"""Pinned, redirect-free HTTP(S) with SSRF and response-size controls.

No environment proxy is used: credentials must not unexpectedly traverse a
proxy.  Every resolved address is checked and the connection is pinned to the
selected address, preventing a second DNS answer from rebinding the request.
TLS still verifies the original hostname through SNI/hostname checking.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit


class NetworkError(RuntimeError):
    pass


@dataclass
class URLPolicy:
    scheme: str
    hostname: str
    port: int
    address: str
    path: str
    origin: str


_EXPLICIT_LOCAL_V4 = tuple(ipaddress.ip_network(network) for network in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))
_EXPLICIT_LOCAL_V6 = tuple(ipaddress.ip_network(network) for network in (
    "::1/128", "fc00::/7",
))


def canonical_origin(url: str) -> str:
    parsed = _parse(url)
    default = 443 if parsed.scheme == "https" else 80
    effective_port = parsed.port or default
    port = "" if effective_port == default else f":{effective_port}"
    host = parsed.hostname.lower().rstrip(".")
    if ":" in host:
        host = "[" + host + "]"
    return f"{parsed.scheme}://{host}{port}"


def _parse(url: str) -> Any:
    if not isinstance(url, str) or len(url) > 4096 or any(ord(c) < 32 for c in url):
        raise NetworkError("некорректный URL")
    try:
        parsed = urlsplit(url.strip())
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise NetworkError("некорректный URL или port") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise NetworkError("разрешены только http/https URL")
    if parsed.username or parsed.password or parsed.fragment:
        raise NetworkError("credentials и fragment в URL запрещены")
    try:
        hostname = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise NetworkError("некорректное имя хоста") from exc
    if not hostname or len(hostname) > 253:
        raise NetworkError("некорректное имя хоста")
    return parsed


def resolve_policy(url: str, *, allow_private: bool) -> URLPolicy:
    parsed = _parse(url)
    hostname = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise NetworkError(f"DNS не разрешил {hostname}: {exc}") from exc
    if not infos:
        raise NetworkError("DNS вернул пустой ответ")
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    for raw in addresses:
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise NetworkError("DNS вернул некорректный адрес") from exc
        # Do not let an IPv4-mapped IPv6 answer hide the actual IPv4 policy.
        ip = getattr(ip, "ipv4_mapped", None) or ip
        non_unicast = ip.is_unspecified or ip.is_multicast or ip.is_link_local
        public_unicast = ip.is_global and not ip.is_reserved
        networks = _EXPLICIT_LOCAL_V4 if ip.version == 4 else _EXPLICIT_LOCAL_V6
        explicit_local = any(ip in network for network in networks)
        # Public HTTPS backends remain available in both modes.  The private
        # opt-in adds only loopback/RFC1918/ULA; link-local metadata, multicast,
        # CGNAT, benchmarking and other non-global space are never allowed.
        prohibited = non_unicast or not (public_unicast or (allow_private and explicit_local))
        if prohibited:
            kind = ("non-unicast/link-local" if non_unicast else
                    "private/loopback" if not allow_private else "non-public/non-LAN")
            raise NetworkError(f"адрес {raw} запрещён политикой ({kind})")
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    origin = canonical_origin(url)
    return URLPolicy(parsed.scheme, hostname, port, addresses[0], path, origin)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, address: str, port: int, server_hostname: str, timeout: float) -> None:
        super().__init__(address, port, timeout=timeout,
                         context=ssl.create_default_context())
        self._server_hostname = server_hostname

    def connect(self) -> None:
        self.sock = socket.create_connection((self.host, self.port), self.timeout,
                                             self.source_address)
        if self._tunnel_host:
            self._tunnel()
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self._server_hostname)


@dataclass
class Response:
    status: int
    reason: str
    headers: dict[str, str]
    _response: Any
    _connection: Any
    max_bytes: int = 16 * 1024 * 1024
    _consumed: int = 0

    def _remaining(self) -> int:
        return self.max_bytes - self._consumed

    def _quota_error(self) -> NetworkError:
        return NetworkError(f"ответ превышает кумулятивный лимит {self.max_bytes} байт")

    def read(self, limit: int = 1024 * 1024) -> bytes:
        """Read with both a per-call limit and the response-wide byte quota.

        The extra byte is only a probe for overflow.  Every byte returned by
        the underlying response is accounted for, including after an error,
        so catching an exception cannot reset the budget and read again.
        """
        if type(limit) is not int or limit <= 0 or limit > 16 * 1024 * 1024:
            raise NetworkError("некорректный лимит ответа")
        remaining = self._remaining()
        if remaining < 0:
            raise self._quota_error()
        allowed = min(limit, remaining)
        data = self._response.read(allowed + 1)
        self._consumed += len(data)
        if len(data) > allowed or self._consumed > self.max_bytes:
            if len(data) > limit and self._consumed <= self.max_bytes:
                raise NetworkError(f"ответ превышает лимит {limit} байт")
            raise self._quota_error()
        return data

    def readline(self, limit: int = 65_536) -> bytes:
        """Read one line without letting repeated lines bypass max_bytes."""
        if type(limit) is not int or limit <= 0 or limit > 16 * 1024 * 1024:
            raise NetworkError("некорректный лимит строки ответа")
        remaining = self._remaining()
        if remaining < 0:
            raise self._quota_error()
        allowed = min(limit, remaining)
        line = self._response.readline(allowed + 1)
        self._consumed += len(line)
        if len(line) > allowed or self._consumed > self.max_bytes:
            if len(line) > limit and self._consumed <= self.max_bytes:
                raise NetworkError("строка ответа слишком длинная")
            raise self._quota_error()
        return line

    def iter_bytes(self, chunk_size: int = 1024 * 1024):
        """Stream a response with one cumulative, caller-configured quota."""
        if type(chunk_size) is not int or not (1 <= chunk_size <= 16 * 1024 * 1024):
            raise NetworkError("некорректный размер network chunk")
        while True:
            remaining = self._remaining()
            if remaining < 0:
                # A previous overflow is sticky: catching its exception must
                # not turn a later iterator into a successful EOF.
                raise self._quota_error()
            if remaining == 0:
                # Probe once at the boundary: EOF is valid, any further byte
                # is an overflow and is included in the accounting.
                extra = self._response.read(1)
                self._consumed += len(extra)
                if extra:
                    raise self._quota_error()
                return
            requested = min(chunk_size, remaining)
            data = self._response.read(requested)
            if not data:
                return
            self._consumed += len(data)
            if len(data) > requested or self._consumed > self.max_bytes:
                raise self._quota_error()
            yield data

    def close(self) -> None:
        try:
            self._response.close()
        finally:
            self._connection.close()

    def __enter__(self) -> "Response":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


def open_url(url: str, *, allow_private: bool = False, method: str = "GET",
             headers: dict[str, str] | None = None, data: bytes | None = None,
             timeout: float = 20.0, max_response_bytes: int = 16 * 1024 * 1024) -> Response:
    if type(max_response_bytes) is not int or not (1 <= max_response_bytes <= 64 * 1024**3):
        raise NetworkError("некорректный лимит ответа")
    # 22.12.2026: редиректы разрешены БЕЗОПАСНО — каждый hop заново проходит
    # resolve_policy (только https + публичный хост; SSRF-защита сохраняется),
    # максимум 3 редиректа, только для GET/HEAD. Раньше302 huggingface.co
    # (resolve/main → CDN) блокировал скачивание каталога моделей (грабля 91).
    from urllib.parse import urljoin
    for hop in range(4):
        policy = resolve_policy(url, allow_private=allow_private)
        if policy.scheme == "https":
            connection: Any = _PinnedHTTPSConnection(policy.address, policy.port,
                                                     policy.hostname, timeout)
        else:
            connection = http.client.HTTPConnection(policy.address, policy.port, timeout=timeout)
        request_headers = {"Accept": "application/json", "User-Agent": "SparkOS/15-fixed",
                           **(headers or {})}
        # http.client would otherwise use the pinned IP in Host.
        host = policy.hostname
        if ":" in host:
            host = "[" + host + "]"
        default = 443 if policy.scheme == "https" else 80
        if policy.port != default:
            host += f":{policy.port}"
        try:
            connection.putrequest(method, policy.path, skip_host=True, skip_accept_encoding=True)
            connection.putheader("Host", host)
            for key, value in request_headers.items():
                if not isinstance(key, str) or not isinstance(value, str) or "\n" in key + value or "\r" in key + value:
                    raise NetworkError("некорректный HTTP header")
                connection.putheader(key, value)
            if data is not None:
                connection.putheader("Content-Length", str(len(data)))
            connection.endheaders(data)
            raw = connection.getresponse()
            if 300 <= raw.status < 400:
                location = None
                for key, value in raw.getheaders():
                    if key.lower() == "location":
                        location = value
                        break
                raw.close()
                connection.close()
                if not location or method not in ("GET", "HEAD") or hop == 3:
                    raise NetworkError("HTTP redirect без безопасного URL или превышен лимит хопов")
                nxt = urljoin(url, location)
                if resolve_policy(nxt, allow_private=False).scheme != "https":
                    raise NetworkError("redirect ведёт не на https — запрещено")
                url = nxt
                continue
            response_headers = {key.lower(): value for key, value in raw.getheaders()}
            length = response_headers.get("content-length")
            if length and (not length.isdigit() or int(length) > max_response_bytes):
                raw.close()
                connection.close()
                raise NetworkError("Content-Length превышает безопасный лимит")
            return Response(raw.status, raw.reason, response_headers, raw, connection,
                            max_bytes=max_response_bytes)
        except Exception:
            connection.close()
            raise
    raise NetworkError("HTTP redirects: превышен лимит хопов")


def error_detail(status: int, body: bytes) -> str:
    text = body.decode("utf-8", "replace")
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            error = value.get("error") or value.get("message")
            if isinstance(error, dict):
                error = error.get("message")
            if error:
                text = str(error)
    except json.JSONDecodeError:
        pass
    import re
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:300] or f"HTTP {status}"
