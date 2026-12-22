"""Безопасный поиск и локальное воспроизведение музыки.

Музыкальный контур повторяет политику локального видео, но намеренно
отделённым модулем: аудиофайл получает свой подписанный ``music_id`` и не
может случайно попасть в video-stream. Поиск работает только в разрешённых
папках пользователя и на уже смонтированных съёмных накопителях.

Модуль не монтирует устройства, не скачивает музыку и не открывает
произвольные URL. Для online-источников используется отдельный allowlist в
``online_music.py`` и отдельное подтверждение человека.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from . import config, media

AUDIO_EXTS = frozenset({
    ".aac", ".aif", ".aiff", ".alac", ".flac", ".m4a", ".mka", ".mp2",
    ".mp3", ".oga", ".ogg", ".opus", ".wav", ".weba", ".webm", ".wma",
})
MUSIC_DIR_NAMES = (
    "Музыка", "Music", "Аудио", "Audio", "Загрузки", "Downloads",
)
MAX_LIST = 300
MAX_SEARCH = 60
MAX_SCAN_FILES = 6000
MAX_DEPTH = 6
TOKEN_TTL = 6 * 60 * 60
_SECRET_LOCK = threading.Lock()


def is_audio(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_EXTS


def mime_type(path: Path) -> str:
    guessed = mimetypes.guess_type(path.name)[0]
    if guessed and guessed.startswith("audio/"):
        return guessed
    # Эти расширения часто не распознаются минимальной системной таблицей
    # MIME, но браузер всё равно умеет их проигрывать.
    return {
        ".m4a": "audio/mp4", ".flac": "audio/flac", ".opus": "audio/ogg",
        ".oga": "audio/ogg", ".ogg": "audio/ogg", ".wav": "audio/wav",
        ".webm": "audio/webm", ".weba": "audio/webm",
    }.get(path.suffix.lower(), "audio/*")


def _roots() -> list[tuple[Path, dict[str, Any]]]:
    """Разрешённые корни музыки; политика корней едина с video/media.py."""
    rows: list[tuple[Path, dict[str, Any]]] = []
    seen: set[Path] = set()

    def add(raw: str | Path, kind: str, label: str,
            device: dict[str, Any] | None = None) -> None:
        try:
            path = Path(raw).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return
        if not path.is_dir() or path in seen:
            return
        seen.add(path)
        meta: dict[str, Any] = {
            "path": str(path), "label": label or path.name,
            "kind": kind, "removable": kind == "removable",
        }
        if device:
            meta.update({
                "device": device.get("path", ""),
                "size": device.get("size", ""),
                "fstype": device.get("fstype", ""),
            })
        rows.append((path, meta))

    home = Path.home()
    for name in MUSIC_DIR_NAMES:
        add(home / name, "local", name)

    # Используем тот же inventory hardware/storage, что и video. Важная
    # деталь: mountpoints не монтируются автоматически и ограничены
    # /media, /run/media и /mnt внутри media._roots().
    try:
        devices = media.hardware.storage_inventory()
    except Exception:  # noqa: BLE001
        devices = []
    for device in devices:
        for raw_mount in device.get("mountpoints") or []:
            try:
                mount = Path(str(raw_mount)).expanduser()
            except (OSError, ValueError):
                continue
            if not media._safe_mount(mount):
                continue
            label = str(device.get("label") or device.get("name") or mount.name)
            add(mount, "removable", label, device)
    return rows


def roots() -> list[dict[str, Any]]:
    return [meta for _, meta in _roots()]


def inventory() -> dict[str, Any]:
    try:
        devices = media.hardware.storage_inventory()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "devices": [], "roots": [], "error": str(exc)}
    return {
        "ok": True,
        "devices": devices,
        "roots": roots(),
        "hint": (
            "Подключите флешку и откройте её в проводнике. SparkOS не "
            "монтирует и не изменяет накопитель без отдельного подтверждения."
        ) if not devices else "",
    }


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _root_for(path: str | Path) -> tuple[Path, Path, dict[str, Any]]:
    try:
        candidate = Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("Неправильный путь к локальному хранилищу") from exc
    for root, meta in _roots():
        if _under(candidate, root):
            return candidate, root, meta
    raise ValueError("Путь находится вне разрешённых музыкальных папок SparkOS")


def _display_path(path: Path, root: Path) -> str:
    rel = path.relative_to(root)
    return "/" if not rel.parts else "/".join(rel.parts)


def _size(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


def _key_path() -> Path:
    config.ensure_dirs()
    return config.DATA_DIR / "music.key"


def _secret() -> bytes:
    path = _key_path()
    with _SECRET_LOCK:
        try:
            raw = path.read_bytes()
            if len(raw) >= 32:
                return raw
        except OSError:
            pass
        raw = secrets.token_bytes(32)
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_bytes(raw)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except OSError:
            tmp.unlink(missing_ok=True)
        return raw


def _token(path: Path) -> str:
    payload = json.dumps({
        "kind": "music", "path": str(path),
        "exp": int(time.time() + TOKEN_TTL),
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(payload).rstrip(b"=")
    sig = hmac.new(_secret(), body, hashlib.sha256).digest()[:18]
    return body.decode("ascii") + "." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")


def resolve_token(music_id: str) -> Path | None:
    try:
        body, sig = str(music_id).split(".", 1)
        raw_body = body.encode("ascii")
        raw_sig = base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4))
        expected = hmac.new(_secret(), raw_body, hashlib.sha256).digest()[:18]
        if not hmac.compare_digest(raw_sig, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if payload.get("kind") != "music" or int(payload.get("exp", 0)) < int(time.time()):
            return None
        path = Path(str(payload.get("path") or ""))
        path, _, _ = _root_for(path)
        if not path.is_file() or not is_audio(path):
            return None
        return path
    except (ValueError, TypeError, KeyError, OSError, json.JSONDecodeError,
            UnicodeError, binascii.Error):
        return None


def _entry(path: Path, root: Path, root_meta: dict[str, Any]) -> dict[str, Any] | None:
    if path.name.startswith(".") or path.is_symlink():
        return None
    try:
        is_dir = path.is_dir()
        is_file = path.is_file()
        stat = path.stat()
    except OSError:
        return None
    if not is_dir and not is_file:
        return None
    kind = "dir" if is_dir else ("audio" if is_audio(path) else "file")
    row: dict[str, Any] = {
        "name": path.name, "path": str(path), "relative": _display_path(path, root),
        "kind": kind, "size": int(stat.st_size) if is_file else 0,
        "root": root_meta.get("path", ""), "root_label": root_meta.get("label", ""),
        "openable": False,
    }
    if is_file and is_audio(path):
        row.update({"mime": mime_type(path), "music_id": _token(path), "openable": True})
    return row


def list_directory(path: str = "", limit: int = MAX_LIST) -> dict[str, Any]:
    available = _roots()
    if not available:
        return {"ok": True, "path": "", "root": "", "entries": [], "roots": [],
                "hint": "Разрешённых папок с музыкой пока нет."}
    if path:
        current, root, meta = _root_for(path)
    else:
        root, meta = available[0]
        current = root
    if not current.is_dir():
        raise ValueError("Это не папка")
    try:
        children = sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name.casefold()))
    except OSError as exc:
        raise ValueError(f"Не удалось прочитать папку: {exc}") from exc
    max_items = max(1, min(int(limit), MAX_LIST))
    entries: list[dict[str, Any]] = []
    for child in children:
        item = _entry(child, root, meta)
        if item is not None:
            entries.append(item)
        if len(entries) >= max_items:
            break
    parent = None if current == root else str(current.parent)
    return {
        "ok": True, "path": str(current), "relative": _display_path(current, root),
        "root": meta, "roots": roots(), "parent": parent, "entries": entries,
        "truncated": len(children) > len(entries),
    }


def _tokens(query: str) -> list[str]:
    return [x for x in re.findall(r"[\w\d]+", (query or "").casefold()) if x]


def _score(name: str, query_tokens: list[str]) -> int:
    stem = Path(name).stem.casefold()
    if not query_tokens:
        return 0
    score = 0
    if " ".join(query_tokens) == stem:
        score += 100
    if all(token in stem for token in query_tokens):
        score += 50
    score += sum(8 for token in query_tokens if token in stem)
    return score


def search_music(query: str, path: str = "", limit: int = 8) -> dict[str, Any]:
    query_tokens = _tokens(query)
    if not query_tokens:
        raise ValueError("Нужен хотя бы один поисковый термин")
    if path:
        start, root, meta = _root_for(path)
        scan_roots = [(start, root, meta)]
    else:
        scan_roots = [(root, root, meta) for root, meta in _roots()]
    hits: list[dict[str, Any]] = []
    scanned = 0
    truncated = False
    for start, root, meta in scan_roots:
        if not start.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(start, followlinks=False):
            try:
                depth = len(Path(dirpath).relative_to(root).parts)
            except ValueError:
                continue
            if depth >= MAX_DEPTH:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in {
                    "node_modules", "__pycache__", "System Volume Information", "$RECYCLE.BIN",
                }]
            for filename in filenames:
                scanned += 1
                if scanned > MAX_SCAN_FILES:
                    truncated = True
                    break
                candidate = Path(dirpath) / filename
                if not is_audio(candidate) or candidate.is_symlink():
                    continue
                score = _score(filename, query_tokens)
                if score <= 0:
                    continue
                item = _entry(candidate, root, meta)
                if item is not None:
                    item["score"] = score
                    hits.append(item)
            if scanned > MAX_SCAN_FILES:
                break
        if scanned > MAX_SCAN_FILES:
            break
    hits.sort(key=lambda item: (-int(item.get("score", 0)), item["name"].casefold()))
    max_hits = max(1, min(int(limit), MAX_SEARCH))
    selected = hits[:max_hits]
    return {
        "ok": True, "query": query, "files": selected, "count": len(selected),
        "scanned": scanned, "truncated": truncated or len(hits) > len(selected),
        "roots": roots(),
    }


def open_music(music_id: str = "", path: str = "") -> dict[str, Any]:
    candidate = resolve_token(music_id) if music_id else None
    if candidate is None and path:
        candidate, root, meta = _root_for(path)
        if not candidate.is_file() or not is_audio(candidate):
            raise ValueError("Можно открыть только локальный аудиофайл")
    if candidate is None:
        raise ValueError("Музыка не найдена или ссылка устарела")
    _, root, meta = _root_for(candidate)
    token = _token(candidate)
    return {
        "music_id": token, "name": candidate.name, "size": _size(candidate),
        "mime": mime_type(candidate), "relative": _display_path(candidate, root),
        "root": meta.get("label", ""),
        "stream_url": "/api/music/stream/" + token, "local": True,
    }


__all__ = [
    "AUDIO_EXTS", "inventory", "is_audio", "list_directory", "mime_type",
    "open_music", "resolve_token", "roots", "search_music",
]
