"""SSRF-guarded fetcher that writes capped, scrubbed, hash-locked saved copies."""

import hashlib
import http.client
import ipaddress
import re
import socket
import ssl
import time
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from . import validate as v
from .store import new_id
from .validate import Refusal

SOCKET_TIMEOUT = 10
TOTAL_READ_TIMEOUT = 60
MAX_REDIRECTS = 5
REDIRECT_CODES = (301, 302, 303, 307, 308)
CGNAT = ipaddress.ip_network("100.64.0.0/10")

REDACTED = "[REDACTED]"
TRUNCATED = "[TRUNCATED]"

_KEY_BEGIN = r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
_KEY_BLOCK = re.compile(_KEY_BEGIN + r"[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")
_KEY_CUT_OFF = re.compile(_KEY_BEGIN + r"[\s\S]*\Z")
_TOKENS = [
    re.compile(p)
    for p in (
        r"sk-ant-[A-Za-z0-9_-]{8,}",
        r"sk-[A-Za-z0-9_-]{16,}",
        r"ghp_[A-Za-z0-9]{16,}",
        r"AKIA[0-9A-Z]{16}",
        r"Bearer [A-Za-z0-9._~+/-]{12,}",
    )
]


def _blocked(reason):
    return Refusal(f"blocked_address: {reason}")


# -- address checks ------------------------------------------------------
def _unwrap(ip):
    """Reduce IPv6 wrappers to the IPv4 address that would really be reached."""
    if ip.version == 6:
        return ip.ipv4_mapped or ip.sixtofour or ip
    return ip


def is_forbidden(ip, allow_loopback=False):
    ip = _unwrap(ip)
    if ip.is_loopback:
        return not allow_loopback
    return (
        not ip.is_global  # private LAN, link-local/metadata, documentation, ...
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (ip.version == 4 and ip in CGNAT)
        or (ip.version == 6 and ip.is_site_local)
    )


