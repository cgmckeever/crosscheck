"""Epic 1: Safe SSRF-guarded HTTP/HTTPS fetcher, cap, secret scrubbing, and hash-locked storage."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import re
import socket
import sqlite3
import ssl
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

from crosscheck.clock import format_timestamp
from crosscheck.db import (
    get_max_source_bytes,
    new_id,
    require_line,
    require_task,
    sources_dir_for,
)
from crosscheck.errors import BlockedAddressError, CrossCheckError

SOCKET_TIMEOUT_SECONDS = 10.0
MAX_REDIRECTS = 5
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

_FORBIDDEN_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)

_PEM_FULL_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
_PEM_TRUNCATED_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*$")
_SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"ghp_[A-Za-z0-9]{16,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"Bearer [A-Za-z0-9._~+/-]{12,}"),
)


def is_ip_allowed(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_loopback: bool = False,
) -> bool:
    """Validate whether a parsed IP address is safe to connect to."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped

    if ip_obj.is_loopback:
        return allow_loopback

    if (
        ip_obj.is_unspecified
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
    ):
        return False

    for net in _FORBIDDEN_NETS:
        if ip_obj.version == net.version and ip_obj in net:
            return False

    return bool(ip_obj.is_global)


def _resolve_and_validate_host(
    host: str,
    port: int,
    *,
    allow_loopback: bool,
) -> list[tuple[int, str]]:
    """Resolve host without AI_ADDRCONFIG and verify EVERY address is allowed.

    Parses literal IPs before calling getaddrinfo so offline literal checks
    work cleanly even with networking disabled.
    """
    raw_host = host.strip()
    if not raw_host:
        raise CrossCheckError("URL is missing a hostname.")

    ip_candidate = raw_host.split("%", 1)[0]
    literal_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        literal_ip = ipaddress.ip_address(ip_candidate)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not is_ip_allowed(literal_ip, allow_loopback=allow_loopback):
            raise BlockedAddressError(f"Forbidden IP literal '{raw_host}'.")
        # If IPv4-mapped IPv6 was allowed (e.g. ::ffff:127.0.0.1 with --allow-loopback),
        # connect via the unwrapped IPv4 address for reliable dual-stack behavior.
        if isinstance(literal_ip, ipaddress.IPv6Address) and literal_ip.ipv4_mapped is not None:
            return [(socket.AF_INET, str(literal_ip.ipv4_mapped))]
        family = socket.AF_INET6 if literal_ip.version == 6 else socket.AF_INET
        return [(family, str(literal_ip))]

    try:
        infos = socket.getaddrinfo(raw_host, port, 0, socket.SOCK_STREAM, 0, 0)
    except OSError as exc:
        raise CrossCheckError(f"DNS resolution failed for '{raw_host}': {exc}") from exc

    if not infos:
        raise CrossCheckError(f"DNS resolution returned no addresses for '{raw_host}'.")

    candidates: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()
    for family, _socktype, _proto, _canon, sockaddr in infos:
        ip_str = str(sockaddr[0])
        clean_ip = ip_str.split("%", 1)[0]
        try:
            parsed_ip = ipaddress.ip_address(clean_ip)
        except ValueError as exc:
            raise BlockedAddressError(f"Unparseable resolved IP '{ip_str}' for '{raw_host}'.") from exc
        if not is_ip_allowed(parsed_ip, allow_loopback=allow_loopback):
            raise BlockedAddressError(
                f"Hostname '{raw_host}' resolved to forbidden address '{ip_str}'."
            )
        target_family = family
        target_ip = clean_ip
        if isinstance(parsed_ip, ipaddress.IPv6Address) and parsed_ip.ipv4_mapped is not None:
            target_family = socket.AF_INET
            target_ip = str(parsed_ip.ipv4_mapped)
        pair = (target_family, target_ip)
        if pair not in seen:
            seen.add(pair)
            candidates.append(pair)

    return candidates


