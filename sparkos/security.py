"""Web/session security, strict identifiers and one-time confirmations.

The module deliberately uses only the standard library.  It is shared by the
HTTP server and tests; no Flask/FastAPI dependency is required for the policy
functions themselves.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlsplit

SESSION_HEADER = "x-sparkos-token"
SESSION_META = "sparkos-session"
COOKIE_NAME = "sparkos_session"
WS_PROTOCOL_PREFIX = "sparkos."
MAX_CONFIRMATION_PARAM_CHARS = 16_000
CONFIRMATION_TTL = 300.0

CHAT_ID_RE = re.compile(r"^[0-9a-f]{10}$")
FILE_ID_RE = CHAT_ID_RE
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$")
ACTION_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,95}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{40,128}$")
CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{32}$")


class SecurityError(ValueError):
    """A request or identifier failed a security policy check."""


def strict_id(value: Any, pattern: re.Pattern[str], label: str) -> str:
    if not isinstance(value, str):
        raise SecurityError(f"{label} должен быть строкой")
    value = value.strip()
    if not pattern.fullmatch(value) or value in {".", ".."} or ".." in value:
        raise SecurityError(f"некорректный {label}")
    if "/" in value or "\\" in value or "\x00" in value:
        raise SecurityError(f"некорректный {label}")
    return value


def chat_id(value: Any) -> str:
    return strict_id(value, CHAT_ID_RE, "ID чата")


def file_id(value: Any) -> str:
    return strict_id(value, FILE_ID_RE, "ID файла")


def model_id(value: Any) -> str:
    return strict_id(value, MODEL_ID_RE, "ID модели")


def job_id(value: Any) -> str:
    return strict_id(value, JOB_ID_RE, "ID задачи")


def contained_path(root: str | Path, candidate: str | Path, *, allow_root: bool = False) -> Path:
    """Resolve an existing path and prove containment, including symlinks."""
    root_path = Path(root).resolve(strict=True)
    path = Path(candidate).resolve(strict=True)
    if path == root_path:
        if allow_root:
            return path
        raise SecurityError("нужен файл внутри разрешённого каталога")
    if root_path not in path.parents:
        raise SecurityError("путь выходит за разрешённый каталог")
    return path


def canonical_json(value: Any) -> str:
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise SecurityError("параметры должны быть корректным JSON") from exc
    if len(raw) > MAX_CONFIRMATION_PARAM_CHARS:
        raise SecurityError("слишком большие параметры подтверждения")
    return raw


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class ConfirmationManager:
    """Short-lived, action-bound, single-use confirmation tokens."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: dict[str, dict[str, Any]] = {}
        self._challenges: dict[str, dict[str, Any]] = {}

    def _cleanup(self, now: float) -> None:
        expired = [key for key, row in self._records.items()
                   if row["expires"] <= now or row.get("used")]
        for key in expired:
            self._records.pop(key, None)
        expired_challenges = [key for key, row in self._challenges.items()
                              if row["expires"] <= now or row.get("used")]
        for key in expired_challenges:
            self._challenges.pop(key, None)

    def issue(self, action: str, params: Any, ttl: float = CONFIRMATION_TTL) -> str:
        if not isinstance(action, str) or not ACTION_RE.fullmatch(action):
            raise SecurityError("некорректное действие подтверждения")
        params_raw = canonical_json(params)
        ttl = max(1.0, min(float(ttl), CONFIRMATION_TTL))
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            self._cleanup(now)
            if len(self._records) >= 128:
                raise SecurityError("слишком много ожидающих подтверждений")
            self._records[_digest(token)] = {
                "action": action,
                "params": _digest(params_raw),
                "expires": now + ttl,
                "used": False,
            }
        return token

    def challenge(self, action: str, params: Any, ttl: float = CONFIRMATION_TTL) -> str:
        """Store server-side action/params without echoing secrets to the client."""
        if not isinstance(action, str) or not ACTION_RE.fullmatch(action):
            raise SecurityError("некорректное действие подтверждения")
        params_digest = _digest(canonical_json(params))
        challenge = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self._lock:
            self._cleanup(now)
            if len(self._challenges) >= 128:
                raise SecurityError("слишком много ожидающих подтверждений")
            self._challenges[_digest(challenge)] = {
                "action": action, "params": params_digest,
                "expires": now + max(1.0, min(float(ttl), CONFIRMATION_TTL)),
                "used": False,
            }
        return challenge

    def issue_for_challenge(self, challenge: Any) -> str:
        if not isinstance(challenge, str) or not CHALLENGE_RE.fullmatch(challenge):
            raise SecurityError("некорректный challenge")
        key = _digest(challenge)
        now = time.monotonic()
        with self._lock:
            self._cleanup(now)
            row = self._challenges.get(key)
            if not row or row.get("used") or row["expires"] <= now:
                raise SecurityError("challenge не найден или истёк")
            row["used"] = True
            self._challenges.pop(key, None)
            token = secrets.token_urlsafe(32)
            self._records[_digest(token)] = {
                "action": row["action"], "params": row["params"],
                "expires": now + CONFIRMATION_TTL, "used": False,
            }
            return token

    def consume(self, token: Any, action: str, params: Any) -> None:
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            raise SecurityError("нужен одноразовый токен подтверждения")
        params_raw = canonical_json(params)
        key = _digest(token)
        now = time.monotonic()
        with self._lock:
            self._cleanup(now)
            row = self._records.get(key)
            if not row or row.get("used") or row["expires"] <= now:
                raise SecurityError("подтверждение не найдено или истекло")
            if row["action"] != action or not hmac.compare_digest(row["params"], _digest(params_raw)):
                raise SecurityError("подтверждение не соответствует действию или параметрам")
            # Consume before executing: retries can never execute the action twice.
            row["used"] = True
            self._records.pop(key, None)


