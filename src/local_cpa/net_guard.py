"""
DNS-Rebinding-Immune, IP-Pinned Loopback / Private-LAN HTTP Opener for LocalCPA.

IRC § 7216 security invariants:
  - Resolves DNS ONCE via `resolve_and_validate_ip()`, verifying that EVERY returned
    address is strictly loopback (127.0.0.1 / ::1) by default, or RFC-1918 IPv4
    (10/8, 172.16/12, 192.168/16) / IPv6 ULA (fc00::/7) when `allow_private_lan=True`.
  - ALWAYS rejects public IPs, link-local / cloud metadata (169.254.0.0/16, fe80::/10),
    unspecified (0.0.0.0 / ::), and multicast addresses.
  - `build_pinned_opener()` uses custom `http.client.HTTPConnection` / `HTTPSConnection`
    subclasses that open a TCP socket directly to the validated IP address without
    performing a second `socket.getaddrinfo()` lookup (eliminating DNS-rebinding TOCTOU),
    while preserving the `Host` header and TLS SNI `server_hostname = orig_host`.
  - Always bypasses environment proxies (`ProxyHandler({})`) and blocks HTTP redirects
    by default.
  - Pure Python stdlib — zero third-party dependencies.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import urllib.parse
import urllib.request
from typing import Any, List, Optional, Sequence, Tuple, Union

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

_RFC1918_NETWORKS: Tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_IPV6_ULA_NETWORK = ipaddress.ip_network("fc00::/7")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise ValueError(f"Privacy guard blocked HTTP {code} redirect to '{newurl}'.")


def _unwrap_ip(addr: IPAddress) -> IPAddress:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower().strip("[]")
    if h == "localhost":
        return True
    try:
        ip = _unwrap_ip(ipaddress.ip_address(h))
        return ip.is_loopback
    except ValueError:
        return False


def is_private_lan_ip(addr: IPAddress) -> bool:
    """Return True strictly for RFC-1918 IPv4 or IPv6 ULA addresses (excludes link-local/cloud metadata)."""
    ip = _unwrap_ip(addr)
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _RFC1918_NETWORKS)
    return ip in _IPV6_ULA_NETWORK


def _is_ip_allowed(ip: IPAddress, *, allow_private_lan: bool) -> bool:
    unwrapped = _unwrap_ip(ip)
    if unwrapped.is_unspecified or unwrapped.is_multicast or unwrapped.is_link_local:
        return False
    if unwrapped.is_loopback:
        return True
    if allow_private_lan and is_private_lan_ip(unwrapped):
        return True
    return False


def resolve_and_validate_ips(
    url: str,
    *,
    allow_private_lan: bool = False,
) -> Tuple[List[str], str, int]:
    """
    Validate `url` scheme (`http`/`https`), resolve its hostname via `socket.getaddrinfo`,
    verify EVERY resolved IP is loopback (or RFC-1918/ULA private LAN when
    `allow_private_lan=True`), and return `(validated_ips, orig_host, port)` with
    deduplicated IPs in resolution order.

    Rejects public, link-local (including cloud metadata 169.254.169.254),
    unspecified (0.0.0.0 / ::), and multicast IP addresses.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Privacy guard: invalid local LLM URL.")
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Privacy guard: invalid local LLM URL (expected http:// or https:// with hostname).")

    orig_host = parsed.hostname.strip().lower().strip("[]")
    if not allow_private_lan and not is_loopback_host(orig_host):
        raise ValueError(
            "Privacy guard: LocalCPA only connects to loopback hosts "
            "(127.0.0.1 / localhost / ::1) unless allow_private_lan=True for an office RFC-1918 LAN server."
        )

    # If hostname is a literal IP, validate it before calling getaddrinfo as well
    try:
        literal_ip = _unwrap_ip(ipaddress.ip_address(orig_host))
    except ValueError:
        literal_ip = None

    if literal_ip is not None and not _is_ip_allowed(literal_ip, allow_private_lan=allow_private_lan):
        if allow_private_lan:
            raise ValueError(
                f"Privacy guard: host '{orig_host}' is not loopback or RFC-1918/ULA private LAN."
            )
        raise ValueError(f"Privacy guard: host '{orig_host}' is not a loopback address.")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(orig_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Could not resolve local LLM host '{orig_host}': {exc}") from exc

    if not infos:
        raise ValueError(f"Could not resolve local LLM host '{orig_host}'.")

    validated_ips: List[str] = []
    seen_ips: set[str] = set()
    for info in infos:
        raw_addr = str(info[4][0])
        clean_addr = raw_addr.split("%", 1)[0]
        resolved_ip = _unwrap_ip(ipaddress.ip_address(clean_addr))
        if not _is_ip_allowed(resolved_ip, allow_private_lan=allow_private_lan):
            if allow_private_lan:
                raise ValueError(
                    f"Privacy guard: host '{orig_host}' resolved to disallowed IP '{raw_addr}' "
                    "(only loopback or RFC-1918/ULA private LAN allowed)."
                )
            raise ValueError(
                f"Privacy guard: host '{orig_host}' resolved to non-loopback IP '{raw_addr}'."
            )
        ip_str = str(resolved_ip)
        if ip_str not in seen_ips:
            seen_ips.add(ip_str)
            validated_ips.append(ip_str)

    assert validated_ips
    return validated_ips, orig_host, int(port)


def resolve_and_validate_ip(
    url: str,
    *,
    allow_private_lan: bool = False,
) -> Tuple[str, str, int]:
    """
    Validate `url` scheme (`http`/`https`), resolve its hostname via `socket.getaddrinfo`,
    verify EVERY resolved IP is loopback (or RFC-1918/ULA private LAN when
    `allow_private_lan=True`), and return `(validated_ip, orig_host, port)`.
    """
    validated_ips, orig_host, port = resolve_and_validate_ips(
        url, allow_private_lan=allow_private_lan
    )
    return validated_ips[0], orig_host, port


def _connect_pinned_socket(
    pinned_ip: str,
    port: int,
    timeout: Any,
    source_address: Optional[Tuple[str, int]],
) -> socket.socket:
    """
    Open a TCP socket directly to `(pinned_ip, port)` without calling `socket.getaddrinfo`.
    This eliminates DNS-rebinding TOCTOU between validation and connection.
    """
    ip_obj = _unwrap_ip(ipaddress.ip_address(pinned_ip))
    family = socket.AF_INET6 if isinstance(ip_obj, ipaddress.IPv6Address) else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT and timeout is not None:
            sock.settimeout(timeout)
        if source_address:
            sock.bind(source_address)
        sock.connect((str(ip_obj), int(port)))
    except Exception:
        sock.close()
        raise
    return sock


def _connect_pinned_sockets(
    pinned_ips: Sequence[str],
    port: int,
    timeout: Any,
    source_address: Optional[Tuple[str, int]],
) -> socket.socket:
    """
    Try connecting directly to each pre-validated IP in order without calling
    `socket.getaddrinfo`, fixing dual-stack `localhost` (`[::1, 127.0.0.1]`) when
    a local server binds IPv4 only.
    """
    last_err: Optional[OSError] = None
    for ip_str in pinned_ips:
        try:
            return _connect_pinned_socket(ip_str, port, timeout, source_address)
        except OSError as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    raise OSError("No validated IP addresses available for pinned connection.")


def build_pinned_opener(
    validated_ip: Union[str, Sequence[str]],
    orig_host: str,
    *,
    block_redirects: bool = True,
) -> urllib.request.OpenerDirector:
    """
    Build a `urllib.request.OpenerDirector` that:
      - Connects TCP sockets directly to `validated_ip` (single IP or ordered list of
        pre-validated IPs, trying each in order without ever re-resolving DNS).
      - Preserves `Host: orig_host[:port]` and TLS `server_hostname = orig_host`.
      - Ignores all environment proxy variables (`ProxyHandler({})`).
      - Blocks HTTP redirects when `block_redirects=True` (default).
    """
    raw_ips: Sequence[str] = [validated_ip] if isinstance(validated_ip, str) else list(validated_ip)
    clean_ips: List[str] = []
    seen_ips: set[str] = set()
    for item in raw_ips:
        ip_str = str(_unwrap_ip(ipaddress.ip_address(str(item).strip().strip("[]"))))
        if ip_str not in seen_ips:
            seen_ips.add(ip_str)
            clean_ips.append(ip_str)
    if not clean_ips:
        raise ValueError("validated_ip must contain at least one valid IP address.")
    clean_orig_host = str(orig_host or "").strip().lower().strip("[]")
    if not clean_orig_host:
        raise ValueError("orig_host must be a non-empty hostname.")

    class _PinnedHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            self.sock = _connect_pinned_sockets(
                clean_ips,
                self.port,
                self.timeout,
                self.source_address,
            )

    class _PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            raw_sock = _connect_pinned_sockets(
                clean_ips,
                self.port,
                self.timeout,
                self.source_address,
            )
            try:
                if self._tunnel_host:
                    self.sock = raw_sock
                    self._tunnel()
                ctx = self._context if getattr(self, "_context", None) is not None else ssl.create_default_context()
                self.sock = ctx.wrap_socket(raw_sock, server_hostname=clean_orig_host)
            except Exception:
                raw_sock.close()
                raise

    class _PinnedHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req: urllib.request.Request):  # type: ignore[override]
            return self.do_open(_PinnedHTTPConnection, req)

    class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request):  # type: ignore[override]
            return self.do_open(_PinnedHTTPSConnection, req, context=self._context)

    handlers: list[Any] = [
        urllib.request.ProxyHandler({}),
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
    ]
    if block_redirects:
        handlers.append(_NoRedirectHandler())
    return urllib.request.build_opener(*handlers)


def pinned_urlopen(
    req_or_url: Union[str, urllib.request.Request],
    *,
    allow_private_lan: bool = False,
    timeout: float = 30.0,
) -> Any:
    """
    Resolve and validate the target URL once, then execute the request through
    an IP-pinned, proxy-bypassing, redirect-blocking opener.
    """
    url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else str(req_or_url)
    validated_ips, orig_host, _port = resolve_and_validate_ips(url, allow_private_lan=allow_private_lan)
    opener = build_pinned_opener(validated_ips, orig_host, block_redirects=True)
    return opener.open(req_or_url, timeout=timeout)