class _DirectHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection connecting directly to a pre-validated IP (no DNS, no proxy)."""

    def __init__(
        self,
        connect_ip: str,
        port: int,
        *,
        host_header: str,
        timeout: float = SOCKET_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(host=connect_ip, port=port, timeout=timeout)
        self._connect_ip = connect_ip
        self._host_header = host_header

    def connect(self) -> None:
        self.sock = socket.create_connection((self._connect_ip, self.port), self.timeout)


class _DirectHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection connecting directly to a pre-validated IP with SNI for original host."""

    def __init__(
        self,
        connect_ip: str,
        port: int,
        *,
        sni_host: str,
        host_header: str,
        timeout: float = SOCKET_TIMEOUT_SECONDS,
    ) -> None:
        ctx = ssl.create_default_context()
        super().__init__(host=connect_ip, port=port, timeout=timeout, context=ctx)
        self._connect_ip = connect_ip
        self._sni_host = sni_host
        self._host_header = host_header

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._connect_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._sni_host)


def _format_host_header(scheme: str, host: str, port: int) -> str:
    formatted_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    default_port = 443 if scheme == "https" else 80
    if port != default_port:
        return f"{formatted_host}:{port}"
    return formatted_host


def _open_request(
    scheme: str,
    host: str,
    port: int,
    target_path: str,
    candidates: list[tuple[int, str]],
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    """Open direct connection to one of the validated IPs and return (conn, response)."""
    host_header = _format_host_header(scheme, host, port)
    headers = {
        "Host": host_header,
        "User-Agent": "crosscheck/0.1",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    last_exc: Exception | None = None
    for _family, ip_str in candidates:
        conn: http.client.HTTPConnection
        if scheme == "https":
            conn = _DirectHTTPSConnection(
                ip_str,
                port,
                sni_host=host,
                host_header=host_header,
                timeout=SOCKET_TIMEOUT_SECONDS,
            )
        else:
            conn = _DirectHTTPConnection(
                ip_str,
                port,
                host_header=host_header,
                timeout=SOCKET_TIMEOUT_SECONDS,
            )
        try:
            conn.request("GET", target_path, headers=headers)
            resp = conn.getresponse()
            return conn, resp
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            last_exc = exc
            try:
                conn.close()
            except Exception:
                pass
            continue

    raise CrossCheckError(f"Failed to fetch '{scheme}://{host}:{port}{target_path}': {last_exc}")


def scrub_secrets(text: str, *, truncated: bool) -> tuple[str, int]:
    """Scrub secret patterns in the exact PRD E1.2 order and return (scrubbed_text, count)."""
    total = 0

    text, n = _PEM_FULL_RE.subn("[REDACTED]", text)
    total += n

    if truncated:
        text, n = _PEM_TRUNCATED_RE.subn("[REDACTED]", text)
        total += n

    for pat in _SECRET_PATTERNS:
        text, n = pat.subn("[REDACTED]", text)
        total += n

    return text, total


def _download_with_ssrf_guard(
    url: str,
    *,
    allow_loopback: bool,
    max_bytes: int,
) -> tuple[str, bytes, bool]:
    """Fetch URL directly with SSRF & redirect validation, returning (final_url, raw_bytes, truncated)."""
    current_url = url
    for hop in range(MAX_REDIRECTS + 1):
        parsed = urllib.parse.urlsplit(current_url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise BlockedAddressError(f"Unsupported scheme '{parsed.scheme}' in URL '{current_url}'.")

        host = parsed.hostname
        if not host:
            raise CrossCheckError(f"URL '{current_url}' is missing a host.")

        try:
            port = parsed.port
        except ValueError as exc:
            raise CrossCheckError(f"Invalid port in URL '{current_url}': {exc}") from exc
        if port is None:
            port = 443 if scheme == "https" else 80

        candidates = _resolve_and_validate_host(host, port, allow_loopback=allow_loopback)

        target_path = parsed.path or "/"
        if parsed.query:
            target_path = f"{target_path}?{parsed.query}"

        conn, resp = _open_request(scheme, host, port, target_path, candidates)
        try:
            status = resp.status
            if status in REDIRECT_STATUSES:
                if hop >= MAX_REDIRECTS:
                    raise CrossCheckError(f"Too many redirects (> {MAX_REDIRECTS}) fetching '{url}'.")
                location = resp.getheader("Location")
                if not location:
                    raise CrossCheckError(f"Redirect HTTP {status} missing Location header.")
                current_url = urllib.parse.urljoin(current_url, location)
                continue

            if 300 <= status < 400:
                raise CrossCheckError(f"Unsupported HTTP redirect status {status} for '{current_url}'.")

            if not (200 <= status < 300):
                raise CrossCheckError(f"HTTP error {status} fetching '{current_url}'.")

            try:
                raw = resp.read(max_bytes + 1)
            except (OSError, http.client.HTTPException) as exc:
                raise CrossCheckError(f"Error reading response body from '{current_url}': {exc}") from exc

            truncated = len(raw) > max_bytes
            if truncated:
                raw = raw[:max_bytes]
            return current_url, raw, truncated
        finally:
            try:
                conn.close()
            except Exception:
                pass

    raise CrossCheckError(f"Too many redirects (> {MAX_REDIRECTS}) fetching '{url}'.")


def fetch_source(
    conn: sqlite3.Connection,
    *,
    root: Path,
    task_id: str,
    url: str,
    now: datetime,
    allow_loopback: bool = False,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """Fetch, scrub, hash-lock, and record a source for an open task."""
    task = require_task(conn, task_id)
    if task["status"] != "open":
        raise CrossCheckError(f"Cannot fetch for task '{task_id}': task status is '{task['status']}'.")
    line = require_line(conn, task["line_id"])
    if line["status"] != "open":
        raise CrossCheckError(
            f"Cannot fetch for task '{task_id}': line '{line['line_id']}' status is '{line['status']}'."
        )

    if max_bytes is not None:
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
            raise CrossCheckError("--max-bytes must be an integer >= 1.")
        limit = max_bytes
    else:
        limit = get_max_source_bytes(conn)

    if not isinstance(url, str) or not url.strip():
        raise CrossCheckError("URL must be a non-empty string.")

    final_url, raw_bytes, truncated = _download_with_ssrf_guard(
        url.strip(),
        allow_loopback=allow_loopback,
        max_bytes=limit,
    )

    text = raw_bytes.decode("utf-8", errors="replace")
    scrubbed, redactions_count = scrub_secrets(text, truncated=truncated)
    if truncated:
        scrubbed = scrubbed + "\n[TRUNCATED]\n"

    final_bytes = scrubbed.encode("utf-8")
    digest = hashlib.sha256(final_bytes).hexdigest()

    source_id = new_id("src")
    sources_dir = sources_dir_for(root)
    sources_dir.mkdir(parents=True, exist_ok=True)
    file_path = (sources_dir / f"{source_id}.txt").resolve()

    ts = format_timestamp(now)
    file_path.write_bytes(final_bytes)
    try:
        conn.execute(
            """
            INSERT INTO sources (
                source_id, task_id, line_id, url, final_url,
                file_path, sha256, truncated, redactions_count, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source_id,
                task_id,
                task["line_id"],
                url.strip(),
                final_url,
                str(file_path),
                digest,
                1 if truncated else 0,
                redactions_count,
                ts,
            ),
        )
        conn.commit()
    except Exception:
        try:
            file_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return {
        "source_id": source_id,
        "task_id": task_id,
        "url": url.strip(),
        "final_url": final_url,
        "file_path": str(file_path),
        "sha256": digest,
        "truncated": truncated,
        "redactions_count": redactions_count,
    }
