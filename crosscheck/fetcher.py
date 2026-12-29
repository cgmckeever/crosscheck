"""SSRF-guarded fetcher and secret scrubber. Agents never write saved copies; this does."""

import hashlib
import http.client
import ipaddress
import re
import socket
import ssl
import time
from urllib.parse import quote, urldefrag, urljoin, urlsplit

from .util import Refusal, new_id

SOCKET_TIMEOUT = 10
TOTAL_READ_TIMEOUT = 60
MAX_REDIRECTS = 5
REDIRECTS = (301, 302, 303, 307, 308)
REDACTED = "[REDACTED]"
TRUNCATED = "[TRUNCATED]"

CGNAT = ipaddress.ip_network("100.64.0.0/10")
SITE_LOCAL = ipaddress.ip_network("fec0::/10")

_KEY_BEGIN = r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
PRIVATE_KEY = re.compile(_KEY_BEGIN + r"[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")
CUT_PRIVATE_KEY = re.compile(_KEY_BEGIN + r"[\s\S]*\Z")
TOKEN_PATTERNS = [
    re.compile(pattern)
    for pattern in (
        r"sk-ant-[A-Za-z0-9_-]{8,}",
        r"sk-[A-Za-z0-9_-]{16,}",
        r"ghp_[A-Za-z0-9]{16,}",
        r"AKIA[0-9A-Z]{16}",
        r"Bearer [A-Za-z0-9._~+/-]{12,}",
    )
]


def blocked(reason):
    return Refusal(f"blocked_address: {reason}")


def check_ip(ip, allow_loopback):
    """Return the address to connect to, or refuse with blocked_address."""
    target = getattr(ip, "ipv4_mapped", None) or ip
    if target.is_loopback:
        if allow_loopback:
            return target
        raise blocked(f"{ip} is a loopback address")
    embedded = [getattr(target, "sixtofour", None), *(getattr(target, "teredo", None) or ())]
    for candidate in [target, *filter(None, embedded)]:
        if (
            not candidate.is_global
            or candidate.is_private
            or candidate.is_link_local
            or candidate.is_multicast
            or candidate.is_reserved
            or candidate.is_unspecified
            or candidate.is_loopback
            or (candidate.version == 4 and candidate in CGNAT)
            or (candidate.version == 6 and candidate in SITE_LOCAL)
        ):
            raise blocked(f"{ip} is not a public address")
    return target


def resolve(host, port, allow_loopback):
    """Validate every address a host maps to, and return them for a direct connection."""
    try:
        return [str(check_ip(ipaddress.ip_address(host), allow_loopback))]
    except ValueError:
        pass  # not an IP literal
    if host.rstrip(".").lower() == "localhost":
        if not allow_loopback:
            raise blocked("localhost is a loopback address")
        return ["127.0.0.1", "::1"]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise Refusal(f"cannot resolve host {host!r}: {exc}")
    # Checking all of them before connecting means one forbidden answer refuses the host.
    found = [str(check_ip(ipaddress.ip_address(info[4][0]), allow_loopback)) for info in infos]
    if not found:
        raise Refusal(f"host {host!r} has no addresses")
    return list(dict.fromkeys(found))


def _connect_any(addresses, port):
    error = None
    for address in addresses:
        try:
            return socket.create_connection((address, port), SOCKET_TIMEOUT)
        except OSError as exc:
            error = exc
    raise error


class _PinnedHTTP(http.client.HTTPConnection):
    """Connects straight to validated IPs: no second DNS lookup and no environment proxy."""

    def __init__(self, host, port, addresses):
        super().__init__(host, port, timeout=SOCKET_TIMEOUT)
        self.addresses = addresses

    def connect(self):
        self.sock = _connect_any(self.addresses, self.port)


class _PinnedHTTPS(_PinnedHTTP):
    default_port = 443

    def connect(self):
        super().connect()
        self.sock = ssl.create_default_context().wrap_socket(self.sock, server_hostname=self.host)


def _split(url):
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise Refusal(f"invalid URL {url!r}: {exc}")
    if parts.scheme not in ("http", "https"):
        raise blocked(f"scheme {parts.scheme!r} is not allowed, only http and https")
    if not parts.hostname:
        raise Refusal(f"invalid URL {url!r}: no host")
    return parts, port if port is not None else (443 if parts.scheme == "https" else 80)