confirmations = ConfirmationManager()


_TOKEN_CACHE: tuple[Path, str] | None = None
_TOKEN_LOCK = threading.RLock()


def _session_path() -> Path:
    from . import config
    return config.DATA_DIR / "session.key"


def _read_session_file(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if (st.st_uid not in {0, os.geteuid()} or st.st_nlink != 1
                or st.st_size > 128 or (st.st_mode & 0o077)):
            raise SecurityError("небезопасные владелец/права session.key")
        raw = os.read(fd, 129)
    finally:
        os.close(fd)
    try:
        token = raw.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise SecurityError("повреждён session.key") from exc
    if not TOKEN_RE.fullmatch(token):
        raise SecurityError("повреждён session.key")
    return token


def session_token() -> str:
    """Return the per-installation UI token, creating it with mode 0600."""
    global _TOKEN_CACHE
    path = _session_path()
    with _TOKEN_LOCK:
        if _TOKEN_CACHE and _TOKEN_CACHE[0] == path:
            return _TOKEN_CACHE[1]
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            token = _read_session_file(path)
        except FileNotFoundError:
            token = secrets.token_urlsafe(32)
            flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0))
            try:
                fd = os.open(path, flags, 0o600)
            except FileExistsError:
                token = _read_session_file(path)
            else:
                try:
                    os.fchmod(fd, 0o600)
                    os.write(fd, (token + "\n").encode("ascii"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
        _TOKEN_CACHE = (path, token)
        return token


def reset_session_cache_for_tests() -> None:
    global _TOKEN_CACHE
    with _TOKEN_LOCK:
        _TOKEN_CACHE = None


def valid_session_token(supplied: Any) -> bool:
    if not isinstance(supplied, str) or not TOKEN_RE.fullmatch(supplied):
        return False
    try:
        return hmac.compare_digest(supplied, session_token())
    except (OSError, SecurityError):
        return False


def inject_session(html: str) -> str:
    """Inject the UI credential into same-origin, Host-validated HTML."""
    token = session_token()
    meta = f'<meta name="{SESSION_META}" content="{token}">'
    lowered = html.lower()
    index = lowered.find("<head>")
    if index >= 0:
        return html[:index + 6] + meta + html[index + 6:]
    return meta + html


def _split_host(value: str, default_port: int) -> tuple[str, int] | None:
    value = (value or "").strip().lower()
    if not value or any(c in value for c in "/\\@") or "\x00" in value:
        return None
    host = value
    port = default_port
    if value.startswith("["):
        match = re.fullmatch(r"\[([0-9a-f:.]+)\](?::([0-9]{1,5}))?", value)
        if not match:
            return None
        host = match.group(1)
        if match.group(2):
            port = int(match.group(2))
    elif value.count(":") == 1:
        host, raw_port = value.rsplit(":", 1)
        if not raw_port.isdigit():
            return None
        port = int(raw_port)
    elif ":" in value:
        # Bare IPv6 is accepted only without a port.
        host = value
    host = host.rstrip(".")
    if not host or not (1 <= port <= 65535):
        return None
    try:
        if not ipaddress.ip_address(host).is_loopback and host not in {"localhost", "localhost.localdomain"}:
            return None
    except ValueError:
        if host not in {"localhost", "localhost.localdomain"}:
            return None
    return host, port


def validate_host(host: Any, server_port: int) -> None:
    parsed = _split_host(str(host or ""), int(server_port))
    if not parsed or parsed[1] != int(server_port):
        raise SecurityError("недопустимый Host; нужен loopback-адрес этого сервера")


def validate_origin(origin: Any, host: Any, scheme: str, server_port: int) -> None:
    if not isinstance(origin, str) or not origin or origin.lower() == "null":
        raise SecurityError("отсутствует или недопустим Origin")
    try:
        parsed = urlsplit(origin)
        origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise SecurityError("некорректный Origin") from exc
    if (parsed.scheme != scheme or parsed.username or parsed.password
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise SecurityError("Origin не совпадает с этим сервером")
    origin_host = _split_host(parsed.hostname or "", origin_port)
    host_pair = _split_host(str(host or ""), int(server_port))
    if (not origin_host or not host_pair or origin_port != int(server_port)
            or origin_host != host_pair):
        raise SecurityError("Origin не совпадает с Host")


def _headers(scope: dict[str, Any]) -> dict[str, str]:
    return {key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])}


def _cookie_session(header: str) -> str | None:
    values = []
    for part in (header or "").split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name == COOKIE_NAME:
            values.append(value.strip())
    return values[0] if len(values) == 1 else None


def validate_http_scope(scope: dict[str, Any]) -> None:
    """Validate Host, session and Origin before any API handler is called."""
    headers = _headers(scope)
    server = scope.get("server") or ("127.0.0.1", 7077)
    port = int(server[1])
    path = scope.get("path", "")
    method = scope.get("method", "GET").upper()
    validate_host(headers.get("host", ""), port)
    if not path.startswith("/api/"):
        return
    supplied = headers.get(SESSION_HEADER)
    # Media elements and downloads cannot set custom headers.  The matching
    # HttpOnly SameSite=Strict cookie is accepted only for safe methods; every
    # state-changing request still needs the explicit header + exact Origin.
    if not supplied and method in {"GET", "HEAD"}:
        supplied = _cookie_session(headers.get("cookie", ""))
    if not valid_session_token(supplied):
        raise SecurityError("требуется сессионный токен")
    if method not in {"GET", "HEAD"} and not headers.get(SESSION_HEADER):
        raise SecurityError("для изменения состояния нужен сессионный header")
    fetch_site = headers.get("sec-fetch-site", "").lower()
    if fetch_site in {"cross-site", "same-site"}:
        raise SecurityError("cross-site запрос запрещён")
    origin = headers.get("origin")
    if method in {"POST", "PUT", "PATCH", "DELETE"} or origin is not None:
        validate_origin(origin, headers.get("host", ""),
                        scope.get("scheme", "http"), port)
    if path == "/api/models/upload" and method == "POST":
        # Before FastAPI parses a potentially multi-GB multipart body.
        from . import admin_gate
        try:
            admin_gate.require_admin()
            raw_size = headers.get("x-sparkos-file-size", "")
            size = int(raw_size)
            if size <= 0 or str(size) != raw_size:
                raise ValueError
            params = {
                "filename": headers.get("x-sparkos-file-name", ""),
                "content_type": headers.get("x-sparkos-file-type", ""),
                "sha256": headers.get("x-sparkos-file-sha256", ""),
                "size": size,
            }
            if not re.fullmatch(r"[0-9a-f]{64}", params["sha256"]):
                raise SecurityError("нужен SHA-256 загружаемой модели")
            confirmations.consume(headers.get("x-sparkos-confirmation"),
                                  "model.upload", params)
            scope["sparkos.model_upload_authorized"] = True
        except (admin_gate.AdminRequired, ValueError) as exc:
            raise SecurityError("для загрузки модели нужны admin и подтверждение файла") from exc


def websocket_protocol(scope: dict[str, Any]) -> str:
    headers = _headers(scope)
    server = scope.get("server") or ("127.0.0.1", 7077)
    port = int(server[1])
    validate_host(headers.get("host", ""), port)
    # ASGI WebSocket scopes use ws/wss, whereas browser Origin uses
    # http/https.  Comparing the literal strings rejects every valid WS
    # handshake on uvicorn/Starlette, so compare the equivalent HTTP scheme.
    scope_scheme = scope.get("scheme", "http")
    origin_scheme = {"ws": "http", "wss": "https"}.get(scope_scheme, scope_scheme)
    validate_origin(headers.get("origin"), headers.get("host", ""),
                    origin_scheme, port)
    offered = headers.get("sec-websocket-protocol", "")
    expected = WS_PROTOCOL_PREFIX + session_token()
    protocols = [item.strip() for item in offered.split(",") if item.strip()]
    if expected not in protocols:
        raise SecurityError("недопустимый WebSocket session token")
    return expected


SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; media-src 'self' blob:; "
        "connect-src 'self' ws://127.0.0.1:* ws://localhost:*; object-src 'none'; base-uri 'none'; "
        # The optional in-app browser uses sandboxed iframes.  The frame itself
        # has no allow-same-origin/top-navigation; remote X-Frame-Options and
        # the external-tab fallback still apply.
        "frame-src 'self' https: http:; "
        "frame-ancestors 'none'; form-action 'self'"
    ),
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "permissions-policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "cross-origin-resource-policy": "same-origin",
}


