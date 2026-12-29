"""SSRF-guarded HTTP(S) GET.

Every hop is resolved once, every resolved address is checked, and the socket
connects to a checked address. Environment proxies are never consulted.
"""

import http.client
import ipaddress
import socket
import ssl
import time
from dataclasses import dataclass
from urllib.parse import quote, urldefrag, urljoin, urlsplit

from .errors import BlockedAddress, CrossCheckError

SOCKET_TIMEOUT = 10
BODY_DEADLINE = 60
MAX_REDIRECTS = 5
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
CGNAT = ipaddress.ip_network("100.64.0.0/10")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class Target:
    url: str
    scheme: str
    host: str
    port: int
    request_path: str
    addresses: list[IPAddress]


@dataclass(frozen=True)
class Response:
    final_url: str
    body: bytes
    truncated: bool


def unwrap(ip: IPAddress) -> IPAddress:
    """Reduce an IPv4-mapped IPv6 address to the IPv4 address it reaches."""
    return getattr(ip, "ipv4_mapped", None) or ip


def is_allowed(ip: IPAddress, allow_loopback: bool) -> bool:
    ip = unwrap(ip)
    if ip.is_loopback:
        return allow_loopback
    # 6to4 embeds an IPv4 destination, which has to be acceptable as well.
    embedded = getattr(ip, "sixtofour", None)
    if embedded is not None and not is_allowed(embedded, False):
        return False
    return not (
        ip.is_private
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
        or getattr(ip, "is_site_local", False)
        or (ip.version == 4 and ip in CGNAT)
    )


def resolve(host: str, port: int) -> list[IPAddress]:
    """Classify literals without the resolver; look hostnames up exactly once."""
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    if host.lower().rstrip(".") == "localhost":
        return [ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise CrossCheckError(f"cannot resolve host {host!r}: {exc}") from None
    addresses = list(dict.fromkeys(ipaddress.ip_address(info[4][0]) for info in infos))
    if not addresses:
        raise CrossCheckError(f"host {host!r} has no addresses")
    return addresses


def check_url(url: str, allow_loopback: bool) -> Target:
    """Parse one hop and refuse it unless every address it resolves to is allowed."""
    url = urldefrag(url).url
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
        if host and not host.isascii():
            host = host.encode("idna").decode("ascii")
    except ValueError as exc:
        raise CrossCheckError(f"invalid URL {url!r}: {exc}") from None
    if parts.scheme not in ("http", "https"):
        raise BlockedAddress(f"scheme {parts.scheme!r} is not http or https")
    if not host:
        raise CrossCheckError(f"invalid URL {url!r}: no host")
    if any(char <= " " or char == "\x7f" for char in host):
        raise CrossCheckError(f"invalid URL {url!r}: whitespace or control character in host")
    if port is None:
        port = 443 if parts.scheme == "https" else 80

    addresses = resolve(host, port)
    for ip in addresses:
        if not is_allowed(ip, allow_loopback):
            raise BlockedAddress(f"{host} resolves to forbidden address {ip}")
    if parts.username is not None or parts.password is not None:
        raise CrossCheckError("URLs with embedded credentials are not supported")

    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=~")
    if parts.query:
        path += "?" + quote(parts.query, safe="/%:@!$&'()*+,;=~?[]")
    return Target(url, parts.scheme, host, port, path, [unwrap(ip) for ip in addresses])


def open_socket(target: Target) -> socket.socket:
    """Connect to the first reachable checked address, adding TLS for https."""
    failure: Exception | None = None
    for ip in target.addresses:
        family = socket.AF_INET if ip.version == 4 else socket.AF_INET6
        sock = None
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.settimeout(SOCKET_TIMEOUT)
            sock.connect((str(ip), target.port))
            if target.scheme == "https":
                context = ssl.create_default_context()
                sock = context.wrap_socket(sock, server_hostname=target.host)
            return sock
        except OSError as exc:
            if sock is not None:
                sock.close()
            failure = exc
    raise CrossCheckError(f"cannot connect to {target.host}:{target.port}: {failure}")


def read_body(response: http.client.HTTPResponse, limit: int) -> bytes:
    """Read up to `limit` bytes, refusing bodies that end early or trickle in."""
    deadline = time.monotonic() + BODY_DEADLINE
    body = bytearray()
    while len(body) < limit:
        chunk = response.read1(limit - len(body))
        if not chunk:
            if response.length:
                raise CrossCheckError("connection closed before the full body arrived")
            break
        body += chunk
        if time.monotonic() > deadline:
            raise CrossCheckError(f"response body took longer than {BODY_DEADLINE}s")
    return bytes(body)


def fetch(url: str, *, limit: int, allow_loopback: bool = False) -> Response:
    """GET `url`, following checked redirects, keeping at most `limit` bytes."""
    for _ in range(MAX_REDIRECTS + 1):
        target = check_url(url, allow_loopback)
        connection_class = (
            http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        )
        connection = connection_class(target.host, target.port, timeout=SOCKET_TIMEOUT)
        # With a socket already in place http.client never resolves or connects.
        connection.sock = open_socket(target)
        try:
            connection.request("GET", target.request_path, headers={"User-Agent": "crosscheck"})
            with connection.getresponse() as response:
                if 200 <= response.status < 300:
                    raw = read_body(response, limit + 1)
                    return Response(target.url, raw[:limit], len(raw) > limit)
                if response.status not in REDIRECT_STATUSES:
                    raise CrossCheckError(f"HTTP status {response.status} from {target.url}")
                location = response.getheader("Location")
        except (OSError, http.client.HTTPException) as exc:
            detail = str(exc) or type(exc).__name__
            raise CrossCheckError(f"fetching {target.url} failed: {detail}") from None
        finally:
            connection.close()
        if not location:
            raise CrossCheckError(f"redirect without a Location from {target.url}")
        try:
            url = urljoin(target.url, location)
        except ValueError as exc:
            raise CrossCheckError(f"invalid redirect target {location!r}: {exc}") from None
    raise CrossCheckError(f"more than {MAX_REDIRECTS} redirects")