def resolve(host, port, allow_loopback=False):
    """Return the validated addresses for host. One bad address refuses them all."""
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        name = host.rstrip(".").lower()
        if name == "localhost" or name.endswith(".localhost"):
            addresses = [ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")]
        else:
            try:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except (OSError, UnicodeError) as e:
                raise Refusal(f"cannot resolve host {host!r}: {e}") from None
            addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    for ip in addresses:
        if is_forbidden(ip, allow_loopback):
            raise _blocked(f"{host} resolves to forbidden address {ip}")
    if not addresses:
        raise Refusal(f"cannot resolve host {host!r}")
    return list(dict.fromkeys(str(_unwrap(ip)) for ip in addresses))


# -- HTTP ----------------------------------------------------------------
def _dial(addresses, port):
    error = None
    for address in addresses:
        try:
            return socket.create_connection((address, port), timeout=SOCKET_TIMEOUT)
        except OSError as e:
            error = e
    raise error


class _PinnedHTTP(http.client.HTTPConnection):
    """Connects to already validated addresses: no proxy, no second DNS lookup."""

    addresses = ()

    def connect(self):
        self.sock = _dial(self.addresses, self.port)


class _PinnedHTTPS(_PinnedHTTP):
    default_port = 443

    def connect(self):
        super().connect()
        context = ssl.create_default_context()
        self.sock = context.wrap_socket(self.sock, server_hostname=self.host)


def _open(url, allow_loopback):
    """Validate one hop and send the request. Returns (connection, response)."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError as e:
        raise Refusal(f"invalid URL {url!r}: {e}") from None
    if parts.scheme not in ("http", "https"):
        raise _blocked(f"scheme {parts.scheme!r} is not allowed (http and https only)")
    if not host:
        raise Refusal(f"invalid URL {url!r}: no host")
    secure = parts.scheme == "https"
    port = port if port is not None else (443 if secure else 80)
    addresses = resolve(host, port, allow_loopback)
    if parts.username is not None or parts.password is not None:
        raise Refusal("URLs with embedded credentials are not supported")

    connection = (_PinnedHTTPS if secure else _PinnedHTTP)(host, port)
    connection.addresses = addresses
    keep = "/%:=&?~#+!$,;'@()*[]"
    target = quote(parts.path or "/", safe=keep)
    if parts.query:
        target += "?" + quote(parts.query, safe=keep)
    try:
        connection.request("GET", target, headers={"User-Agent": "crosscheck",
                                                   "Accept": "*/*", "Connection": "close"})
        return connection, connection.getresponse()
    except BaseException:
        connection.close()
        raise


def _read_capped(response, limit):
    """Read at most limit + 1 raw bytes, with an overall deadline."""
    expected, deadline = response.length, time.monotonic() + TOTAL_READ_TIMEOUT
    wanted = limit + 1 if expected is None else min(limit + 1, expected)
    chunks, size = [], 0
    while size < wanted:
        if time.monotonic() > deadline:
            raise Refusal("timed out reading the response body")
        chunk = response.read1(min(wanted - size, 65536))
        if not chunk:
            if expected is not None:
                raise Refusal("connection closed before the full response arrived")
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def download(url, limit, allow_loopback=False):
    """GET url, re-validating every redirect hop. Returns (final_url, bytes)."""
    current = url
    try:
        for _ in range(MAX_REDIRECTS + 1):
            connection, response = _open(current, allow_loopback)
            try:
                if response.status in REDIRECT_CODES:
                    location = response.getheader("Location")
                    if not location:
                        raise Refusal(f"HTTP {response.status} without a Location header")
                    location = location.encode("latin-1", "replace").decode("utf-8", "replace")
                    current = urljoin(current, location)
                    continue
                if not 200 <= response.status < 300:
                    raise Refusal(f"HTTP {response.status} from {current}")
                final_url = urlunsplit(urlsplit(current)._replace(fragment=""))
                return final_url, _read_capped(response, limit)
            finally:
                connection.close()
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise Refusal(f"fetch failed for {current}: {type(e).__name__}: {e}") from None
    raise Refusal(f"more than {MAX_REDIRECTS} redirects starting at {url}")


# -- saved copies --------------------------------------------------------
def scrub(text, truncated=False):
    """Replace secrets with [REDACTED]. Returns (text, replacements)."""
    text, total = _KEY_BLOCK.subn(REDACTED, text)
    if truncated:
        text, n = _KEY_CUT_OFF.subn(REDACTED, text)
        total += n
    for pattern in _TOKENS:
        text, n = pattern.subn(REDACTED, text)
        total += n
    return text, total


def _check_eligible(store, task_id):
    task = store.task(task_id)
    if task["status"] != "open":
        raise Refusal(f"task {task_id} is closed")
    store.open_line(task["line_id"])
    return task


def fetch(store, task_id, url, allow_loopback=False, max_bytes=None):
    if max_bytes is not None:
        v.integer(max_bytes, "--max-bytes", 1)
    _check_eligible(store, task_id)
    limit = max_bytes or store.max_source_bytes()
    final_url, raw = download(url, limit, allow_loopback)

    truncated = len(raw) > limit
    body, redactions = scrub(raw[:limit].decode("utf-8", errors="replace"), truncated)
    if truncated:
        body += f"\n{TRUNCATED}\n"
    data = body.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    source_id = new_id("src")
    path = store.source_path(source_id)
    with store.tx() as db:
        task = _check_eligible(store, task_id)  # may have changed during the download
        store.write_file(path, data)
        db.execute(
            "INSERT INTO sources (source_id, task_id, line_id, url, final_url, sha256, truncated,"
            " redactions_count, fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (source_id, task_id, task["line_id"], url, final_url, digest, int(truncated),
             redactions, store.stamp()),
        )
    return {"source_id": source_id, "task_id": task_id, "url": url, "final_url": final_url,
            "file_path": str(path), "sha256": digest, "truncated": truncated,
            "redactions_count": redactions}


def read_saved_copy(store, source):
    """Text of a saved copy, refusing if the file no longer matches its hash."""
    source_id = source["source_id"]
    try:
        data = store.source_path(source_id).read_bytes()
    except OSError as e:
        raise Refusal(f"saved copy {source_id} cannot be read: {e}") from None
    if hashlib.sha256(data).hexdigest() != source["sha256"]:
        raise Refusal(f"saved copy {source_id} was modified after it was fetched (sha256 mismatch)")
    return data.decode("utf-8")


def register(cli):
    p = cli.command(
        "fetch", lambda s, a: fetch(s, a.task_id, a.url, a.allow_loopback, a.max_bytes),
        "fetch a URL and save a scrubbed, hash-locked copy")
    p.add_argument("task_id")
    p.add_argument("url")
    p.add_argument("--allow-loopback", action="store_true",
                   help="test only: permit 127.0.0.0/8, ::1 and localhost")
    p.add_argument("--max-bytes", type=int, metavar="N")
