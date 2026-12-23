"""Root-mediated admin unlock and narrow privileged-helper client.

A normal UI session is not an admin session.  Privileged operations require a
separate high-entropy credential whose *hash* lives in a root-owned file.  The
raw credential is kept only in this process's memory for a short session and is
sent to the fixed root helper over stdin, never in argv or logs.

The helper independently verifies the same root-owned credential.  Therefore a
web confirmation alone never authorizes root and a user-writable JSON file can
never unlock privileged operations.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
from typing import Any, Callable

CREDENTIAL_PATH = Path("/etc/sparkos/admin-credential.json")
HELPER_PATH = Path("/usr/local/libexec/sparkos-admin-helper")
ENFORCE_ROOT_OWNERSHIP = True
SESSION_TTL = 15 * 60.0
PBKDF2_ROUNDS = 210_000
MAX_HELPER_INPUT = 2 * 1024 * 1024
MAX_HELPER_OUTPUT = 4 * 1024 * 1024
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{40,256}$")


class AdminRequired(PermissionError):
    """The requested action needs a fresh admin unlock."""


class AdminError(RuntimeError):
    """The admin credential/helper failed closed."""


class AdminConfirmationRequired(PermissionError):
    """A server-side action/params challenge awaits explicit UI approval."""

    def __init__(self, message: str, action: str, challenge: str) -> None:
        super().__init__(message)
        self.action = action
        self.challenge = challenge


_LOCK = threading.RLock()
_SESSION: dict[str, Any] | None = None
_FAILURES = 0
_LOCKED_UNTIL = 0.0
_ROOT_BROKER: Callable[[str, dict[str, Any], float], dict[str, Any]] | None = None


def _now() -> float:
    return time.monotonic()


def _credential_signature(path: Path) -> tuple[int, int, int]:
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_mtime_ns


def _check_root_path(path: Path) -> None:
    if not ENFORCE_ROOT_OWNERSHIP:
        return
    chain = [path, *path.parents]
    for item in chain:
        if item == Path("/"):
            continue
        try:
            st = item.lstat()
        except OSError as exc:
            raise AdminError(f"admin credential path недоступен: {item}") from exc
        if stat.S_ISLNK(st.st_mode) or st.st_uid != 0 or stat.S_IMODE(st.st_mode) & 0o022:
            raise AdminError(f"небезопасный root-owned путь: {item}")


def _read_credential() -> tuple[dict[str, Any], tuple[int, int, int]]:
    path = CREDENTIAL_PATH
    _check_root_path(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 16_384
                or stat.S_IMODE(st.st_mode) & 0o022):
            raise AdminError("небезопасный файл admin-credential.json")
        if ENFORCE_ROOT_OWNERSHIP and st.st_uid != 0:
            raise AdminError("admin-credential.json должен принадлежать root")
        raw = os.read(fd, 16_385)
        signature = (st.st_dev, st.st_ino, st.st_mtime_ns)
    finally:
        os.close(fd)
    try:
        row = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdminError("повреждён admin-credential.json") from exc
    if not isinstance(row, dict) or row.get("version") != 1:
        raise AdminError("неподдерживаемый формат admin-credential.json")
    salt = row.get("salt")
    digest = row.get("sha256")
    rounds = row.get("rounds")
    if (not isinstance(salt, str) or not re.fullmatch(r"[0-9a-f]{32}", salt)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or type(rounds) is not int or not (100_000 <= rounds <= 1_000_000)):
        raise AdminError("некорректные параметры admin credential")
    return row, signature


def _derive(token: str, row: dict[str, Any]) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", token.encode("utf-8"), bytes.fromhex(row["salt"]),
        row["rounds"], dklen=32,
    ).hex()


def verify_credential(token: Any) -> bool:
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return False
    try:
        row, _ = _read_credential()
        return hmac.compare_digest(_derive(token, row), row["sha256"])
    except (OSError, AdminError, ValueError):
        return False


def credential_available() -> bool:
    try:
        _read_credential()
        return True
    except (OSError, AdminError):
        return False


def _checked_helper_path() -> Path:
    """Revalidate the exact executable immediately before every invocation."""
    try:
        if ENFORCE_ROOT_OWNERSHIP:
            _check_root_path(HELPER_PATH)
        st = HELPER_PATH.lstat()
        if (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1 or not st.st_mode & 0o111
                or (ENFORCE_ROOT_OWNERSHIP and st.st_uid != 0)):
            raise AdminError("небезопасный или неисполняемый root helper")
        return HELPER_PATH
    except OSError as exc:
        raise AdminError(f"root helper недоступен: {exc}") from exc


def helper_available() -> bool:
    try:
        _checked_helper_path()
        return True
    except (OSError, AdminError):
        return False


def status() -> dict[str, Any]:
    with _LOCK:
        active = bool(_SESSION and _SESSION["expires"] > _now())
        expires = _SESSION["expires"] if active and _SESSION else None
        locked_until = max(0.0, _LOCKED_UNTIL - _now())
    return {
        "available": credential_available(),
        "helper_available": helper_available(),
        "unlocked": active,
        "expires_in": max(0, round(expires - _now())) if expires else 0,
        "locked_for": round(locked_until),
    }


def lock() -> None:
    global _SESSION
    with _LOCK:
        _SESSION = None


def reset_for_tests() -> None:
    """Clear process state; tests also monkeypatch paths/ownership explicitly."""
    global _SESSION, _FAILURES, _LOCKED_UNTIL
    with _LOCK:
        _SESSION = None
        _FAILURES = 0
        _LOCKED_UNTIL = 0.0


def unlock(token: Any) -> dict[str, Any]:
    global _SESSION, _FAILURES, _LOCKED_UNTIL
    with _LOCK:
        if _now() < _LOCKED_UNTIL:
            raise AdminRequired("слишком много неудачных попыток; повторите позже")
        try:
            row, signature = _read_credential()
        except (OSError, AdminError) as exc:
            raise AdminRequired("admin credential не настроен или небезопасен") from exc
        valid = (isinstance(token, str) and TOKEN_RE.fullmatch(token)
                 and hmac.compare_digest(_derive(token, row), row["sha256"]))
        if not valid:
            _FAILURES += 1
            if _FAILURES >= 5:
                _LOCKED_UNTIL = _now() + 30.0
                _FAILURES = 0
            raise AdminRequired("неверный admin token")
        _FAILURES = 0
        _LOCKED_UNTIL = 0.0
        _SESSION = {
            "token": token,
            "expires": _now() + SESSION_TTL,
            "signature": signature,
        }
        return status()


def _require_session() -> dict[str, Any]:
    global _SESSION
    with _LOCK:
        if not _SESSION or _SESSION["expires"] <= _now():
            _SESSION = None
            raise AdminRequired("нужна разблокировка admin-режима")
        session = dict(_SESSION)
    try:
        _, signature = _read_credential()
    except (OSError, AdminError) as exc:
        lock()
        raise AdminRequired("admin credential изменился или стал небезопасен") from exc
    if signature != session["signature"]:
        lock()
        raise AdminRequired("admin credential был изменён; разблокируйте снова")
    return session


def require_admin() -> None:
    _require_session()


def _set_isolated_root_broker(broker):
    """Install a child-local broker; parent/direct credential path is unchanged."""
    global _ROOT_BROKER
    with _LOCK:
        previous = _ROOT_BROKER
        _ROOT_BROKER = broker
        return previous


def _validated_root_request(action: str, payload: dict[str, Any] | None,
                            timeout: float) -> tuple[str, dict[str, Any], float]:
    if not isinstance(action, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,95}", action):
        raise AdminError("некорректное root action")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise AdminError("payload root helper должен быть JSON-объектом")
    try:
        timeout = float(timeout)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AdminError("некорректный root helper timeout") from exc
    if not math.isfinite(timeout) or not 0 < timeout <= 86_400:
        raise AdminError("root helper timeout вне bounded range")
    return action, payload, timeout


def _validated_root_result(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        raise AdminError("root helper вернул некорректный JSON")
    returncode = result.get("returncode")
    if type(returncode) is not int or result["ok"] != (returncode == 0):
        raise AdminError("root helper вернул противоречивые ok/returncode")
    return result


def _run_root_direct(action: str, payload: dict[str, Any],
                     timeout: float, *, require_session: bool = True) -> dict[str, Any]:
    """The only path that reads the raw admin session and builds its envelope.

    require_session=False — только установочный флоу (installer.run,
    setup.reboot; решение владельца 22.12.2026, WP0 amendment к R111):
    конверт уходит без admin_token, helper аутентифицирует все остальные
    действия сам.
    """
    admin_token = _require_session()["token"] if require_session else None
    helper = _checked_helper_path()
    envelope: dict[str, Any] = {
        "version": 1,
        "action": action,
        "payload": payload,
    }
    if admin_token is not None:
        envelope["admin_token"] = admin_token
    try:
        raw = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise AdminError("некорректные параметры root helper") from exc
    if len(raw) > MAX_HELPER_INPUT:
        raise AdminError("слишком большой запрос root helper")
    command = [str(helper)]
    if os.geteuid() != 0:
        command = ["sudo", "-n", "--", *command]
    try:
        proc = subprocess.run(
            command, input=raw, capture_output=True, timeout=timeout,
            env={"LC_ALL": "C.UTF-8", "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AdminError(f"не удалось запустить root helper: {exc}") from exc
    output = (proc.stdout or b"")[:MAX_HELPER_OUTPUT]
    try:
        result = json.loads(output.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        detail = (proc.stderr or b"").decode("utf-8", "replace")[-500:]
        raise AdminError(f"root helper вернул некорректный ответ ({proc.returncode}): {detail}") from exc
    if not isinstance(result, dict):
        raise AdminError("root helper вернул некорректный JSON")
    result["returncode"] = proc.returncode
    return _validated_root_result(result)


def run_root(action: str, payload: dict[str, Any] | None = None,
             timeout: float = 120.0, *, require_session: bool = True) -> dict[str, Any]:
    """Invoke a child broker or the direct fixed helper with admin credential.

    require_session=False действует только на прямом пути (см.
    _run_root_direct); брокер-ветка авторизует вызов независимо.
    """
    action, payload, timeout = _validated_root_request(action, payload, timeout)
    with _LOCK:
        broker = _ROOT_BROKER
    if broker is not None:
        # No _require_session(), raw token or credential envelope exists on
        # this branch.  The parent broker independently authorizes the call.
        return _validated_root_result(broker(action, payload, timeout))
    return _run_root_direct(action, payload, timeout, require_session=require_session)


def rotate(new_token: Any) -> dict[str, Any]:
    if not isinstance(new_token, str) or not TOKEN_RE.fullmatch(new_token):
        raise AdminError("новый admin token должен содержать 40–256 base64url-символов")
    result = run_root("admin.rotate", {"new_token": new_token}, timeout=30)
    if result.get("ok"):
        lock()
    return result