class BodyTooLarge(SecurityError):
    pass


def _body_limit(scope: dict[str, Any]) -> int:
    path = scope.get("path", "")
    if path == "/api/models/upload":
        return 64 * 1024**3 + 1024 * 1024
    if path == "/api/upload":
        return 200 * 1024**2 + 1024 * 1024
    if path.startswith("/api/"):
        return 1024 * 1024
    return 2 * 1024 * 1024


class SecurityMiddleware:
    """Pure ASGI middleware; rejects requests before routing/body parsing."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        started = False

        async def send_with_headers(message: dict[str, Any]) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = list(message.get("headers", []))
                present = {key.lower() for key, _ in headers}
                for key, value in SECURITY_HEADERS.items():
                    if key.encode() not in present:
                        headers.append((key.encode("latin-1"), value.encode("latin-1")))
                if scope.get("path", "").startswith("/api/") and b"cache-control" not in present:
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        async def reject(status: int, message: str) -> None:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4403 if status == 403 else 4409,
                            "reason": message[:120]})
                return
            body = json.dumps({"ok": False, "error": message},
                              ensure_ascii=False).encode("utf-8")
            headers = [(b"content-type", b"application/json; charset=utf-8"),
                       (b"content-length", str(len(body)).encode("ascii")),
                       (b"cache-control", b"no-store")]
            headers += [(k.encode(), v.encode()) for k, v in SECURITY_HEADERS.items()]
            await send({"type": "http.response.start", "status": status, "headers": headers})
            await send({"type": "http.response.body", "body": body})

        limit = 65_536 if scope["type"] == "websocket" else _body_limit(scope)
        total = 0

        async def limited_receive() -> dict[str, Any]:
            nonlocal total
            message = await receive()
            if message["type"] in {"http.request", "websocket.receive"}:
                total += len(message.get("body") or message.get("bytes") or
                             (message.get("text") or "").encode("utf-8"))
                if total > limit:
                    raise BodyTooLarge(f"превышен лимит тела/frame: {limit} байт")
            return message

        try:
            if scope["type"] == "http":
                headers = _headers(scope)
                raw_length = headers.get("content-length")
                if raw_length and (not raw_length.isdigit() or int(raw_length) > limit):
                    raise BodyTooLarge(f"превышен лимит Content-Length: {limit} байт")
                validate_http_scope(scope)
            elif scope.get("path") == "/ws/chat":
                scope["sparkos.ws_protocol"] = websocket_protocol(scope)
            await self.app(scope, limited_receive, send_with_headers)
        except BodyTooLarge as exc:
            if not started:
                await reject(413, str(exc))
        except (SecurityError, OSError) as exc:
            if not started:
                await reject(403, str(exc))
