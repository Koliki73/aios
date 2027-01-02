"""
SparkOS — локальный сервер (единственный процесс в системе).

Крутит HTTP+WebSocket на 127.0.0.1 и отдаёт единственный человеческий
интерфейс — окно SparkOS. Никаких настольных иконок, меню «Пуск» и панелей:
только чат, файлы и модели.

Запуск:  python -m sparkos.server       (или ./sparkos в терминале)
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import stat
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - target image is Debian/Linux
    fcntl = None

import uvicorn
from fastapi import FastAPI, Request, UploadFile, File, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, HTMLResponse, FileResponse

from . import (admin_gate, agent, backends, chats, config, continuity, files as filemod,
               hardware, imagegen, install_wizard, jobs, media, memory, models,
               music, ocr, online_media, online_music, registration, scheduler, security, tools)
from .engine import engine, EngineNotReady

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

# ── МОЖЕТ ЛИ СЕРВЕР ДЕРЖАТЬ ЧАТ ──────────────────────────────────────────────
# uvicorn без websockets (или wsproto) запускается и отвечает на обычные
# запросы, но на попытку открыть чат отдаёт 404 и пишет в лог
#     «No supported WebSocket library detected».
#
# Человек при этом видит работающий интерфейс: модели скачиваются, настройки
# открываются. А на любой вопрос — ТИШИНА. Без единой подсказки, что не так.
# Ровно это случилось 05.12.2026 на ноутбуке владельца — и стоило часа
# диагностики. Больше так не должно быть: сервер сам проверяет себя и tells.
def _check_health() -> tuple[bool, list[str]]:
    problems: list[str] = []
    ws_ok = True
    try:
        import websockets  # noqa: F401
    except Exception:
        try:
            import wsproto  # noqa: F401
        except Exception:
            ws_ok = False
            problems.append(
                "в системе нет библиотеки websockets: чат не сможет отвечать. "
                "Подключите интернет и перезагрузитесь — установка повторится сама."
            )
    try:
        import llama_cpp  # noqa: F401
    except Exception:
        problems.append(
            "нет движка локальных моделей (llama_cpp): ответы не смогут "
                "генерироваться. Нужен интернет и перезагрузка — установка повторится."
        )
    return ws_ok, problems


WS_AVAILABLE, HEALTH_PROBLEMS = _check_health()

# Генератор агентского цикла останавливается на approval-yield. Заявка
# хранит именно этот генератор и изменяемый ToolResult: после нажатия кнопки
# тот же цикл продолжается с уже подтверждённым результатом, а не стартует
# новый разговор и не просит модель повторять всю работу.
_PENDING_RUNS: dict[str, dict] = {}
_PENDING_LOCK = threading.RLock()
_PENDING_FILE_LOCK = threading.RLock()
_PENDING_CLAIMS: dict[str, dict] = {}
_BACKUP_SERVER_GUARD_FD: int | None = None


def _pending_path() -> Path:
    config.ensure_dirs()
    return config.DATA_DIR / "agent_pending.json"


class _PendingFileTransaction:
    """Serialize pending-file read/modify/write cycles across processes."""
    def __enter__(self):
        self._thread_lock = _PENDING_FILE_LOCK
        self._thread_lock.acquire()
        self._fd = None
        try:
            path = _pending_path()
            lock_path = path.with_name(path.name + ".lock")
            self._fd = os.open(lock_path, os.O_RDWR | os.O_CREAT |
                               getattr(os, "O_NOFOLLOW", 0), 0o600)
            st = os.fstat(self._fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise security.SecurityError("небезопасный lock file pending-заявок")
            if fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_EX)
            return self
        except Exception:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            self._thread_lock.release()
            raise

    def __exit__(self, *_args):
        try:
            if self._fd is not None and fcntl is not None:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            self._thread_lock.release()


_PENDING_ID_RE = re.compile(r"^(?:approval|retry)-[0-9a-f]{12}$")
_PENDING_FIELDS = {
    "id", "kind", "chat_id", "assistant_index", "turn_id", "tool", "args", "plan_node",
    "plan_snapshot", "result", "prefix", "actions", "created", "retry_spec", "auth",
}


def _pending_auth(record: dict) -> str:
    """Authenticate the exact durable continuation, not just its public id."""
    payload = {key: value for key, value in record.items() if key != "auth"}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > 1024 * 1024:
        raise ValueError("pending record is too large")
    # The session credential is not accepted from this file.  A web/model
    # attacker who can alter SPARKOS_HOME therefore cannot mint a resumable
    # tool call without also obtaining the installation session secret.
    key = hashlib.sha256(b"SparkOS pending-v1\0" +
                         security.session_token().encode("ascii")).digest()
    return hmac.new(key, raw, hashlib.sha256).hexdigest()


def _pending_json_bounded(value: Any, depth: int = 0, budget: list[int] | None = None) -> bool:
    if budget is None:
        budget = [5000]
    budget[0] -= 1
    if budget[0] < 0 or depth > 8:
        return False
    if value is None or type(value) in {bool, int}:
        return True
    if type(value) is float:
        return math.isfinite(value)
    if isinstance(value, str):
        return len(value) <= 12_000
    if isinstance(value, list):
        return len(value) <= 100 and all(_pending_json_bounded(v, depth + 1, budget) for v in value)
    if isinstance(value, dict):
        return (len(value) <= 100 and all(isinstance(k, str) and len(k) <= 120
                and _pending_json_bounded(v, depth + 1, budget) for k, v in value.items()))
    return False


def _valid_pending_record(record_id: Any, record: Any) -> bool:
    if not isinstance(record_id, str) or not _PENDING_ID_RE.fullmatch(record_id):
        return False
    required = {"id", "kind", "chat_id", "assistant_index", "turn_id", "tool", "args",
                "plan_node", "plan_snapshot", "result", "prefix", "actions", "created", "auth"}
    if (not isinstance(record, dict) or set(record) - _PENDING_FIELDS
            or not required <= set(record)):
        return False
    if record.get("id") != record_id:
        return False
    kind = record.get("kind")
    if kind not in {"approval", "retry"} or not record_id.startswith(kind + "-"):
        return False
    try:
        security.chat_id(record.get("chat_id"))
    except (security.SecurityError, TypeError, ValueError):
        return False
    index = record.get("assistant_index")
    if type(index) is not int or index < 0:
        return False
    if not isinstance(record.get("turn_id"), str) or not re.fullmatch(r"[0-9a-f]{16}", record["turn_id"]):
        return False
    if not isinstance(record.get("tool"), str) or not record["tool"][:120]:
        return False
    if not isinstance(record.get("args"), dict) or not _pending_json_bounded(record["args"]):
        return False
    if (record.get("plan_node") is not None
            and (not isinstance(record.get("plan_node"), str) or len(record["plan_node"]) > 40)):
        return False
    if (record.get("plan_snapshot") is not None
            and (not isinstance(record.get("plan_snapshot"), list)
                 or len(record["plan_snapshot"]) > 16
                 or not _pending_json_bounded(record["plan_snapshot"]))):
        return False
    result = record.get("result")
    if (not isinstance(result, dict) or set(result) - {"ok", "text", "meta"}
            or type(result.get("ok")) is not bool
            or not isinstance(result.get("text", ""), str) or len(result.get("text", "")) > 20_000
            or not isinstance(result.get("meta", {}), dict)
            or not _pending_json_bounded(result)):
        return False
    if not isinstance(record.get("prefix", ""), str) or len(record.get("prefix", "")) > 4000:
        return False
    if (not isinstance(record.get("actions", []), list) or len(record.get("actions", [])) > 80
            or not _pending_json_bounded(record["actions"])):
        return False
    created = record.get("created")
    if type(created) not in {int, float} or not math.isfinite(float(created)) or created <= 0:
        return False
    if kind == "retry":
        spec = record.get("retry_spec")
        if (not isinstance(spec, dict) or set(spec) - {"name", "args", "depends_on"}
                or not isinstance(spec.get("name"), str) or not spec["name"][:120]
                or not isinstance(spec.get("args", {}), dict)
                or not isinstance(spec.get("depends_on", []), list)
                or not all(isinstance(x, str) and len(x) <= 120 for x in spec.get("depends_on", []))
                or not _pending_json_bounded(spec)):
            return False
    elif "retry_spec" in record:
        return False
    auth = record.get("auth")
    if not isinstance(auth, str) or not re.fullmatch(r"[0-9a-f]{64}", auth):
        return False
    try:
        return hmac.compare_digest(auth, _pending_auth(record))
    except (OSError, TypeError, ValueError, security.SecurityError):
        return False


def _pending_disk_read() -> dict[str, dict]:
    """Read only authenticated, bounded records; never trust caller JSON."""
    path = _pending_path()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return {}
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                or st.st_size > 2 * 1024 * 1024
                or stat.S_IMODE(st.st_mode) & 0o077):
            raise security.SecurityError("небезопасный файл pending-заявок")
        chunks = []
        remaining = st.st_size + 1
        while remaining:
            chunk = os.read(fd, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw_bytes = b"".join(chunks)
        if len(raw_bytes) > 2 * 1024 * 1024:
            raise security.SecurityError("файл pending-заявок слишком большой")
    finally:
        os.close(fd)
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise security.SecurityError("повреждён файл pending-заявок") from exc
    if not isinstance(raw, dict) or len(raw) > 100:
        raise security.SecurityError("некорректная схема файла pending-заявок")
    out = {}
    for record_id, record in raw.items():
        # Unsigned legacy rows are deliberately ignored, never executed.
        if _valid_pending_record(record_id, record):
            out[record_id] = record
    return out


def _pending_disk_read_locked() -> dict[str, dict]:
    """Read a consistent snapshot while excluding pending-file writers."""
    with _PENDING_FILE_LOCK, _PendingFileTransaction():
        return _pending_disk_read()


def _pending_disk_write(data: dict[str, dict]) -> None:
    if not isinstance(data, dict) or len(data) > 50:
        raise security.SecurityError("некорректное число pending-заявок")
    path = _pending_path()
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = None
    try:
        payload = (json.dumps(data, ensure_ascii=False, indent=1, allow_nan=False) + "\n").encode("utf-8")
        if len(payload) > 2 * 1024 * 1024:
            raise security.SecurityError("файл pending-заявок слишком большой")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                     getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = None
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if path.is_symlink():
            raise security.SecurityError("symlink pending-файла запрещён")
        if path.exists():
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise security.SecurityError("небезопасный pending-файл")
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if fd is not None:
            os.close(fd)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _pending_record(event: dict, kind: str, chat_id: str,
                    assistant_index: int | None,
                    answer: list[str] | None = None,
                    actions: list[dict] | None = None) -> dict:
    result = event.get("_approval_result") or event.get("_retry_result")
    return {
        "id": (event.get("meta") or {}).get("approval_id") or "",
        "kind": kind,
        "chat_id": chat_id,
        "assistant_index": assistant_index,
        "tool": event.get("name", ""),
        "args": event.get("args") or {},
        "plan_node": event.get("plan_node"),
        "plan_snapshot": event.get("_plan_snapshot"),
        "result": result.to_dict() if result is not None else None,
        "prefix": "".join(answer or [])[-4000:],
        "actions": _compact_actions(actions),
        "created": time.time(),
    }


def _pending_disk_put(record: dict, record_id: str) -> None:
    if not isinstance(record, dict) or not isinstance(record_id, str):
        raise security.SecurityError("некорректная durable-заявка")
    signed = dict(record)
    signed["id"] = record_id
    signed["auth"] = _pending_auth(signed)
    if not _valid_pending_record(record_id, signed):
        raise security.SecurityError("durable-заявка не прошла схему или аутентификацию")
    with _PENDING_LOCK, _PendingFileTransaction():
        data = _pending_disk_read()
        now = time.time()
        data = {k: v for k, v in data.items()
                if 0 <= now - float(v.get("created", now)) <= 1800}
        data[record_id] = signed
        if len(data) > 50:
            keep = sorted(data.items(), key=lambda item: float(item[1].get("created", 0)))[-50:]
            data = dict(keep)
        _pending_disk_write(data)


def _pending_disk_take(record_id: str) -> dict | None:
    if not isinstance(record_id, str) or not _PENDING_ID_RE.fullmatch(record_id):
        return None
    with _PENDING_LOCK, _PendingFileTransaction():
        data = _pending_disk_read()
        record = data.pop(record_id, None)
        if record is not None:
            _pending_disk_write(data)
        return record


app = FastAPI(title="SparkOS", docs_url=None, redoc_url=None)
app.add_middleware(security.SecurityMiddleware)


@app.exception_handler(security.SecurityError)
async def _security_error(_req: Request, exc: security.SecurityError):
    return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)


@app.exception_handler(admin_gate.AdminRequired)
async def _admin_required(_req: Request, exc: admin_gate.AdminRequired):
    return JSONResponse({"ok": False, "error": str(exc), "admin_required": True,
                         "admin": admin_gate.status()}, status_code=403)


@app.exception_handler(admin_gate.AdminConfirmationRequired)
async def _admin_confirmation(_req: Request, exc: admin_gate.AdminConfirmationRequired):
    return JSONResponse({"ok": False, "error": str(exc), "admin_required": True,
                         "confirmation_required": True, "action": exc.action,
                         "challenge": exc.challenge}, status_code=403)


@app.exception_handler(admin_gate.AdminError)
async def _admin_error(_req: Request, exc: admin_gate.AdminError):
    return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)


def _admin_gate(req: Request, action: str, params: dict) -> None:
    """Require a fresh admin session and a single-use exact-action token."""
    admin_gate.require_admin()
    try:
        security.confirmations.consume(req.headers.get("x-sparkos-confirmation"), action, params)
    except security.SecurityError as exc:
        challenge = security.confirmations.challenge(action, params)
        raise admin_gate.AdminConfirmationRequired(str(exc), action, challenge) from exc


async def _pending_id_request(req: Request) -> tuple[dict, str]:
    try:
        body = await req.json()
    except (TypeError, ValueError) as exc:
        raise security.SecurityError("нужен JSON-объект с id заявки") from exc
    if (not isinstance(body, dict) or set(body) != {"id"}
            or not isinstance(body.get("id"), str)
            or not _PENDING_ID_RE.fullmatch(body["id"])):
        raise security.SecurityError("нужен один корректный id заявки")
    return body, body["id"]


def _pending_confirmation_params(body: dict, durable: dict | None) -> dict:
    # For a durable record, bind the human token to the authenticated exact
    # tool/args snapshot as well as its public identifier.
    if durable is not None:
        return {"id": body["id"], "record_auth": durable["auth"]}
    return body


@app.get("/api/admin/status")
def api_admin_status():
    return admin_gate.status()


@app.post("/api/admin/unlock")
async def api_admin_unlock(req: Request):
    body = await req.json()
    if not isinstance(body, dict):
        raise security.SecurityError("нужен JSON-объект")
    return admin_gate.unlock(body.get("token"))


@app.post("/api/admin/lock")
def api_admin_lock():
    admin_gate.lock()
    return {"ok": True, **admin_gate.status()}


@app.post("/api/admin/confirm")
async def api_admin_confirm(req: Request):
    """Mint a token only for a server-created challenge after explicit approval."""
    admin_gate.require_admin()
    body = await req.json()
    if not isinstance(body, dict) or body.get("acknowledged") is not True:
        raise security.SecurityError("нужно явное подтверждение challenge")
    token = security.confirmations.issue_for_challenge(body.get("challenge"))
    return {"ok": True, "token": token, "expires_in": int(security.CONFIRMATION_TTL)}


@app.post("/api/admin/challenge")
async def api_admin_challenge(req: Request):
    """Pre-authorize a large upload before its multipart body is parsed."""
    admin_gate.require_admin()
    body = await req.json()
    if not isinstance(body, dict) or body.get("action") != "model.upload":
        raise security.SecurityError("этот endpoint только для model.upload")
    params = body.get("params")
    if not isinstance(params, dict):
        raise security.SecurityError("нужны параметры файла")
    size = params.get("size")
    if (type(size) is not int or not (0 < size <= 64 * 1024**3)
            or not re.fullmatch(r"[0-9a-f]{64}", str(params.get("sha256", "")))
            or not isinstance(params.get("filename"), str)
            or len(params["filename"]) > 255
            or not isinstance(params.get("content_type"), str)
            or len(params["content_type"]) > 120):
        raise security.SecurityError("некорректные параметры файла")
    challenge = security.confirmations.challenge("model.upload", params)
    return {"ok": True, "challenge": challenge, "action": "model.upload"}


# ── статика ─────────────────────────────────────────────────────────────────
def _index() -> str:
    try:
        return (WEB_DIR / "index.html").read_text("utf-8")
    except FileNotFoundError:
        return "<h1>SparkOS: не найден web/index.html</h1>"


# ── «ПРАВКИ ДОЛЖНЫ ДОЕЗЖАТЬ ДО ЧЕЛОВЕКА» ────────────────────────────────────
# У интерфейса нет версий в имени файла: app.js всегда по одному адресу.
# Chromium в киоске кэширует его на диск и МОЖЕТ показывать старый после
# обновления системы — тогда исправленный сервер и устаревший экран
# встречаются, и любые наши починки «не работают» у владельца.
# Поэтому интерфейс отдаётся с запретом кэша. Файлы маленькие (60–80 КБ),
# они с локального сервера — скорость от этого не страдает.
NO_STORE = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache", "Expires": "0"}


def _session_html(html: str, req: Request) -> HTMLResponse:
    response = HTMLResponse(security.inject_session(html), headers=NO_STORE)
    response.set_cookie(security.COOKIE_NAME, security.session_token(),
                        max_age=12 * 3600, path="/", secure=req.url.scheme == "https",
                        httponly=True, samesite="strict")
    return response


@app.get("/", response_class=HTMLResponse)
def index(req: Request):
    return _session_html(_index(), req)


@app.get("/assets/{path:path}")
def asset(path: str):
    try:
        root = (WEB_DIR / "assets").resolve(strict=True)
        f = security.contained_path(root, root / path)
        if not f.is_file():
            return Response(status_code=404)
        data = f.read_bytes()
    except (OSError, security.SecurityError):
        return Response(status_code=404)
    mime = mimetypes.guess_type(str(f))[0] or "application/octet-stream"
    return Response(data, media_type=mime, headers=NO_STORE)


@app.get("/favicon.svg")
def favicon():
    f = WEB_DIR / "favicon.svg"
    if f.exists():
        return Response(f.read_bytes(), media_type="image/svg+xml", headers=NO_STORE)
    return Response(status_code=204)


# ── системная информация ────────────────────────────────────────────────────
# ── ДВИЖОК МОДЕЛЕЙ: ЕСТЬ ЛИ ОН И МОЖНО ЛИ ПОЧИНИТЬ БЕЗ ИНТЕРНЕТА ─────────────
# Проверять ВНУТРИ этого процесса нельзя: если модуль уже импортирован, он
# «есть» даже после удаления пакета. Спрашиваем ОТДЕЛЬНЫЙ интерпретатор —
# ровно тот, которым запускается сервер.
def _engine_installed() -> tuple[bool, str]:
    try:
        out = subprocess.run(
            [sys.executable, "-c",
             "import llama_cpp,sys; sys.stdout.write(llama_cpp.__version__)"],
            capture_output=True, text=True, timeout=60)
        if out.returncode == 0:
            return True, (out.stdout or "").strip()
        err = (out.stderr or "").strip().splitlines()
        return False, (err[-1] if err else "нет модуля llama_cpp")
    except Exception as e:  # noqa: BLE001
        return False, str(e)


# Кэш: проверка поднимает отдельный Python (~1 с). На каждый запрос нельзя,
# но и вечно кэшировать нельзя — после починки движок должен «появиться».
_ENGINE_CACHE: dict = {"at": 0.0, "ok": None, "ver": ""}


def _engine_cached(ttl: float = 30.0) -> tuple[bool, str]:
    now = time.time()
    if _ENGINE_CACHE["ok"] is None or now - _ENGINE_CACHE["at"] > ttl:
        ok, ver = _engine_installed()
        _ENGINE_CACHE.update(at=now, ok=ok, ver=ver)
    return bool(_ENGINE_CACHE["ok"]), _ENGINE_CACHE["ver"]


def _wheel_dir() -> Path | None:
    """Где лежат колёса из образа. Их кладёт сборка в /opt/sparkos/wheels."""
    for d in (Path("/opt/sparkos/wheels"), Path("/sparkos-wheels"),
              config.DATA_DIR.parent / "wheels"):
        if d.is_dir() and any(d.glob("*llama*.whl")):
            return d
    return None


# ── ПОЧИНКА ДВИЖКА МОДЕЛЕЙ ─────────────────────────────────────────────────
# Человек в киоске не может открыть терминал и набрать pip install. Если
# движка нет, кнопка в интерфейсе обязана поставить его сама — и БЕЗ
# интернета, из колёс, которые лежат в образе.
@app.get("/api/engine/status")
def engine_status():
    ok, ver = _engine_cached(ttl=5.0)
    wd = _wheel_dir()
    return {"installed": ok, "version": ver, "repairable": wd is not None,
            "wheels": str(wd) if wd else None}


@app.post("/api/engine/repair")
def engine_repair(req: Request):
    """Поставить движок из локальных колёс. Возвращает человеческий текст."""
    _admin_gate(req, "engine.repair", {})
    wd = _wheel_dir()
    if wd is None:
        return JSONResponse({"ok": False, "error":
            "В образе нет файлов для установки движка. Подключите ноутбук к "
            "интернету и попробуйте ещё раз — или перезагрузитесь: при "
            "первой загрузке система попробует поставить его снова."}, status_code=400)

    # ── ПОЧЕМУ --no-deps И ПО ОДНОМУ ──────────────────────────────────────
    # llama-cpp-python тянет numpy, diskcache, jinja2, typing-extensions.
    # Все они лежат в том же каталоге. `--no-deps` избавляет от попытки
    # сходить в сеть за версией, которой в образе нет; остальное доставляем
    # отдельными вызовами, чтобы падение одного не отменило все.
    log: list[str] = []
    # ── СНАЧАЛА ЗАВИСИМОСТИ, ПОТОМ ДВИЖОК С ВИДЕОКАРТОЙ ──────────────────
    # Порядок важен: колесо с Vulkan при импорте грузит libvulkan.so.1 и
    # требует numpy/jinja2/diskcache. Если поставить его первым, проверка
    # импорта упадёт — и мы зря решим, что оно «не работает».
    # Само колесо Vulkan в образе лежит отдельно (sparkos-vulkan/), а не в
    # каталоге колёс: у него нестандартное имя, которое pip иначе отвергает.
    vk = None
    for cand in Path("/opt/sparkos/vulkan").glob("llama_cpp_python-*+vulkan-*.whl"):
        vk = cand
        break
    pkgs = ["numpy", "diskcache", "typing-extensions", "jinja2"]
    if vk is None:
        pkgs.append("llama-cpp-python")       # обычное, если Vulkan нет
    for pkg in pkgs:
        try:
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "--no-index",
                 "--find-links", str(wd), "--no-deps", pkg],
                capture_output=True, text=True, timeout=300)
            tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-1:]
            log.append(f"{pkg}: {'ok' if r.returncode == 0 else (tail[0] if tail else 'ошибка')}")
        except Exception as e:  # noqa: BLE001
            log.append(f"{pkg}: {e}")

    # теперь сам движок: с Vulkan, если он есть в образе
    try:
        if vk is not None:
            # --force-reinstall обязателен: версия внутри та же (0.3.38),
            # без него pip скажет «already installed» и ничего не сделает
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "--no-deps",
                 "--force-reinstall", str(vk)],
                capture_output=True, text=True, timeout=300)
            log.append(f"движок с Vulkan: {'ok' if r.returncode == 0 else 'ошибка'}")
            # не загрузился (нет libvulkan1?) — ставим обычный, чтобы чат жил
            if subprocess.run([sys.executable, "-c", "import llama_cpp"],
                              capture_output=True).returncode != 0:
                subprocess.run(
                    [sys.executable, "-m", "pip", "install", "-q", "--no-index",
                     "--find-links", str(wd), "--no-deps", "--force-reinstall",
                     "llama-cpp-python"],
                    capture_output=True, text=True, timeout=300)
                log.append("Vulkan не загрузился → обычный движок")
        else:
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "--no-index",
                 "--find-links", str(wd), "--no-deps", "llama-cpp-python"],
                capture_output=True, text=True, timeout=300)
            log.append(f"llama-cpp-python: {'ok' if r.returncode == 0 else 'ошибка'}")
    except Exception as e:  # noqa: BLE001
        log.append(f"движок: {e}")

    ok, ver = _engine_installed()
    _ENGINE_CACHE.update(at=0.0, ok=ok, ver=ver)   # сбрасываем кэш

    if ok:
        # ── ПОЧЕМУ ПЕРЕЗАПУСК ────────────────────────────────────────────
        # Установка пакетов под РАБОТАЮЩИМ интерпретатором роняет его (Bus
        # error, проверено 12.12.2026). Поэтому движок ставится отдельным
        # процессом, а сервер после этого надо поднять заново — это делает
        # сторож в sparkos-session.
        threading.Timer(1.5, lambda: os._exit(0)).start()
        return {"ok": True, "version": ver, "restart": True, "log": log}

    return JSONResponse({"ok": False, "version": ver, "log": log,
                         "error": "Движок не установился. Подключите ноутбук к "
                                  "интернету и нажмите кнопку ещё раз."}, status_code=500)


def _public_config(cfg: dict | None = None) -> dict:
    """Конфиг для UI без текстовых/API-ключей."""
    out = dict(cfg or config.load_config())
    for key in ("remote_key", "image_remote_key"):
        out.pop(key, None)
    return out


def _bind_remote_key_origin(cfg: dict, *, key_supplied: bool) -> str:
    """Never retarget a saved Bearer key to a different scheme/host/port."""
    key = str(cfg.get("remote_key") or "")
    base = str(cfg.get("remote_base_url") or "")
    if not key:
        cfg["remote_key_origin"] = ""
        return ""
    try:
        origin = backends.origin_for_base(base)
    except (ValueError, backends.netsec.NetworkError) as exc:
        cfg["remote_enabled"] = False
        cfg["remote_key"] = ""
        cfg["remote_key_origin"] = ""
        return f"Некорректный remote URL; ключ не сохранён: {exc}"
    if key_supplied:
        cfg["remote_key_origin"] = origin
        return ""
    if cfg.get("remote_key_origin") != origin:
        cfg["remote_key"] = ""
        cfg["remote_key_origin"] = ""
        return ("Origin изменился или у старого ключа нет привязки. Сохранённый ключ "
                "удалён и НЕ отправлен; введите его заново для этого endpoint.")
    return ""


def _bind_image_remote_key_origin(cfg: dict, *, key_supplied: bool) -> str:
    """Bind an image Bearer key to its exact HTTPS endpoint, never retarget it."""
    key = str(cfg.get("image_remote_key") or "")
    base = str(cfg.get("image_remote_base_url") or "")
    if not key:
        cfg["image_remote_key_origin"] = ""
        return ""
    try:
        normalized = imagegen._https_url(base, "image endpoint", allow_query=False)
        origin = backends.netsec.canonical_origin(normalized)
    except (ValueError, backends.netsec.NetworkError) as exc:
        cfg["image_remote_enabled"] = False
        cfg["image_remote_key"] = ""
        cfg["image_remote_key_origin"] = ""
        return f"Некорректный image remote URL; ключ не сохранён: {exc}"
    if key_supplied:
        cfg["image_remote_key_origin"] = origin
        return ""
    if cfg.get("image_remote_key_origin") != origin:
        cfg["image_remote_key"] = ""
        cfg["image_remote_key_origin"] = ""
        return ("Origin image endpoint изменился или у старого ключа нет привязки. "
                "Сохранённый ключ удалён и НЕ отправлен; введите его заново.")
    return ""


@app.get("/api/status")
def status():
    cfg = config.load_config()
    hw = config.hardware_info()
    mlist = models.list_models()
    active = cfg.get("active_model")
    return {
        "ok": True,
        "hardware": hw,
        "config": _public_config(cfg),
        "imagegen": imagegen.status(),
        "engine": engine.status(),
        "models_downloaded": sum(1 for m in mlist if m["downloaded"]),
        "ready": engine.ready,
        "version": "1.0",
        # Может ли сервер держать ЖИВОЙ ЧАТ (WebSocket). False — интерфейс
        # работать будет, а ответы не придут: так уже случалось 05.12.2026.
        "chat_ws": WS_AVAILABLE,
        "problems": HEALTH_PROBLEMS,
        # Есть ли в системе сам движок моделей. Без него никакой ответ не
        # получится, и человек должен увидеть это ДО вопроса, а не после.
        "engine_installed": _engine_cached()[0],
        "engine_version": _engine_cached()[1],
        "engine_repairable": _wheel_dir() is not None,
        "pending_actions": len(_pending_disk_read_locked()),
        "jobs": jobs.job_status(),
    }


@app.get("/api/config")
def get_config():
    return _public_config()



@app.post("/api/config")
async def set_config(req: Request):
    patch = await req.json()
    if not isinstance(patch, dict):
        return JSONResponse({"ok": False, "error": "Настройки должны быть JSON-объектом."}, status_code=400)
    cfg = config.load_config()
    allowed = {"active_model", "context_size", "temperature", "gpu_layers",
               "threads", "memory_auto", "access_level", "agent_mode", "image_backend",
               "media_root", "music_root",
               # внешняя text/vision модель
               "remote_enabled", "remote_base_url", "remote_key",
               "remote_model", "remote_name", "remote_preset", "vision_remote_enabled",
               # отдельный image-generation endpoint
               "image_remote_enabled", "image_remote_base_url", "image_remote_key",
               "image_remote_model", "image_remote_name"}
    if "agent_mode" in patch and patch.get("agent_mode") not in {"agent", "chat"}:
        return JSONResponse({"ok": False, "error": "Режим должен быть agent или chat."}, status_code=400)
    if "image_backend" in patch and patch.get("image_backend") not in {"auto", "local", "remote"}:
        return JSONResponse({"ok": False, "error": "Image-backend должен быть auto, local или remote."}, status_code=400)
    if patch.get("vision_remote_enabled") is True and patch.get("confirm") is not True:
        return JSONResponse({"ok": False, "error":
                             "Vision отправляет изображение на внешний сервер; "
                             "включение требует отдельного подтверждения."}, status_code=400)
    if "access_level" in patch and patch.get("access_level") not in tools.LEVELS:
        return JSONResponse({"ok": False, "error": "Неизвестный уровень доступа."}, status_code=400)
    sensitive = {"access_level", "active_model", "remote_enabled", "remote_base_url",
                 "remote_key", "remote_model", "remote_name", "remote_preset",
                 "vision_remote_enabled", "image_backend", "image_remote_enabled",
                 "image_remote_base_url", "image_remote_key", "image_remote_model",
                 "image_remote_name"}
    if sensitive.intersection(patch):
        _admin_gate(req, "config.update", patch)

    # Какие настройки физически вшиты в загруженную модель. Их смена без
    # перезагрузки НИ НА ЧТО не влияет: llama.cpp читает n_ctx, число потоков
    # и слоёв GPU один раз, при создании. Владелец 06.12.2026 увеличил
    # «Контекст» в настройках, ответа не получил и решил, что дело в железе:
    # настройка сохранялась, а модель продолжала работать со старым окном.
    LOAD_ONLY = {"context_size", "threads", "gpu_layers", "active_model"}
    restart = [k for k in patch if k in allowed and k in LOAD_ONLY
               and cfg.get(k) != patch[k]]
    for k, v in patch.items():
        if k in allowed:
            cfg[k] = v
    remote_warning = ""
    if sensitive.intersection(patch):
        supplied_key = patch.get("remote_key")
        key_supplied = (isinstance(supplied_key, str) and bool(supplied_key.strip())
                        and "•" not in supplied_key)
        remote_warning = _bind_remote_key_origin(cfg, key_supplied=key_supplied)
        image_supplied_key = patch.get("image_remote_key")
        image_key_supplied = (isinstance(image_supplied_key, str)
                              and bool(image_supplied_key.strip())
                              and "•" not in image_supplied_key)
        image_warning = _bind_image_remote_key_origin(
            cfg, key_supplied=image_key_supplied)
        remote_warning = remote_warning or image_warning
    cfg = config.save_config(cfg)
    if restart or "active_model" in patch:
        engine.unload()
        print(f"  настройки {restart} вшиты в модель — перезагружу её при "
              f"следующем вопросе")
    return {"config": _public_config(cfg), "engine": engine.status(),
            "warning": remote_warning,
            "message": "Настройка сохранена; модель перезагрузится при следующем вопросе."
            if restart or "active_model" in patch else "Настройка сохранена."}


# ── ВНЕШНЯЯ МОДЕЛЬ (ОБЛАКО) ────────────────────────────────────────────────
@app.get("/api/remote")
def api_remote_get():
    """
    Всё, что интерфейсу нужно знать о внешней модели.

    Ключ НИКОГДА не отдаётся целиком: только замаскированный. Даже если
    кто-то откроет эту страницу с другого устройства в той же сети, ключ
    он не увидит.
    """
    c = config.load_config()
    return {
        "ok": True,
        "enabled": bool(c.get("remote_enabled")),
        "active": backends.active(),
        "base_url": c.get("remote_base_url") or "",
        "model": c.get("remote_model") or "",
        "name": c.get("remote_name") or "",
        "preset": c.get("remote_preset") or "",
        "key_masked": backends.mask(c.get("remote_key") or ""),
        "has_key": bool((c.get("remote_key") or "").strip()),
        "label": backends.label(),
        "presets": backends.PRESETS,
        "privacy": ("Вопросы уходят на выбранный вами сервер. Доступ к файлам "
                    "и системе при этом закрывается — личные документы никуда "
                    "не отправляются."),
    }


@app.post("/api/remote/test")
async def api_remote_test(req: Request):
    """
    Проверить подключение и получить список моделей.

    Человек не должен угадывать название модели по буквам — иначе получит
    «модель не найдена» уже на первом вопросе. Здесь мы ходим на сервер и
    возвращаем то, что он сам о себе говорит.
    """
    body = await req.json()
    _admin_gate(req, "remote.test", body)
    base = (body.get("base_url") or "").strip()
    if not base:
        return {"ok": False, "error": "Не указан адрес сервера."}
    key = body.get("key")
    credential_origin = None
    if key is None:
        # A saved key is returned only for its exact original origin.
        try:
            key = backends.saved_key_for_base(base)
        except (backends.RemoteError, backends.netsec.NetworkError) as exc:
            return {"ok": False, "error": str(exc)}
        credential_origin = config.load_config().get("remote_key_origin") or None
    key = (key or "").strip()
    if not base:
        return {"ok": False, "error": "Не указан адрес сервера."}
    loop = asyncio.get_running_loop()
    try:
        names = await loop.run_in_executor(
            None, lambda: backends.list_models(base, key, credential_origin=credential_origin))
    except backends.RemoteError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return {"ok": True, "models": names, "count": len(names),
            "hint": ("" if names else
                     "Сервер не вернул список моделей — впишите название вручную.")}


@app.post("/api/remote/save")
async def api_remote_save(req: Request):
    """
    Сохранить настройку внешней модели.

    Ключ сохраняется ТОЛЬКО если пришёл непустой и не маска. Иначе человек,
    нажавший «Сохранить» второй раз, стёр бы ключ, который интерфейс
    показывает замаскированным.
    """
    body = await req.json()
    _admin_gate(req, "remote.save", body)
    cfg = config.load_config()
    if "enabled" in body:
        cfg["remote_enabled"] = bool(body["enabled"])
    if "base_url" in body:
        cfg["remote_base_url"] = (body["base_url"] or "").strip()
    if "model" in body:
        cfg["remote_model"] = (body["model"] or "").strip()
    if "name" in body:
        cfg["remote_name"] = (body["name"] or "").strip()
    if "preset" in body:
        cfg["remote_preset"] = (body["preset"] or "").strip()
    k = body.get("key")
    key_supplied = isinstance(k, str) and bool(k.strip()) and "•" not in k
    if key_supplied:
        cfg["remote_key"] = k.strip()
    elif body.get("clear_key"):
        cfg["remote_key"] = ""
        cfg["remote_key_origin"] = ""
    origin_warning = _bind_remote_key_origin(cfg, key_supplied=key_supplied)
    config.save_config(cfg)

    active = backends.active()
    return {
        "ok": True,
        "active": active,
        "label": backends.label(),
        "key_masked": backends.mask(cfg.get("remote_key") or ""),
        # что не так, если не включилось — иначе человек нажимает «Сохранить»
        # и не понимает, почему всё ещё отвечает локальная модель
        "warning": origin_warning or ("" if (not cfg.get("remote_enabled") or active) else
                   "Включено, но не хватает данных: укажите адрес сервера и "
                   "название модели (кнопка «Проверить подключение»).")
    }


@app.post("/api/remote/off")
def api_remote_off():
    """Мгновенно вернуться на локальную модель."""
    cfg = config.load_config()
    cfg["remote_enabled"] = False
    config.save_config(cfg)
    return {"ok": True, "active": backends.active()}


# ── генерация изображений ───────────────────────────────────────────────────
@app.get("/api/imagegen/status")
def api_imagegen_status():
    return imagegen.status()


@app.post("/api/imagegen/generate")
async def api_imagegen_generate(req: Request):
    """Поставить image job из явного UI-действия.

    Это не обход agent policy: кнопку нажимает человек, backend всё равно
    выбирается через imagegen.select_backend, а remote остаётся выключенным
    без отдельного переключателя. Результат проходит общей durable queue и
    verifier.
    """
    body = await req.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "Нужен JSON-объект."}, status_code=400)
    try:
        selected = imagegen.select_backend(str(body.get("backend") or "auto"))
        if not selected.get("ok"):
            return JSONResponse({"ok": False, "error": selected.get("reason") or "Image-backend недоступен.",
                                 "status": imagegen.status()}, status_code=409)
        queued = imagegen.enqueue_generation(
            prompt=str(body.get("prompt") or ""),
            negative_prompt=str(body.get("negative_prompt") or ""),
            width=int(body.get("width") or 512),
            height=int(body.get("height") or 512),
            steps=int(body.get("steps") or 20),
            backend=str(selected.get("backend") or ""),
        )
    except (TypeError, ValueError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"Не удалось поставить image job: {exc}"}, status_code=500)
    job = queued.get("job") or {}
    job_id = str(job.get("id") or "")
    return {"ok": True, "job": job,
            "image_generation": {"job_id": job_id, "backend": selected.get("backend"),
                                  "status": job.get("status", "queued"),
                                  "image_url": f"/api/imagegen/jobs/{job_id}/image",
                                  "deduplicated": bool(queued.get("deduplicated"))},
            "message": f"Генерация поставлена в очередь: {job_id}."}


@app.post("/api/imagegen/remote")
async def api_imagegen_remote(req: Request):
    """Сохранить отдельный image endpoint; включение требует подтверждения."""
    body = await req.json()
    _admin_gate(req, "imagegen.remote.save", body)
    cfg = config.load_config()
    if "enabled" in body and bool(body.get("enabled")) and body.get("confirm") is not True:
        return JSONResponse({"ok": False, "error":
                             "Внешняя генерация отправляет prompt на выбранный сервер; "
                             "включение требует отдельного подтверждения человека."}, status_code=400)
    if "enabled" in body:
        cfg["image_remote_enabled"] = bool(body.get("enabled"))
    for field in ("base_url", "model", "name"):
        if field in body:
            cfg[{"base_url": "image_remote_base_url", "model": "image_remote_model",
                 "name": "image_remote_name"}[field]] = str(body.get(field) or "").strip()
    key = body.get("key")
    if isinstance(key, str) and key.strip() and "•" not in key:
        cfg["image_remote_key"] = key.strip()
    elif body.get("clear_key"):
        cfg["image_remote_key"] = ""
        cfg["image_remote_key_origin"] = ""
    key_supplied = isinstance(key, str) and bool(key.strip()) and "•" not in key
    warning = _bind_image_remote_key_origin(cfg, key_supplied=key_supplied)
    config.save_config(cfg)
    return {"ok": True, "status": imagegen.status(),
            "key_masked": backends.mask(cfg.get("image_remote_key") or ""),
            "warning": warning,
            "message": "Image endpoint сохранён. Внешний backend включён только при явном переключателе."}


@app.get("/api/imagegen/models")
def api_imagegen_models():
    return {"ok": True, "models": imagegen.status().get("models") or [],
            "requests": imagegen._request_data()}


@app.post("/api/imagegen/models/{model_id}/request")
def api_imagegen_model_request(model_id: str, req: Request):
    _admin_gate(req, "imagegen.model.request", {"model_id": model_id})
    try:
        return imagegen.request_model_install(model_id)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.post("/api/imagegen/models/approval/{request_id}")
async def api_imagegen_model_approval(request_id: str, req: Request):
    body = await req.json()
    _admin_gate(req, "imagegen.model.approve", body)
    result = imagegen.approve_model_install(request_id, confirm=body.get("confirm") is True)
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


@app.get("/api/imagegen/jobs/{job_id}/image")
def api_imagegen_image(job_id: str):
    row = jobs.queue().get(job_id)
    path = imagegen.image_for_job(row)
    if path is None:
        return JSONResponse({"ok": False, "error": "Изображение ещё не готово или проверка job не прошла."}, status_code=404)
    return FileResponse(str(path), media_type="image/png", headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "inline",
    })


@app.get("/api/system_prompt")
def get_sp():
    return {"prompt": config.system_prompt()}


@app.post("/api/system_prompt")
async def set_sp(req: Request):
    body = await req.json()
    config.ensure_dirs()
    config.SYSTEM_PROMPT_PATH.write_text(str(body.get("prompt", ""))[:8000], "utf-8")
    return {"ok": True}


# ── чаты ────────────────────────────────────────────────────────────────────
@app.get("/api/chats")
def list_chats(q: str = ""):
    return chats.search(q) if q else chats.list_chats()


@app.post("/api/chats")
def new_chat():
    return chats.create()


def _set_last_assistant_error(chat_id: str, text: str, not_ready: bool = False,
                              index: int | None = None,
                              turn_id: str | None = None) -> None:
    if type(index) is not int:
        return  # never redirect an unscoped error to whichever answer is last
    def change(chat: dict) -> None:
        messages = chat["messages"]
        if not 0 <= index < len(messages):
            return
        target = messages[index]
        if (target.get("role") == "assistant"
                and target.get("turn_id") == turn_id):
            target["content"] = text
            target["error"] = True
            if not_ready:
                target["not_ready"] = True
    chats.mutate(chat_id, change)


def _pop_empty_last_assistant(chat_id: str, index: int | None = None,
                              turn_id: str | None = None) -> None:
    if type(index) is not int:
        return
    def change(chat: dict) -> None:
        messages = chat["messages"]
        if not 0 <= index < len(messages):
            return
        target = messages[index]
        if (target.get("role") == "assistant"
                and target.get("turn_id") == turn_id
                and not target.get("content")):
            messages.pop(index)
    chats.mutate(chat_id, change)


@app.post("/api/chat/simple")
async def api_chat_simple(payload: dict):
    """
    Ответ БЕЗ WebSocket — по обычному HTTP.

    Зачем: чат в интерфейсе работает через живой канал (WebSocket). Если в
    системе не оказалось нужной библиотеки или канал режет окружение, человек
    видел интерфейс, писал вопрос и не получал НИЧЕГО. Теперь интерфейс в
    таком случае спрашивает этим маршрутом: медленнее, без «печатания» по
    буквам, но ответ приходит.

    Порядок действий тот же, что в основном пути: журнал → агент (с
    инструментами) → сохранение в историю чата.
    """
    if set(payload) - {"chat_id", "text", "files"}:
        return JSONResponse({"error": "неизвестные поля запроса"}, status_code=400)
    try:
        chat_id = security.chat_id(payload.get("chat_id"))
    except security.SecurityError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    chat = chats.get(chat_id)
    if not chat:
        return {"error": "Чат не найден", "chat": None}

    raw_text = payload.get("text", "")
    if not isinstance(raw_text, str) or len(raw_text) > 32_000:
        return JSONResponse({"error": "text должен быть строкой до 32000 символов"}, status_code=400)
    text_in = raw_text.strip()
    incoming = payload.get("files", [])
    if not isinstance(incoming, list) or len(incoming) > 8:
        return JSONResponse({"error": "files должен быть списком до 8 элементов"}, status_code=400)
    file_ctx, attached_files = _resolve_chat_uploads(incoming)

    chat = chats.begin_turn(chat_id, text_in, attached_files,
                            include_user=bool(text_in or attached_files))
    history = chat["messages"]
    assistant_index = len(history) - 1
    assistant_turn_id = history[-1].get("turn_id")

    loop = asyncio.get_running_loop()
    answer: list[str] = []
    err = None
    pending_id = None
    events: list[dict] = []
    actions: list[dict] = []
    t0 = time.time()
    gen = agent.run(engine, history, file_ctx, chat_id=chat_id)
    while True:
        try:
            ev = await loop.run_in_executor(None, next, gen)
        except StopIteration:
            break
        except Exception as e:  # noqa: BLE001
            err = str(e)
            break
        kind = ev.get("type")
        if kind == "token":
            answer.append(ev.get("t", ""))
        elif kind == "tool_call":
            _track_action(actions, ev)
            events.append(_public_agent_event(ev))
        elif kind == "tool_result" and ev.get("_approval_result") is not None:
            _track_action(actions, ev)
            events.append(_public_agent_event(ev))
            pending_id = _store_pending_run(ev, gen, chat_id, answer, t0, actions,
                                             assistant_index=assistant_index,
                                             assistant_turn_id=assistant_turn_id)
            break
        elif kind == "tool_result" and ev.get("_retry_result") is not None:
            _track_action(actions, ev)
            retry_id = _store_retry_run(ev, gen, chat_id, answer, t0, actions,
                                        assistant_index=assistant_index,
                                        assistant_turn_id=assistant_turn_id)
            public = _public_agent_event(ev)
            if retry_id:
                public["meta"] = {**(public.get("meta") or {}),
                                   "retryable": True, "retry_id": retry_id}
                pending_id = retry_id
                for item in reversed(actions):
                    if item.get("id") == public.get("action_id"):
                        item["meta"] = public["meta"]
                        break
            events.append(public)
            break
        elif kind in {"tool_result", "plan", "graph", "step", "memory", "continuity"}:
            if kind == "tool_result":
                _track_action(actions, ev)
            events.append(_public_agent_event(ev))
        elif kind == "error":
            err = ev.get("message") or "ошибка генерации"
            break
        elif kind == "done":
            break

    text = "".join(answer).strip()
    if err and not text and not pending_id:
        text = humanize_error(err)
        _set_last_assistant_error(chat_id, text, index=assistant_index,
                                  turn_id=assistant_turn_id)
    if text or actions or pending_id:
        _persist_assistant(chat_id, assistant_index, text,
                           actions, {"chars": len(text), "via": "http", "error": bool(err)},
                           turn_id=assistant_turn_id)
    elif not pending_id:
        # пустой ответ не оставляем в истории — иначе в чате будет «дырка»
        _pop_empty_last_assistant(chat_id, assistant_index, turn_id=assistant_turn_id)
    return {"ok": not err, "error": err, "chat": chats.get(chat_id),
            "answer": text, "pending": pending_id, "events": events[-80:]}


@app.get("/api/chats/{chat_id}")
def get_chat(chat_id: str):
    c = chats.get(chat_id)
    if not c:
        return JSONResponse({"error": "not found"}, status_code=404)
    return c


@app.delete("/api/chats/{chat_id}")
def del_chat(chat_id: str):
    return chats.delete(chat_id)


@app.post("/api/chats/{chat_id}/rename")
async def rename_chat(chat_id: str, req: Request):
    body = await req.json()
    return chats.rename(chat_id, body.get("title", "Чат"))


@app.get("/api/chats/{chat_id}/export")
def export_chat(chat_id: str, fmt: str = "md"):
    c = chats.get(chat_id)
    if not c:
        return JSONResponse({"error": "not found"}, status_code=404)
    md = chats.export_markdown(chat_id)
    if fmt == "txt":
        return Response(md, media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{chat_id}.txt"'})
    return Response(md, media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{chat_id}.md"'})


# ── файлы ───────────────────────────────────────────────────────────────────
@app.post("/api/upload")
async def upload(req: Request, file: UploadFile = File(...)):
    config.ensure_dirs()
    temp = config.UPLOADS_DIR / f".{uuid.uuid4().hex}.upload"
    written = 0
    fd = None
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                     getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = None
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > filemod.MAX_UPLOAD_BYTES:
                    raise ValueError("Файл больше 200 МБ")
                stream.write(chunk)
            stream.flush()
            os.fsync(stream.fileno())
        if written == 0:
            raise ValueError("пустой файл")
        return filemod.save_upload_path(file.filename or "file", temp, written)
    except (OSError, ValueError) as exc:
        temp.unlink(missing_ok=True)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=413)
    finally:
        if fd is not None:
            os.close(fd)
        temp.unlink(missing_ok=True)
        await file.close()


def _resolve_chat_uploads(incoming: list | None) -> tuple[list[dict], list[dict]]:
    """Resolve public upload IDs; never trust client-supplied filesystem paths."""
    if incoming is None:
        incoming = []
    if not isinstance(incoming, list) or len(incoming) > 8:
        raise security.SecurityError("files должен быть списком до 8 элементов")
    contexts, attached = [], []
    total = 0
    for item in incoming:
        if not isinstance(item, dict) or set(item) - {"id"}:
            raise security.SecurityError("каждое вложение должно содержать только id")
        fid = security.file_id(str(item.get("id") or ""))
        path = filemod.by_id(fid)
        meta = filemod.public_meta(fid)
        if path is None or meta is None:
            raise security.SecurityError("вложение не найдено")
        attached.append(meta)
        try:
            extracted = filemod.read_text_for(path)
        except (OSError, ValueError) as exc:
            raise security.SecurityError(f"не удалось прочитать вложение {meta['name']}: {exc}") from exc
        total += len(extracted)
        if total > filemod.MAX_TEXT_CHARS:
            raise security.SecurityError("суммарный текст вложений превышает лимит")
        contexts.append({"name": meta["name"], "text": extracted})
    return contexts, attached


@app.get("/api/files/{file_id}/preview")
def file_preview(file_id: str):
    path = filemod.by_id(file_id)
    meta = filemod.public_meta(file_id)
    if path is None or meta is None:
        return JSONResponse({"ok": False, "error": "файл не найден"}, status_code=404)
    kind = meta["kind"]
    response = {"ok": True, **meta}
    if kind in {"image", "audio"}:
        response["preview_url"] = f"/api/files/{meta['id']}/content"
        return response
    if kind not in {"text", "pdf", "office"}:
        response["preview_note"] = "Для этого формата доступно скачивание оригинала."
        return response
    if meta["size"] > 20 * 1024 * 1024:
        response["preview_note"] = "Файл больше 20 МБ; откройте или скачайте оригинал."
        return response
    try:
        text = filemod.read_text_for(path)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"Не удалось подготовить предпросмотр: {exc}"}, status_code=422)
    limit = 24000
    response["text"] = text[:limit]
    response["truncated"] = len(text) > limit
    return response


@app.get("/api/files/{file_id}/content")
def file_content(file_id: str):
    path = filemod.by_id(file_id)
    meta = filemod.public_meta(file_id)
    if path is None or meta is None:
        return JSONResponse({"ok": False, "error": "файл не найден"}, status_code=404)
    ext = meta["ext"]
    media_type = filemod.IMAGE_MIME.get(ext) or filemod.AUDIO_MIME.get(ext)
    if not media_type:
        return JSONResponse({"ok": False, "error": "предпросмотр этого типа не поддерживается"}, status_code=415)
    return FileResponse(str(path), media_type=media_type, headers={
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
    })


@app.get("/api/files/{file_id}/download")
def file_download(file_id: str):
    path = filemod.by_id(file_id)
    meta = filemod.public_meta(file_id)
    if path is None or meta is None:
        return JSONResponse({"ok": False, "error": "файл не найден"}, status_code=404)
    return FileResponse(str(path), media_type="application/octet-stream",
                        filename=meta["name"], headers={
                            "X-Content-Type-Options": "nosniff",
                            "Cache-Control": "private, no-store",
                        })


@app.post("/api/files/{file_id}/ocr")
def file_ocr(file_id: str, req: Request):
    _admin_gate(req, "file.ocr", {"file_id": file_id})
    path = filemod.by_id(file_id)
    if path is None:
        return JSONResponse({"ok": False, "error": "файл не найден"}, status_code=404)
    result = filemod.ocr_for(path)
    if result.get("ok") and result.get("text"):
        filemod.cache_ocr(file_id, str(result["text"]))
    return {"ok": bool(result.get("ok")), "result": result,
            "message": ocr.user_note(result)}


# ── модели ──────────────────────────────────────────────────────────────────
@app.get("/api/models")
def list_models():
    return models.list_models()


@app.post("/api/models/{model_id}/download")
def download_model(model_id: str, req: Request):
    # User-level model library operation: models.start_download() enforces the
    # pinned registry URL, size and SHA-256, and writes only as the spark user.
    # Keep the ordinary session/Origin middleware; do not require admin here.
    try:
        return models.start_download(model_id)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/models/progress/{dl_id}")
def dl_progress(dl_id: str):
    return models.progress(dl_id)


@app.post("/api/models/progress/{dl_id}/cancel")
def dl_cancel(dl_id: str):
    return models.cancel_download(dl_id)


@app.get("/api/models/storage")
def scan_model_storage():
    """Показать GGUF на уже смонтированных съёмных накопителях."""
    try:
        # The model picker needs mountable partitions, not whole-disk rows.
        # inventory() already limits devices to explicit RM/USB metadata.
        devices = [
            row for row in hardware.storage_inventory()
            if row.get("type") == "part" and row.get("path")
            and (row.get("removable") or str(row.get("transport") or "").lower() == "usb")
        ]
        files = models.external_model_files()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "devices": [], "files": [], "error": str(exc)}
    return {"ok": True, "devices": devices, "files": files,
            "hint": ("Подключите флешку и нажмите «Найти снова». Если раздел виден "
                     "без точки монтирования, интерфейс предложит отдельное "
                     "подключение с явным подтверждением; форматирование запрещено.")
            if not devices else ""}


@app.post("/api/models/storage/mount")
async def mount_model_storage(req: Request):
    body = await req.json()
    # Local desktop UI path: the ordinary session, Origin and explicit human
    # confirmation remain required, while udisks/polkit authorizes the mount
    # as spark. Do not call _admin_gate or the root helper for this non-
    # destructive removable-partition operation. The agent tool's privileged
    # path in hardware.mount_storage is intentionally unchanged.
    if body.get("confirm") is not True:
        return JSONResponse({"ok": False, "error": "Подключение накопителя требует явного подтверждения человека."}, status_code=400)
    device = str(body.get("device") or "")
    result = hardware.mount_storage_desktop(device)
    tools._audit_event("mount_human_confirmed", "mount_storage", {"device": device},
                       tools.ToolResult(result.ok, result.text, result.meta))
    return {"ok": result.ok, "text": result.text,
            "meta": {**(result.meta or {}), "human_confirmed": True}}


@app.post("/api/models/storage/install")
async def install_model_storage(req: Request):
    """Copy a confirmed GGUF from a mounted flash disk to the local library.

    This is intentionally a separate, narrow user-level operation.  The old
    ``/api/models/import`` route remains admin-gated for manual paths, and no
    root helper, mount, format or erase operation is involved here.
    """
    try:
        body = await req.json()
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "нужен JSON-объект"}, status_code=400)
    if not isinstance(body, dict) or set(body) != {"path", "confirm"}:
        return JSONResponse({"ok": False, "error": "нужны только path и confirm"}, status_code=400)
    if body.get("confirm") is not True:
        return JSONResponse({
            "ok": False,
            "error": "Установка модели требует явного подтверждения человека.",
        }, status_code=400)
    try:
        result = models.register_removable_file(body.get("path"))
    except (ValueError, OSError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    tools._audit_event(
        "model_install_removable_confirmed", "model.install_removable",
        {"model": result.get("id", "")},
        tools.ToolResult(True, str(result.get("note") or "Модель скопирована"),
                         {"model": result.get("id", ""), "human_confirmed": True}),
    )
    return result


# ── локальные файлы и видео ─────────────────────────────────────────────────
@app.get("/api/media/storage")
def media_storage():
    """Показать безопасные корни и обнаруженные съёмные накопители."""
    return media.inventory()


@app.get("/api/media/list")
def media_list(path: str = "", limit: int = 200):
    """Список файлов только внутри разрешённого media-root."""
    try:
        return media.list_directory(path, limit)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.get("/api/media/search")
def media_search(q: str = "", path: str = "", limit: int = 8):
    """Найти локальные видео по названию, не сканируя весь диск."""
    try:
        return media.search_videos(q, path, limit)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.post("/api/media/open")
async def media_open(req: Request):
    body = await req.json()
    _admin_gate(req, "media.open", body)
    try:
        result = media.open_media(str(body.get("media_id") or ""),
                                  str(body.get("path") or ""))
        return {"ok": True, "media": result}
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.get("/api/media/online-search")
def media_online_search(q: str = "", limit: int = 6):
    """Найти источники фильма через общий web_search и allowlist доменов."""
    result = tools.call("media_online_search", {"query": q, "limit": limit}, human_initiated=True)
    return {"ok": result.ok, "text": result.text, "meta": result.meta}


@app.post("/api/media/online-open")
async def media_online_open(req: Request):
    """Открыть подготовленный источник только после клика подтверждения."""
    body = await req.json()
    _admin_gate(req, "media.online.open", body)
    if body.get("confirm") is not True:
        return JSONResponse({"ok": False, "error": "Открытие внешнего источника требует подтверждения человека."},
                            status_code=400)
    try:
        info = online_media.open_source(str(body.get("url") or ""),
                                        str(body.get("title") or ""),
                                        str(body.get("provider") or ""))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    result = tools.ToolResult(True, "Источник открыт после подтверждения человека.",
                              {"provider": info["provider"], "online_media": info,
                               "human_confirmed": True})
    tools._audit_event("online_media_open_confirmed", "media_online_open",
                       {"url": info["url"], "provider": info["provider"]}, result)
    return {"ok": True, "media": info, "text": result.text}


@app.get("/api/media/stream/{media_id}")
def media_stream(media_id: str):
    """Отдать видео браузеру только после проверки подписанного media-id."""
    path = media.resolve_token(media_id)
    if path is None:
        return JSONResponse({"ok": False, "error": "Видео не найдено или ссылка устарела."},
                            status_code=404)
    return FileResponse(str(path), media_type=media.mime_type(path),
                        headers={"Cache-Control": "no-store",
                                 "X-Content-Type-Options": "nosniff",
                                 "Content-Disposition": "inline"})


# ── локальная и online-музыка ───────────────────────────────────────────────
@app.get("/api/music/storage")
def music_storage():
    return music.inventory()


@app.get("/api/music/list")
def music_list(path: str = "", limit: int = 200):
    try:
        return music.list_directory(path, limit)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.get("/api/music/search")
def music_search(q: str = "", path: str = "", limit: int = 8):
    try:
        return music.search_music(q, path, limit)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.post("/api/music/open")
async def music_open(req: Request):
    body = await req.json()
    _admin_gate(req, "music.open", body)
    try:
        result = music.open_music(str(body.get("music_id") or ""), str(body.get("path") or ""))
        return {"ok": True, "music": result}
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.get("/api/music/online-search")
def music_online_search(q: str = "", limit: int = 6):
    result = tools.call("music_online_search", {"query": q, "limit": limit}, human_initiated=True)
    return {"ok": result.ok, "text": result.text, "meta": result.meta}


@app.post("/api/music/online-open")
async def music_online_open(req: Request):
    body = await req.json()
    _admin_gate(req, "music.online.open", body)
    if body.get("confirm") is not True:
        return JSONResponse({"ok": False, "error": "Открытие online-музыки требует отдельного подтверждения человека."}, status_code=400)
    try:
        info = online_music.open_source(str(body.get("url") or ""),
                                        str(body.get("title") or ""),
                                        str(body.get("provider") or ""))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    result = tools.ToolResult(True, "Официальный музыкальный источник открыт после подтверждения человека.",
                              {"provider": info["provider"], "online_music": info,
                               "human_confirmed": True, "download_allowed": False,
                               "drm_bypass": False})
    tools._audit_event("online_music_open_confirmed", "music_online_open",
                       {"url": info["url"], "provider": info["provider"]}, result)
    return {"ok": True, "music": info, "text": result.text}


@app.get("/api/music/stream/{music_id}")
def music_stream(music_id: str):
    path = music.resolve_token(music_id)
    if path is None:
        return JSONResponse({"ok": False, "error": "Аудиофайл не найден или ссылка устарела."}, status_code=404)
    return FileResponse(str(path), media_type=music.mime_type(path),
                        headers={"Cache-Control": "no-store",
                                 "X-Content-Type-Options": "nosniff",
                                 "Content-Disposition": "inline"})


# ── управляемая регистрация на внешних сайтах ────────────────────────────────
@app.get("/api/registrations")
def registrations_list():
    return {"ok": True, "registrations": registration.list_rows()}


@app.post("/api/registrations/start")
async def registrations_start(req: Request):
    body = await req.json()
    _admin_gate(req, "registration.start", body)
    if body.get("confirm") is not True:
        return JSONResponse({"ok": False, "error": "Создание черновика требует подтверждения человека."},
                            status_code=400)
    try:
        row = registration.start(str(body.get("url") or ""),
                                 str(body.get("site_name") or ""),
                                 str(body.get("display_name") or ""))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    result = tools.ToolResult(True, "Черновик регистрации создан.",
                              {"registration": row, "manual_only": True,
                               "human_confirmed": True})
    tools._audit_event("registration_draft_created", "registration_start",
                       {"url": row["url"], "domain": row["domain"]}, result)
    return {"ok": True, "registration": row,
            "message": "Черновик создан. Пароль, CAPTCHA, подтверждение почты и отправку выполняет человек."}


@app.post("/api/registrations/open")
async def registrations_open(req: Request):
    body = await req.json()
    _admin_gate(req, "registration.open", body)
    if body.get("confirm") is not True:
        return JSONResponse({"ok": False, "error": "Открытие сайта требует подтверждения человека."},
                            status_code=400)
    try:
        row = registration.open_draft(str(body.get("id") or ""))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    result = tools.ToolResult(True, "Сайт разрешён к открытию.",
                              {"registration": row, "human_confirmed": True})
    tools._audit_event("registration_site_open_confirmed", "registration_open",
                       {"id": row["id"], "url": row["open_url"]}, result)
    return {"ok": True, "registration": row, "open_url": row["open_url"]}


@app.post("/api/registrations/cancel")
async def registrations_cancel(req: Request):
    body = await req.json()
    _admin_gate(req, "registration.cancel", body)
    try:
        row = registration.cancel(str(body.get("id") or ""))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True, "registration": row}


@app.post("/api/models/{model_id}/activate")
def activate_model(model_id: str, req: Request):
    # The UI calls activate immediately after download. Keep the existing
    # path, GGUF and shard validation, but do not require an admin token for
    # this user-level model selection operation.
    # Activation is a trust boundary, not just a config write.  Malformed
    # path/parser input must produce a controlled 4xx and must not unload a
    # working model or partially change the active configuration.
    try:
        path = config.model_path(model_id)
        exists = bool(path and path.exists())
    except Exception as exc:
        return JSONResponse({"error": "Некорректный или небезопасный ID модели.",
                             "detail": str(exc)[:500]}, status_code=400)
    if not exists:
        return JSONResponse({"error": "Файл модели не найден."}, status_code=404)
    try:
        profile = models.model_profile(path)
        if not isinstance(profile, dict):
            raise ValueError("проверка модели вернула некорректный профиль")
    except Exception as exc:
        profile = {"valid": False, "ready": False,
                   "reason": str(exc)[:500] or exc.__class__.__name__}
        return JSONResponse({"error": "Модель не прошла безопасную проверку.",
                             "profile": profile}, status_code=400)
    if not profile.get("valid") or not profile.get("shards_complete", True):
        return JSONResponse({"error": "Модель не прошла проверку: " +
                             str(profile.get("reason") or "невалидный GGUF"),
                             "profile": profile}, status_code=400)
    try:
        cfg = config.load_config()
        cfg["active_model"] = model_id
        cfg = config.save_config(cfg)
    except Exception as exc:
        return JSONResponse({"error": "Не удалось сохранить выбор модели: " +
                             (str(exc)[:500] or exc.__class__.__name__)},
                            status_code=503)
    engine.unload()
    return {"ok": True, "active": model_id, "ready": bool(profile.get("ready")),
            "profile": profile, "engine": engine.status(),
            "message": "Модель выбрана, но фактическая загрузка будет подтверждена первым сообщением."
            if not profile.get("ready") else "Модель прошла предварительную проверку."}


@app.delete("/api/models/{model_id}")
def remove_model(model_id: str, req: Request):
    _admin_gate(req, "model.delete", {"model_id": model_id})
    engine.unload()
    models.delete_model(model_id)
    return {"ok": True}


@app.post("/api/models/upload")
async def upload_model(req: Request, file: UploadFile = File(...)):
    """Stream an admin-confirmed GGUF into a private temporary inode.

    The multipart parser is preceded by SecurityMiddleware's exact-file
    confirmation.  The route checks its scope marker as defense in depth and
    never publishes a file before hash, size and full GGUF validation pass.
    """
    admin_gate.require_admin()
    if not req.scope.get("sparkos.model_upload_authorized"):
        raise security.SecurityError("model upload lacks middleware confirmation")
    raw_name = file.filename or ""
    try:
        confirmed_name = req.headers.get("x-sparkos-file-name", "")
        confirmed_type = req.headers.get("x-sparkos-file-type", "")
        if raw_name != confirmed_name or (file.content_type or "") != confirmed_type:
            raise ValueError("multipart filename/type не совпали с подтверждёнными параметрами")
        name = models._safe_model_filename(confirmed_name)
        expected_sha = req.headers.get("x-sparkos-file-sha256", "")
        raw_size = req.headers.get("x-sparkos-file-size", "")
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha) or not raw_size.isdigit():
            raise ValueError("нужны lowercase SHA-256 и точный размер")
        expected_size = int(raw_size)
        if not (0 < expected_size <= models.MAX_MODEL_BYTES):
            raise ValueError("недопустимый размер модели")
        dest = models._model_path_in_root(name)
        if dest.exists():
            raise ValueError("модель с таким именем уже существует")
        config.ensure_dirs()
        if shutil.disk_usage(config.MODELS_DIR).free < expected_size + 16 * 1024 * 1024:
            raise ValueError("недостаточно свободного места для модели")
    except (ValueError, OSError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    part = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.part")
    written = 0
    digest = hashlib.sha256()
    fd = None
    published = False
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                     getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as out:
            fd = None
            while True:
                chunk = await file.read(4 * 1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > expected_size:
                    raise ValueError("файл превысил подтверждённый размер")
                digest.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if written != expected_size or not hmac.compare_digest(digest.hexdigest(), expected_sha):
            raise ValueError("SHA-256 или размер файла не совпали с подтверждёнными")
        profile = models.inspect_gguf(part)
        if not profile.get("valid"):
            raise ValueError("файл не прошёл полную проверку GGUF: "
                             + str(profile.get("reason") or "неизвестная структура"))
        models.publish_new_file(part, dest)
        published = True
        dir_fd = os.open(dest.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        profile = models.model_profile(dest)
        if not profile.get("valid") or not profile.get("shards_complete", True):
            dest.unlink(missing_ok=True)
            raise ValueError("опубликованный файл не прошёл проверку: "
                             + str(profile.get("reason") or "неполный набор шардов"))
        return {"ok": True, "name": dest.name, "size": written,
                "sha256": digest.hexdigest(), "ready": bool(profile.get("ready")),
                "profile": profile}
    except (ValueError, OSError) as exc:
        if published:
            dest.unlink(missing_ok=True)
        return JSONResponse({"error": f"загрузка отклонена: {exc}"}, status_code=400)
    finally:
        if fd is not None:
            os.close(fd)
        part.unlink(missing_ok=True)


@app.post("/api/models/import")
async def import_model(req: Request):
    body = await req.json()
    _admin_gate(req, "model.import", body)
    try:
        return models.register_local_file(body.get("path", ""))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/api/models/unload")
def unload_model():
    engine.unload()
    return {"ok": True, "engine": engine.status(),
            "message": "Модель выгружена; активный чат и история сохранены."}


# ── чат через WebSocket (токен-стриминг) ────────────────────────────────────
# ── ОШИБКИ — ЧЕЛОВЕЧЕСКИМ ЯЗЫКОМ ────────────────────────────────────────────
# Движок (llama.cpp) объясняется по-английски и техническими словами:
# «Failed to load model from file». Человеку в киоске это ничего не говорит,
# а главное — не подсказывает, что делать. Переводим ОДИН раз здесь и
# используем на всех путях, чтобы ни один сбой не дошёл до экрана сырым.
def humanize_error(raw: str) -> str:
    msg = (raw or "").strip() or "неизвестная ошибка"
    low = msg.lower()
    if any(t in low for t in ("alloca", "out of memory", "bad_alloc",
                              "cannot allocate", "недостаточно")):
        return ("Не хватило оперативной памяти, чтобы запустить модель.\n\n"
                "Что сделать: закройте лишние программы и попробуйте ещё раз. "
                "Если не помогает — в разделе «Модели» выберите вариант полегче "
                "(1.5B рассчитана на компьютеры с 4 ГБ). Ещё можно уменьшить "
                "«Контекст» в настройках — например, до 2048.")
    if any(t in low for t in ("failed to load", "load model", "gguf",
                              "invalid", "corrupt", "unsupported", "magic")):
        return ("Файл модели повреждён или не подходит этой системе — загрузить его "
                "не удалось.\n\n"
                "Что сделать: откройте раздел «Модели», удалите эту модель и скачайте "
                "её заново (при скачивании проверяется целостность файла). "
                f"\n\n(подробность для диагностики: {msg[:200]})")
    if any(t in low for t in ("context", "n_ctx", "exceed")):
        return ("История не помещается в контекст модели.\n\n"
                "Что сделать: увеличьте «Контекст» в настройках (например, до 4096) "
                "или начните новый чат — там истории нет.")
    return ("Не получилось получить ответ: случилась ошибка в движке модели.\n\n"
            "Что сделать: попробуйте отправить вопрос ещё раз. Если повторяется — "
            "перезагрузите компьютер. Если и это не поможет, покажите это сообщение "
            f"специалисту — оно поможет найти причину.\n\n(подробность: {msg[:200]})")


@app.websocket("/ws/chat")
async def ws_chat(ws: WebSocket):
    protocol = ws.scope.get("sparkos.ws_protocol")
    if not protocol:
        await ws.close(code=4403)
        return
    await ws.accept(subprotocol=protocol)
    chat_id = ""
    assistant_index = None
    assistant_turn_id = None
    loop = asyncio.get_running_loop()
    try:
        while True:
            assistant_index = None
            assistant_turn_id = None
            raw = await ws.receive_text()
            try:
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError("кадр должен быть JSON-объектом")
                if payload.get("action") == "cancel":
                    if set(payload) - {"action", "chat_id"}:
                        raise ValueError("неизвестные поля cancel")
                    if payload.get("chat_id"):
                        security.chat_id(payload["chat_id"])
                    engine.cancel()
                    await ws.send_text(json.dumps({"type": "cancelled"}))
                    continue
                if payload.get("action") not in {None, "chat"}:
                    raise ValueError("неизвестное action")
                if set(payload) - {"action", "chat_id", "text", "files", "regenerate"}:
                    raise ValueError("неизвестные поля запроса")
                chat_id = security.chat_id(payload.get("chat_id"))
                text_value = payload.get("text", "")
                if not isinstance(text_value, str) or len(text_value) > 32_000:
                    raise ValueError("text должен быть строкой до 32000 символов")
                incoming_value = payload.get("files", [])
                if not isinstance(incoming_value, list) or len(incoming_value) > 8:
                    raise ValueError("files должен быть списком до 8 элементов")
                regen_value = payload.get("regenerate", False)
                if type(regen_value) is not bool:
                    raise ValueError("regenerate должен быть boolean")
                chat = chats.get(chat_id)
            except (ValueError, TypeError, json.JSONDecodeError, security.SecurityError) as exc:
                await ws.send_text(json.dumps({"type": "error", "message": str(exc)}))
                await ws.send_text(json.dumps({"type": "done", "chat": None}))
                continue
            if not chat:
                # done обязателен: без него интерфейс остаётся в «печатает»
                await ws.send_text(json.dumps({"type": "error", "message": "Чат не найден"}))
                await ws.send_text(json.dumps({"type": "done", "chat": None}))
                continue

            regen = regen_value
            file_ctx = []
            if regen:
                # Remove old answers and create the new placeholder in one
                # transaction; the returned snapshot identifies our turn.
                chat = chats.begin_turn(chat_id, regenerate=True)
                msgs = chat["messages"]
                if len(msgs) >= 2 and msgs[-2].get("role") == "user":
                    for f in msgs[-2].get("files", []):
                        p = filemod.by_id(f.get("id", ""))
                        if p:
                            file_ctx.append({"name": f.get("name", p.name),
                                             "text": filemod.read_text_for(p)})
            else:
                user_text = text_value
                incoming = incoming_value
                file_ctx, attached_files = _resolve_chat_uploads(incoming)
                chat = chats.begin_turn(chat_id, user_text, attached_files)

            history = chat["messages"]
            assistant_index = len(history) - 1
            assistant_turn_id = history[-1].get("turn_id")

            t0 = time.time()
            answer: list[str] = []
            actions: list[dict] = []
            # Агентный цикл: модель может вызывать инструменты (файлы, система,
            # команды). Уровень доступа проверяется в sparkos/tools.py — в коде,
            # а не в промпте, поэтому чужим текстом его не переубедить.
            gen = agent.run(engine, history, file_ctx, chat_id=chat_id)
            while True:
                try:
                    ev = await loop.run_in_executor(None, next, gen)
                except StopIteration:
                    break
                if ev["type"] == "token":
                    answer.append(ev["t"])
                    await ws.send_text(json.dumps({"type": "token", "t": ev["t"]}))
                elif ev["type"] == "error":
                    msg = humanize_error(ev["message"])
                    await ws.send_text(json.dumps({"type": "error", "message": msg,
                                                   "not_ready": ev.get("not_ready", False),
                                                   "engine_state": ev.get("engine_state"),
                                                   "recoverable": ev.get("recoverable", False)}))
                    if not answer:
                        # ── ОБЪЯСНЕНИЕ ДОЛЖНО ОСТАТЬСЯ В ЧАТЕ ───────────────
                        # Раньше пустой ответ ассистента просто удалялся, и
                        # следующий кадр "done" перерисовывал чат БЕЗ него —
                        # объяснение стиралось, человек видел пустоту.
                        # Именно так «Модель ещё не выбрана» превращалось в
                        # молчание на экране. Теперь текст ошибки СОХРАНЯЕТСЯ
                        # как ответ системы: он и есть ответ на вопрос.
                        _set_last_assistant_error(chat_id, msg, ev.get("not_ready", False),
                                                  index=assistant_index,
                                                  turn_id=assistant_turn_id)
                    break
                elif ev["type"] == "tool_call":
                    _track_action(actions, ev)
                    await ws.send_text(json.dumps({
                        "type": "tool_call", "action_id": ev.get("action_id"),
                        "name": ev["name"], "args": ev["args"],
                        "plan_node": ev.get("plan_node"),
                        "parallel": ev.get("parallel", False)}))
                elif ev["type"] in ("step", "graph", "plan", "continuity"):
                    # Граф выполнения — отдельный канал, чтобы UI мог показать
                    # план/шаги, не смешивая их с текстом ответа.
                    await ws.send_text(json.dumps(ev, ensure_ascii=False))
                elif ev["type"] == "tool_result":
                    _track_action(actions, ev)
                    meta = dict(ev.get("meta", {}))
                    approval_id = None
                    retry_id = None
                    if meta.get("approval_required"):
                        approval_id = _store_pending_run(
                            ev, gen, chat_id, answer, t0, actions,
                            assistant_index=assistant_index,
                            assistant_turn_id=assistant_turn_id)
                    elif ev.get("_retry_result") is not None:
                        retry_id = _store_retry_run(
                            ev, gen, chat_id, answer, t0, actions,
                            assistant_index=assistant_index,
                            assistant_turn_id=assistant_turn_id)
                        if retry_id:
                            meta.update({"retryable": True, "retry_id": retry_id})
                            for item in reversed(actions):
                                if item.get("id") == ev.get("action_id"):
                                    item["meta"] = meta
                                    break
                    await ws.send_text(json.dumps({
                        "type": "tool_result", "action_id": ev.get("action_id"),
                        "name": ev["name"], "args": ev.get("args", {}),
                        "ok": ev["ok"], "text": ev["text"],
                        "meta": meta,
                        "plan_node": ev.get("plan_node"),
                        "parallel": ev.get("parallel", False)}))
                    if approval_id:
                        await ws.send_text(json.dumps({
                            "type": "approval_wait",
                            "approval_id": approval_id}, ensure_ascii=False))
                        # Не делать следующий next(gen): генератор стоит
                        # на этом yield и продолжится из HTTP-кнопки.
                        break
                    if retry_id:
                        await ws.send_text(json.dumps({
                            "type": "retry_wait", "retry_id": retry_id}, ensure_ascii=False))
                        break
                elif ev["type"] == "done":
                    break
            text = "".join(answer).strip()
            if text or actions:
                _persist_assistant(chat_id, assistant_index, text, actions, {
                    "sec": round(time.time() - t0, 1), "chars": len(text)},
                    turn_id=assistant_turn_id)
            await ws.send_text(json.dumps({
                "type": "done", "chat": chats.get(chat_id),
                "sec": round(time.time() - t0, 1),
            }))
    except WebSocketDisconnect:
        engine.cancel()
    except security.BodyTooLarge as exc:
        # limited_receive() raises this inside receive_text().  Do not let the
        # broad UI fallback misreport a bounded frame as a model failure or
        # return without a close (which uvicorn turns into abnormal 1006).
        await ws.close(code=4409, reason=str(exc)[:120])
    except Exception as e:  # noqa: BLE001
        # ── ПОСЛЕДНИЙ РУБЕЖ ПРОТИВ «ТИШИНЫ» ─────────────────────────────
        # Владелец 10.12.2026: «пробовал и на ноуте и на пк — чат в ответ
        # молчит». Причина: ЛЮБАЯ ошибка вне EngineNotReady — прежде всего
        # нехватка ОЗУ при загрузке модели (llama.cpp: «failed to allocate
        # buffer»), падение самого движка, испорченный файл модели, — уходила
        # из обработчика наверх. WebSocket закрывался без единого кадра, и
        # человек видел пустой ответ без объяснений.
        #
        # Теперь такой сбой ВСЕГДА доходит до экрана текстом по-русски:
        # что случилось и что конкретно сделать.
        human = humanize_error(str(e) or e.__class__.__name__)
        try:
            await ws.send_text(json.dumps({"type": "error", "message": human}))
            await ws.send_text(json.dumps({"type": "done",
                                           "chat": chats.get(chat_id) if chat_id else None}))
        except Exception:  # noqa: BLE001
            pass
        # Ответ ассистента мог остаться пустым — заполняем объяснением,
        # чтобы человек увидел его и в истории чата, а не только что мелькнуло.
        try:
            if chat_id:
                _set_last_assistant_error(chat_id, human, index=assistant_index,
                                          turn_id=assistant_turn_id)
        except Exception:  # noqa: BLE001
            pass


# ── память между сессиями ───────────────────────────────────────────────────
@app.get("/api/memory")
def api_memory():
    """Что система помнит. Человек должен это видеть и мочь удалить."""
    return {
        "facts": memory.facts(),
        "tasks_open": memory.tasks_open(),
        "stats": memory.stats(),
        "files": {"facts": str(memory.FACTS), "tasks": str(memory.TASKS),
                  "journal": str(config.DATA_DIR / "journal")},
    }


@app.post("/api/memory/add")
async def api_memory_add(req: Request):
    body = await req.json()
    text = str(body.get("text", "")).strip()
    if not text:
        return JSONResponse({"ok": False, "error": "пусто"}, status_code=400)
    if body.get("kind") == "task":
        ok, msg = memory.task_add(text)
    else:
        ok, msg = memory.remember(text, source="человек")
    return {"ok": ok, "message": msg}


@app.post("/api/memory/forget")
async def api_memory_forget(req: Request):
    body = await req.json()
    ok, msg = memory.forget(str(body.get("text", "")))
    return {"ok": ok, "message": msg}


@app.post("/api/memory/task_done")
async def api_memory_task_done(req: Request):
    body = await req.json()
    ok, msg = memory.task_done(str(body.get("text", "")))
    return {"ok": ok, "message": msg}


@app.post("/api/memory/clear")
async def api_memory_clear(req: Request):
    body = await req.json()
    return {"ok": True, "message": memory.clear(str(body.get("kind", "all")))}


@app.get("/api/memory/preview")
def api_memory_preview():
    """Ровно то, что уйдёт в системный промпт. Без догадок — как есть."""
    return {"block": memory.context_block(),
            "chars": len(memory.context_block())}


# ── планировщик ─────────────────────────────────────────────────────────────
@app.get("/api/schedule")
def api_schedule():
    return {"tasks": scheduler.list_tasks(), "status": scheduler.status()}


@app.post("/api/schedule/add")
async def api_schedule_add(req: Request):
    body = await req.json()
    try:
        task = scheduler.add(str(body.get("prompt", "")),
                             str(body.get("when", "")),
                             str(body.get("title", "")))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return {"ok": True, "task": task, "human": scheduler.describe(task["rule"])}


@app.post("/api/schedule/preview")
async def api_schedule_preview(req: Request):
    """Проверить фразу ДО создания задачи — чтобы человек видел, что поймёт система."""
    body = await req.json()
    try:
        rule = scheduler.parse_when(str(body.get("when", "")))
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    nxt = scheduler.next_run(rule)
    return {"ok": True, "human": scheduler.describe(rule),
            "next": nxt.strftime("%d.%m %H:%M") if nxt else None}


@app.post("/api/schedule/{task_id}/toggle")
def api_schedule_toggle(task_id: str):
    ok, msg, state = scheduler.toggle(task_id)
    return {"ok": ok, "message": msg, "enabled": state}


@app.post("/api/schedule/{task_id}/run")
def api_schedule_run(task_id: str, req: Request):
    _admin_gate(req, "schedule.run", {"task_id": task_id})
    ok, msg, job_id = scheduler.run_now(task_id)
    return {"ok": ok, "message": msg, "job_id": job_id}


@app.delete("/api/schedule/{task_id}")
def api_schedule_delete(task_id: str):
    ok, msg = scheduler.remove(task_id)
    return {"ok": ok, "message": msg}


@app.get("/api/schedule/notifications")
def api_notifications(since: float = 0):
    """Что случилось, пока человек не смотрел."""
    items = scheduler.notifications(since)
    return {"notifications": items, "now": time.time()}


@app.post("/api/schedule/notifications/clear")
def api_notifications_clear():
    scheduler.clear_notifications()
    return {"ok": True}


# ── durable queue ───────────────────────────────────────────────────────────
@app.get("/api/jobs")
def api_jobs(status: str = "", limit: int = 100):
    """Список фоновых запусков без содержимого payload по умолчанию."""
    try:
        rows = jobs.list_jobs(status=status, limit=limit)
    except jobs.JobError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True, "jobs": rows, "status": jobs.job_status()}


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str):
    row = jobs.queue().get(job_id)
    if not row:
        return JSONResponse({"ok": False, "error": "Задача не найдена"}, status_code=404)
    return {"ok": True, "job": row}


@app.post("/api/jobs/{job_id}/cancel")
def api_job_cancel(job_id: str):
    try:
        out = jobs.queue().cancel(job_id)
    except jobs.JobError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    return {"ok": True, **out}


@app.post("/api/jobs/{job_id}/resume")
def api_job_resume(job_id: str):
    try:
        out = jobs.queue().resume(job_id)
    except jobs.JobError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True, **out}


@app.post("/api/jobs/{job_id}/verify")
def api_job_verify(job_id: str):
    try:
        out = jobs.queue().verify(job_id)
    except jobs.JobError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    return {"ok": bool((out.get("verification") or {}).get("ok")), **out}


# ── инструменты и доступ ────────────────────────────────────────────────────
# ── СЕТЬ ────────────────────────────────────────────────────────────────────
# ── ЗАЧЕМ ЭТИ МАРШРУТЫ ──────────────────────────────────────────────────────
# Владелец первого живого образца (02.12.2026) подключил телефон по USB, чтобы
# раздать интернет, и НИЧЕГО не произошло: в киоске нет терминала, нет
# настройки сети, нет даже индикатора. Сеть настраивалась только командами
# nmcli вручную, а ввести их было некуда.
#
# При этом всё необходимое в образе УЖЕ было: NetworkManager, wpa_supplicant,
# прошивки iwlwifi/realtek/atheros/brcm, модули cdc_ether/rndis_host для
# USB-модемов. Не хватало ровно одного — экрана.
#
# Эти маршруты дают интерфейсу возможность:
#   · увидеть, что вообще есть (кабель / Wi-Fi / телефон по USB);
#   · просканировать и подключиться к Wi-Fi с паролем;
#   · включить/выключить радио;
#   · проверить, есть ли настоящий выход в интернет (а не только линк).
# Работают через hardware.py — те же проверенные функции, что у чат-инструмента
# «управление железом», только с явными ответами для интерфейса.

@app.get("/api/maintenance")
def api_maintenance():
    """Состояние «дома»: память, диск, модель, последняя проверка."""
    import json

    RAM_MB = 0
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    RAM_MB = int(line.split()[1]) // 1024
                    break
    except Exception:
        pass

    disk_free = disk_total = 0
    try:
        st = os.statvfs("/")
        disk_free = st.f_bavail * st.f_frsize // (1024 * 1024)
        disk_total = st.f_blocks * st.f_frsize // (1024 * 1024)
    except Exception:
        pass

    profile = {}
    try:
        with open("/var/lib/sparkos/hardware.json", encoding="utf-8") as fh:
            profile = json.load(fh)
    except Exception:
        pass

    last_lines: list[str] = []
    try:
        with open("/var/log/sparkos-maintenance.log", encoding="utf-8") as fh:
            last_lines = [ln.rstrip() for ln in fh.readlines()[-6:]]
    except Exception:
        pass

    model_file = config.MODELS_DIR / "Qwen2.5-1.5B-Instruct-Q4_K_M.gguf"
    return {
        "ram_mb": RAM_MB,
        "ram_gb": round(RAM_MB / 1024, 1),
        "disk_free_mb": disk_free,
        "disk_total_mb": disk_total,
        "disk_free_gb": round(disk_free / 1024, 1),
        "swappiness": _read_int("/proc/sys/vm/swappiness"),
        "profile": profile,
        "model_ready": model_file.exists(),
        "model_mb": (model_file.stat().st_size // (1024 * 1024)) if model_file.exists() else 0,
        "log": last_lines,
    }


def _read_int(path: str) -> int | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return int(fh.read().strip())
    except Exception:
        return None


@app.post("/api/maintenance/run")
def api_maintenance_run(req: Request):
    """Запустить обслуживание прямо сейчас (из настроек)."""
    _admin_gate(req, "maintenance.run", {})
    def _run() -> None:
        try:
            result = admin_gate.run_root("maintenance.run", {}, timeout=600)
            if not result.get("ok"):
                print("SparkOS maintenance failed:", result.get("error") or result.get("stderr"))
        except (admin_gate.AdminError, admin_gate.AdminRequired) as exc:
            print("SparkOS maintenance denied:", exc)

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "started": True}


@app.get("/api/keyboard")
def api_keyboard_status():
    """Есть ли чем переключать раскладку и какая сейчас включена."""
    import shutil as _sh
    import subprocess as _sp
    has_setxkbmap = bool(_sh.which("setxkbmap"))
    layout = ""
    if has_setxkbmap:
        try:
            r = _sp.run(["setxkbmap", "-query"], capture_output=True, text=True,
                        timeout=8, env={**os.environ, "DISPLAY": ":0"})
            for line in (r.stdout or "").splitlines():
                if line.strip().startswith("layout:"):
                    layout = line.split(":", 1)[1].strip()
        except Exception:
            pass
    return {
        "ok": True,
        "has_setxkbmap": has_setxkbmap,
        "layout": layout,
        "hint": "" if has_setxkbmap else
                "В системе нет setxkbmap — раскладку переключить нечем. "
                "Подключите интернет и перезагрузитесь: система доставит "
                "недостающий пакет сама.",
    }


@app.post("/api/keyboard/fix")
def api_keyboard_fix(req: Request):
    """
    Применить раскладку ru+us заново.

    Нужно, если человек переключал что-то в настройках экрана/языка или окно
    перезапустилось и раскладка слетела. Одна кнопка вместо объяснений
    про setxkbmap и XKB — в киоске объяснять негде.
    """
    _admin_gate(req, "keyboard.fix", {})
    import subprocess as _sp

    env = {**os.environ, "DISPLAY": ":0"}
    try:
        r = _sp.run(["setxkbmap", "-layout", "ru,us",
                     "-option", "grp:alt_shift_toggle",
                     "-option", "grp:win_space_toggle",
                     "-option", "compose:ralt",
                     "-option", "terminate:ctrl_alt_bksp"],
                    capture_output=True, text=True, timeout=10, env=env)
        if r.returncode == 0:
            return {"ok": True, "message": "Раскладка включена: Alt+Shift или Win+Пробел"}
        return {"ok": False, "message": (r.stderr or "").strip()[:300] or "setxkbmap отказал"}
    except FileNotFoundError:
        # Пакета нет — пробуем доставить сами (нужна сеть)
        try:
            inst = admin_gate.run_root("package.install", {"package": "x11-xkb-utils"}, timeout=600)
            if inst.get("ok"):
                _sp.run(["setxkbmap", "-layout", "ru,us",
                         "-option", "grp:alt_shift_toggle",
                         "-option", "grp:win_space_toggle"],
                        capture_output=True, text=True, timeout=10, env=env)
                return {"ok": True, "message": "Пакет поставлен, раскладка включена"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": f"не удалось поставить: {e}"}
        return {"ok": False, "message": "Нет setxkbmap и нет сети для его установки"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": str(e)[:300]}


@app.get("/api/net/status")
def api_net_status():
    """Полная картина сети: интерфейсы, подключение, выход в интернет."""
    import subprocess

    def sh(*args: str, timeout: int = 12) -> str:
        try:
            r = subprocess.run(list(args), capture_output=True, text=True,
                               timeout=timeout)
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:
            return ""

    out: dict = {"nm": False, "devices": [], "wifi_enabled": None,
                 "internet": False, "ip": "", "ssid": "", "hint": ""}

    if not shutil.which("nmcli"):
        out["hint"] = ("NetworkManager (nmcli) не найден — сеть настроить нельзя. "
                       "Похоже, SparkOS запущен не из образа.")
        return out
    out["nm"] = True

    # радио Wi-Fi
    radio = sh("nmcli", "radio", "wifi")
    out["wifi_enabled"] = (radio == "enabled")

    # устройства: DEVICE,TYPE,STATE,CONNECTION
    for line in sh("nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device").splitlines():
        parts = line.split(":")
        if len(parts) < 4:
            continue
        dev, kind, state, conn = parts[0], parts[1], parts[2], parts[3]
        if kind not in ("wifi", "ethernet"):
            continue
        out["devices"].append({"dev": dev, "type": kind, "state": state,
                               "connection": conn})
        if state == "connected" and kind == "wifi":
            out["ssid"] = conn

    # адрес и шлюз — по любому «поднятому» интерфейсу
    for d in out["devices"]:
        if d["state"] != "connected":
            continue
        ip = sh("nmcli", "-g", "IP4.ADDRESS", "device", "show", d["dev"])
        if ip:
            out["ip"] = ip.splitlines()[0]
            break

    # Настоящий выход в интернет: линка мало — телефон может быть подключён
    # по USB, но не раздавать. Проверяем коротким запросом к двум адресам.
    for probe in ("https://deb.debian.org", "https://pypi.org", "https://huggingface.co"):
        try:
            r = subprocess.run(["curl", "-fs", "--max-time", "6", "-o", "/dev/null", probe],
                               capture_output=True, timeout=10)
            if r.returncode == 0:
                out["internet"] = True
                break
        except Exception:
            pass

    # подсказка, если что-то не так
    has_wifi = any(d["type"] == "wifi" for d in out["devices"])
    if not out["devices"]:
        out["hint"] = ("Сетевых устройств не видно. Если это ноутбук — Wi-Fi может "
                       "быть выключен клавишей/переключателем на корпусе.")
    elif not out["internet"]:
        if not out["wifi_enabled"] and has_wifi:
            out["hint"] = "Wi-Fi выключен. Включите его кнопкой ниже."
        elif out["ssid"]:
            out["hint"] = (f"Подключено к «{out['ssid']}», но интернета нет. "
                           "Проверьте, что сеть действительно даёт выход в интернет.")
        elif any(d["type"] == "ethernet" and d["state"] == "connected" for d in out["devices"]):
            out["hint"] = ("Кабель подключён, но адрес не получен. Обычно это значит, "
                           "что интернета нет у самого роутера.")
        else:
            out["hint"] = ("Нет подключения. Выберите Wi-Fi ниже, или подключите "
                           "телефон по USB и включите на нём «USB-модем».")
    return out


@app.get("/api/net/wifi")
def api_net_wifi():
    """Список видимых Wi-Fi-сетей."""
    import subprocess

    try:
        r = subprocess.run(
            ["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY",
             "device", "wifi", "list", "--rescan", "yes"],
            capture_output=True, text=True, timeout=40)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"Скан не удался: {e}"}, status_code=500)
    if r.returncode != 0:
        return JSONResponse({"error": (r.stderr or "nmcli не ответил").strip()[-300:]},
                            status_code=500)

    seen: dict[str, dict] = {}
    for line in r.stdout.splitlines():
        # ssid может содержать «:» — поле разделяется по двоеточию, но у нас
        # 4 поля и SSID берётся как «всё между первым и последними двумя»
        parts = line.split(":")
        if len(parts) < 4:
            continue
        in_use = parts[0]
        ssid = ":".join(parts[1:-2])
        sig_s = parts[-2]
        sec = parts[-1]
        if not ssid:
            continue
        sig = int(sig_s) if sig_s.isdigit() else 0
        cur = seen.get(ssid)
        if not cur or sig > cur["signal"]:
            seen[ssid] = {"ssid": ssid, "signal": sig,
                          "secure": bool(sec and sec not in ("--", "")),
                          "active": in_use.strip() in ("yes", "*")}
    nets = sorted(seen.values(), key=lambda n: (not n["active"], -n["signal"]))
    return {"networks": nets}


@app.post("/api/net/wifi/connect")
async def api_net_wifi_connect(req: Request):
    """Подключиться к Wi-Fi. Пароль не логируем и не возвращаем."""
    import subprocess

    body = await req.json()
    _admin_gate(req, "network.wifi.connect", body)
    ssid = (body.get("ssid") or "").strip()
    password = body.get("password") or ""
    if not ssid:
        return JSONResponse({"error": "не указана сеть"}, status_code=400)

    cmd = ["nmcli", "device", "wifi", "connect", ssid]
    if password:
        cmd += ["password", password]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        return JSONResponse({"error": "подключение не завершилось за 90 секунд"}, status_code=504)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "").strip()
        low = msg.lower()
        if "secrets were required" in low or "not authorized" in low:
            return JSONResponse({"error": "нужен пароль — проверьте, что он верный"},
                                status_code=400)
        if "no network with ssid" in low:
            return JSONResponse({"error": f"сеть «{ssid}» не найдена — обновите список"},
                                status_code=404)
        return JSONResponse({"error": msg[-300:] or "не удалось подключиться"}, status_code=500)
    return {"ok": True, "ssid": ssid}


@app.post("/api/net/wifi/radio")
async def api_net_wifi_radio(req: Request):
    """Включить/выключить Wi-Fi."""
    import subprocess

    body = await req.json()
    _admin_gate(req, "network.wifi.radio", body)
    state = "on" if body.get("on") else "off"
    try:
        r = subprocess.run(["nmcli", "radio", "wifi", state],
                           capture_output=True, text=True, timeout=20)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=500)
    if r.returncode != 0:
        return JSONResponse({"error": (r.stderr or "").strip()[-200:]}, status_code=500)
    return {"ok": True, "enabled": state == "on"}


@app.get("/api/continuity/{chat_id}")
def get_continuity(chat_id: str):
    ledger = continuity.ContinuityLedger(chat_id)
    return {
        "chat_id": chat_id,
        "passport": ledger.passport(),
        "state": ledger.state(),
        "items": ledger.active()[-100:],
        "paths": {
            "passport": str(ledger.passport_path),
            "state": str(ledger.state_path),
            "ledger": str(ledger.ledger_path),
        },
    }


@app.post("/api/continuity/{chat_id}/checkpoint")
async def commit_continuity(chat_id: str, req: Request):
    try:
        result = continuity.ContinuityLedger(chat_id).commit(await req.json())
        return {"ok": True, "result": result}
    except continuity.ContinuityError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.get("/api/net/check")
def api_net_check():
    """Быстрая проверка выхода в интернет (для опроса после подключения)."""
    import subprocess

    for probe in ("https://deb.debian.org", "https://pypi.org"):
        try:
            r = subprocess.run(["curl", "-fs", "--max-time", "5", "-o", "/dev/null", probe],
                               capture_output=True, timeout=8)
            if r.returncode == 0:
                return {"internet": True}
        except Exception:
            pass
    return {"internet": False}


@app.get("/api/tools")
def api_tools():
    """Что умеет система и с какого уровня. Для панели настроек."""
    lvl = tools.current_level()
    return {
        "level": lvl,
        "agent_mode": tools.agent_enabled(),
        "mode": "agent" if tools.agent_enabled() else "chat",
        "levels": [
            {"id": k, "name": tools.LEVEL_NAMES[k], "desc": tools.LEVEL_DESC[k],
             "available": tools.level_allows(lvl, k)}
            for k in tools.LEVELS
        ],
        "tools": [
            {"name": t.name, "title": t.title, "level": t.level,
             "risk": t.risk, "args": t.args,
             "allowed": tools.level_allows(lvl, t.level)}
            for t in tools.REGISTRY.values()
        ],
        "roots": [str(r) for r in tools.allowed_roots()],
        "installable": [
            {"key": k, **v} for k, v in tools.INSTALLABLE.items()
        ],
    }


@app.post("/api/tools/level")
async def api_set_level(req: Request):
    body = await req.json()
    _admin_gate(req, "tools.level", body)
    try:
        lvl = tools.set_level(str(body.get("level", "read")))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return {"ok": True, "level": lvl}


@app.get("/api/tools/approvals")
def api_tool_approvals():
    requests = tools.approval_list()
    pending = _pending_disk_read_locked()
    by_id = {str(item.get("id")): item for item in requests}
    for request_id, record in pending.items():
        item = by_id.get(str(request_id))
        if not item and record.get("kind") in {"approval", "retry"}:
            args = record.get("args") or {}
            result_meta = (record.get("result") or {}).get("meta") or {}
            preview = str(result_meta.get("preview") or
                          (str(record.get("tool", "")) + " " +
                           json.dumps(args, ensure_ascii=False)[:1000]))[:4000]
            item = {
                "id": request_id,
                "name": record.get("tool", ""),
                "preview": preview,
                "created": record.get("created"),
                "status": "pending",
            }
            requests.append(item)
        if item:
            item.update({"chat_id": record.get("chat_id"),
                         "resumable": True,
                         "kind": record.get("kind"),
                         "plan_node": record.get("plan_node")})
    return {"requests": requests}


def _safe_action_args(args: dict | None) -> dict:
    """Компактная копия аргументов для чата/диска, без больших секретов."""
    out = {}
    for key, value in (args or {}).items():
        if key == "content":
            text = str(value or "")
            out[key] = f"(содержимое не сохраняется; {len(text)} симв.)"
            continue
        if isinstance(value, (dict, list)):
            try:
                value = json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError):
                value = str(value)
        out[str(key)] = str(value)[:500]
    return out


def _track_action(actions: list[dict], ev: dict) -> dict | None:
    """Собрать одну message-scoped карточку из call/result событий."""
    kind = ev.get("type")
    if kind not in {"tool_call", "tool_result"}:
        return None
    action_id = str(ev.get("action_id") or "")
    if kind == "tool_call":
        action_id = action_id or ("action-" + uuid.uuid4().hex[:12])
        ev["action_id"] = action_id
        action = {
            "id": action_id, "name": str(ev.get("name") or ""),
            "args": _safe_action_args(ev.get("args") or {}),
            "pending": True, "ok": False, "text": "", "meta": {},
            "plan_node": ev.get("plan_node"), "parallel": bool(ev.get("parallel")),
        }
        actions.append(action)
        return action
    action = next((a for a in reversed(actions)
                   if action_id and a.get("id") == action_id), None)
    if action is None:
        action = next((a for a in reversed(actions)
                       if a.get("pending") and a.get("name") == ev.get("name")
                       and (not ev.get("plan_node") or a.get("plan_node") == ev.get("plan_node"))), None)
    if action is None:
        action_id = action_id or ("action-" + uuid.uuid4().hex[:12])
        action = {
            "id": action_id, "name": str(ev.get("name") or ""),
            "args": _safe_action_args(ev.get("args") or {}),
            "pending": False, "ok": False, "text": "", "meta": {},
        }
        actions.append(action)
    action_id = str(action.get("id") or action_id)
    ev["action_id"] = action_id
    action["pending"] = False
    action["ok"] = bool(ev.get("ok"))
    action["text"] = str(ev.get("text") or "")[:4000]
    action["meta"] = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
    action["plan_node"] = ev.get("plan_node") or action.get("plan_node")
    action["parallel"] = bool(ev.get("parallel", action.get("parallel", False)))
    if not action["ok"]:
        action["error"] = action["text"]
    else:
        action.pop("error", None)
    return action


def _compact_actions(actions: list[dict] | None) -> list[dict]:
    """Не даём action journal разрастись или унести содержимое документа."""
    out = []
    for item in (actions or [])[-80:]:
        if not isinstance(item, dict):
            continue
        copy_item = dict(item)
        copy_item["args"] = _safe_action_args(copy_item.get("args") or {})
        copy_item["text"] = str(copy_item.get("text") or "")[:4000]
        if copy_item.get("error"):
            copy_item["error"] = str(copy_item["error"])[:4000]
        if not isinstance(copy_item.get("meta"), dict):
            copy_item["meta"] = {}
        out.append(copy_item)
    return out


def _persist_assistant(chat_id: str, index: int | None, content: str,
                       actions: list[dict], stats: dict | None = None,
                       turn_id: str | None = None) -> None:
    safe = _compact_actions(actions)
    if type(index) is not int:
        return  # no unscoped fallback to a newer/last assistant
    # Never redirect a stale indexed write to a newer turn.  Regeneration
    # or deletion may make the original placeholder disappear; dropping
    # that write is safer than corrupting somebody else's answer.
    chats.update_message(chat_id, index, content, stats, safe, turn_id=turn_id)


def _public_agent_event(ev: dict) -> dict:
    """Убрать внутреннюю ссылку на ToolResult перед возвратом в браузер."""
    return {k: v for k, v in ev.items() if not k.startswith("_")}


def _require_assistant_index(chat_id: str, index: Any, turn_id: Any) -> None:
    if type(index) is not int or index < 0:
        raise ValueError("для pending-заявки нужен явный assistant index")
    if not isinstance(turn_id, str) or not re.fullmatch(r"[0-9a-f]{16}", turn_id):
        raise ValueError("для pending-заявки нужен turn_id")
    chat = chats.get(chat_id)
    messages = (chat or {}).get("messages", [])
    if (index >= len(messages) or messages[index].get("role") != "assistant"
            or messages[index].get("turn_id") != turn_id):
        raise ValueError("assistant turn для pending-заявки не найден или изменён")


def _store_pending_run(ev: dict, gen, chat_id: str, answer: list[str], started: float,
                       actions: list[dict] | None = None,
                       assistant_index: int | None = None,
                       assistant_turn_id: str | None = None) -> str | None:
    meta = ev.get("meta") or {}
    approval_id = meta.get("approval_id")
    result = ev.get("_approval_result")
    if not approval_id or result is None:
        return None
    _require_assistant_index(chat_id, assistant_index, assistant_turn_id)
    record = _pending_record(ev, "approval", chat_id, assistant_index, answer, actions)
    record["turn_id"] = assistant_turn_id
    record["id"] = str(approval_id)
    # Publish the durable snapshot before exposing the in-memory button.  A
    # write failure must not silently create a resume that disappears on restart.
    _pending_disk_put(record, str(approval_id))
    with _PENDING_LOCK:
        now = time.time()
        for key, old in list(_PENDING_RUNS.items()):
            if now - old.get("created", now) > 1800:
                _PENDING_RUNS.pop(key, None)
        _PENDING_RUNS[str(approval_id)] = {
            "kind": "approval",
            "gen": gen,
            "result": result,
            "chat_id": chat_id,
            "assistant_index": assistant_index,
            "turn_id": assistant_turn_id,
            "answer": answer,
            "actions": actions if actions is not None else [],
            "started": started,
            "created": now,
            # New runs always have an authenticated durable mirror.  If that
            # mirror is taken by another process, this local generator must
            # not execute the same approval independently.
            "durable": True,
        }
    return str(approval_id)


def _store_retry_run(ev: dict, gen, chat_id: str, answer: list[str], started: float,
                     actions: list[dict] | None = None,
                     assistant_index: int | None = None,
                     assistant_turn_id: str | None = None) -> str | None:
    result = ev.get("_retry_result")
    spec = ev.get("_retry_spec")
    if result is None or not isinstance(spec, dict) or not spec.get("harness"):
        return None
    _require_assistant_index(chat_id, assistant_index, assistant_turn_id)
    retry_id = "retry-" + uuid.uuid4().hex[:12]
    if actions is not None:
        for item in reversed(actions):
            if item.get("id") == ev.get("action_id"):
                item["meta"] = {**(item.get("meta") or {}),
                                "retryable": True, "retry_id": retry_id}
                break
    record = _pending_record(ev, "retry", chat_id, assistant_index, answer, actions)
    record["turn_id"] = assistant_turn_id
    record["id"] = retry_id
    record["retry_spec"] = {
        "name": spec.get("name", ""),
        "args": spec.get("args") or {},
        "depends_on": spec.get("depends_on") or [],
    }
    _pending_disk_put(record, retry_id)
    with _PENDING_LOCK:
        now = time.time()
        for key, old in list(_PENDING_RUNS.items()):
            if now - old.get("created", now) > 1800:
                _PENDING_RUNS.pop(key, None)
        _PENDING_RUNS[retry_id] = {
            "kind": "retry",
            "gen": gen,
            "result": result,
            "retry_spec": spec,
            "chat_id": chat_id,
            "assistant_index": assistant_index,
            "turn_id": assistant_turn_id,
            "answer": answer,
            "actions": actions if actions is not None else [],
            "started": started,
            "created": time.time(),
            "durable": True,
        }
    return retry_id


async def _consume_pending_generator(gen, pending: dict) -> dict:
    """Собрать продолжение и остановиться на следующем approval/retry."""
    events: list[dict] = []
    nested_id = None
    error = None
    loop = asyncio.get_running_loop()
    answer = pending["answer"]
    actions = pending.setdefault("actions", [])
    while True:
        try:
            ev = await loop.run_in_executor(None, next, gen)
        except StopIteration:
            break
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
            break
        kind = ev.get("type")
        if kind == "token":
            answer.append(ev.get("t", ""))
        elif kind == "tool_call":
            _track_action(actions, ev)
            events.append(_public_agent_event(ev))
        elif kind == "tool_result" and ev.get("_approval_result") is not None:
            _track_action(actions, ev)
            events.append(_public_agent_event(ev))
            nested_id = _store_pending_run(
                ev, gen, pending["chat_id"], answer, pending["started"], actions,
                assistant_index=pending.get("assistant_index"),
                assistant_turn_id=pending.get("turn_id"))
            break
        elif kind == "tool_result" and ev.get("_retry_result") is not None:
            _track_action(actions, ev)
            nested_id = _store_retry_run(
                ev, gen, pending["chat_id"], answer, pending["started"], actions,
                assistant_index=pending.get("assistant_index"),
                assistant_turn_id=pending.get("turn_id"))
            public = _public_agent_event(ev)
            if nested_id:
                public["meta"] = {**(public.get("meta") or {}),
                                   "retryable": True, "retry_id": nested_id}
                for item in reversed(actions):
                    if item.get("id") == public.get("action_id"):
                        item["meta"] = public["meta"]
                        break
            events.append(public)
            break
        elif kind == "done":
            break
        elif kind in {"tool_result", "plan", "graph", "step", "memory", "continuity"}:
            if kind == "tool_result":
                _track_action(actions, ev)
            events.append(_public_agent_event(ev))

    text = "".join(answer).strip()
    if error and not text:
        text = "Не удалось продолжить выполнение после подтверждения: " + error[:400]
    if text or actions or nested_id:
        stats = {
            "sec": round(time.time() - pending["started"], 1),
            "chars": len(text), "resumed": error is None,
        }
        _persist_assistant(pending["chat_id"], pending.get("assistant_index"),
                           text, actions, stats, turn_id=pending.get("turn_id"))
    return {
        # The decision may have executed, but only a clean generator stop or
        # a successfully stored nested wait is a completed continuation.
        "resumed": error is None,
        "continuation_completed": error is None,
        "error": error,
        "answer": text,
        "events": events[-80:],
        "pending": nested_id,
        "chat": chats.get(pending["chat_id"]),
    }


def _mark_action_decision(item: dict, request_id: str,
                          decision: tools.ToolResult, rejected: bool = False) -> None:
    """Отразить approve/reject до возобновления генератора и в чате."""
    actions = item.setdefault("actions", [])
    for action in reversed(actions):
        meta = action.get("meta") or {}
        if meta.get("approval_id") == request_id or meta.get("retry_id") == request_id:
            action["pending"] = False
            action["ok"] = bool(decision.ok) and not rejected
            action["text"] = str(decision.text or "")[:4000]
            action["meta"] = {**meta, **(decision.meta or {}),
                              "approval_decision": "rejected" if rejected else
                              ("approved" if meta.get("approval_id") else "retried")}
            action["meta"].pop("approval_required", None)
            action["meta"].pop("retryable", None)
            if action["ok"]:
                action.pop("error", None)
            else:
                action["error"] = action["text"]
            return


async def _resume_pending_run(pending: dict, decision: tools.ToolResult,
                              rejected: bool = False, request_id: str = "") -> dict:
    """Продолжить остановленный generator после решения человека."""
    _validate_resume_record(pending)
    waiting_meta = pending.get("result").meta or {}
    _mark_action_decision(pending, request_id or str(waiting_meta.get("approval_id") or
                                                     waiting_meta.get("retry_id") or ""),
                          decision, rejected)
    waiting = pending["result"]
    old_meta = dict(waiting.meta or {})
    if rejected:
        decision.ok = False
        decision.meta = dict(decision.meta or {})
        decision.meta["approval_rejected"] = True
    # Не теряем id execution graph при замене результата слоем approvals.
    new_meta = dict(decision.meta or {})
    if old_meta.get("harness_node"):
        new_meta["harness_node"] = old_meta["harness_node"]
    waiting.ok = decision.ok
    waiting.text = decision.text
    waiting.meta = new_meta
    return await _consume_pending_generator(pending["gen"], pending)


def _resume_messages(record: dict) -> tuple[list[dict], int]:
    """Return the exact pre-answer history or reject a stale record."""
    if not isinstance(record, dict):
        raise ValueError("повреждённая заявка на продолжение")
    try:
        chat_id = security.chat_id(record.get("chat_id"))
    except (security.SecurityError, TypeError, ValueError) as exc:
        raise ValueError("некорректный chat_id в заявке") from exc
    chat = chats.get(chat_id)
    if not chat:
        raise ValueError("чат для продолжения не найден")
    messages = chat.get("messages", [])
    index = record.get("assistant_index")
    turn_id = record.get("turn_id")
    if (type(index) is not int or not 0 <= index < len(messages)
            or messages[index].get("role") != "assistant"
            or not isinstance(turn_id, str)
            or messages[index].get("turn_id") != turn_id):
        raise ValueError("assistant turn для продолжения удалён или изменён")
    return messages, index


def _validate_resume_record(record: dict) -> None:
    _resume_messages(record)


def _resume_history(record: dict) -> list[dict]:
    messages, index = _resume_messages(record)
    return [
        {"role": m.get("role"), "content": m.get("content", "")}
        for m in messages[:index] if m.get("role") in {"user", "assistant"}
    ]


def _resume_files(record: dict) -> list[dict]:
    """Восстановить локальные вложения, но не отдавать их облаку."""
    if backends.active():
        return []
    messages, index = _resume_messages(record)
    user = next((m for m in reversed(messages[:index]) if m.get("role") == "user"), None)
    out = []
    for item in (user or {}).get("files", []):
        path = filemod.by_id(item.get("id", ""))
        if path:
            out.append({"name": item.get("name", path.name),
                        "text": filemod.read_text_for(path)})
    return out


def _plan_from_record(record: dict):
    snapshot = record.get("plan_snapshot")
    if not isinstance(snapshot, list) or not snapshot:
        return None
    payload = {"steps": [
        {"id": item.get("id"), "tool": item.get("tool"),
         "args": item.get("args") or {},
         "depends_on": item.get("depends_on") or []}
        for item in snapshot if isinstance(item, dict)
    ]}
    plan = agent.PlanGraph.from_payload(payload)
    for saved in snapshot:
        node = plan.by_id.get(saved.get("id"))
        if node and saved.get("status") in {"pending", "running", "ok", "error", "skipped"}:
            node.status = saved["status"]
            node.detail = str(saved.get("detail") or "")[:500]
    return plan


def _durable_continuation(record: dict, decision: tools.ToolResult):
    """Новый generator для случая, когда старый процесс уже исчез."""
    history = _resume_history(record)
    files = _resume_files(record)
    plan = None
    try:
        plan = _plan_from_record(record)
    except Exception as exc:  # noqa: BLE001
        yield {"type": "error", "message": f"Не удалось восстановить план: {exc}"}
        return

    if plan is not None:
        current = plan.by_id.get(record.get("plan_node"))
        resume_result = None
        if current is not None:
            # The authenticated record is the authority for the exact call.
            # Refuse to attach its result to a different node or arguments.
            if (current.tool != record.get("tool")
                    or current.args != (record.get("args") or {})):
                yield {"type": "error", "message": "Сохранённый узел не совпадает с подтверждённым вызовом"}
                return
            resume_result = (current.id, decision)
        harness = agent.AgentHarness()
        for ev in agent.execute_plan(
                plan, harness, str(record.get("chat_id", "")), tools.current_level(),
                resume_result=resume_result):
            yield ev
        plan_payload = {"steps": [
            {"id": n.id, "tool": n.tool, "args": n.args,
             "depends_on": n.depends_on} for n in plan.nodes
        ]}
        msgs = history + [
            {"role": "assistant", "content": "<plan>" +
             json.dumps(plan_payload, ensure_ascii=False) + "</plan>"},
            {"role": "user", "content": agent.plan_result_text(plan)[:agent.MAX_TOOL_OUTPUT]},
        ]
    else:
        call = {"name": record.get("tool", ""), "args": record.get("args") or {}}
        result_text = decision.text[:agent.MAX_TOOL_OUTPUT]
        msgs = history + [
            {"role": "assistant", "content": json.dumps(call, ensure_ascii=False)},
            {"role": "user", "content":
             f"РЕЗУЛЬТАТ ИНСТРУМЕНТА «{call['name']}» "
             f"({'успешно' if decision.ok else 'отказ или ошибка'}):\n{result_text}"},
        ]

    for ev in agent.run(
            engine, msgs, files,
            chat_id=str(record.get("chat_id", ""))):
        yield ev


def _claim_pending_request(request_id: str) -> dict | None:
    """Atomically claim one local decision before executing or resuming."""
    with _PENDING_LOCK:
        if request_id in _PENDING_CLAIMS:
            return None
        claim = {"id": request_id, "started": time.monotonic()}
        _PENDING_CLAIMS[request_id] = claim
        return claim


def _release_pending_claim(request_id: str, claim: dict | None) -> None:
    if claim is None:
        return
    with _PENDING_LOCK:
        if _PENDING_CLAIMS.get(request_id) is claim:
            _PENDING_CLAIMS.pop(request_id, None)


def _consume_pending_request(request_id: str, pending: dict | None,
                             durable: dict | None) -> tuple[bool, dict | None]:
    """Take the durable authority before any decision can execute a tool.

    The file transaction is the cross-process arbitration point.  A local
    generator is removed only after that take succeeds.  New in-memory runs
    carry ``durable=True``; if their mirror has already been taken, they must
    not fall back to executing through the process-local approval queue.
    """
    needs_durable = durable is not None or bool(pending and pending.get("durable"))
    if needs_durable:
        taken = _pending_disk_take(request_id)
        if taken is None:
            # The durable authority is gone (another process took it, or it
            # expired).  Do not leave a stale local button that can never be
            # consumed safely; legacy memory-only runs have needs_durable=False.
            if pending is not None:
                with _PENDING_LOCK:
                    if _PENDING_RUNS.get(request_id) is pending:
                        _PENDING_RUNS.pop(request_id, None)
            return False, None
        durable = taken
    if pending is not None:
        with _PENDING_LOCK:
            if _PENDING_RUNS.get(request_id) is pending:
                _PENDING_RUNS.pop(request_id, None)
    return True, durable


def _restore_pending_request(request_id: str, pending: dict | None,
                             durable: dict | None) -> None:
    """Restore a request rejected before its side-effecting decision.

    Restoration is deliberately limited to validation/policy failures.  Once
    a tool or continuation may have run, callers do not restore the record:
    replaying a non-idempotent action after an uncertain failure is unsafe.
    """
    if durable is not None:
        _pending_disk_put(durable, request_id)
    if pending is not None:
        with _PENDING_LOCK:
            _PENDING_RUNS.setdefault(request_id, pending)


async def _resume_durable_record(record: dict, decision: tools.ToolResult,
                                 rejected: bool = False, request_id: str = "") -> dict:
    _validate_resume_record(record)
    if rejected:
        decision.ok = False
        decision.meta = dict(decision.meta or {})
        decision.meta["approval_rejected"] = True
    answer = [record.get("prefix", "")] if record.get("prefix") else []
    pending = {
        "kind": record.get("kind", "approval"),
        "chat_id": str(record.get("chat_id", "")),
        "assistant_index": record.get("assistant_index"),
        "turn_id": record.get("turn_id"),
        "answer": answer,
        "actions": record.get("actions") if isinstance(record.get("actions"), list) else [],
        "started": float(record.get("created", time.time())),
    }
    _mark_action_decision(pending, request_id or str((record.get("id") or "")),
                          decision, rejected)
    gen = _durable_continuation(record, decision)
    return await _consume_pending_generator(gen, pending)


@app.post("/api/tools/approve")
async def api_tool_approve(req: Request):
    body, request_id = await _pending_id_request(req)
    claim = _claim_pending_request(request_id)
    if claim is None:
        return {"ok": False, "error": "Заявка уже обрабатывается"}
    try:
        return await _api_tool_approve_claimed(req, body, request_id)
    finally:
        _release_pending_claim(request_id, claim)


async def _api_tool_approve_claimed(req: Request, body: dict, request_id: str):
    with _PENDING_LOCK:
        pending = _PENDING_RUNS.get(request_id)
        durable = _pending_disk_read_locked().get(request_id)
        item = pending or durable
        if item is not None and item.get("kind") != "approval":
            return {"ok": False, "error": "Заявка имеет другой тип"}
        if item is not None:
            try:
                _validate_resume_record(item)
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "meta": {}}
        _admin_gate(req, "tool.approve", _pending_confirmation_params(body, durable))
        isolated = next((row for row in tools.approval_list()
                         if row.get("id") == request_id and row.get("isolated_job_id")), None)
        if isolated is not None:
            if pending is not None or durable is not None:
                return {"ok": False, "error": "isolated approval не может использовать chat continuation",
                        "meta": {"isolated_approval": True}}
            result = tools.approve_request(request_id)
            return {"ok": result.ok, "text": result.text, "meta": result.meta,
                    "isolated_approval": True,
                    "job_id": isolated.get("isolated_job_id"),
                    "resume_required": bool(result.ok)}
        if pending is not None:
            status = next((row.get("status") for row in tools.approval_list()
                           if row.get("id") == request_id), None)
            if status != "pending":
                return {"ok": False, "error": "Заявка не найдена или уже обработана",
                        "meta": {}}
        elif durable is None:
            # Standalone queue entries have no durable continuation.  Do not
            # turn an already-taken durable ID into a new local execution.
            status = next((row.get("status") for row in tools.approval_list()
                           if row.get("id") == request_id), None)
            if status != "pending":
                return {"ok": False, "error": "Заявка не найдена или уже обработана",
                        "meta": {}}
        consumed, durable = _consume_pending_request(request_id, pending, durable)
        if not consumed:
            return {"ok": False, "error": "Заявка уже обрабатывается или исчезла",
                    "meta": {}}
        if pending is not None:
            result = tools.approve_request(request_id)
        elif durable is not None:
            # A restart has no process-local tools._APPROVALS entry.  Execute
            # the authenticated recorded call through the normal policy rather
            # than marking its plan node successful without running it.
            result = tools.call(str(durable.get("tool") or ""),
                                durable.get("args") or {}, approved=True)
        else:
            result = tools.approve_request(request_id)
        policy_gate = any((result.meta or {}).get(key) for key in
                          ("approval_required", "admin_required", "denied"))
        if policy_gate and getattr(result, "execution_started", None) is False:
            _restore_pending_request(request_id, pending, durable)
            return {"ok": False, "text": result.text, "meta": result.meta,
                    "error": "Повторное выполнение запрещено политикой; заявка сохранена"}
        # A denial returned after tool.run() is an execution outcome, not a
        # preflight refusal.  The record stays consumed; resume with the error
        # so the user sees an honest result and cannot replay the side effect.
        out = {"ok": result.ok, "text": result.text, "meta": result.meta}
    if pending is not None:
        out.update(await _resume_pending_run(pending, result, request_id=request_id))
    elif durable is not None:
        out.update(await _resume_durable_record(durable, result, request_id=request_id))
    return out


@app.post("/api/tools/reject")
async def api_tool_reject(req: Request):
    body, request_id = await _pending_id_request(req)
    claim = _claim_pending_request(request_id)
    if claim is None:
        return {"ok": False, "error": "Заявка уже обрабатывается"}
    try:
        return await _api_tool_reject_claimed(req, body, request_id)
    finally:
        _release_pending_claim(request_id, claim)


async def _api_tool_reject_claimed(req: Request, body: dict, request_id: str):
    with _PENDING_LOCK:
        pending = _PENDING_RUNS.get(request_id)
        durable = _pending_disk_read_locked().get(request_id)
        item = pending or durable
        if item is not None and item.get("kind") != "approval":
            return {"ok": False, "error": "Заявка имеет другой тип"}
        if item is not None:
            try:
                _validate_resume_record(item)
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "meta": {}}
        _admin_gate(req, "tool.reject", _pending_confirmation_params(body, durable))
        isolated = next((row for row in tools.approval_list()
                         if row.get("id") == request_id and row.get("isolated_job_id")), None)
        if isolated is not None:
            if pending is not None or durable is not None:
                return {"ok": False, "error": "isolated approval не может использовать chat continuation",
                        "meta": {"isolated_approval": True}}
            result = tools.reject_approval(request_id)
            return {"ok": result.ok, "text": result.text, "meta": result.meta,
                    "isolated_approval": True,
                    "job_id": isolated.get("isolated_job_id"),
                    "resume_required": False}
        if pending is not None:
            status = next((row.get("status") for row in tools.approval_list()
                           if row.get("id") == request_id), None)
            if status != "pending":
                return {"ok": False, "error": "Заявка не найдена или уже обработана",
                        "meta": {}}
        elif durable is None:
            status = next((row.get("status") for row in tools.approval_list()
                           if row.get("id") == request_id), None)
            if status != "pending":
                return {"ok": False, "error": "Заявка не найдена или уже обработана",
                        "meta": {}}
        consumed, durable = _consume_pending_request(request_id, pending, durable)
        if not consumed:
            return {"ok": False, "error": "Заявка уже обрабатывается или исчезла",
                    "meta": {}}
        if pending is not None:
            result = tools.reject_approval(request_id)
        elif durable is not None:
            result = tools.ToolResult(False, "Действие отменено человеком",
                                      {"approval_rejected": True})
        else:
            result = tools.reject_approval(request_id)
        out = {"ok": False, "text": result.text, "meta": result.meta}
    if pending is not None:
        out.update(await _resume_pending_run(pending, result, rejected=True,
                                             request_id=request_id))
    elif durable is not None:
        out.update(await _resume_durable_record(durable, result, rejected=True,
                                                request_id=request_id))
    else:
        out["ok"] = result.ok
    return out


@app.post("/api/tools/retry")
async def api_tool_retry(req: Request):
    body, retry_id = await _pending_id_request(req)
    claim = _claim_pending_request(retry_id)
    if claim is None:
        return {"ok": False, "error": "Заявка уже обрабатывается"}
    try:
        return await _api_tool_retry_claimed(req, body, retry_id)
    finally:
        _release_pending_claim(retry_id, claim)


async def _api_tool_retry_claimed(req: Request, body: dict, retry_id: str):
    with _PENDING_LOCK:
        pending = _PENDING_RUNS.get(retry_id)
        durable = _pending_disk_read_locked().get(retry_id)
        item = pending or durable
        if not item or item.get("kind") != "retry":
            return {"ok": False, "error": "Заявка на повтор не найдена или уже обработана"}
        try:
            _validate_resume_record(item)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "meta": {}}
        _admin_gate(req, "tool.retry", _pending_confirmation_params(body, durable))
        spec = pending.get("retry_spec") if pending is not None else item.get("retry_spec")
        if (not isinstance(spec, dict) or not isinstance(spec.get("name"), str)
                or not isinstance(spec.get("args", {}), dict)
                or not isinstance(spec.get("depends_on", []), list)
                or not all(isinstance(x, str) for x in spec.get("depends_on", []))):
            return {"ok": False, "error": "Повреждённые параметры повтора; заявка сохранена"}
        consumed, durable = _consume_pending_request(retry_id, pending, durable)
        if not consumed:
            return {"ok": False, "error": "Заявка уже обрабатывается или исчезла"}
        try:
            harness = spec.get("harness") if pending is not None else agent.AgentHarness()
            if not callable(getattr(harness, "call_tool", None)):
                raise ValueError("harness недоступен")
            result = harness.call_tool(
                spec["name"], spec.get("args") or {},
                depends_on=spec.get("depends_on") or [], update_tail=False)
        except Exception as exc:  # noqa: BLE001
            # The call may have had side effects before raising.  Keep the
            # request consumed and continue with an honest error result.
            result = tools.ToolResult(False, f"Ошибка повтора: {exc}")
        policy_gate = any((result.meta or {}).get(key) for key in
                          ("approval_required", "admin_required", "denied"))
        if policy_gate and getattr(result, "execution_started", None) is False:
            _restore_pending_request(retry_id, pending, durable)
            return {"ok": False, "text": result.text,
                    "meta": result.meta, "retry": retry_id}
        # If the tool was entered, keep the retry consumed and continue with
        # its error result rather than restoring a replayable request.
    if pending is not None:
        out = await _resume_pending_run(pending, result, request_id=retry_id)
    elif durable is not None:
        out = await _resume_durable_record(durable, result, request_id=retry_id)
    else:
        return {"ok": False, "error": "Заявка исчезла до возобновления"}
    out.update({"ok": result.ok, "text": result.text, "meta": result.meta})
    return out


@app.post("/api/tools/continue")
async def api_tool_continue(req: Request):
    body, retry_id = await _pending_id_request(req)
    claim = _claim_pending_request(retry_id)
    if claim is None:
        return {"ok": False, "error": "Заявка уже обрабатывается"}
    try:
        return await _api_tool_continue_claimed(req, body, retry_id)
    finally:
        _release_pending_claim(retry_id, claim)


async def _api_tool_continue_claimed(req: Request, body: dict, retry_id: str):
    with _PENDING_LOCK:
        pending = _PENDING_RUNS.get(retry_id)
        durable = _pending_disk_read_locked().get(retry_id)
        item = pending or durable
        if not item or item.get("kind") != "retry":
            return {"ok": False, "error": "Заявка на продолжение не найдена или уже обработана"}
        try:
            _validate_resume_record(item)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "meta": {}}
        _admin_gate(req, "tool.continue", _pending_confirmation_params(body, durable))
        if pending is not None:
            original = pending.get("result")
            if not isinstance(original, tools.ToolResult):
                return {"ok": False, "error": "Повреждённый результат; заявка сохранена"}
        else:
            original_data = durable.get("result") or {}
            original = tools.ToolResult(
                bool(original_data.get("ok", False)),
                str(original_data.get("text", "")),
                original_data.get("meta") or {},
            )
        consumed, durable = _consume_pending_request(retry_id, pending, durable)
        if not consumed:
            return {"ok": False, "error": "Заявка уже обрабатывается или исчезла"}
    # Continue with the original error; dependent DAG nodes remain skipped.
    # The request is already consumed: a failed continuation must not replay
    # any tool calls that may have run before the failure.
    if pending is not None:
        out = await _resume_pending_run(pending, original, request_id=retry_id)
    elif durable is not None:
        out = await _resume_durable_record(durable, original, request_id=retry_id)
    else:
        return {"ok": False, "error": "Заявка исчезла до возобновления"}
    out.update({"ok": False, "text": original.text, "meta": original.meta})
    return out


@app.get("/api/install/requests")
def api_install_requests():
    return {"requests": tools.install_request_list()}


@app.post("/api/install/approve")
async def api_install_approve(req: Request):
    """Человек нажал «Установить». Модель этого делать не может."""
    body = await req.json()
    _admin_gate(req, "install.approve", body)
    res = tools.install_approve(str(body.get("id", "")))
    return {"ok": res.ok, "message": res.text}


@app.get("/api/journal")
def api_journal(limit: int = 100):
    """Журнал действий: что система делала. Только чтение."""
    d = config.DATA_DIR / "journal"
    if not d.is_dir():
        return {"events": []}
    files = sorted(d.glob("*.jsonl"))[-7:]
    events: list[dict] = []
    for f in files:
        try:
            for line in f.read_text("utf-8").splitlines():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        except OSError:
            continue
    return {"events": events[-max(1, min(limit, 500)):]}


# ── мастер установки (live-режим) ───────────────────────────────────────────
@app.get("/setup", response_class=HTMLResponse)
def setup_page(req: Request):
    return _session_html(install_wizard.page(), req)


@app.get("/api/setup/info")
def setup_info():
    disks = install_wizard.list_disks()
    req = install_wizard.requirements()
    is_root = os.geteuid() == 0
    admin = admin_gate.status()
    # Legacy field name only: this means credential + fixed helper are available,
    # never that spark has general sudo. Authorization still goes through _admin_gate.
    is_sudo = bool(admin.get("helper_available") and admin.get("available"))
    return {
        "disks": disks,
        "requirements": req,
        "tools": install_wizard._command_paths(),
        "mode": "live" if Path("/lib/live/mount/medium").exists() or Path("/run/live/medium").exists() else "app",
        "is_root": is_root,
        "is_sudo": is_sudo,
        "admin": admin,
    }


@app.post("/api/setup/install")
async def setup_install(req: Request):
    try:
        body = await req.json()
    except (TypeError, ValueError):
        return JSONResponse({"error": "нужен JSON-объект"}, status_code=400)
    if not isinstance(body, dict) or set(body) != {"disk", "ack", "expected"}:
        return JSONResponse({"error": "нужны только disk, ack и expected"}, status_code=400)
    disk = body.get("disk")
    ack = body.get("ack")
    expected = body.get("expected")
    if (not isinstance(disk, str) or len(disk) > 80
            or not re.fullmatch(r"/dev/(?:sd[a-z]|mmcblk[0-9]+|nvme[0-9]+n[0-9]+)", disk)):
        return JSONResponse({"error": "некорректный диск"}, status_code=400)
    if not isinstance(ack, str) or ack != "ERASE AND INSTALL SPARKOS":
        return JSONResponse({"error": "нужно точное текстовое подтверждение ERASE AND INSTALL SPARKOS"}, status_code=400)
    if not isinstance(expected, dict) or set(expected) != {"size_bytes", "model"}:
        return JSONResponse({"error": "expected должен содержать только size_bytes и model"}, status_code=400)
    size_bytes = expected.get("size_bytes")
    model = expected.get("model")
    if (type(size_bytes) is not int or not (0 < size_bytes <= 2**63 - 1)
            or not isinstance(model, str) or len(model) > 256
            or any(ord(char) < 32 or ord(char) == 127 for char in model)):
        return JSONResponse({"error": "некорректная identity диска"}, status_code=400)
    if install_wizard.job.running:
        return JSONResponse({"error": "установка уже идёт"}, status_code=409)
    disks = {d["dev"]: d for d in install_wizard.list_disks()}
    current = disks.get(disk)
    if current is None:
        return JSONResponse({"error": "такого диска нет в системе"}, status_code=400)
    # Fail closed on malformed disk data as well as on the live device.
    if current.get("is_live") is not False:
        return JSONResponse({"error": "это диск, с которого загружена SparkOS — выберите другой"},
                            status_code=400)
    current_size = current.get("size_bytes")
    current_model = current.get("model")
    if type(current_size) is not int or current_size <= 0 or not isinstance(current_model, str):
        return JSONResponse({"error": "не удалось проверить identity диска"}, status_code=409)
    if size_bytes != current_size or model != current_model:
        return JSONResponse({"error": "диск изменился после показа списка; обновите страницу"}, status_code=409)
    normalized = {"size_bytes": size_bytes, "model": model}
    # admin-гейт установки убран по решению владельца 22.12.2026 (WP0 amendment
    # к D-S8-R5/R111): остаются session-токен, Host/Origin, точная фраза ACK,
    # live-диск и identity-сверка; агент без session-токена по-прежнему не может
    # вызвать установку.
    try:
        started = install_wizard.job.start(disk, normalized)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    if not started:
        return JSONResponse({"error": "установка уже идёт"}, status_code=409)
    return {"ok": True, "started": True}


@app.get("/api/setup/progress")
def setup_progress():
    return install_wizard.job.snapshot()


@app.post("/api/setup/reboot")
async def setup_reboot(req: Request):
    """Reboot only the disk whose install emitted the success marker."""
    try:
        body = await req.json()
    except (TypeError, ValueError):
        return JSONResponse({"error": "нужен JSON-объект с disk"}, status_code=400)
    if not isinstance(body, dict) or set(body) != {"disk"} or not isinstance(body.get("disk"), str):
        return JSONResponse({"error": "нужен один корректный disk"}, status_code=400)
    disk = body["disk"]
    state = install_wizard.job.snapshot()
    if state.get("running") or state.get("done") is not True:
        return JSONResponse({"error": "перезагрузка доступна только после успешной установки"}, status_code=409)
    if not isinstance(state.get("disk"), str) or disk != state["disk"]:
        return JSONResponse({"error": "disk не совпадает с завершённой установкой"}, status_code=409)
    # admin-гейт перезагрузки убран тем же решением 22.12.2026: защищают
    # done-marker-состояние, сверка disk и fixed-helper setup.reboot.
    def _reboot() -> None:
        time.sleep(1.0)  # flush the HTTP response before systemd stops services
        try:
            # The web confirmation is bound to the completed disk above;
            # the fixed helper's reboot action intentionally takes no payload.
            # без admin-сессии (то же решение 22.12.2026): done-marker и
            # сверка disk уже проверены выше и перепроверяются helper'ом.
            result = admin_gate.run_root("setup.reboot", {}, timeout=180,
                                         require_session=False)
            if not result.get("ok"):
                print("SparkOS reboot failed:", result.get("error") or result.get("stderr"))
        except (admin_gate.AdminError, admin_gate.AdminRequired) as exc:
            print("SparkOS reboot denied:", exc)
    threading.Thread(target=_reboot, daemon=True).start()
    return {"ok": True, "started": True}

def _selfheal_ws() -> bool:
    """
    Попытка «вылечить себя»: если websockets нет, но есть интернет — поставить.

    Зачем это здесь, а не только в sparkos-oobe: oobe отрабатывает ОДИН раз,
    на первой загрузке. Если тогда не было сети или колесо не подошло под
    версию Python, человек остаётся с молчащим чатом НАВСЕГДА — до тех пор,
    пока сам не догадается. Здесь мы пробуем снова при каждом запуске сервера:
    сеть появилась → чат заработал.
    """
    global WS_AVAILABLE, HEALTH_PROBLEMS
    if WS_AVAILABLE:
        return True
    import subprocess
    import sys
    env = dict(os.environ)
    env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q",
             "--timeout", "20", "--retries", "0", "websockets"],
            capture_output=True, text=True, timeout=120, env=env,
        )
        ok = r.returncode == 0
    except Exception:
        ok = False
    if ok:
        WS_AVAILABLE, HEALTH_PROBLEMS = _check_health()
        if WS_AVAILABLE:
            print("  чат: догрузил websockets — теперь ответы будут доходить")
    return WS_AVAILABLE


class _DeferredSignal(BaseException):
    """Carry a deferred signal through SparkOS cleanup."""

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


class _SignalGate:
    """Defer main-thread signals without interrupting cleanup a second time."""

    def __init__(self) -> None:
        self.pending: list[int] = []
        self.previous: dict[int, Any] = {}
        self.armed = True

    def install(self) -> None:
        def defer_signal(signum: int, _frame: Any) -> None:
            self.pending.append(signum)
            if self.armed:
                # Only the first signal unwinds application code.  Later
                # signals are recorded but cannot interrupt the cleanup finally.
                self.armed = False
                raise _DeferredSignal(signum)

        handled = (signal.SIGINT, signal.SIGTERM)
        # Save every old disposition before changing any handler.  If a signal
        # unwinds during installation, restore() still knows both originals.
        for sig in handled:
            self.previous[sig] = signal.getsignal(sig)
        for sig in handled:
            signal.signal(sig, defer_signal)

    def disarm(self) -> None:
        self.armed = False

    def restore(self) -> None:
        for sig, handler in self.previous.items():
            signal.signal(sig, handler)
        self.previous.clear()


def _run(host: str, port: int, listener: Any, server_callback: Any,
         signal_gate: _SignalGate | None) -> None:
    """Run the application; the public wrapper owns main-thread signal policy."""
    global _BACKUP_SERVER_GUARD_FD
    from . import data_backup
    _BACKUP_SERVER_GUARD_FD = None
    guard_acquired = False
    try:
        # Take the shared guard before ensure_dirs(): startup itself may create
        # SPARKOS_HOME state, so it must wait for any offline backup/restore.
        _BACKUP_SERVER_GUARD_FD = data_backup._acquire_server_guard(config.DATA_DIR)
        guard_acquired = True
        config.ensure_dirs()
        # Эксклюзивный backup/restore получает противоположную блокировку и
        # ждёт остановки SparkOS. Архивы не создаются из живой изменяемой сессии.
        # сторож планировщика живёт вместе с сервером: пока система запущена —
        # запланированные задачи выполняются
        if scheduler.start():
            st = scheduler.status()
            if st["tasks"]:
                print(f"  планировщик: {st['enabled']} задач из {st['tasks']}, "
                      f"ближайшая — {st['next'] or '—'}")
        if not WS_AVAILABLE:
            print("  ! чат не сможет отвечать: нет websockets. Пробую поставить…")
            _selfheal_ws()
        for p in HEALTH_PROBLEMS:
            print(f"  ! {p}")
        if listener is None:
            uvicorn.run(app, host=host, port=port, log_level="warning")
        else:
            uv_config = uvicorn.Config(app, host=host, port=port, log_level="warning")
            uv_server = uvicorn.Server(uv_config)
            if server_callback is not None:
                server_callback(uv_server)
            uv_server.run(sockets=[listener])
    finally:
        if signal_gate is not None:
            # Once cleanup starts, later signals are deferred rather than
            # interrupting scheduler.stop or guard release.
            signal_gate.disarm()
        if guard_acquired:
            # Stop the scheduler before releasing the exclusive data guard.  The
            # parent supervisor observes _stop even while a child is blocked in
            # inference/tool code; bounded join failure is reported, not hidden.
            try:
                if not scheduler.stop():
                    print("  ! планировщик не подтвердил остановку в отведённое время",
                          flush=True)
            except Exception as exc:  # noqa: BLE001 — guard release must still run
                print(f"  ! ошибка остановки планировщика: {exc}", flush=True)
            if listener is not None:
                try:
                    listener.close()
                except OSError:
                    pass
            data_backup._release_operation_lock(_BACKUP_SERVER_GUARD_FD)
            _BACKUP_SERVER_GUARD_FD = None


def run(host: str = "127.0.0.1", port: int = 7077, *, listener: Any = None,
        server_callback: Any = None) -> None:
    """Run SparkOS with cleanup before preserved main-thread signal semantics.

    Uvicorn 0.58 restores old handlers and re-raises captured signals after its
    internal shutdown.  The gate covers startup as well as Uvicorn, so that
    re-raise cannot bypass scheduler/backup cleanup.  Embedded worker-thread
    callers retain their existing caller-owned signal policy.
    """
    if threading.current_thread() is not threading.main_thread():
        _run(host, port, listener, server_callback, None)
        return

    gate = _SignalGate()
    try:
        try:
            gate.install()
            _run(host, port, listener, server_callback, gate)
        except _DeferredSignal:
            # Any _run finally has completed before this unwind reaches the
            # wrapper; installation-time signals simply have no app cleanup yet.
            # Original dispositions are restored below in either case.
            pass
    finally:
        gate.disarm()
        gate.restore()
    if gate.pending:
        # Cleanup is complete.  Preserve the caller's original signal semantics
        # (including exit status/custom handler), coalescing repeated signals.
        signal.raise_signal(gate.pending[0])


def main() -> None:  # python -m sparkos.server
    import argparse
    ap = argparse.ArgumentParser(description="SparkOS")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7077)
    a = ap.parse_args()
    print(f"  SparkOS запущен → http://{a.host}:{a.port}")
    run(a.host, a.port)


if __name__ == "__main__":
    main()