def _read_body(response, limit):
    """Read at most limit + 1 bytes, so the caller can tell a full body from a cut one."""
    chunks, size, deadline = [], 0, time.monotonic() + TOTAL_READ_TIMEOUT
    while size <= limit:
        if time.monotonic() > deadline:
            raise Refusal(f"response took longer than {TOTAL_READ_TIMEOUT}s")
        chunk = response.read1(min(65536, limit + 1 - size))
        if not chunk:
            if response.length:
                raise Refusal("connection closed before the full response arrived")
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def download(url, limit, allow_loopback=False):
    """Return (final_url, raw bytes up to limit + 1), re-validating every redirect hop."""
    current = urldefrag(url.strip()).url
    for _ in range(MAX_REDIRECTS + 1):
        parts, port = _split(current)
        addresses = resolve(parts.hostname, port, allow_loopback)
        if parts.username is not None or parts.password is not None:
            raise Refusal("URLs with embedded credentials are not allowed")
        kind = _PinnedHTTPS if parts.scheme == "https" else _PinnedHTTP
        connection = kind(parts.hostname, port, addresses)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        try:
            connection.request(
                "GET",
                quote(target, safe="/%:=&?~#+!$,;'@()*[]"),
                headers={"User-Agent": "crosscheck", "Accept-Encoding": "identity", "Connection": "close"},
            )
            response = connection.getresponse()
            if 200 <= response.status < 300:
                return current, _read_body(response, limit)
            location = response.getheader("Location")
            if response.status not in REDIRECTS:
                raise Refusal(f"HTTP {response.status} from {current}")
            if not location:
                raise Refusal(f"HTTP {response.status} from {current} without a Location header")
            current = urldefrag(urljoin(current, location)).url
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise Refusal(f"fetch of {current} failed: {type(exc).__name__}: {exc}")
        finally:
            connection.close()
    raise Refusal(f"more than {MAX_REDIRECTS} redirects")


def scrub(text, truncated):
    """Replace known secret shapes, in a fixed order. Returns (text, replacement count)."""
    text, total = PRIVATE_KEY.subn(REDACTED, text)
    if truncated:
        text, count = CUT_PRIVATE_KEY.subn(REDACTED, text)
        total += count
    for pattern in TOKEN_PATTERNS:
        text, count = pattern.subn(REDACTED, text)
        total += count
    return text, total


def _check_task(app, task_id):
    task = app.task(task_id)
    if task["status"] != "open":
        raise Refusal(f"task {task_id} is closed")
    app.open_line(task["line_id"])


def fetch(app, task_id, url, allow_loopback=False, max_bytes=None):
    _check_task(app, task_id)
    limit = max_bytes or app.max_source_bytes()
    final_url, raw = download(url, limit, allow_loopback)
    truncated = len(raw) > limit
    text, redactions = scrub(raw[:limit].decode("utf-8", errors="replace"), truncated)
    if truncated:
        text += f"\n{TRUNCATED}\n"
    data = text.encode("utf-8")
    source_id = new_id("src")
    path = app.source_path(source_id)
    digest = hashlib.sha256(data).hexdigest()
    with app.tx():
        _check_task(app, task_id)  # the task may have closed while we were downloading
        app.insert(
            "sources",
            source_id=source_id,
            task_id=task_id,
            url=url,
            final_url=final_url,
            sha256=digest,
            truncated=truncated,
            redactions_count=redactions,
            fetched_at=app.stamp(),
        )
        app.write_file(path, data)
    return {
        "source_id": source_id,
        "task_id": task_id,
        "url": url,
        "final_url": final_url,
        "file_path": str(path),
        "sha256": digest,
        "truncated": truncated,
        "redactions_count": redactions,
    }


def read_verified(app, source):
    """Read a saved copy, refusing if it is missing or no longer matches its hash."""
    path = app.source_path(source["source_id"])
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise Refusal(f"saved copy for {source['source_id']} cannot be read: {exc}")
    if hashlib.sha256(data).hexdigest() != source["sha256"]:
        raise Refusal(f"saved copy for {source['source_id']} was modified: sha256 mismatch")
    return data.decode("utf-8")
