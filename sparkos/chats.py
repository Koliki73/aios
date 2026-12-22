"""SparkOS chat storage: strict schemas, atomic writes and interprocess transactions."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from functools import wraps
import json
import math
import os
import re
import stat
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

try:
    import fcntl
except ImportError:  # pragma: no cover - target image is Debian/Linux
    fcntl = None

from . import config, security
from .engine import title_for

MAX_TITLE = 60
MAX_CHAT_BYTES = 16 * 1024 * 1024
MAX_MESSAGES = 10_000
MAX_CONTENT_CHARS = 1_000_000
_LOCK = threading.RLock()
_TOP_FIELDS = {"id", "title", "created", "updated", "messages"}
_MESSAGE_FIELDS = {"role", "content", "t", "turn_id", "files", "stats", "actions", "error", "not_ready"}
_TURN_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_FILE_FIELDS = {"id", "name", "kind", "ext", "size"}
_ACTION_FIELDS = {"id", "name", "args", "pending", "ok", "text", "meta",
                  "plan_node", "parallel", "error"}


def _number(value: Any) -> bool:
    return type(value) in {int, float} and math.isfinite(float(value))


def _bounded_json(value: Any, depth: int = 0, budget: list[int] | None = None) -> bool:
    """Accept JSON only, with small depth/node/string limits."""
    if budget is None:
        budget = [2000]
    budget[0] -= 1
    if budget[0] < 0 or depth > 6:
        return False
    if value is None or type(value) in {bool, int, float}:
        return type(value) is not float or math.isfinite(value)
    if isinstance(value, str):
        return len(value) <= 4000
    if isinstance(value, list):
        return len(value) <= 100 and all(_bounded_json(v, depth + 1, budget) for v in value)
    if isinstance(value, dict):
        return (len(value) <= 100 and all(isinstance(k, str) and len(k) <= 100
                and _bounded_json(v, depth + 1, budget) for k, v in value.items()))
    return False


def _title(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("title должен быть строкой")
    value = value.strip() or "Чат"
    if len(value) > MAX_TITLE or any(ord(c) < 32 for c in value):
        raise ValueError("некорректный title")
    return value


def _validate_file(item: Any) -> dict:
    if not isinstance(item, dict) or set(item) - _FILE_FIELDS:
        raise ValueError("некорректная схема вложения")
    fid = security.file_id(item.get("id"))
    name = item.get("name", "file")
    kind = item.get("kind", "other")
    if (not isinstance(name, str) or not isinstance(kind, str)
            or not name or len(name) > 120 or len(kind) > 16
            or any(ord(c) < 32 for c in name + kind)):
        raise ValueError("некорректные метаданные вложения")
    out = {"id": fid, "name": name, "kind": kind}
    if "ext" in item:
        ext = item["ext"]
        # public_meta() legitimately returns "" for an extensionless upload;
        # the original storage format omitted that optional key.
        if ext == "":
            ext = None
        if ext is not None and (not isinstance(ext, str)
                                or not re.fullmatch(r"\.[a-z0-9]{1,10}", ext)):
            raise ValueError("некорректное расширение вложения")
        if ext is not None:
            out["ext"] = ext
    if "size" in item:
        size = item["size"]
        if type(size) is not int or not 0 <= size <= 256 * 1024**3:
            raise ValueError("некорректный размер вложения")
        out["size"] = size
    return out


def _validate_action(item: Any) -> dict:
    if not isinstance(item, dict) or set(item) - _ACTION_FIELDS:
        raise ValueError("некорректная схема action")
    out = {}
    for key in ("id", "name", "plan_node"):
        if key in item:
            if item[key] is None and key == "plan_node":
                out[key] = None
                continue
            if not isinstance(item[key], str) or len(item[key]) > 200:
                raise ValueError("некорректный action identifier")
            out[key] = item[key]
    for key in ("pending", "ok", "parallel"):
        if key in item:
            if type(item[key]) is not bool:
                raise ValueError("некорректный action flag")
            out[key] = item[key]
    for key in ("text", "error"):
        if key in item:
            if not isinstance(item[key], str) or len(item[key]) > 4000:
                raise ValueError("некорректный action text")
            out[key] = item[key]
    for key in ("args", "meta"):
        if key in item:
            if not isinstance(item[key], dict) or not _bounded_json(item[key]):
                raise ValueError("некорректные action JSON")
            out[key] = copy.deepcopy(item[key])
    return out


def _validate_chat(value: Any, chat_id: str) -> dict:
    if not isinstance(value, dict) or set(value) - _TOP_FIELDS:
        raise ValueError("некорректная схема чата")
    if value.get("id") != chat_id or not isinstance(value.get("title"), str):
        raise ValueError("chat id/title не совпадают")
    if not isinstance(value.get("messages"), list) or len(value["messages"]) > MAX_MESSAGES:
        raise ValueError("некорректный messages")
    for key in ("created", "updated"):
        if key in value and not _number(value[key]):
            raise ValueError("некорректная timestamp чата")
    messages = []
    for raw in value["messages"]:
        if not isinstance(raw, dict) or set(raw) - _MESSAGE_FIELDS:
            raise ValueError("некорректная схема сообщения")
        if raw.get("role") not in {"user", "assistant", "system"}:
            raise ValueError("некорректная роль сообщения")
        content = raw.get("content")
        if not isinstance(content, str) or len(content) > MAX_CONTENT_CHARS:
            raise ValueError("некорректный текст сообщения")
        msg = {"role": raw["role"], "content": content}
        if "t" in raw:
            if not _number(raw["t"]):
                raise ValueError("некорректная timestamp сообщения")
            msg["t"] = raw["t"]
        if "turn_id" in raw:
            turn_id = raw["turn_id"]
            if (raw["role"] != "assistant" or not isinstance(turn_id, str)
                    or not _TURN_ID_RE.fullmatch(turn_id)):
                raise ValueError("некорректный turn_id сообщения")
            msg["turn_id"] = turn_id
        if "files" in raw:
            if not isinstance(raw["files"], list) or len(raw["files"]) > 16:
                raise ValueError("некорректный список вложений")
            msg["files"] = [_validate_file(item) for item in raw["files"]]
        if "stats" in raw:
            if not isinstance(raw["stats"], dict) or not _bounded_json(raw["stats"]):
                raise ValueError("некорректная stats")
            msg["stats"] = copy.deepcopy(raw["stats"])
        if "actions" in raw:
            if not isinstance(raw["actions"], list) or len(raw["actions"]) > 80:
                raise ValueError("некорректный список actions")
            msg["actions"] = [_validate_action(item) for item in raw["actions"]]
        for key in ("error", "not_ready"):
            if key in raw:
                if type(raw[key]) is not bool:
                    raise ValueError("некорректный message flag")
                msg[key] = raw[key]
        messages.append(msg)
    return {"id": chat_id, "title": _title(value["title"]),
            "created": value.get("created", time.time()),
            "updated": value.get("updated", time.time()), "messages": messages}


def _root() -> Path:
    config.ensure_dirs()
    raw = config.CHATS_DIR
    if raw.is_symlink():
        raise security.SecurityError("CHATS_DIR не должен быть symlink")
    return raw.resolve(strict=True)


def _path(chat_id: str) -> Path:
    cid = security.chat_id(chat_id)
    root = _root()
    path = root / f"{cid}.json"
    if path.parent != root:
        raise security.SecurityError("chat path containment failed")
    return path


def _read(chat_id: str) -> dict | None:
    """Read one validated snapshot; malformed input is never echoed as a chat."""
    path = _path(chat_id)  # identifier errors remain visible to the caller
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                    or st.st_size > MAX_CHAT_BYTES):
                return None
            chunks = []
            remaining = MAX_CHAT_BYTES + 1
            while remaining:
                chunk = os.read(fd, min(65_536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) > MAX_CHAT_BYTES:
                return None
        finally:
            os.close(fd)
        value = json.loads(raw.decode("utf-8"))
        return _validate_chat(value, security.chat_id(chat_id))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError,
            TypeError, security.SecurityError):
        return None


def _write(chat: dict) -> None:
    cid = security.chat_id(chat.get("id"))
    chat = _validate_chat(chat, cid)
    path = _path(cid)
    payload = (json.dumps(chat, ensure_ascii=False, indent=1, allow_nan=False) + "\n").encode("utf-8")
    if len(payload) > MAX_CHAT_BYTES:
        raise ValueError("чат превышает безопасный размер")
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                     getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short chat write")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        # Do not replace a symlink/hardlink planted between read and write.
        if path.is_symlink():
            raise security.SecurityError("symlink чата запрещён")
        if path.exists():
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise security.SecurityError("небезопасный существующий чат")
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def _file_lock(chat_id: str):
    """Serialize writers across processes, not only threads."""
    root = _root()
    lock_root = root / ".locks"
    lock_root.mkdir(mode=0o700, exist_ok=True)
    if lock_root.is_symlink():
        raise security.SecurityError("lock directory symlink запрещён")
    name = "global" if chat_id == "global" else security.chat_id(chat_id)
    path = lock_root / f"{name}.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise security.SecurityError("небезопасный lock file")
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _serialized(fn: Callable):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _LOCK:
            if fn.__name__ == "create":
                with _file_lock("global"):
                    return fn(*args, **kwargs)
            candidate = kwargs.get("chat_id", args[0] if args else None)
            if isinstance(candidate, str) and re.fullmatch(r"[0-9a-f]{10}", candidate):
                with _file_lock(candidate):
                    return fn(*args, **kwargs)
            return fn(*args, **kwargs)
    return wrapped


def list_chats() -> list[dict]:
    out = []
    for path in _root().glob("*.json"):
        try:
            cid = security.chat_id(path.stem)
            chat = _read(cid)
            if not chat:
                continue
            msgs = chat["messages"]
            last = next((m for m in reversed(msgs) if m.get("role") == "assistant"), None)
            out.append({"id": cid, "title": chat["title"],
                        "updated": float(chat.get("updated", 0)), "count": len(msgs),
                        "preview": " ".join(str((last or {}).get("content", ""))
                                            .replace("#", "").replace("*", "").split())[:90]})
        except (OSError, ValueError, TypeError, security.SecurityError):
            continue
    out.sort(key=lambda chat: chat["updated"], reverse=True)
    return out


@_serialized
def create(title: str = "Новый чат") -> dict:
    chat = {"id": uuid.uuid4().hex[:10], "title": _title(title),
            "created": time.time(), "updated": time.time(), "messages": []}
    _write(chat)
    return copy.deepcopy(chat)


def get(chat_id: str) -> dict | None:
    chat = _read(chat_id)
    return copy.deepcopy(chat) if chat is not None else None


@_serialized
def delete(chat_id: str) -> dict:
    path = _path(chat_id)
    if path.is_symlink():
        raise security.SecurityError("symlink чата запрещён")
    if path.exists():
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise security.SecurityError("небезопасный чат")
    path.unlink(missing_ok=True)
    return {"ok": True}


@_serialized
def rename(chat_id: str, title: str) -> dict:
    chat = _read(chat_id)
    if not chat:
        raise ValueError("Чат не найден")
    chat["title"] = _title(title)
    chat["updated"] = time.time()
    _write(chat)
    return copy.deepcopy(chat)


@_serialized
def mutate(chat_id: str, function: Callable[[dict], None]) -> dict:
    if not callable(function):
        raise ValueError("mutate требует callable")
    chat = _read(chat_id)
    if not chat:
        raise ValueError("Чат не найден")
    function(chat)
    chat["updated"] = time.time()
    _write(chat)
    return copy.deepcopy(chat)


def _new_message(role: str, content: str, files: list | None = None,
                 stats: dict | None = None, turn_id: str | None = None) -> dict:
    if role not in {"user", "assistant", "system"}:
        raise ValueError("некорректная роль сообщения")
    if not isinstance(content, str) or len(content) > MAX_CONTENT_CHARS:
        raise ValueError("некорректный текст сообщения")
    msg = {"role": role, "content": content, "t": time.time()}
    if turn_id is not None:
        if role != "assistant" or not isinstance(turn_id, str) or not _TURN_ID_RE.fullmatch(turn_id):
            raise ValueError("некорректный turn_id сообщения")
        msg["turn_id"] = turn_id
    if files is not None:
        if not isinstance(files, list) or len(files) > 16:
            raise ValueError("слишком много вложений")
        msg["files"] = [_validate_file(item) for item in files]
    if stats is not None:
        if not isinstance(stats, dict) or not _bounded_json(stats):
            raise ValueError("некорректная stats")
        msg["stats"] = copy.deepcopy(stats)
    return msg


def _append_message(chat: dict, msg: dict) -> None:
    if len(chat["messages"]) >= MAX_MESSAGES:
        raise ValueError("в чате слишком много сообщений")
    chat["messages"].append(msg)
    chat["updated"] = time.time()
    if msg["role"] == "user" and chat.get("title") in ("Новый чат", "Чат", ""):
        files = msg.get("files") or []
        chat["title"] = _title(title_for(
            msg["content"] or (files[0]["name"] if files else ""))[:MAX_TITLE])


@_serialized
def begin_turn(chat_id: str, text: str = "", files: list | None = None,
               regenerate: bool = False, include_user: bool = True) -> dict:
    """Append a user/assistant pair (or a regeneration placeholder) atomically.

    The returned snapshot contains the placeholder's exact index.  Callers must
    use that index for the eventual answer instead of updating whichever
    assistant happens to be last when a slow model finishes.
    """
    if type(regenerate) is not bool or type(include_user) is not bool:
        raise ValueError("некорректные флаги начала turn")
    if regenerate and (text or files):
        raise ValueError("regenerate не принимает новый текст/вложения")
    user_msg = None if regenerate else _new_message("user", text, files)
    # A random identity distinguishes a regenerated placeholder from an old
    # response even when both happen to occupy the same list index (ABA).
    assistant_msg = _new_message("assistant", "", turn_id=uuid.uuid4().hex[:16])
    chat = _read(chat_id)
    if not chat:
        raise ValueError("Чат не найден")
    if regenerate:
        while chat["messages"] and chat["messages"][-1].get("role") == "assistant":
            chat["messages"].pop()
    if user_msg is not None and include_user:
        _append_message(chat, user_msg)
    _append_message(chat, assistant_msg)
    _write(chat)
    return copy.deepcopy(chat)


@_serialized
def add_message(chat_id: str, role: str, content: str, files: list | None = None,
                stats: dict | None = None) -> dict:
    msg = _new_message(role, content, files, stats)
    chat = _read(chat_id)
    if not chat:
        raise ValueError("Чат не найден")
    _append_message(chat, msg)
    _write(chat)
    return copy.deepcopy(msg)


def update_last_assistant(chat_id: str, content: str, stats: dict | None = None,
                          actions: list | None = None) -> None:
    # Keep the historical no-op result when there is no trailing assistant.
    # Validate all values before taking the writer lock so bad input cannot
    # leave a partially updated in-memory snapshot behind.
    if not isinstance(content, str) or len(content) > MAX_CONTENT_CHARS:
        raise ValueError("некорректный текст сообщения")
    if stats is not None and (not isinstance(stats, dict) or not _bounded_json(stats)):
        raise ValueError("некорректная stats")
    if actions is not None:
        if not isinstance(actions, list) or len(actions) > 80:
            raise ValueError("некорректный список actions")
        actions = [_validate_action(item) for item in actions]

    def change(chat: dict) -> None:
        if not chat["messages"]:
            return
        msg = chat["messages"][-1]
        if msg.get("role") != "assistant":
            return
        msg["content"] = content
        if stats is not None:
            msg["stats"] = copy.deepcopy(stats)
        if actions is not None:
            msg["actions"] = copy.deepcopy(actions)
    mutate(chat_id, change)


@_serialized
def update_message(chat_id: str, index: int, content: str,
                   stats: dict | None = None, actions: list | None = None,
                   turn_id: str | None = None) -> bool:
    chat = _read(chat_id)
    if not chat or type(index) is not int or not 0 <= index < len(chat["messages"]):
        return False
    msg = chat["messages"][index]
    if msg.get("role") != "assistant":
        return False
    # Legacy messages without turn_id remain index-compatible.  New placeholders
    # must match both index and random identity, preventing regenerated-turn ABA.
    if msg.get("turn_id") != turn_id:
        return False
    if not isinstance(content, str) or len(content) > MAX_CONTENT_CHARS:
        raise ValueError("некорректный текст сообщения")
    if stats is not None and (not isinstance(stats, dict) or not _bounded_json(stats)):
        raise ValueError("некорректная stats")
    if actions is not None:
        if not isinstance(actions, list) or len(actions) > 80:
            raise ValueError("некорректный список actions")
        actions = [_validate_action(item) for item in actions]
    msg["content"] = content
    if stats is not None:
        msg["stats"] = copy.deepcopy(stats)
    if actions is not None:
        msg["actions"] = copy.deepcopy(actions)
    chat["updated"] = time.time()
    _write(chat)
    return True


def export_markdown(chat_id: str) -> str:
    chat = _read(chat_id)
    if not chat:
        raise ValueError("Чат не найден")
    lines = [f"# {chat['title']}", ""]
    for msg in chat["messages"]:
        who = "Вы" if msg["role"] == "user" else "Spark"
        lines.append(f"**{who}:** {msg['content']}")
        for item in msg.get("files", []):
            lines.append(f"_(файл: {item['name']})_")
        lines.append("")
    return "\n".join(lines)


def search(q: str) -> list[dict]:
    q = str(q or "").lower().strip()[:200]
    if not q:
        return list_chats()
    out = []
    for item in list_chats():
        chat = _read(item["id"])
        if not chat:
            continue
        hit = q in chat["title"].lower() or any(
            q in msg["content"].lower() for msg in chat["messages"])
        if hit:
            out.append(item)
    return out
