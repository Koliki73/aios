"""
SparkOS — инструменты, которыми модель может действовать.

Смысл модуля: разница между «ассистент» и «тело» ровно в одном — может ли
модель *сделать*, а не только *сказать*. Этот файл даёт ей руки.

Главный принцип, из-за которого файл выглядит именно так:

    РАЗРЕШЕНИЯ ПРОВЕРЯЮТСЯ В КОДЕ, А НЕ В ПРОМПТЕ.

Модель не «обещает» не трогать /etc — её туда просто не пускают, и она
получает честный отказ, который видит человек. Промпт можно переубедить
чужим текстом в файле (prompt injection), проверку в коде — нельзя.

Уровни (выбираются человеком, живут в ~/.sparkos/config.json):

    read   — только смотреть: файлы, система, ответы.         
    work   — + создавать и менять файлы в разрешённых папках,
             запускать безопасные команды, писать скрипты.      
    admin   — + интернет, установка пакетов, команды «хозяйничать».
    system  — ограниченное обслуживание SparkOS/драйверных настроек; каждое
              изменение останавливается на явном подтверждении человека.

Даже системный уровень не является «делай что хочешь»: внутри ноутбука
лежат SSH-ключи, пароли браузера и токены, поэтому root-shell не выдаётся.
Правки SparkOS требуют SHA-предусловия и резервной копии, а критические
действия проходят approval-gate.
"""
from __future__ import annotations

import copy
import csv
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import admin_gate, netsec

# ── уровни доступа ──────────────────────────────────────────────────────────
LEVELS = ("read", "work", "admin", "system")
LEVEL_NAMES = {
    "read": "Читать",
    "work": "Работать",
    "admin": "Хозяйничать",
    "system": "Система с подтверждением",
}
LEVEL_DESC = {
    "read": "Смотреть файлы и систему, отвечать",
    "work": "Создавать и менять файлы, запускать безопасные команды, писать скрипты",
    "admin": "Плюс интернет, установка пакетов и команды управления системой",
    "system": "Обслуживать SparkOS и драйверы; каждое критическое действие требует подтверждения",
}

# Сколько текста отдаём модели за один раз (иначе контекст лопнет)
MAX_READ_BYTES = 200_000
MAX_OUTPUT_CHARS = 20_000
MAX_APPROVAL_CONTENT_CHARS = 12_000
DEFAULT_TIMEOUT = 60

# расширения, которые читаются парсером (архивы внутри), а не как текст
DOC_EXTS = {".pdf", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}


class Denied(Exception):
    """Действие запрещено уровнем доступа — это нормальный ответ, не сбой."""

    def __init__(self, message: str, need: str = "work"):
        super().__init__(message)
        self.need = need


@dataclass
class ToolResult:
    ok: bool
    text: str
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "text": self.text, "meta": self.meta}

    def preflight(self) -> "ToolResult":
        """Explicitly mark a result produced before entering tool.run()."""
        self._execution_started = False
        return self

    @property
    def execution_started(self) -> bool | None:
        """False=proven preflight, True=entered tool, None=unknown/fail closed."""
        return getattr(self, "_execution_started", None)


@dataclass
class Tool:
    name: str
    title: str
    level: str                      # минимальный уровень
    args: dict[str, str]            # имя → описание
    run: Callable[..., ToolResult]
    risk: str = "low"               # low | medium | high (для подтверждений)

    def spec(self) -> dict:
        """Описание для модели (JSON-schema не нужна: llama.cpp съедает и так)."""
        return {
            "name": self.name,
            "description": self.title,
            "arguments": self.args,
        }


# ── настройки ───────────────────────────────────────────────────────────────
def _cfg_path() -> Path:
    from . import config
    return config.DATA_DIR / "config.json"


def current_level() -> str:
    try:
        from . import config
        lvl = config.load_config().get("access_level") or "read"
    except Exception:  # noqa: BLE001 — не роняем из-за битого конфига
        return "read"
    return lvl if lvl in LEVELS else "read"


def set_level(level: str) -> str:
    if level not in LEVELS:
        raise ValueError(f"неизвестный уровень: {level}")
    from . import config
    cfg = config.load_config()
    cfg["access_level"] = level
    config.save_config(cfg)
    return level


def agent_enabled() -> bool:
    """Включён ли режим, в котором модель вообще может вызывать инструменты."""
    try:
        from . import config
        return (config.load_config().get("agent_mode") or "agent") == "agent"
    except Exception:  # noqa: BLE001
        return True


def level_allows(level: str, need: str) -> bool:
    """read ⊂ work ⊂ admin: старший уровень разрешает всё младшее."""
    return LEVELS.index(level) >= LEVELS.index(need)


# ── песочница путей ─────────────────────────────────────────────────────────
def home() -> Path:
    return Path.home()


def allowed_roots() -> list[Path]:
    """
    Где модели вообще позволено писать. Список расширяется человеком.

    Важно: рабочая папка SparkOS (~/Документы/SparkOS) создаётся всегда, даже
    если в системе нет русских папок. Иначе на минимальной системе писать
    оказывается некуда — и инструменты бесполезны.
    """
    from . import config
    workdir = home() / "Документы" / "SparkOS"
    try:
        workdir.mkdir(parents=True, exist_ok=True)
    except OSError:
        workdir = config.DATA_DIR / "работа"
        workdir.mkdir(parents=True, exist_ok=True)
    roots = [
        workdir,
        home() / "Документы",
        home() / "Documents",
        home() / "Загрузки",
        home() / "Downloads",
        config.DATA_DIR,
        Path("/tmp"),
    ]
    extra = config.load_config().get("allowed_dirs") or []
    for e in extra:
        try:
            roots.append(Path(str(e)).expanduser())
        except (OSError, ValueError):
            continue
    # только существующие, без дублей, в каноническом виде
    out, seen = [], set()
    for r in roots:
        try:
            rp = r.resolve()
        except (OSError, RuntimeError):
            continue
        if rp in seen:
            continue
        seen.add(rp)
        out.append(rp)
    return out


def is_writable(path: Path) -> bool:
    try:
        rp = path.resolve()
    except (OSError, RuntimeError):
        return False
    for root in allowed_roots():
        if rp == root or root in rp.parents:
            return True
    return False


def _deny_outside(path: Path, level: str) -> None:
    if is_writable(path):
        return
    roots = "\n".join(f"  • {r}" for r in allowed_roots())
    raise Denied(
        f"Запись в {path} запрещена: эта папка вне разрешённых.\n"
        f"Разрешено писать только сюда:\n{roots}\n"
        "Если действительно нужно — человек может добавить папку в настройках "
        "(«allowed_dirs» в ~/.sparkos/config.json).",
        need="work",
    )


# ── S6: ресурсные классы, read-containment, host-owned audit, typed args ─────
# Authorization: Arena `authorize-s6-implementation`, recorded 2026-12-20T06:10:47Z;
# scope WP0-S6-REMEDIATION-SCOPE.md (R-F01/R-F02/R-F07/R-F11; decisions D1-D6).
# Existing gates (arbitrary-code denial, root helper, pinning, job fencing,
# exact approval matching, signal cleanup) must remain untouched by this block.

WRITE_SENSITIVE_NAMES = {"config.json", "session.key", "approvals.json", "system_prompt.txt"}
READ_SENSITIVE_NAMES = {"config.json", "session.key", "approvals.json"}
SENSITIVE_NAME_PREFIXES = ("policy",)
SENSITIVE_NAME_TOKENS = ("secret", "credential", "password", "token")
SENSITIVE_SUFFIXES = (".key",)
AUDIT_DIR_NAME = "journal"
APPROVAL_POLICY_VERSION = "s6-tools-v2"
APPROVAL_TTL_SECONDS = 900
_SECRET_REDACT_KEYS = frozenset({
    "password", "key", "token", "content", "secret", "credential",
    "api_key", "authorization",
})
_SECURITY_AUDIT_EVENTS = frozenset({
    "approval_requested", "approval_executed", "approval_rejected",
    "isolated_approval_authorized",
})


class AuditError(RuntimeError):
    """Autoritative host audit is unavailable for a security event (fail-closed)."""


_audit_degraded = {"host_failures": 0, "mirror_failures": 0, "last_error": None}


def _sensitive_class(path: Path, *, read: bool) -> str | None:
    """R-F01/R-F02: resource class for SparkOS state under DATA_DIR, else None.

    Whole-file D2: config.json is class-protected for reads and writes.
    system_prompt.txt is write-protected only (the prompt is model-visible).
    """
    from . import config
    try:
        target = path.expanduser().resolve()
        data = config.DATA_DIR.resolve()
    except (OSError, RuntimeError):
        return "unresolvable_path"
    if not (target == data or data in target.parents):
        return None
    name = target.name.lower()
    names = READ_SENSITIVE_NAMES if read else WRITE_SENSITIVE_NAMES
    if name in names:
        return "sparkos_state"
    if name.startswith(SENSITIVE_NAME_PREFIXES):
        return "policy_state"
    if any(token in name for token in SENSITIVE_NAME_TOKENS):
        return "secret_state"
    if target.suffix.lower() in SENSITIVE_SUFFIXES:
        return "secret_state"
    journal = data / AUDIT_DIR_NAME
    if target == journal or journal in target.parents:
        return "audit_state"
    return None


def _read_guard(path: Path) -> ToolResult | None:
    """R-F02: read-containment + class DENY. None means the read may proceed."""
    if not is_writable(path):
        return ToolResult(
            False,
            f"Чтение запрещено: {path} вне разрешённых корней.",
            {"denied": True, "reason": "outside_allowed_roots"},
        )
    cls = _sensitive_class(path, read=True)
    if cls:
        return ToolResult(
            False,
            f"Чтение запрещено: защищённый класс ресурсов ({cls}).",
            {"denied": True, "reason": "sensitive_class", "resource_class": cls},
        )
    return None


def _write_guard(path: Path) -> ToolResult | None:
    """R-F01: class DENY for security-sensitive writes. None means allowed."""
    cls = _sensitive_class(path, read=False)
    if cls:
        return ToolResult(
            False,
            f"Запись запрещена: защищённый класс ресурсов ({cls}). "
            "Изменяет только отдельно аутентифицированный admin-флоу.",
            {"denied": True, "reason": "sensitive_class", "resource_class": cls},
        )
    return None


# ── WP2 agent-home confinement (opt-in; WP2-AGENT-HOME-SCOPE §2.1/§2.5) ─────
# Конфиг: "agent_home_root" (+ необязательный "agent_home_limits"). Если ключа
# нет — ни один код ниже не выполняется, поведение инструментов байт-в-байт
# прежнее. Если задан — list_dir/read_file/write_file целиком замкнуты внутри
# дома (D4: снаружи отказ, не legacy-провайдка); пути в выводе относительные.
_AGENT_HOME_CACHE: dict[tuple, object] = {}


def _agent_home():
    """Opt-in confined home from config, or None → legacy roots (unchanged)."""
    from . import config
    cfg = config.load_config()
    root = cfg.get("agent_home_root")
    if not root:
        return None
    limits = cfg.get("agent_home_limits")
    limits = limits if isinstance(limits, dict) else {}
    kw = {}
    for key in ("max_bytes", "max_files", "max_file_bytes"):
        value = limits.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            kw[key] = value
    cache_key = (str(root), kw.get("max_bytes"), kw.get("max_files"),
                 kw.get("max_file_bytes"))
    inst = _AGENT_HOME_CACHE.get(cache_key)
    if inst is None:
        from .agent_home import AgentHome
        inst = AgentHome(Path(str(root)), **kw)  # может бросить → отказ ветки
        _AGENT_HOME_CACHE[cache_key] = inst
    return inst


def _agent_home_rel(ah, path_str: str) -> str:
    """Map a tool path argument to a home-relative posix path (lexical)."""
    from .agent_home import AgentHomeError
    text = str(path_str)
    if text in ("", "~", "."):
        return "."
    if text.startswith("~/"):
        rest = text[2:]
        return rest if rest else "."
    candidate = Path(text)
    if candidate.is_absolute():
        try:
            rel = candidate.relative_to(ah.root)
        except ValueError as exc:
            raise AgentHomeError("outside_agent_home", text) from exc
        return rel.as_posix() if rel.parts else "."
    return text  # уже относительный — лексическую проверку делает сам дом


def _agent_home_meta(reason: str, detail: str = "") -> dict:
    meta = {"denied": True, "reason": reason, "agent_home": True}
    if detail:
        meta["detail"] = detail
    return meta


def _agent_home_text(exc: Exception, verb: str) -> str:
    reason = getattr(exc, "reason", "agent_home_error")
    detail = getattr(exc, "detail", "") or str(exc)
    return f"{verb} в agent home отклонено ({reason}): {detail}"


def _t_list_dir_confined(ah, path: str, limit: int) -> ToolResult:
    from .agent_home import AgentHomeError
    try:
        rel = _agent_home_rel(ah, path)
        rows = ah.safe_list(rel)
    except AgentHomeError as exc:
        return ToolResult(False, _agent_home_text(exc, "Список"),
                          _agent_home_meta(exc.reason, exc.detail))
    except OSError as exc:
        return ToolResult(False, f"Список не удался: {exc}",
                          _agent_home_meta("os_error", str(exc)))
    shown = [r for r in rows
             if _sensitive_class(ah.root / r["name"], read=True) is None]
    dirs = sum(1 for r in shown if r["dir"])
    files = len(shown) - dirs
    body = []
    for r in shown[:limit]:
        if r["dir"]:
            body.append(f"  {r['name']}/")
        else:
            body.append(f"  {r['name']}  ({_human(r['size'])})")
    tail = ""
    if dirs + files > limit:
        tail = f"\n  … и ещё {dirs + files - limit} объектов (показан {limit})"
    head = f"{rel}\n  папок: {dirs}, файлов: {files}"
    return ToolResult(True, head + ("\n" + "\n".join(body) if body else "\n  (пусто)") + tail,
                      {"path": rel, "dirs": dirs, "files": files, "agent_home": True})


def _t_read_file_confined(ah, path: str, start: int, lines: int) -> ToolResult:
    from .agent_home import AgentHomeError
    try:
        rel = _agent_home_rel(ah, path)
        target = ah.root if rel == "." else ah.root.joinpath(*rel.split("/"))
    except AgentHomeError as exc:
        return ToolResult(False, _agent_home_text(exc, "Чтение"),
                          _agent_home_meta(exc.reason, exc.detail))
    cls = _sensitive_class(target, read=True)
    if cls:
        return ToolResult(
            False,
            f"Чтение запрещено: защищённый класс ресурсов ({cls}).",
            {"denied": True, "reason": "sensitive_class",
             "resource_class": cls, "agent_home": True},
        )
    from pathlib import PurePosixPath
    ext = "" if rel == "." else PurePosixPath(rel).suffix.lower()
    if ext in DOC_EXTS:
        # D5.4/D5.5: doc-extract inside the home (W7 followup completed).
        # The target is resolved with op-time no-follow checks, then handed
        # to the parser — TOCTOU window documented, same-UID trust (§15/§18).
        from . import files as filemod
        try:
            verified = ah.resolve_existing(rel)
            text = filemod.read_text_for(verified)
        except AgentHomeError as exc:
            return ToolResult(False, _agent_home_text(exc, "Чтение"),
                              _agent_home_meta(exc.reason, exc.detail))
        except Exception as exc:  # noqa: BLE001 — parser failures are honest
            return ToolResult(False, f"Не удалось разобрать документ: {exc}",
                              _agent_home_meta("parse_failed", str(exc)[:300]))
        if not isinstance(text, str):
            text = str(text)
    else:
        try:
            data = ah.safe_read(rel, max_bytes=MAX_READ_BYTES)
        except AgentHomeError as exc:
            return ToolResult(False, _agent_home_text(exc, "Чтение"),
                              _agent_home_meta(exc.reason, exc.detail))
        except OSError as exc:
            return ToolResult(False, f"Не удалось прочитать в agent home: {exc}",
                              _agent_home_meta("os_error", str(exc)))
        # Parity with _read_any's text branch.
        text = None
        for enc in ("utf-8", "cp1251", "latin-1"):
            try:
                text = data.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            text = data.decode("utf-8", "replace")
    all_lines = text.splitlines()
    chunk = all_lines[max(0, start - 1): max(0, start - 1) + max(1, lines)]
    body = "\n".join(chunk)
    note = ""
    if start - 1 + len(chunk) < len(all_lines):
        note = f"\n… (файл длиннее: всего строк {len(all_lines)}, показан с {start})"
    return ToolResult(True, body + note, {"path": rel, "lines": len(all_lines),
                                          "agent_home": True})


def _t_write_file_confined(ah, path: str, content: str, append: bool) -> ToolResult:
    from .agent_home import AgentHomeError
    try:
        rel = _agent_home_rel(ah, path)
        target = ah.root if rel == "." else ah.root.joinpath(*rel.split("/"))
    except AgentHomeError as exc:
        return ToolResult(False, _agent_home_text(exc, "Запись"),
                          _agent_home_meta(exc.reason, exc.detail))
    denied = _write_guard(target)
    if denied is not None:
        meta = dict(denied.meta)
        meta["agent_home"] = True
        return ToolResult(False, denied.text, meta)
    try:
        data = content.encode("utf-8")
    except (AttributeError, TypeError):
        return ToolResult(False, "content должен быть текстом.",
                          _agent_home_meta("bad_type", "content not str"))
    try:
        result = ah.safe_write(rel, data, append=append)
    except AgentHomeError as exc:
        return ToolResult(False, _agent_home_text(exc, "Запись"),
                          _agent_home_meta(exc.reason, exc.detail))
    except OSError as exc:
        return ToolResult(False, f"Не удалось записать в agent home: {exc}",
                          _agent_home_meta("os_error", str(exc)))
    verb = "дописано в" if append else "записано"
    return ToolResult(True, f"Файл {verb} {rel} ({_human(result['bytes'])})",
                      {"path": rel, "op": result["op"], "bytes": result["bytes"],
                       "agent_home": True})


# ── WP2 D5 followup: confined breadth — search/document/ocr/image/make ─────
# Closeout §18, design D5.1–D5.7. Same contract as the W-phase: configured →
# fully confined (outside => deny), unconfigured → legacy behavior unchanged.
_SEARCH_SKIP_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", ".cache",
    "site-packages", ".mozilla", ".config/google-chrome",
})
_SEARCH_SKIP_PREFIXES = (".Trash",)
_SEARCH_TEXT_CAP = 2_000_000


def _decode_text(data: bytes) -> str:
    """Parity with _read_any's text decode chain."""
    for enc in ("utf-8", "cp1251", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _confined_read_prep(ah, path: str) -> dict:
    """rel-map + op-time resolve + class check for confined read-class tools.

    Returns dict: rel, target (Path|None), error (AgentHomeError|None),
    cls (str|None). rel is set even when resolve fails (not_found parity).
    """
    from .agent_home import AgentHomeError
    out: dict = {"rel": "", "target": None, "error": None, "cls": None}
    try:
        out["rel"] = _agent_home_rel(ah, path)
    except AgentHomeError as exc:
        out["error"] = exc
        return out
    try:
        out["target"] = ah.resolve_existing(out["rel"])
    except AgentHomeError as exc:
        out["error"] = exc
        return out
    cls = _sensitive_class(out["target"], read=True)
    if cls:
        out["cls"] = cls
    return out


def _class_read_denied(cls: str) -> ToolResult:
    return ToolResult(
        False,
        f"Чтение запрещено: защищённый класс ресурсов ({cls}).",
        {"denied": True, "reason": "sensitive_class",
         "resource_class": cls, "agent_home": True},
    )


def _t_search_confined(ah, path: str, query: str, kind: str,
                       limit: int) -> ToolResult:
    from .agent_home import AgentHomeError
    prep = _confined_read_prep(ah, path)
    if prep["error"] is not None:
        exc = prep["error"]
        if exc.reason == "not_found":
            return ToolResult(False, f"Нет такого пути: {prep['rel'] or path}",
                              _agent_home_meta("not_found", prep["rel"]))
        return ToolResult(False, _agent_home_text(exc, "Поиск"),
                          _agent_home_meta(exc.reason, exc.detail))
    if prep["cls"]:
        return _class_read_denied(prep["cls"])
    if not query:
        return ToolResult(False, "Нужен запрос (query)")
    if kind not in ("name", "text"):
        kind = "name"
    try:
        rows = ah.safe_walk(skip_names=tuple(_SEARCH_SKIP_DIRS),
                            skip_prefixes=_SEARCH_SKIP_PREFIXES)
    except AgentHomeError as exc:
        return ToolResult(False, _agent_home_text(exc, "Поиск"),
                          _agent_home_meta(exc.reason, exc.detail))
    label = prep["rel"] if prep["rel"] != "." else "."
    hits: list[str] = []
    for row in rows:
        rel = row["rel"]
        file_path = ah.root.joinpath(*rel.split("/"))
        if _sensitive_class(file_path, read=True) is not None:
            continue
        if kind == "name":
            if query.lower() in row["name"].lower():
                hits.append(rel)
        else:
            try:
                ext = ("." + rel.rsplit(".", 1)[-1].lower()) if "." in rel else ""
                if ext in DOC_EXTS:
                    # op-time-verified path into the parser (D5.5, TOCTOU noted)
                    from . import files as filemod
                    text = filemod.read_text_for(ah.resolve_existing(rel))
                    if query.lower() in str(text).lower():
                        hits.append(rel)
                    continue
                if row["size"] > _SEARCH_TEXT_CAP:
                    continue
                data = ah.safe_read(rel, max_bytes=_SEARCH_TEXT_CAP)
                if b"\x00" in data[:2048]:
                    continue
                if query.lower() in _decode_text(data).lower():
                    hits.append(rel)
            except (AgentHomeError, OSError, ValueError):
                continue
        if len(hits) >= limit:
            break
    if not hits:
        return ToolResult(True, f"Ничего не нашлось: «{query}» в {label}",
                          {"count": 0, "agent_home": True})
    return ToolResult(True,
                      f"Найдено {len(hits)}:\n" + "\n".join(f"  {h}" for h in hits),
                      {"count": len(hits), "agent_home": True})


def _t_document_confined(ah, path: str) -> ToolResult:
    from .agent_home import AgentHomeError
    from . import files as filemod
    from pathlib import PurePosixPath
    prep = _confined_read_prep(ah, path)
    if prep["error"] is not None:
        exc = prep["error"]
        if exc.reason == "not_found":
            return ToolResult(False, f"Нет такого файла: {prep['rel'] or path}",
                              _agent_home_meta("not_found", prep["rel"]))
        return ToolResult(False, _agent_home_text(exc, "Документ"),
                          _agent_home_meta(exc.reason, exc.detail))
    if prep["cls"]:
        return _class_read_denied(prep["cls"])
    target, rel = prep["target"], prep["rel"]
    try:
        text = filemod.read_text_for(target)
        ocr_meta = None
        if rel != "." and (PurePosixPath(rel).suffix.lower() in filemod.IMAGE_EXT
                           or PurePosixPath(rel).suffix.lower() == ".pdf"):
            ocr_meta = filemod.ocr_for(target)
    except Exception as e:  # noqa: BLE001 — parity: honest parse failure
        return ToolResult(False, f"Не удалось разобрать документ: {e}",
                          _agent_home_meta("parse_failed", str(e)[:300]))
    if not text or not text.strip():
        meta = {"path": rel, "chars": 0, "agent_home": True}
        if ocr_meta:
            meta["ocr"] = {k: v for k, v in ocr_meta.items() if k != "text"}
        return ToolResult(False,
                          f"В документе не нашлось текста: {rel}. "
                          + ("Причина OCR: " + str(ocr_meta.get("reason") or ocr_meta.get("status"))
                             if ocr_meta else "Возможно, это скан или картинка."), meta)
    truncated = text[:MAX_OUTPUT_CHARS * 4]
    meta = {"path": rel, "chars": len(text), "agent_home": True}
    if ocr_meta:
        meta["ocr"] = {k: v for k, v in ocr_meta.items() if k != "text"}
    return ToolResult(True, truncated, meta)


def _t_make_document_confined(ah, path: str, title: str, content: str,
                              fmt: str) -> ToolResult:
    from .agent_home import AgentHomeError
    from pathlib import PurePosixPath as _PP
    try:
        rel = _agent_home_rel(ah, path)
    except AgentHomeError as exc:
        return ToolResult(False, _agent_home_text(exc, "Запись"),
                          _agent_home_meta(exc.reason, exc.detail))
    fmt = (fmt or "").lower().lstrip(".")
    rp = _PP(rel)
    if fmt == "auto":
        fmt = rp.suffix.lower().lstrip(".") or "docx"
    if fmt not in ("docx", "xlsx", "md", "txt", "csv"):
        return ToolResult(False, f"Формат {fmt} не поддерживаю: docx, xlsx, md, txt, csv")
    if rp.suffix.lower().lstrip(".") != fmt:
        rp = rp.with_suffix("." + fmt)
    rel = rp.as_posix()
    if rel in ("", ".", "..") or rp.is_absolute() or any(
            part in ("..", "") for part in rp.parts):
        return ToolResult(False, _agent_home_text(
            AgentHomeError("lexical_denied", rel), "Запись"),
            _agent_home_meta("lexical_denied", rel))
    target = ah.root.joinpath(*rp.parts)
    denied = _write_guard(target)
    if denied is not None:
        meta = dict(denied.meta)
        meta["agent_home"] = True
        return ToolResult(False, denied.text, meta)
    # parent chain: create missing dirs inside the home (no-follow per dir)
    acc: list[str] = []
    for part in rp.parent.parts:
        if part == ".":
            continue
        acc.append(part)
        try:
            ah.ensure_dir("/".join(acc))
        except AgentHomeError as exc:
            return ToolResult(False, _agent_home_text(exc, "Запись"),
                              _agent_home_meta(exc.reason, exc.detail))
    parent_path = ah.root if not rp.parent.parts or rp.parent.parts == (".",) \
        else ah.root.joinpath(*rp.parent.parts)
    try:
        if fmt in ("md", "txt", "csv"):
            text = (f"# {title}\n\n" if title and fmt == "md" else "") + content
            result = ah.safe_write(rel, text.encode("utf-8"))
            size = result["bytes"]
        else:
            # D5.6: generate to an unguessable tmp in the verified parent
            # (TOCTOU-documented), read bytes, then commit via safe_write.
            tmp = parent_path / (f".gen-{rp.stem}-" + os.urandom(6).hex()
                                 + "." + fmt)
            try:
                if fmt == "docx":
                    _write_docx(tmp, title or rp.stem, content)
                else:
                    _write_xlsx(tmp, title or rp.stem, content)
                data = tmp.read_bytes()
            except ImportError:
                return ToolResult(
                    False,
                    "Для .docx нужен пакет python-docx. Скажи человеку разрешить установку "
                    "инструмента «python-docx», либо сохрани как .md — его откроет любой "
                    "редактор.",
                    {"need_package": "python-docx", "agent_home": True},
                )
            except (OSError, ValueError, zipfile.BadZipFile) as e:
                return ToolResult(False, f"Не удалось создать документ: {e}",
                                  _agent_home_meta("create_failed", str(e)[:300]))
            finally:
                tmp.unlink(missing_ok=True)
            result = ah.safe_write(rel, data)
            size = result["bytes"]
    except AgentHomeError as exc:
        return ToolResult(False, _agent_home_text(exc, "Запись"),
                          _agent_home_meta(exc.reason, exc.detail))
    except (OSError, ValueError, zipfile.BadZipFile) as e:
        return ToolResult(False, f"Не удалось создать документ: {e}",
                          _agent_home_meta("create_failed", str(e)[:300]))
    if size < 100:
        return ToolResult(False,
                          f"Файл {rel} не появился или пустой — создание не подтверждено.",
                          {"path": rel, "fmt": fmt, "verified": False,
                           "agent_home": True})
    if fmt == "xlsx":
        try:
            verified = ah.resolve_existing(rel)
        except AgentHomeError as exc:
            return ToolResult(False, _agent_home_text(exc, "Запись"),
                              _agent_home_meta(exc.reason, exc.detail))
        valid, reason, meta = _verify_xlsx(verified)
        if not valid:
            merged = {**meta, "path": rel, "fmt": fmt, "agent_home": True}
            return ToolResult(False,
                              f"Файл {rel} записан, но проверка XLSX не пройдена: {reason}. "
                              "Успех не подтверждён.", merged)
        return ToolResult(True, f"Документ создан и проверен: {rel} ({_human(size)})",
                          {"path": rel, "fmt": fmt, "verified": True,
                           "agent_home": True, **meta})
    return ToolResult(True, f"Документ создан и проверен: {rel} ({_human(size)})",
                      {"path": rel, "fmt": fmt, "verified": True,
                       "agent_home": True})


def _append_jsonl(dir_path: Path, filename: str, row: dict) -> None:
    """R-F07-3: descriptor append with O_NOFOLLOW on dir and file components."""
    payload = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    dfd = os.open(dir_path,
                  os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                  | getattr(os, "O_NOFOLLOW", 0))
    try:
        fd = os.open(filename,
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND
                     | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=dfd)
        try:
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("короткая запись audit")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        os.close(dfd)


# ── инструменты: чтение ─────────────────────────────────────────────────────
def t_list_dir(path: str = "~", limit: int = 200) -> ToolResult:
    ah = _agent_home()
    if ah is not None:
        return _t_list_dir_confined(ah, path, limit)
    p = Path(path).expanduser()
    denied = _read_guard(p)
    if denied is not None:
        return denied
    if not p.exists():
        return ToolResult(False, f"Нет такого пути: {p}")
    if not p.is_dir():
        return ToolResult(False, f"Это не папка: {p}")
    rows, dirs, files = [], 0, 0
    try:
        entries = sorted(p.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
    except PermissionError:
        return ToolResult(False, f"Нет прав на чтение папки {p}")
    # R-F02-2: sensitive-class names never appear in listings.
    entries = [e for e in entries if _sensitive_class(e, read=True) is None]
    for e in entries[:limit]:
        try:
            if e.is_dir():
                dirs += 1
                rows.append(f"  {e.name}/")
            else:
                files += 1
                rows.append(f"  {e.name}  ({_human(e.stat().st_size)})")
        except OSError:
            continue
    tail = ""
    if dirs + files > limit:
        tail = f"\n  … и ещё {dirs + files - limit} объектов (показано {limit})"
    head = f"{p}\n  папок: {dirs}, файлов: {files}"
    return ToolResult(True, head + ("\n" + "\n".join(rows) if rows else "\n  (пусто)") + tail,
                      {"path": str(p), "dirs": dirs, "files": files})


def t_read_file(path: str, start: int = 1, lines: int = 400) -> ToolResult:
    ah = _agent_home()
    if ah is not None:
        return _t_read_file_confined(ah, path, start, lines)
    p = Path(path).expanduser()
    denied = _read_guard(p)
    if denied is not None:
        return denied
    if not p.exists():
        return ToolResult(False, f"Нет такого файла: {p}")
    if p.is_dir():
        return ToolResult(False, f"Это папка, а не файл: {p}. Используй list_dir.")
    try:
        size = p.stat().st_size
        if size > MAX_READ_BYTES:
            return ToolResult(
                False,
                f"Файл слишком большой ({_human(size)}). Читай частями: "
                f"start=<строка>, lines=<сколько>. Он текстовый?",
            )
        text = _read_any(p)
    except OSError as e:
        return ToolResult(False, f"Не удалось прочитать {p}: {e}")
    all_lines = text.splitlines()
    chunk = all_lines[max(0, start - 1): max(0, start - 1) + max(1, lines)]
    body = "\n".join(chunk)
    note = ""
    if start - 1 + len(chunk) < len(all_lines):
        note = f"\n… (файл длиннее: всего строк {len(all_lines)}, показаны с {start})"
    return ToolResult(True, body + note, {"path": str(p), "lines": len(all_lines)})


def t_search(path: str = "~", query: str = "", kind: str = "name",
             limit: int = 50) -> ToolResult:
    """kind=name — по именам, kind=text — по содержимому текстовых файлов."""
    ah = _agent_home()
    if ah is not None:
        return _t_search_confined(ah, path, query, kind, limit)
    root = Path(path).expanduser()
    denied = _read_guard(root)
    if denied is not None:
        return denied
    if not root.exists():
        return ToolResult(False, f"Нет такого пути: {root}")
    if not query:
        return ToolResult(False, "Нужен запрос (query)")
    hits: list[str] = []
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", ".cache",
                 "site-packages", ".mozilla", ".config/google-chrome"}
    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
            # R-F02: sensitive-class directories/files are never traversed.
            dirnames[:] = [d for d in dirnames
                           if d not in skip_dirs and not d.startswith(".Trash")
                           and _sensitive_class(Path(dirpath) / d, read=True) is None]
            for name in filenames:
                p = Path(dirpath) / name
                if _sensitive_class(p, read=True) is not None:
                    continue
                if kind == "name":
                    if query.lower() in name.lower():
                        hits.append(str(p))
                else:
                    try:
                        # документы (pdf/docx/xlsx/pptx) — тоже текст, но
                        # лежат в архиве: читаем их парсером, иначе поиск
                        # по содержимому их просто не видит
                        ext = p.suffix.lower()
                        if ext in DOC_EXTS:
                            text = _read_any(p)
                            if query.lower() in text.lower():
                                hits.append(str(p))
                            continue
                        if p.stat().st_size > 2_000_000:
                            continue
                        if not _looks_text(p):
                            continue
                        if query.lower() in _read_any(p, limit=2_000_000).lower():
                            hits.append(str(p))
                    except (OSError, ValueError):
                        continue
                if len(hits) >= limit:
                    raise StopIteration
    except StopIteration:
        pass
    if not hits:
        return ToolResult(True, f"Ничего не нашлось: «{query}» в {root}")
    return ToolResult(True, f"Найдено {len(hits)}:\n" + "\n".join(f"  {h}" for h in hits),
                      {"count": len(hits)})


def t_document(path: str) -> ToolResult:
    """Прочитать документ: pdf, docx, xlsx, pptx, odt, txt, csv, md.

    Для изображения и PDF агент получает не только text layer: при его
    отсутствии запускается общий OCR-модуль, который честно сообщает
    отсутствие Tesseract, языка или PDF-рендерера.
    """
    ah = _agent_home()
    if ah is not None:
        return _t_document_confined(ah, path)
    p = Path(path).expanduser()
    denied = _read_guard(p)
    if denied is not None:
        return denied
    if not p.exists():
        return ToolResult(False, f"Нет такого файла: {p}")
    try:
        from . import files as filemod
        text = filemod.read_text_for(p)
        ocr_meta = None
        if p.suffix.lower() in filemod.IMAGE_EXT or p.suffix.lower() == ".pdf":
            ocr_meta = filemod.ocr_for(p)
    except Exception as e:  # noqa: BLE001
        return ToolResult(False, f"Не удалось разобрать документ: {e}")
    if not text or not text.strip():
        meta = {"path": str(p), "chars": 0}
        if ocr_meta:
            meta["ocr"] = {k: v for k, v in ocr_meta.items() if k != "text"}
        return ToolResult(False,
                          f"В документе не нашлось текста: {p}. "
                          + ("Причина OCR: " + str(ocr_meta.get("reason") or ocr_meta.get("status"))
                             if ocr_meta else "Возможно, это скан или картинка."), meta)
    truncated = text[:MAX_OUTPUT_CHARS * 4]
    meta = {"path": str(p), "chars": len(text)}
    if ocr_meta:
        meta["ocr"] = {k: v for k, v in ocr_meta.items() if k != "text"}
    return ToolResult(True, truncated, meta)


def t_ocr(path: str, languages: str = "rus+eng", max_pages: int = 80) -> ToolResult:
    """Явно распознать изображение или сканированный PDF."""
    ah = _agent_home()
    if ah is not None:
        prep = _confined_read_prep(ah, path)
        if prep["error"] is not None:
            exc = prep["error"]
            if exc.reason == "not_found":
                return ToolResult(False, f"Нет такого файла: {prep['rel'] or path}",
                                  _agent_home_meta("not_found", prep["rel"]))
            return ToolResult(False, _agent_home_text(exc, "OCR"),
                              _agent_home_meta(exc.reason, exc.detail))
        if prep["cls"]:
            return _class_read_denied(prep["cls"])
        p = prep["target"]  # op-time verified; engine body below unchanged
    else:
        p = Path(path).expanduser()
        denied = _read_guard(p)
        if denied is not None:
            return denied
        if not p.exists():
            return ToolResult(False, f"Нет такого файла: {p}")
    try:
        from . import files as filemod
        result = filemod.ocr_for(p, languages, max_pages=max(1, min(int(max_pages or 80), 80)))
    except Exception as exc:  # noqa: BLE001
        return ToolResult(False, f"OCR не запустился: {exc}")
    text = str(result.get("text") or "")
    meta = {k: v for k, v in result.items() if k != "text"}
    if result.get("ok") and text:
        return ToolResult(True, text[:MAX_OUTPUT_CHARS * 4], meta)
    from . import ocr as ocrmod
    return ToolResult(False, ocrmod.user_note(result), meta)


def t_system_info() -> ToolResult:
    rows: list[str] = []
    try:
        from . import config
        hw = config.hardware_info()
        for k, v in hw.items():
            rows.append(f"  {k}: {v}")
    except Exception:  # noqa: BLE001
        pass
    rows.append(f"  система: {_cmd_text(['uname', '-sr'])}")
    cpu = _cmd_text(["sh", "-c", "grep -m1 model name /proc/cpuinfo | cut -d: -f2"])
    if cpu:
        rows.append("  процессор: " + cpu)
    mem = _meminfo()
    if mem:
        rows.append(f"  память: {mem}")
    disk = shutil.disk_usage(str(home()))
    rows.append(f"  диск: свободно {_human(disk.free)} из {_human(disk.total)}")
    bat = _battery()
    if bat:
        rows.append(f"  батарея: {bat}")
    net = _cmd_text(["sh", "-c", "ip -br addr show scope global 2>/dev/null | head -5"])
    if net:
        rows.append(f"  сеть:\n{_indent(net)}")
    return ToolResult(True, "\n".join(r for r in rows if r.strip()))


# ── инструменты: запись ─────────────────────────────────────────────────────
def t_write_file(path: str, content: str, append: bool = False) -> ToolResult:
    # R-F11-1: append is typed Boolean; strings/numbers are refused (not coerced).
    if not isinstance(append, bool):
        return ToolResult(
            False,
            "append должен быть Boolean true/false; строки и числа не принимаются.",
            {"denied": True, "reason": "typed_arg_invalid", "need": "work"},
        )
    ah = _agent_home()
    if ah is not None:
        return _t_write_file_confined(ah, path, content, append)
    p = Path(path).expanduser()
    _deny_outside(p, "work")
    denied = _write_guard(p)
    if denied is not None:
        return denied
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if append else "w"
        with open(p, mode, encoding="utf-8") as fh:
            fh.write(content)
    except OSError as e:
        return ToolResult(False, f"Не удалось записать {p}: {e}")
    verb = "дописано в" if append else "записано"
    return ToolResult(True, f"Файл {verb}: {p} ({_human(len(content.encode()))})",
                      {"path": str(p)})


def _sheet_rows(content: str, title: str = "") -> list[list[str]]:
    """Превратить простой ответ модели в строки листа без openpyxl."""
    raw = (content or "").strip()
    if not raw:
        return [[title or "SparkOS"]]
    if raw[:1] in "[{":
        try:
            value = json.loads(raw)
            if isinstance(value, list):
                rows: list[list[str]] = []
                for item in value:
                    if isinstance(item, list):
                        rows.append([str(x) for x in item])
                    elif isinstance(item, dict):
                        if not rows:
                            rows.append([str(k) for k in item])
                        rows.append([str(item.get(k, "")) for k in rows[0]])
                    else:
                        rows.append([str(item)])
                if rows:
                    return rows
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    rows = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("|") and line.endswith("|"):
            cells = [x.strip() for x in line.strip("|").split("|")]
        else:
            delimiter = "\t" if "\t" in line else (";" if ";" in line and "," not in line else ",")
            try:
                cells = next(csv.reader([line], delimiter=delimiter))
            except (csv.Error, TypeError):
                cells = [line]
            cells = [x.strip() for x in cells]
        if cells and all(re.fullmatch(r":?-{3,}:?", x.replace(" ", "")) for x in cells):
            continue
        rows.append(cells)
    return rows or [[title or "SparkOS"]]


def _xlsx_col(n: int) -> str:
    out = ""
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out or "A"


def _write_xlsx(path: Path, title: str, content: str) -> None:
    """Создать настоящий минимальный XLSX стандартной библиотекой."""
    from xml.sax.saxutils import escape

    rows = _sheet_rows(content, title)
    sheet_rows = []
    for rno, row in enumerate(rows, 1):
        cells = []
        for cno, value in enumerate(row, 1):
            ref = f"{_xlsx_col(cno)}{rno}"
            text = str(value)
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">'
                         f'{escape(text)}</t></is></c>')
        sheet_rows.append(f'<row r="{rno}">' + "".join(cells) + "</row>")
    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
             'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
             '<sheetData>' + "".join(sheet_rows) + '</sheetData></worksheet>')
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Лист1" sheetId="1" r:id="rId1"/></sheets></workbook>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>')
    root_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                 '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                 '</Relationships>')
    types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
             '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
             '<Default Extension="xml" ContentType="application/xml"/>'
             '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
             '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
             '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
             '</Types>')
    styles = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
              '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              '<fonts count="1"><font><sz val="11"/><name val="Arial"/></font></fonts>'
              '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
              '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
              '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
              '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellXfs>'
              '</styleSheet>')
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", types)
        z.writestr("_rels/.rels", root_rels)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", rels)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
        z.writestr("xl/styles.xml", styles)


def _verify_xlsx(path: Path) -> tuple[bool, str, dict[str, Any]]:
    """Проверить OOXML-контейнер, а не только расширение и размер."""
    required = {
        "[Content_Types].xml", "_rels/.rels", "xl/workbook.xml",
        "xl/_rels/workbook.xml.rels", "xl/worksheets/sheet1.xml",
    }
    import xml.etree.ElementTree as ET
    try:
        if not path.exists() or not path.is_file():
            return False, "файл не найден после создания", {"verified": False}
        if not zipfile.is_zipfile(path):
            return False, "файл не является ZIP-контейнером OOXML", {"verified": False}
        with zipfile.ZipFile(path, "r") as archive:
            bad = archive.testzip()
            names = set(archive.namelist())
            missing = sorted(required - names)
            if bad:
                return False, f"повреждённая часть OOXML: {bad}", {"verified": False}
            if missing:
                return False, "в XLSX нет обязательных частей: " + ", ".join(missing), {"verified": False}
            # XML-парсер ловит обрезанный или синтаксически испорченный
            # workbook/worksheet, что zipfile сам по себе не замечает.
            for part in ("[Content_Types].xml", "xl/workbook.xml",
                         "xl/worksheets/sheet1.xml"):
                ET.fromstring(archive.read(part))
            return True, "", {"verified": True, "ooxml": True,
                               "parts": len(names), "size": path.stat().st_size}
    except (OSError, zipfile.BadZipFile, ET.ParseError) as exc:
        return False, f"не удалось проверить OOXML: {exc}", {"verified": False}


def t_make_document(path: str, title: str = "", content: str = "",
                    fmt: str = "docx") -> ToolResult:
    """Создать документ: docx, xlsx, md, txt или csv."""
    ah = _agent_home()
    if ah is not None:
        return _t_make_document_confined(ah, path, title, content, fmt)
    p = Path(path).expanduser()
    _deny_outside(p, "work")
    fmt = (fmt or "").lower().lstrip(".")
    if fmt == "auto":
        fmt = p.suffix.lower().lstrip(".") or "docx"
    if fmt not in ("docx", "xlsx", "md", "txt", "csv"):
        return ToolResult(False, f"Формат {fmt} не поддерживаю: docx, xlsx, md, txt, csv")
    if p.suffix.lower().lstrip(".") != fmt:
        p = p.with_suffix("." + fmt)
    denied = _write_guard(p)
    if denied is not None:
        return denied
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "docx":
            _write_docx(p, title or p.stem, content)
        elif fmt == "xlsx":
            _write_xlsx(p, title or p.stem, content)
        else:
            with open(p, "w", encoding="utf-8") as fh:
                fh.write((f"# {title}\n\n" if title and fmt == "md" else "") + content)
    except ImportError:
        return ToolResult(
            False,
            "Для .docx нужен пакет python-docx. Скажи человеку разрешить установку "
            "инструмента «python-docx», либо сохрани как .md — его откроет любой "
            "редактор.",
            {"need_package": "python-docx"},
        )
    except (OSError, ValueError, zipfile.BadZipFile) as e:
        return ToolResult(False, f"Не удалось создать документ: {e}")
    if not p.exists() or p.stat().st_size < 100:
        return ToolResult(False, f"Файл {p} не появился или пустой — создание не подтверждено.",
                          {"path": str(p), "fmt": fmt, "verified": False})
    if fmt == "xlsx":
        valid, reason, meta = _verify_xlsx(p)
        if not valid:
            return ToolResult(False,
                              f"Файл {p} записан, но проверка XLSX не пройдена: {reason}. "
                              "Успех не подтверждён.",
                              {"path": str(p), "fmt": fmt, **meta})
    else:
        meta = {"verified": True}
    return ToolResult(True, f"Документ создан и проверен: {p} ({_human(p.stat().st_size)})",
                      {"path": str(p), "fmt": fmt, **meta})


def _arbitrary_code_disabled() -> ToolResult:
    return ToolResult(
        False,
        "Произвольный Python/Bash/sudo отключён для модели. "
        "Доступны только узкие операции через admin-gated root helper "
        "с явным подтверждением человека.",
        {"denied": True, "admin_required": True, "arbitrary_code": True},
    )


def t_run_script(language: str, code: str, timeout: int = 30,
                  workdir: str | None = None) -> ToolResult:
    return _arbitrary_code_disabled()


def t_bash(command: str, timeout: int = 60,
           workdir: str | None = None) -> ToolResult:
    return _arbitrary_code_disabled()


def t_run_command(command: str, timeout: int = 60,
                  workdir: str | None = None) -> ToolResult:
    return _arbitrary_code_disabled()


# ── интернет ────────────────────────────────────────────────────────────────
def t_web_fetch(url: str, max_chars: int = 20_000) -> ToolResult:
    max_chars = max(100, min(int(max_chars or 20_000), 100_000))
    try:
        with netsec.open_url(url, allow_private=False, timeout=20,
                             headers={"User-Agent": "SparkOS/15-fixed",
                                      "Accept": "text/html,text/plain,application/pdf",
                                      "Accept-Language": "ru,en;q=0.8"}) as response:
            if not 200 <= response.status < 300:
                return ToolResult(False, f"HTTP {response.status}: " +
                                  netsec.error_detail(response.status, response.read(65_536)))
            raw = response.read(4_000_000)
            ctype = response.headers.get("content-type", "")
    except (OSError, ValueError, netsec.NetworkError) as exc:
        return ToolResult(False, f"Не удалось открыть {url}: {exc}")
    if "pdf" in ctype.lower():
        try:
            import io
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw))
            if len(reader.pages) > 50:
                return ToolResult(False, "PDF превышает лимит 50 страниц для web_fetch")
            txt = "\n".join((pg.extract_text() or "") for pg in reader.pages)
        except Exception as exc:  # parser boundary
            return ToolResult(False, f"PDF скачан, но не разобран: {exc}")
    else:
        txt = raw.decode("utf-8", "replace")
        if "<html" in txt[:3000].lower():
            txt = _html_to_text(txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    if not txt:
        return ToolResult(False, "Страница пустая или без текста")
    cut = txt[:max_chars]
    note = "" if len(txt) <= max_chars else f"\n… (обрезано, всего {len(txt)} символов)"
    return ToolResult(True, cut + note, {"url": url, "chars": len(txt)})


def _search_bing_rss(query: str, limit: int) -> list[dict]:
    """Стабильный RSS-путь Bing; не зависит от CSS-классов HTML."""
    import urllib.parse
    import urllib.request
    import xml.etree.ElementTree as ET

    url = "https://www.bing.com/search?" + urllib.parse.urlencode({
        "format": "rss", "q": query,
    })
    with netsec.open_url(url, allow_private=False, timeout=20, headers={
        "User-Agent": "SparkOS/15-fixed",
        "Accept": "application/rss+xml,application/xml,text/xml",
    }) as r:
        if not 200 <= r.status < 300:
            raise netsec.NetworkError(f"search HTTP {r.status}")
        raw = r.read(2_000_000)
    root = ET.fromstring(raw)
    items = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = (item.findtext("description") or "").strip()
        if title and link:
            items.append({"title": title, "url": link, "snippet": desc})
        if len(items) >= limit:
            break
    return items


def _search_bing_html(query: str, limit: int) -> list[dict]:
    """Запасной HTML-парсер для Bing, если RSS отключён провайдером."""
    import base64
    import html as htmllib
    import urllib.parse
    import urllib.request

    url = "https://www.bing.com/search?" + urllib.parse.urlencode({"q": query})
    with netsec.open_url(url, allow_private=False, timeout=20,
                         headers={"User-Agent": "SparkOS/15-fixed"}) as r:
        if not 200 <= r.status < 300:
            raise netsec.NetworkError(f"search HTTP {r.status}")
        page = r.read(2_000_000).decode("utf-8", "replace")
    items = []
    for block in re.findall(r'<li[^>]+class=["\'][^"\']*b_algo[^"\']*["\'][^>]*>(.*?)</li>', page, re.S | re.I):
        hit = re.search(r'<h2[^>]*>\s*<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', block, re.S | re.I)
        if not hit:
            hit = re.search(r'<h2[^>]*>.*?<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', block, re.S | re.I)
        if not hit:
            continue
        link = htmllib.unescape(hit.group(1))
        # Bing иногда заворачивает ссылку в /ck/a?...&u=a1<base64url>.
        parsed = urllib.parse.urlparse(link)
        qs = urllib.parse.parse_qs(parsed.query)
        encoded = qs.get("u", [""])[0]
        if encoded.startswith("a1"):
            try:
                pad = "=" * (-len(encoded[2:]) % 4)
                link = base64.urlsafe_b64decode(encoded[2:] + pad).decode("utf-8", "replace")
            except (ValueError, UnicodeError):
                pass
        title = re.sub(r"<[^>]+>", " ", hit.group(2))
        title = re.sub(r"\s+", " ", htmllib.unescape(title)).strip()
        sm = re.search(r'<p[^>]*>(.*?)</p>', block, re.S | re.I)
        snippet = re.sub(r"<[^>]+>", " ", sm.group(1)) if sm else ""
        snippet = re.sub(r"\s+", " ", htmllib.unescape(snippet)).strip()
        items.append({"title": title, "url": link, "snippet": snippet})
        if len(items) >= limit:
            break
    return items


def _search_ddg_html(query: str, limit: int) -> list[dict]:
    """Последний запасной путь; DDG иногда отдаёт challenge вместо результатов."""
    import html as htmllib
    import urllib.parse
    import urllib.request
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
    with netsec.open_url(url, allow_private=False, timeout=20,
                         headers={"User-Agent": "SparkOS/15-fixed"}) as r:
        if not 200 <= r.status < 300:
            raise netsec.NetworkError(f"search HTTP {r.status}")
        page = r.read(2_000_000).decode("utf-8", "replace")
    if "anomaly-modal" in page or "bots use DuckDuckGo" in page:
        return []
    items = []
    for hit in re.finditer(r'<a[^>]+class=["\'][^"\']*(?:result__a|result-link)[^"\']*["\'][^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', page, re.S | re.I):
        link = htmllib.unescape(hit.group(1))
        query_link = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
        link = query_link.get("uddg", [link])[0]
        title = re.sub(r"<[^>]+>", " ", hit.group(2))
        title = re.sub(r"\s+", " ", htmllib.unescape(title)).strip()
        items.append({"title": title, "url": link, "snippet": ""})
        if len(items) >= limit:
            break
    return items


_SEARCH_STOP = {
    "the", "and", "for", "with", "from", "what", "how", "про", "для", "как",
    "что", "где", "когда", "найти", "поищи", "поиск", "это", "или", "из", "на",
    "в", "и", "а", "о", "об", "к", "до", "по", "же", "ли", "не",
}


def _search_terms(value: str) -> list[str]:
    return [x for x in re.findall(r"[^\W_]{3,}", (value or "").lower(), re.UNICODE)
            if x not in _SEARCH_STOP]


def _relevant_search_items(query: str, items: list[dict]) -> list[dict]:
    """Отсечь случайную выдачу провайдера/страницы ошибки."""
    terms = _search_terms(query)
    if not terms:
        return items
    need = 1 if len(terms) == 1 else min(len(terms), max(2, (len(terms) + 1) // 2))
    scored = []
    for index, item in enumerate(items):
        hay = " ".join(str(item.get(k) or "") for k in ("title", "snippet", "url"))
        words = set(_search_terms(hay))
        hits = sum(1 for term in set(terms) if term in words or any(
            len(term) >= 5 and (term in word or word in term) for word in words))
        if hits >= need:
            scored.append((hits, -index, item))
    scored.sort(reverse=True, key=lambda row: (row[0], row[1]))
    return [item for _, _, item in scored]


def t_web_search(query: str, limit: int = 5) -> ToolResult:
    """Поиск в интернете с несколькими реальными провайдерами.

    Не называем DuckDuckGo единственным источником: он периодически отвечает
    антибот-проверкой, из-за чего старый парсер честно возвращал «ничего».
    Сначала используем Bing RSS, затем HTML, затем DDG; если все отказали,
    возвращаем настоящую причину, а не выдуманный результат.
    """
    query = (query or "").strip()
    if not query:
        return ToolResult(False, "Нужен поисковый запрос")
    try:
        lim = max(1, min(int(limit or 5), 10))
    except (TypeError, ValueError):
        lim = 5
    errors: list[str] = []
    for provider, fn in (("Bing RSS", _search_bing_rss),
                         ("Bing HTML", _search_bing_html),
                         ("DuckDuckGo", _search_ddg_html)):
        try:
            raw_items = fn(query, lim)
            items = _relevant_search_items(query, raw_items)
            if items:
                lines = []
                for i, item in enumerate(items, 1):
                    lines.append(f"{i}. {item['title']}\n   {item['url']}")
                    if item.get("snippet"):
                        lines.append(f"   {item['snippet'][:500]}")
                return ToolResult(True, "\n".join(lines),
                                  {"count": len(items), "provider": provider,
                                   "query": query, "relevance_checked": True,
                                   "results": [{"title": str(item.get("title") or "")[:300],
                                                "url": str(item.get("url") or "")[:1000],
                                                "snippet": str(item.get("snippet") or "")[:500]}
                                               for item in items]})
            errors.append(f"{provider}: {'выдача не соответствует запросу' if raw_items else 'результатов нет'}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{provider}: {type(e).__name__}: {e}")
    return ToolResult(False, "Поиск не удался. Проверены Bing RSS, Bing HTML и "
                             "DuckDuckGo. " + " | ".join(errors) +
                             ". Проверьте интернет в разделе «Сеть».",
                      {"provider": "none", "providers_checked": ["Bing RSS", "Bing HTML", "DuckDuckGo"],
                       "query": query, "errors": errors, "relevance_checked": True})


# ── картинки ────────────────────────────────────────────────────────────────
def t_analyze_image(path: str, question: str = "Что на этом изображении?") -> ToolResult:
    """OCR + optional vision-анализ изображения.

    Tesseract остаётся базовым локальным путём. Vision не включается только
    потому, что настроен удалённый чат: человеку нужно отдельно разрешить
    отправку изображения на внешний vision-backend.
    """
    ah = _agent_home()
    if ah is not None:
        prep = _confined_read_prep(ah, path)
        if prep["error"] is not None:
            exc = prep["error"]
            if exc.reason == "not_found":
                return ToolResult(False, f"Нет такого файла: {prep['rel'] or path}",
                                  _agent_home_meta("not_found", prep["rel"]))
            return ToolResult(False, _agent_home_text(exc, "Анализ"),
                              _agent_home_meta(exc.reason, exc.detail))
        if prep["cls"]:
            return _class_read_denied(prep["cls"])
        p = prep["target"]  # op-time verified; engine body below unchanged
    else:
        p = Path(path).expanduser()
        denied = _read_guard(p)
        if denied is not None:
            return denied
        if not p.exists():
            return ToolResult(False, f"Нет такого файла: {p}")
    try:
        size = _human(p.stat().st_size)
        fmt = _cmd_text(["file", "-b", str(p)]) or p.suffix
    except OSError as e:
        return ToolResult(False, f"Не удалось прочитать: {e}")

    from . import files as filemod, ocr as ocrmod
    ocr_result = filemod.ocr_for(p) if p.suffix.lower() in filemod.IMAGE_EXT else None
    ocr_text = str((ocr_result or {}).get("text") or "")
    lines = [f"Файл: {p}", f"  размер: {size}", f"  формат: {fmt}"]
    meta: dict[str, Any] = {"path": str(p), "ocr": bool(ocr_text),
                             "ocr_status": (ocr_result or {}).get("status"),
                             "ocr_result": {k: v for k, v in (ocr_result or {}).items() if k != "text"}}
    if ocr_text:
        lines.append("Распознанный текст:\n" + ocr_text[:6000])
    else:
        lines.append("Текст на изображении распознать не удалось.")
        lines.append(ocrmod.user_note(ocr_result or {"status": "missing_backend"}))

    # Optional external vision is an explicit, separate switch in config.
    try:
        from . import backends
        if backends.vision_active():
            vision = backends.describe_image(p, question or "Что на этом изображении?")
            if vision.get("ok") and vision.get("text"):
                lines.append("Описание vision-модели:\n" + str(vision["text"])[:6000])
                meta["vision"] = True
                meta["vision_backend"] = vision.get("backend", "remote")
            else:
                lines.append("Vision-backend включён, но не вернул описание: " +
                             str(vision.get("reason") or "неизвестная ошибка"))
                meta["vision"] = False
        else:
            lines.append("Локальная текстовая модель не видит изображение. "
                         "Vision-backend не включён; это отдельное разрешение на отправку картинки.")
            meta["vision"] = False
    except Exception as exc:  # noqa: BLE001
        lines.append("Vision-backend недоступен: " + str(exc)[:300])
        meta["vision"] = False

    return ToolResult(bool(ocr_text or meta.get("vision")), "\n".join(lines), meta)


# ── память между сессиями ───────────────────────────────────────────────────
def t_remember(text: str) -> ToolResult:
    """Запомнить факт навсегда (между сессиями)."""
    from . import memory
    ok, msg = memory.remember(text, source="человек")
    return ToolResult(ok, msg)


def t_forget(text: str) -> ToolResult:
    """Забыть факт."""
    from . import memory
    ok, msg = memory.forget(text)
    return ToolResult(ok, msg)


def t_task(text: str, done: bool = False) -> ToolResult:
    """Записать задачу или отметить её выполненной."""
    # R-F11-1: done is typed Boolean; strings/numbers are refused (not coerced).
    if not isinstance(done, bool):
        return ToolResult(
            False,
            "done должен быть Boolean true/false; строки и числа не принимаются.",
            {"denied": True, "reason": "typed_arg_invalid"},
        )
    from . import memory
    ok, msg = memory.task_done(text) if done else memory.task_add(text)
    return ToolResult(ok, msg)


def t_recall(query: str = "") -> ToolResult:
    """Показать, что система помнит. Без запроса — всё."""
    from . import memory
    f = memory.facts()
    if query:
        q = query.lower()
        f = [x for x in f if q in x.lower()]
    tk = memory.tasks_open()
    parts = []
    if f:
        parts.append("Помню:\n" + "\n".join("  " + x for x in f))
    if tk:
        parts.append("Открытые задачи:\n" + "\n".join("  " + x for x in tk))
    if not parts:
        return ToolResult(True, "Память пока пуста.")
    return ToolResult(True, "\n\n".join(parts))


# ── планировщик ─────────────────────────────────────────────────────────────
def t_schedule(prompt: str, when: str, title: str = "") -> ToolResult:
    """Создать задачу, которая выполнится сама в указанное время."""
    from . import scheduler
    try:
        task = scheduler.add(prompt, when, title)
    except ValueError as e:
        return ToolResult(False, str(e))
    nxt = scheduler.next_run(task["rule"])
    return ToolResult(
        True,
        f"Задача создана: «{task['title']}»\n"
        f"Когда: {scheduler.describe(task['rule'])}"
        + (f" (первый запуск: {nxt.strftime('%d.%m %H:%M')})" if nxt else "")
        + "\nОна выполнится сама, пока компьютер включён. Человек увидит "
          "результат в уведомлениях.",
        {"id": task["id"]},
    )


def t_schedule_list() -> ToolResult:
    """Показать все запланированные задачи."""
    from . import scheduler
    tasks = scheduler.list_tasks()
    if not tasks:
        return ToolResult(True, "Запланированных задач нет.")
    rows = []
    for t in tasks:
        mark = "✓" if t["enabled"] else "✕"
        rows.append(f"  {mark} [{t['id']}] {t['title']}\n"
                    f"      {t['human']} | следующий: {t['next']}"
                    + (f" | последний: {t['last_status']}" if t["last_status"] else "")
                    + (f" | job: {t['last_job_id']}" if t.get("last_job_id") else ""))
    return ToolResult(True, "Задачи:\n" + "\n".join(rows), {"count": len(tasks)})


def t_schedule_remove(task_id: str) -> ToolResult:
    """Удалить задачупланировщика по её id."""
    from . import scheduler
    ok, msg = scheduler.remove(task_id)
    return ToolResult(ok, msg)


# ── инструменты: железо ─────────────────────────────────────────────────────
def t_hardware(action: str, target: str = "", value: str = "") -> ToolResult:
    """
    Один вход на всё железо: батарея, сеть, звук, яркость, питание, диски.

    Почему один инструмент, а не шесть: у модели 1.5–3B мало контекста, и
    каждая лишняя схема вызова — это токены, которые она тратит на
    вспоминание имён. С одинаковой формой (action, target, value) она
    ошибается заметно реже: меняется только слово действия.

    Уровень доступа проверяется здесь, в коде, по таблице ACTION_LEVEL.
    Модель может попросить что угодно — получит отказ с объяснением.
    """
    from . import hardware as hw

    act = (action or "").strip().lower()
    if not act:
        return ToolResult(False, "Не сказано, что делать с железом. Доступно: "
                                 + hw.ACTIONS_HELP)

    need = hw.ACTION_LEVEL.get(act)
    if need is None:
        return ToolResult(False, f"Неизвестное действие «{act}». Доступно: "
                                 + hw.ACTIONS_HELP)

    lvl = current_level()
    if not level_allows(lvl, need):
        return ToolResult(False,
            f"«{act}» требует уровня «{LEVEL_NAMES[need]}», а сейчас стоит "
            f"«{LEVEL_NAMES[lvl]}». Человек может поднять уровень в настройках "
            f"или разрешить это отдельно. Пока — не выполняю.")

    def num(default: int = 0) -> int:
        m = re.search(r"-?\d+", str(value))
        if not m:
            raise Denied(f"Для «{act}» нужно число, а пришло «{value}»", need=need)
        return int(m.group())

    try:
        if act == "status":
            r = hw.status()
        elif act == "gpu_info":
            r = hw.gpu_info()
        elif act == "gpu_usage":
            r = hw.gpu_usage()
        elif act == "battery":
            r = hw.battery()
        elif act == "network":
            r = hw.network_status()
        elif act == "wifi_list":
            r = hw.wifi_list()
        elif act == "wifi_on":
            r = hw.wifi_on()
        elif act == "wifi_off":
            r = hw.wifi_off()
        elif act == "wifi_connect":
            r = hw.wifi_connect(target, value)
        elif act == "volume_get":
            r = hw.volume_get()
        elif act == "volume_set":
            r = hw.volume_set(num())
        elif act == "mute":
            r = hw.volume_mute(True)
        elif act == "unmute":
            r = hw.volume_mute(False)
        elif act == "brightness_get":
            r = hw.brightness_get()
        elif act == "brightness_set":
            r = hw.brightness_set(num())
        elif act == "usb":
            r = hw.usb_devices()
        elif act == "storage":
            r = hw.storage_devices()
        elif act == "disks":
            r = hw.disks()
        else:                      # suspend | reboot | poweroff
            r = hw.power_action(act)
    except Denied as d:
        return ToolResult(False, str(d))
    except ValueError as e:
        return ToolResult(False, str(e))

    return ToolResult(r.ok, r.text, r.meta)


def t_mount_storage(device: str) -> ToolResult:
    """Подключить обнаруженный раздел флешки; форматирование запрещено."""
    from . import hardware
    r = hardware.mount_storage(device)
    return ToolResult(r.ok, r.text, r.meta)


def t_media_search(query: str, path: str = "", limit: int = 8) -> ToolResult:
    """Найти локальные видео по названию на разрешённых media-root."""
    from . import media
    try:
        result = media.search_videos(query, path, limit)
    except ValueError as exc:
        return ToolResult(False, str(exc))
    files = result.get("files") or []
    if not files:
        return ToolResult(True, f"Локальное видео «{query}» не найдено.",
                          {"provider": "local storage", "count": 0,
                           "scanned": result.get("scanned", 0)})
    lines = [f"Найдено локальных видео: {len(files)}"]
    for index, item in enumerate(files, 1):
        lines.append(f"{index}. {item.get('name', 'без имени')} "
                     f"({item.get('size', 0)} байт; media_id={item.get('media_id', '')})")
    if result.get("truncated"):
        lines.append("Поиск ограничен безопасным лимитом; уточните название или папку.")
    return ToolResult(True, "\n".join(lines), {
        "provider": "local storage", "count": len(files),
        "results": files, "truncated": bool(result.get("truncated")),
    })


def t_media_open(media_id: str = "", path: str = "") -> ToolResult:
    """Открыть найденное локальное видео в безопасном встроенном плеере."""
    from . import media
    try:
        result = media.open_media(media_id=media_id, path=path)
    except ValueError as exc:
        return ToolResult(False, str(exc))
    return ToolResult(True, f"Открываю локальное видео: {result['name']}", {
        "provider": "local storage", "media": result,
        "media_id": result["media_id"],
    })


def t_media_online_search(query: str, limit: int = 6) -> ToolResult:
    """Найти известные online-провайдеры через общий web_search."""
    query = (query or "").strip()
    if not query:
        return ToolResult(False, "Нужно название фильма или сериала")
    try:
        lim = max(1, min(int(limit or 6), 8))
    except (TypeError, ValueError):
        lim = 6
    # Поиск остаётся единым: provider/relevance/error приходят из web_search.
    # Не добавляем обязательные слова к запросу: relevance-gate должен оценивать
    # именно название фильма, иначе короткий title теряется среди служебных слов.
    base = t_web_search(query, max(lim, 6))
    if not base.ok:
        return ToolResult(False, base.text, {**(base.meta or {}), "movie_query": query})
    from . import online_media
    sources = online_media.filter_results((base.meta or {}).get("results") or [], query, lim)
    if not sources:
        return ToolResult(True,
                          f"Для «{query}» не найдено ссылок на известные видеосервисы. "
                          "Не открываю случайные сайты.",
                          {"provider": base.meta.get("provider", "none"),
                           "count": 0, "movie_query": query,
                           "relevance_checked": True})
    lines = [f"Известные источники для «{query}»: для открытия потребуется подтверждение."]
    for index, item in enumerate(sources, 1):
        kind = "каталог" if item.get("catalog_only") else "сервис"
        lines.append(f"{index}. {item['title']} — {item['provider']} ({kind})\n   {item['url']}")
    return ToolResult(True, "\n".join(lines), {
        "provider": base.meta.get("provider", "unknown"),
        "count": len(sources), "movie_query": query,
        "sources": sources, "relevance_checked": True,
        "availability_note": "Доступность зависит от страны, подписки и аккаунта.",
    })


def t_media_online_open(url: str, title: str = "", provider: str = "") -> ToolResult:
    """Подготовить открытие известного online-сервиса после approval-gate."""
    from . import online_media
    try:
        info = online_media.open_source(url, title, provider)
    except ValueError as exc:
        return ToolResult(False, str(exc))
    return ToolResult(True,
                      f"Источник проверен: {info['provider']}. Нажмите «Открыть источник».",
                      {"provider": info["provider"], "online_media": info,
                       "requires_confirmation": True})


def t_music_search(query: str, path: str = "", limit: int = 8) -> ToolResult:
    """Найти локальную музыку по названию в разрешённых папках и накопителях."""
    from . import music
    try:
        result = music.search_music(query, path, limit)
    except ValueError as exc:
        return ToolResult(False, str(exc))
    files = result.get("files") or []
    if not files:
        return ToolResult(True, f"Локальная музыка «{query}» не найдена.",
                          {"provider": "local storage", "count": 0,
                           "scanned": result.get("scanned", 0)})
    lines = [f"Найдено музыкальных файлов: {len(files)}"]
    for index, item in enumerate(files, 1):
        lines.append(f"{index}. {item.get('name', 'без имени')} "
                     f"({item.get('size', 0)} байт; music_id={item.get('music_id', '')})")
    if result.get("truncated"):
        lines.append("Поиск ограничен безопасным лимитом; уточните название или папку.")
    return ToolResult(True, "\\n".join(lines), {
        "provider": "local storage", "count": len(files),
        "results": files, "truncated": bool(result.get("truncated")),
    })


def t_music_open(music_id: str = "", path: str = "") -> ToolResult:
    """Открыть найденный локальный аудиофайл во встроенном плеере."""
    from . import music
    try:
        result = music.open_music(music_id=music_id, path=path)
    except ValueError as exc:
        return ToolResult(False, str(exc))
    return ToolResult(True, f"Открываю локальную музыку: {result['name']}", {
        "provider": "local storage", "music": result,
        "music_id": result["music_id"],
    })


def t_music_online_search(query: str, limit: int = 6) -> ToolResult:
    """Найти официальные online-источники музыки через web_search."""
    query = (query or "").strip()
    if not query:
        return ToolResult(False, "Нужно название трека, исполнителя или альбома")
    try:
        lim = max(1, min(int(limit or 6), 8))
    except (TypeError, ValueError):
        lim = 6
    base = t_web_search(query, max(lim, 6))
    if not base.ok:
        return ToolResult(False, base.text, {**(base.meta or {}), "music_query": query})
    from . import online_music
    sources = online_music.filter_results((base.meta or {}).get("results") or [], query, lim)
    if not sources:
        return ToolResult(True,
                          f"Для «{query}» не найдено ссылок на разрешённые музыкальные сервисы. "
                          "Случайные и пиратские сайты не открываются.",
                          {"provider": base.meta.get("provider", "none"), "count": 0,
                           "music_query": query, "relevance_checked": True})
    lines = [f"Официальные источники для «{query}»: для открытия потребуется подтверждение."]
    for index, item in enumerate(sources, 1):
        kind = "каталог" if item.get("catalog_only") else "сервис"
        lines.append(f"{index}. {item['title']} — {item['provider']} ({kind})\\n   {item['url']}")
    return ToolResult(True, "\\n".join(lines), {
        "provider": base.meta.get("provider", "unknown"), "count": len(sources),
        "music_query": query, "sources": sources, "media_kind": "music", "relevance_checked": True,
        "availability_note": "Доступность зависит от страны, лицензии, подписки и аккаунта.",
        "download_allowed": False, "drm_bypass": False,
    })


def t_music_online_open(url: str, title: str = "", provider: str = "") -> ToolResult:
    """Подготовить открытие официального music-source после approval."""
    from . import online_music
    try:
        info = online_music.open_source(url, title, provider)
    except ValueError as exc:
        return ToolResult(False, str(exc))
    return ToolResult(True,
                      f"Источник проверен: {info['provider']}. Нажмите «Открыть источник».",
                      {"provider": info["provider"], "online_music": info,
                       "requires_confirmation": True, "download_allowed": False,
                       "drm_bypass": False})


def t_generate_image(prompt: str, negative_prompt: str = "", width: int = 512,
                     height: int = 512, steps: int = 20, backend: str = "") -> ToolResult:
    """Создать durable image-generation job и выбрать доступный backend."""
    from . import imagegen
    try:
        selected = imagegen.select_backend(backend or "")
    except ValueError as exc:
        return ToolResult(False, str(exc))
    if not selected.get("ok"):
        return ToolResult(False, selected.get("reason", "Нет доступного image-backend."),
                          {"image_generation": selected})
    try:
        queued = imagegen.enqueue_generation(
            prompt=prompt, negative_prompt=negative_prompt, width=width,
            height=height, steps=steps, backend=selected["backend"],
        )
    except (ValueError, Exception) as exc:  # noqa: BLE001 — превращаем ошибку в ToolResult
        return ToolResult(False, f"Не удалось поставить генерацию в durable queue: {exc}")
    job = queued.get("job") or {}
    job_id = str(job.get("id") or "")
    return ToolResult(True,
                      f"Генерация поставлена в долговечную очередь: {job_id}. "
                      f"Backend: {selected['backend']}. Результат появится здесь после проверки файла.",
                      {"image_generation": {"job_id": job_id, "backend": selected["backend"],
                                             "status": job.get("status", "queued"),
                                             "image_url": f"/api/imagegen/jobs/{job_id}/image",
                                             "deduplicated": bool(queued.get("deduplicated"))},
                       "job_id": job_id, "provider": selected["backend"]})


def t_image_backend_status() -> ToolResult:
    """Показать доступность локального и явно включённого remote image-backend."""
    from . import imagegen
    status = imagegen.status()
    lines = ["Image backends:"]
    for name, info in (status.get("backends") or {}).items():
        lines.append(f"  {name}: {'доступен' if info.get('available') else 'недоступен'}"
                     + (f" — {info.get('reason')}" if info.get('reason') else ""))
    return ToolResult(True, "\\n".join(lines), status)


def t_image_model_install(model_id: str) -> ToolResult:
    """Создать заявку на тяжёлую image-модель; скачивание не начинается само."""
    from . import imagegen
    try:
        result = imagegen.request_model_install(model_id)
    except ValueError as exc:
        return ToolResult(False, str(exc))
    return ToolResult(bool(result.get("ok")), result.get("message", ""), result)


def t_registration_start(url: str, site_name: str = "", display_name: str = "") -> ToolResult:
    """Создать черновик регистрации; пароль и финальная отправка всегда ручные."""
    from . import registration
    try:
        row = registration.start(url, site_name, display_name)
    except ValueError as exc:
        return ToolResult(False, str(exc))
    return ToolResult(True,
                      f"Создан черновик регистрации на {row['domain']}. "
                      "Email, пароль, CAPTCHA, 2FA и финальную отправку выполняет человек.",
                      {"registration": row, "manual_only": True,
                       "requires_user_steps": row["requires_user_steps"]})


def t_registration_list() -> ToolResult:
    from . import registration
    rows = registration.list_rows()
    if not rows:
        return ToolResult(True, "Черновиков регистрации нет.", {"count": 0})
    lines = ["Черновики регистрации:"]
    for row in rows[:20]:
        lines.append(f"  [{row['id']}] {row['site_name']} · {row['domain']} · {row['state']}")
    return ToolResult(True, "\n".join(lines), {"count": len(rows), "registrations": rows[:20]})


def t_registration_open(reg_id: str) -> ToolResult:
    """Подготовить открытие черновика после отдельного approval."""
    from . import registration
    try:
        row = registration.open_draft(reg_id)
    except ValueError as exc:
        return ToolResult(False, str(exc))
    return ToolResult(True,
                      f"Площадка проверена: {row['domain']}. Нажмите «Открыть сайт».",
                      {"registration": row, "manual_only": True,
                       "requires_confirmation": True})


def t_registration_cancel(reg_id: str) -> ToolResult:
    from . import registration
    try:
        row = registration.cancel(reg_id)
    except ValueError as exc:
        return ToolResult(False, str(exc))
    return ToolResult(True, f"Черновик {reg_id} отменён.", row)


# ── системное обслуживание с подтверждением ─────────────────────────────────
def _system_edit_roots() -> list[Path]:
    """Разрешённые деревья для управляемой правки, не весь корень диска."""
    from . import config
    module = Path(__file__).resolve().parent
    roots = [module, module.parent]
    for system_root in (Path("/etc/sparkos"), Path("/etc/modprobe.d")):
        if system_root.is_dir():
            roots.append(system_root)
    extra = config.load_config().get("system_edit_roots") or []
    for value in extra:
        try:
            roots.append(Path(str(value)).expanduser())
        except (TypeError, OSError, ValueError):
            continue
    out: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        try:
            root = root.resolve()
        except OSError:
            continue
        if root not in seen and root.exists():
            seen.add(root)
            out.append(root)
    return out


def _inside_any(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False
    return any(resolved == root or root in resolved.parents for root in roots)


def _safe_service_name(value: str) -> str | None:
    name = (value or "").strip()
    return name if re.fullmatch(r"[A-Za-z0-9_.@:-]{1,96}", name) else None


def _admin_result(action: str, payload: dict, timeout: float = 120) -> ToolResult:
    try:
        result = admin_gate.run_root(action, payload, timeout=timeout)
    except (admin_gate.AdminRequired, admin_gate.AdminError) as exc:
        return ToolResult(False, str(exc), {"denied": True, "admin_required": True})
    text = str(result.get("text") or result.get("error") or
               result.get("stdout") or result.get("stderr") or "")
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    meta = {**meta, "returncode": result.get("returncode")}
    return ToolResult(bool(result.get("ok")), text[-4000:], meta)


def _run_system_file_transaction(request: dict[str, Any]) -> ToolResult:
    """Delegate to the existing SHA/backup transaction via the one root helper."""
    return _admin_result("file.transaction", request, timeout=90)


def _write_transaction_request(path: Path, content: str, expected_sha256: str = "", *,
                               driver_config: bool = False) -> tuple[dict | None, ToolResult | None]:
    """Build a file-write root request without performing any side effect."""
    from . import config
    try:
        candidate = Path(path).expanduser()
        if driver_config:
            candidate = Path(os.path.abspath(candidate))
            modprobe_root = Path("/etc/modprobe.d")
            if candidate == modprobe_root or modprobe_root not in candidate.parents:
                return None, ToolResult(False,
                    "Конфигурацию драйвера можно менять только в /etc/modprobe.d.",
                    {"denied": True})
        roots = _system_edit_roots()
        if not _inside_any(candidate, roots):
            return None, ToolResult(False,
                "Правка разрешена только внутри исходников SparkOS, /etc/sparkos "
                "или /etc/modprobe.d. Произвольный / не редактируется.",
                {"denied": True})
        target = Path(os.path.abspath(candidate))
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        return None, ToolResult(False, f"Некорректный путь файла: {exc}", {"denied": True})
    return {
        "action": "write", "target": str(target),
        "data_dir": str(config.DATA_DIR), "content": content,
        "expected_sha256": (expected_sha256 or "").strip().lower(),
    }, None


def _backup_and_write(path: Path, content: str, expected_sha256: str = "", *,
                      driver_config: bool = False) -> ToolResult:
    request, error = _write_transaction_request(
        path, content, expected_sha256, driver_config=driver_config)
    if error is not None:
        return error
    return _run_system_file_transaction(request or {})


def _restore_transaction_request(path: Path, backup: str,
                                 expected_sha256: str = "") -> tuple[dict | None, ToolResult | None]:
    """Build a restore root request without performing any side effect."""
    from . import config
    try:
        target = Path(os.path.abspath(Path(path).expanduser()))
        if not _inside_any(target, _system_edit_roots()):
            return None, ToolResult(False,
                "Откат разрешён только для файлов SparkOS, /etc/sparkos или /etc/modprobe.d.",
                {"denied": True})
        backup_path = str(Path(backup).expanduser())
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        return None, ToolResult(False, f"Некорректный путь отката: {exc}", {"denied": True})
    return {
        "action": "restore", "target": str(target),
        "data_dir": str(config.DATA_DIR), "backup": backup_path,
        "expected_sha256": (expected_sha256 or "").strip().lower(),
    }, None


def _restore_backup(path: Path, backup: str, expected_sha256: str = "") -> ToolResult:
    request, error = _restore_transaction_request(path, backup, expected_sha256)
    if error is not None:
        return error
    return _run_system_file_transaction(request or {})


SYSTEM_ADMIN_PACKAGES = frozenset({
    "x11-xkb-utils", "tesseract-ocr", "tesseract-ocr-rus",
    "poppler-utils", "ffmpeg", "git",
})


def t_system_admin(action: str, path: str = "", content: str = "",
                   expected_sha256: str = "", service: str = "",
                   package: str = "", backup: str = "") -> ToolResult:
    """Ограниченное обслуживание SparkOS/драйверов.

    Это не скрытый root-shell. Инструмент появляется только на уровне
    «Система с подтверждением», а каждый его вызов всё равно останавливается
    approval-gate. Внутри есть только инспекция драйвера, сервисы, пакеты и
    правка файлов SparkOS с SHA-предусловием и резервной копией.
    """
    act = (action or "").strip().lower()
    if act == "driver_info":
        from . import hardware
        rows = hardware.gpu_info()
        lspci = _cmd_text(["lspci", "-k"]) if shutil.which("lspci") else "lspci не установлен"
        return ToolResult(rows.ok, rows.text + "\n\nСвязи PCI/драйверов:\n" + lspci,
                          {"driver_info": True})
    if act in {"service_status", "service_start", "service_stop", "service_restart"}:
        name = _safe_service_name(service)
        if not name:
            return ToolResult(False, "Нужно имя systemd-сервиса без пробелов и shell-символов.")
        verb = act.removeprefix("service_")
        if not shutil.which("systemctl"):
            return ToolResult(False, "systemctl не найден — это не systemd-система.")
        if verb == "status":
            return ToolResult(True, _cmd_text(["systemctl", "status", "--no-pager", name]),
                              {"read_only": True})
        if name not in {"sparkos", "sparkos-session"}:
            return ToolResult(False, "Изменять можно только сервисы sparkos и sparkos-session.",
                              {"denied": True})
        return _admin_result("service." + verb, {"service": name}, timeout=120)
    if act == "install_package":
        name = (package or "").strip()
        if name not in SYSTEM_ADMIN_PACKAGES:
            return ToolResult(False, "Пакет вне фиксированного allowlist.", {"denied": True})
        return _admin_result("package.install", {"package": name}, timeout=600)
    if act in {"patch_sparkos", "patch_driver_config"}:
        target = Path(path).expanduser()
        if act == "patch_driver_config":
            try:
                target = Path(os.path.abspath(target))
            except (OSError, TypeError, ValueError):
                return ToolResult(False, "Некорректный путь файла драйвера.")
            modprobe_root = Path("/etc/modprobe.d")
            if target == modprobe_root or modprobe_root not in target.parents:
                return ToolResult(False, "Конфигурацию драйвера можно менять только в /etc/modprobe.d.")
        return _backup_and_write(target, content, expected_sha256,
                                 driver_config=act == "patch_driver_config")
    if act == "rollback_sparkos":
        return _restore_backup(Path(path), backup, expected_sha256)
    return ToolResult(False,
        "Неизвестное системное действие. Доступны: driver_info, service_status, "
        "service_start, service_stop, service_restart, install_package, "
        "patch_sparkos, patch_driver_config, rollback_sparkos.")


def root_request_for_isolated_call(name: str, args: dict) -> tuple[str, dict, float] | None:
    """Derive the only root request permitted for an approved isolated call.

    This is a pure parent-side allowlist/derivation boundary.  It never calls
    ``tool.run()`` or ``admin_gate.run_root()`` and returns ``None`` for tools
    with no approved root operation.
    """
    requested = str(name or "").strip()
    canonical = TOOL_ALIASES.get(requested.lower(), requested)
    tool = REGISTRY.get(canonical)
    if tool is None or not isinstance(args, dict):
        raise ValueError("approved tool is not registered")
    allowed = set(tool.args) | {"self"}
    clean = {key: value for key, value in args.items() if key in allowed}

    def text(key: str) -> str:
        value = clean.get(key, "")
        if not isinstance(value, str):
            raise ValueError(f"approved argument {key} must be a string")
        return value

    if canonical == "system_admin":
        act = text("action").strip().lower()
        if act in {"service_start", "service_stop", "service_restart"}:
            service = _safe_service_name(text("service"))
            if not service or service not in {"sparkos", "sparkos-session"}:
                raise ValueError("service вне isolated root allowlist")
            verb = act.removeprefix("service_")
            return "service." + verb, {"service": service}, 120.0
        if act == "install_package":
            package = text("package").strip()
            if package not in SYSTEM_ADMIN_PACKAGES:
                raise ValueError("package вне isolated root allowlist")
            return "package.install", {"package": package}, 600.0
        if act in {"patch_sparkos", "patch_driver_config"}:
            request, error = _write_transaction_request(
                Path(text("path")),
                text("content"),
                text("expected_sha256"),
                driver_config=act == "patch_driver_config")
            if error is not None:
                raise ValueError(error.text)
            return "file.transaction", request or {}, 90.0
        if act == "rollback_sparkos":
            request, error = _restore_transaction_request(
                Path(text("path")),
                text("backup"),
                text("expected_sha256"))
            if error is not None:
                raise ValueError(error.text)
            return "file.transaction", request or {}, 90.0
        return None
    if canonical == "hardware":
        act = text("action").strip().lower()
        if act in {"suspend", "reboot", "poweroff"}:
            return "system." + act, {}, 30.0
        return None
    if canonical == "mount_storage":
        device = text("device").strip()
        if not re.fullmatch(r"/dev/(sd[a-z][0-9]+|mmcblk[0-9]+p[0-9]+|nvme[0-9]+n[0-9]+p[0-9]+)",
                            device):
            raise ValueError("device вне isolated root allowlist")
        return "storage.mount", {"device": device}, 60.0
    return None


# ── установка инструментов ──────────────────────────────────────────────────
# Что модель может попросить поставить. Список закрытый: выдумать «пакет»
# и выполнить его как команду она не может — только выбрать из этого.
INSTALLABLE: dict[str, dict[str, Any]] = {
    "python-docx": {
        "what": "Создание документов .docx (Word)",
        "kind": "pip", "name": "python-docx", "size": "~0.3 МБ",
        "why": "Без него документы можно делать только как .md/.txt",
    },
    "openpyxl": {
        "what": "Расширенное оформление таблиц .xlsx (Excel)",
        "kind": "pip", "name": "openpyxl", "size": "~0.3 МБ",
        "why": "Базовое создание .xlsx уже встроено; пакет нужен для сложного оформления",
    },
    "python-pptx": {
        "what": "Создание презентаций .pptx",
        "kind": "pip", "name": "python-pptx", "size": "~1 МБ",
        "why": "Чтение уже есть; нет — только создания презентаций",
    },
    "pypdf": {
        "what": "Чтение PDF",
        "kind": "pip", "name": "pypdf", "size": "~0.3 МБ",
        "why": "Без него PDF читается как мусор",
    },
    "pillow": {
        "what": "Работа с изображениями (размер, обрезка, конвертация)",
        "kind": "pip", "name": "Pillow", "size": "~3 МБ",
        "why": "Нужен для конвертации и подготовки картинок",
    },
    "tesseract-ocr": {
        "what": "Распознавание текста на изображениях",
        "kind": "apt", "name": "tesseract-ocr", "size": "~5 МБ",
        "why": "Без него картинку прочитать нельзя вообще",
    },
    "tesseract-ocr-rus": {
        "what": "Русский язык для распознавания текста",
        "kind": "apt", "name": "tesseract-ocr-rus", "size": "~2 МБ",
        "why": "Иначе русский текст на картинках не читается",
    },
    "poppler-utils": {
        "what": "Утилиты PDF (превратить страницы в картинки)",
        "kind": "apt", "name": "poppler-utils", "size": "~1 МБ",
        "why": "Нужны, чтобы читать PDF-сканы через распознавание",
    },
    "ffmpeg": {
        "what": "Аудио и видео",
        "kind": "apt", "name": "ffmpeg", "size": "~40 МБ",
        "why": "Нужен для звука и видео",
    },
    "git": {
        "what": "Система контроля версий",
        "kind": "apt", "name": "git", "size": "~30 МБ",
        "why": "Нужен, чтобы работать с репозиториями",
    },
}


def t_request_install(package: str, reason: str = "") -> ToolResult:
    """
    Попросить человека разрешить установку. НИЧЕГО не устанавливает само:
    создаёт заявку, которую человек видит в интерфейсе и одобряет кнопкой.
    """
    key = (package or "").strip().lower()
    if key not in INSTALLABLE:
        return ToolResult(
            False,
            f"«{package}» нет в списке разрешённых к установке.\n"
            "Можно просить только: " + ", ".join(sorted(INSTALLABLE)) +
            "\nЕсли нужно что-то другое — скажи человеку словами, пусть решит сам.",
        )
    req = {
        "id": f"req-{int(time.time() * 1000)}",
        "package": key,
        "reason": (reason or "")[:500],
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "status": "pending",
    }
    from . import config
    path = config.DATA_DIR / "install_requests.json"
    data = []
    if path.exists():
        try:
            data = json.loads(path.read_text("utf-8"))
        except json.JSONDecodeError:
            data = []
    data.append(req)
    path.write_text(json.dumps(data[-50:], ensure_ascii=False, indent=1), "utf-8")
    info = INSTALLABLE[key]
    return ToolResult(
        True,
        f"Заявка создана: {info['what']} ({info['size']}).\n"
        f"Причина: {reason or 'не указана'}\n"
        "Установка НЕ начата — человек должен одобрить её в интерфейсе. "
        "Скажи ему об этом прямо и подожди.",
        {"request_id": req["id"], "package": key},
    )


def install_request_list() -> list[dict]:
    from . import config
    path = config.DATA_DIR / "install_requests.json"
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text("utf-8"))
    except json.JSONDecodeError:
        return []


def install_approve(request_id: str) -> ToolResult:
    """Execute a fixed-registry request only after human + admin confirmation."""
    from . import config
    try:
        admin_gate.require_admin()
    except admin_gate.AdminRequired as exc:
        return ToolResult(False, str(exc), {"denied": True, "admin_required": True})
    path = config.DATA_DIR / "install_requests.json"
    data = install_request_list()
    req = next((r for r in data if r.get("id") == request_id), None)
    if not req:
        return ToolResult(False, "Заявка не найдена")
    if req.get("status") != "pending":
        return ToolResult(False, f"Заявка уже {req.get('status')}")
    key = req.get("package", "")
    info = INSTALLABLE.get(key)
    if not info:
        return ToolResult(False, f"Пакет {key} неизвестен")
    try:
        if info["kind"] == "pip":
            executable = Path(config.DATA_DIR).parent / "venv" / "bin" / "python"
            if not executable.exists():
                executable = Path(sys.executable)
            cmd = [str(executable), "-m", "pip", "install", "--user", "--quiet", info["name"]]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        else:
            result = admin_gate.run_root("package.install", {"package": info["name"]}, timeout=600)
            proc = subprocess.CompletedProcess(
                [], int(result.get("returncode") or 0), str(result.get("stdout") or ""),
                str(result.get("stderr") or result.get("error") or ""))
    except (OSError, subprocess.SubprocessError, admin_gate.AdminError) as exc:
        return ToolResult(False, f"Не удалось запустить установку: {exc}")
    req["status"] = "installed" if proc.returncode == 0 else "failed"
    req["output"] = ((proc.stdout or "") + (proc.stderr or ""))[-2000:]
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(data[-50:], ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, path)
    if proc.returncode == 0:
        return ToolResult(True, f"Установлено: {info['what']}")
    return ToolResult(False, f"Установка не удалась: {req['output'][-500:]}")


# ── служебное ───────────────────────────────────────────────────────────────
DANGEROUS = [
    r"\brm\b", r"\bmkfs", r"\bdd\b", r"\bdd\s+if=", r"shred", r"\bwipefs",
    r"\bapt(-get)?\s+(install|remove|purge|upgrade|dist-upgrade)",
    r"\b(systemctl|service)\s+(stop|disable|mask|restart)",
    r"\bpoweroff\b", r"\breboot\b", r"\bshutdown\b", r"\binit\s+0\b",
    r"\biptables\b", r"\bnft\b", r"\bufw\b", r"\bmount\b", r"\bumount\b",
    r"\bchown\b", r"\bchmod\s+[0-7]{3,4}\s+/", r"\bpasswd\b", r"\buseradd\b",
    r"\buserdel\b", r"\bcrontab\b", r"\bssh-keygen\b", r">\s*/dev/[sh]d",
]
_DANGER_RE = re.compile("|".join(DANGEROUS), re.IGNORECASE)


def is_dangerous(command: str) -> bool:
    return bool(_DANGER_RE.search(command or ""))


def _exec(cmd: list[str], timeout: int, need_level: str,
          cwd: str | None = None) -> ToolResult:
    """Deprecated arbitrary-command entry point; always fail closed."""
    return _arbitrary_code_disabled()


def _read_any(p: Path, limit: int = MAX_READ_BYTES) -> str:
    # R-F02 backstop: no read adapter may bypass containment/class checks.
    denied = _read_guard(p)
    if denied is not None:
        raise Denied(denied.text, need="work")
    ext = p.suffix.lower()
    if ext in DOC_EXTS:
        from . import files as filemod
        return filemod.read_text_for(p)
    data = p.read_bytes()[:limit]
    for enc in ("utf-8", "cp1251", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _looks_text(p: Path) -> bool:
    try:
        chunk = p.read_bytes()[:2048]
    except OSError:
        return False
    if b"\x00" in chunk:
        return False
    return True


def _write_docx(path: Path, title: str, content: str) -> None:
    from docx import Document  # необязательная зависимость
    doc = Document()
    if title:
        doc.add_heading(title, level=1)
    for block in content.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        if block.startswith("#"):
            text = block.lstrip("#").strip()
            doc.add_heading(text, level=2)
        elif block.startswith("- "):
            for line in block.splitlines():
                if line.strip().startswith("- "):
                    doc.add_paragraph(line.strip()[2:], style="List Bullet")
        else:
            doc.add_paragraph(block)
    doc.save(str(path))


def _ocr_text(p: Path) -> str:
    if not shutil.which("tesseract"):
        return ""
    try:
        proc = subprocess.run(
            ["tesseract", str(p), "-", "-l", "rus+eng"],
            capture_output=True, text=True, timeout=120,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>", "\n", html)
    html = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", html)
    html = re.sub(r"(?s)<[^>]+>", " ", html)
    import html as htmllib
    text = htmllib.unescape(html)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text


def _cmd_text(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _meminfo() -> str:
    try:
        info = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, _, v = line.partition(":")
            info[k.strip()] = int(v.split()[0]) * 1024
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", 0)
        if total:
            return f"{_human(avail)} свободно из {_human(total)}"
    except (OSError, ValueError):
        pass
    return ""


def _battery() -> str:
    base = Path("/sys/class/power_supply")
    if not base.is_dir():
        return ""
    for d in base.iterdir():
        cap = d / "capacity"
        if cap.exists():
            try:
                st = (d / "status").read_text().strip()
                return f"{cap.read_text().strip()}% ({st})"
            except OSError:
                continue
    return ""


def _human(n: float) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if abs(n) < 1024:
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} ПБ"


def _indent(text: str) -> str:
    return "\n".join("    " + l for l in text.splitlines() if l.strip())


# ── реестр ──────────────────────────────────────────────────────────────────
REGISTRY: dict[str, Tool] = {}
TOOL_ALIASES = {
    # Небольшие модели называют один и тот же реальный поиск по-разному.
    # Алиасы не добавляются в prompt, но не дают корректному запросу превратиться
    # в «инструмента нет».
    "google": "web_search",
    "google_search": "web_search",
    "internet": "web_search",
    "internet_search": "web_search",
    "search_web": "web_search",
}


def _reg(tool: Tool) -> None:
    REGISTRY[tool.name] = tool


_reg(Tool("list_dir", "Показать содержимое папки", "read",
          {"path": "путь к папке (по умолчанию домашняя)"}, t_list_dir))
_reg(Tool("read_file", "Прочитать текстовый файл", "read",
          {"path": "путь к файлу", "start": "с какой строки (1)", "lines": "сколько строк (400)"},
          t_read_file))
_reg(Tool("document", "Прочитать документ: pdf, docx, xlsx, pptx, csv, txt", "read",
          {"path": "путь к документу"}, t_document))
_reg(Tool("search", "Поиск по диску: по именам файлов или по тексту внутри", "read",
          {"path": "где искать", "query": "что искать", "kind": "name или text"}, t_search))
_reg(Tool("system_info", "Состояние машины: ОЗУ, диск, процессор, сеть, батарея", "read",
          {}, t_system_info))
_reg(Tool("analyze_image", "Распознать текст и, если отдельно разрешено, понять изображение",
          "read", {"path": "путь к изображению", "question": "что нужно узнать"}, t_analyze_image))
_reg(Tool("ocr", "Распознать изображение или сканированный PDF через Tesseract",
          "read", {"path": "путь к изображению или PDF", "languages": "например rus+eng",
                   "max_pages": "лимит страниц PDF (80)"}, t_ocr))

_reg(Tool("write_file", "Создать или изменить текстовый файл", "work", 
          {"path": "куда писать", "content": "содержимое", "append": "дописать в конец (true/false)"},
          t_write_file, risk="medium"))
_reg(Tool("make_document", "Создать настоящий документ: docx, xlsx, md, txt, csv", "work",
          {"path": "куда сохранить", "title": "заголовок", "content": "текст или строки таблицы",
           "fmt": "docx|xlsx|md|txt|csv"}, t_make_document, risk="medium"))
_reg(Tool("remember", "Запомнить факт навсегда (между сессиями)", "work",
          {"text": "что запомнить"}, t_remember, risk="low"))
_reg(Tool("forget", "Забыть факт из памяти", "work",
          {"text": "что забыть"}, t_forget, risk="low"))
_reg(Tool("task", "Записать задачу или отметить выполненной", "work",
          {"text": "задача", "done": "true — отметить выполненной"}, t_task, risk="low"))
_reg(Tool("recall", "Что система помнит и какие задачи открыты", "read",
          {"query": "фильтр по словам (необязательно)"}, t_recall))
_reg(Tool("schedule", "Создать задачу, которая выполнится сама по расписанию", "work",
          {"prompt": "что делать", "when": "когда: «каждый день в 9:00», «каждые 30 минут», "
                                           "«по понедельникам в 10», «через 2 часа»",
           "title": "короткое название (необязательно)"}, t_schedule, risk="medium"))
_reg(Tool("schedule_list", "Показать запланированные задачи", "read",
          {}, t_schedule_list))
_reg(Tool("schedule_remove", "Удалить запланированную задачу", "work",
          {"task_id": "id задачи"}, t_schedule_remove, risk="medium"))
_reg(Tool("request_install", "Попросить человека установить недостающий инструмент", "work",
          {"package": "имя из списка", "reason": "зачем это нужно"},
          t_request_install))

# Описание намеренно короткое: 32 инструмента × 190 символов — это уже
# 1000 токенов из 4096. Полный список действий модель видит в отказе
# («Неизвестное действие… Доступно: …») — то есть узнаёт по мере надобности,
# а не держит в голове всё сразу.
_reg(Tool("hardware", "Железо: GPU, батарея, Wi-Fi, звук, яркость, диски, питание. "
                       "action: status|gpu_info|gpu_usage|battery|network|wifi_list|wifi_connect|"
                       "volume_get|volume_set|mute|brightness_set|storage|disks|poweroff|reboot",
          "read",
          {"action": "что сделать", "target": "имя Wi-Fi сети", "value": "число или пароль"},
          t_hardware))

_reg(Tool("mount_storage", "Подключить обнаруженный раздел флешки без форматирования (требует подтверждения)", "admin",
          {"device": "путь обнаруженного раздела, например /dev/sdb1"},
          t_mount_storage, risk="high"))
_reg(Tool("media_search", "Найти локальное видео по названию на разрешённых папках и флешках",
          "read",
          {"query": "название фильма или видео", "path": "папка поиска (необязательно)",
           "limit": "сколько вариантов показать (8)"}, t_media_search))
_reg(Tool("media_open", "Открыть найденное локальное видео во встроенном плеере",
          "read",
          {"media_id": "id результата media_search", "path": "полный путь к видео, если id нет"},
          t_media_open))
_reg(Tool("media_online_search", "Найти известные online-видеосервисы для фильма через web_search",
          "admin",
          {"query": "название фильма или сериала", "limit": "сколько источников показать (6)"},
          t_media_online_search))
_reg(Tool("media_online_open", "Подготовить открытие известного online-источника после подтверждения",
          "admin",
          {"url": "HTTPS-ссылка из media_online_search", "title": "название фильма",
           "provider": "источник из результата поиска"},
          t_media_online_open, risk="high"))
_reg(Tool("music_search", "Найти локальную музыку по названию в разрешённых папках и накопителях",
          "read",
          {"query": "название трека, исполнителя или альбома", "path": "папка поиска (необязательно)",
           "limit": "сколько вариантов показать (8)"}, t_music_search))
_reg(Tool("music_open", "Открыть найденный локальный аудиофайл во встроенном плеере",
          "read",
          {"music_id": "id результата music_search", "path": "полный путь к аудио, если id нет"},
          t_music_open))
_reg(Tool("music_online_search", "Найти официальные online-источники музыки через web_search",
          "admin", {"query": "название трека, исполнитель или альбом", "limit": "сколько источников (6)"},
          t_music_online_search))
_reg(Tool("music_online_open", "Подготовить открытие официального online-источника музыки после подтверждения",
          "admin", {"url": "HTTPS-ссылка из music_online_search", "title": "название",
                     "provider": "источник из результата поиска"},
          t_music_online_open, risk="high"))
_reg(Tool("generate_image", "Понять запрос и поставить создание изображения в durable queue",
          "work", {"prompt": "что изобразить", "negative_prompt": "чего избегать",
                    "width": "ширина (512)", "height": "высота (512)",
                    "steps": "число шагов (20)", "backend": "auto|local|remote"},
          t_generate_image, risk="medium"))
_reg(Tool("image_backend_status", "Проверить локальный и явно включённый image-generation backend",
          "read", {}, t_image_backend_status))
_reg(Tool("image_model_install", "Создать заявку на установку тяжёлой image-модели; требуется отдельное approval",
          "admin", {"model_id": "id модели из каталога"}, t_image_model_install, risk="high"))
_reg(Tool("registration_start", "Создать черновик регистрации на HTTPS-площадке; секреты и финальная отправка ручные", 
          "admin",
          {"url": "официальный HTTPS-адрес площадки", "site_name": "название площадки",
           "display_name": "не секретное отображаемое имя"},
          t_registration_start, risk="high"))
_reg(Tool("registration_list", "Показать локальные черновики регистраций", "read",
          {}, t_registration_list))
_reg(Tool("registration_open", "Подготовить открытие сайта из черновика после подтверждения",
          "admin", {"reg_id": "id черновика"}, t_registration_open, risk="high"))
_reg(Tool("registration_cancel", "Отменить локальный черновик регистрации", "work",
          {"reg_id": "id черновика"}, t_registration_cancel, risk="medium"))

_reg(Tool("system_admin", "Системное обслуживание: драйверы, сервисы, пакеты и правка SparkOS. Всегда требует подтверждения человека.", "system", 
          {"action": "driver_info|service_status|service_start|service_stop|service_restart|install_package|patch_sparkos|patch_driver_config|rollback_sparkos",
           "path": "путь к файлу SparkOS или /etc/modprobe.d",
           "content": "новое содержимое файла",
           "expected_sha256": "Обязательный SHA-256 текущего файла для правки и отката",
           "service": "имя systemd-сервиса", "package": "имя apt-пакета",
           "backup": "путь к проверенной root-only копии before.bin с manifest в /var/lib/sparkos/file-transactions"}, 
          t_system_admin, risk="high"))

_reg(Tool("web_fetch", "Открыть страницу в интернете и получить текст", "admin",
          {"url": "адрес http(s)", "max_chars": "сколько символов вернуть"}, t_web_fetch, risk="high"))
_reg(Tool("web_search", "Поиск в интернете", "admin",
          {"query": "что искать", "limit": "сколько результатов (5)"}, t_web_search))


# ── ПРИВАТНОСТЬ В ОБЛАКЕ: ЗАПРЕТ НА ДИСК И СИСТЕМУ ─────────────────────────
# Когда отвечает внешняя модель, содержимое вопросов уходит на чужой сервер.
# Давать ей при этом чтение файлов и запуск команд — значит отправлять
# туда личные документы человека и позволять чужой модели трогать систему.
#
# Правило зашито ЗДЕСЬ, в коде, а не в промпте: промпт модель может
# проигнорировать, а вызов инструмента просто не пройдёт.
# Разрешено в облаке: только то, что не касается диска и не меняет систему.
_CLOUD_ALLOWED = frozenset({
    "web_search", "media_online_search", "music_online_search",
})
_DISABLED_MODEL_TOOLS = frozenset({"run_script", "bash", "run_command"})


def cloud_restricted() -> bool:
    """Fail closed whenever any external backend is enabled/configured."""
    try:
        from . import config
        cfg = config.load_config()
        return bool(cfg.get("remote_enabled") or cfg.get("image_remote_enabled")
                    or cfg.get("vision_remote_enabled"))
    except Exception:  # noqa: BLE001
        return True


def spec_for(level: str | None = None) -> list[dict]:
    """Model-visible tools; remote mode is default-deny, not a blocklist."""
    if not agent_enabled() or cloud_restricted():
        return []
    lvl = level or current_level()
    return [t.spec() for t in REGISTRY.values()
            if level_allows(lvl, t.level) and t.name not in _DISABLED_MODEL_TOOLS]


# ── подтверждение опасных действий ──────────────────────────────────────────
# The active approval queue is process-local and authoritative. approvals.json
# is only a private diagnostic snapshot: user-writable SPARKOS_HOME files must
# never be able to forge or alter a request that a human later approves.
_APPROVAL_LOCK = threading.RLock()
_APPROVALS: list[dict] = []


def _approval_path() -> Path:
    from . import config
    config.ensure_dirs()
    return config.DATA_DIR / "approvals.json"


def _approval_read() -> list[dict]:
    with _APPROVAL_LOCK:
        return copy.deepcopy(_APPROVALS)


def _approval_write(data: list[dict]) -> None:
    """Update the trusted in-memory queue and its non-authoritative snapshot."""
    global _APPROVALS
    with _APPROVAL_LOCK:
        _APPROVALS = copy.deepcopy(data[-50:])
        snapshot = copy.deepcopy(_APPROVALS)
    path = _approval_path()
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        payload = (json.dumps(snapshot, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                     getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("короткая запись approvals.json")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _audit_value(value: Any) -> Any:
    # R-F07-4: redaction set covers credential/secret-class keys in every row.
    if isinstance(value, dict):
        return {str(k): ("(скрыто)" if str(k).lower() in _SECRET_REDACT_KEYS
                         else _audit_value(v)) for k, v in list(value.items())[:30]}
    if isinstance(value, list):
        return [_audit_value(v) for v in value[:20]]
    return str(value)[:500]


def _audit_event(event: str, name: str = "", args: dict | None = None,
                 result: ToolResult | None = None) -> None:
    """R-F07: authoritative host audit + labeled diagnostic mirror.

    Security events (D3) fail closed via AuditError when the authoritative
    host record cannot be written; ordinary events degrade the row with an
    audit_degraded flag instead. The DATA_DIR journal is a diagnostic mirror
    only and is never an availability dependency.
    """
    from . import config
    security = (event in _SECURITY_AUDIT_EVENTS
                or (event == "tool_result" and result is not None
                    and bool((result.meta or {}).get("denied"))))
    row = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event,
           "tool": name, "args": _audit_value(args or {}),
           "authority": "host"}
    if result is not None:
        row.update({"ok": bool(result.ok), "text": str(result.text or "")[:2000],
                    "meta": _audit_value(result.meta or {})})
    day = time.strftime("%Y-%m-%d")
    host_dir = home() / ".local" / "state" / "sparkos" / "audit"
    try:
        host_dir.mkdir(parents=True, exist_ok=True)
        try:
            host_dir.chmod(0o700)
        except OSError:
            pass
        _append_jsonl(host_dir, f"{day}.jsonl", row)
    except OSError as exc:
        _audit_degraded["host_failures"] += 1
        _audit_degraded["last_error"] = type(exc).__name__
        if security:
            raise AuditError(
                f"authoritative audit write failed ({type(exc).__name__})"
            ) from exc
        if result is not None:
            if result.meta is None:
                result.meta = {}
            result.meta["audit_degraded"] = True
    # Diagnostic mirror: best-effort, labeled, never authoritative (D1).
    try:
        d = config.DATA_DIR / "journal"
        d.mkdir(parents=True, exist_ok=True)
        mirror_row = dict(row)
        mirror_row["authority"] = "diagnostic_mirror"
        _append_jsonl(d, f"{day}.jsonl", mirror_row)
    except OSError as exc:
        _audit_degraded["mirror_failures"] += 1
        _audit_degraded["last_error"] = type(exc).__name__
        if result is not None:
            if result.meta is None:
                result.meta = {}
            result.meta.setdefault("audit_mirror_degraded", True)


def _approval_needed(tool: Tool, args: dict) -> bool:
    """Подтверждаем опасное действие, включая питание и сеть."""
    if tool.name in {"run_script", "bash", "run_command"}:
        return True  # arbitrary code is always admin-gated, even if it looks benign
    if tool.name in {"ocr", "analyze_image"}:
        return True  # explicit human gate before expensive parsers/OCR
    if tool.name == "hardware":
        return str(args.get("action") or "").strip().lower() in {
            "poweroff", "reboot", "wifi_off", "wifi_connect",
            "volume_set", "mute", "unmute", "brightness_set",
        }
    if tool.name == "system_admin":
        # Диагностика read-only не должна превращаться в лишнюю кнопку;
        # запуск/остановка, пакет и запись требуют явного подтверждения.
        return str(args.get("action") or "").strip().lower() not in {"driver_info", "service_status"}
    return tool.risk == "high"


def _approval_preview(name: str, args: dict) -> str:
    command = str(args.get("command") or "").strip()
    if command:
        return "$ " + command[:1000]
    if name == "system_admin":
        action = str(args.get("action") or "")
        target = str(args.get("path") or "(путь не указан)")[:500]
        expected = str(args.get("expected_sha256") or "(не указан)")[:80]
        if action in {"patch_sparkos", "patch_driver_config"}:
            content = args.get("content") if isinstance(args.get("content"), str) else ""
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            preview_limit = MAX_APPROVAL_CONTENT_CHARS
            preview_content = content[:preview_limit]
            omitted = len(content) - len(preview_content)
            suffix = f"\n… ещё скрыто {omitted} символов; сверяйте SHA-256 перед подтверждением.\n" if omitted else "\n"
            return (f"СИСТЕМНАЯ ПРАВКА через ограниченный root-helper\n"
                    f"Действие: {action}\nФайл: {target}\n"
                    f"Ожидаемый текущий SHA-256: {expected}\n"
                    f"Новое содержимое: {len(content.encode('utf-8'))} байт, SHA-256 {digest}.\n"
                    f"Предлагаемое содержимое (до {preview_limit} символов):\n{preview_content}{suffix}"
                    "Перед записью будет создана проверяемая копия текущего файла.")
        if action == "rollback_sparkos":
            return (f"СИСТЕМНЫЙ ОТКАТ через ограниченный root-helper\n"
                    f"Файл: {target}\nBackup: {str(args.get('backup') or '(не указан)')[:500]}\n"
                    f"Ожидаемый текущий SHA-256 (обязателен): {expected}\n"
                    "Перед откатом текущая версия будет сохранена отдельной копией.")
    # R-F07-4: the human preview must redact the same secret-class keys the
    # journal redacts (system_admin exact-display branches above stay exact
    # on purpose: the admin flow verifies byte-exact patch content).
    return name + " " + json.dumps(_audit_value(args), ensure_ascii=False)[:1000]


def _request_approval(name: str, args: dict, *, isolated_job_id: str = "",
                      caller_id: str | None = None, task_id: str | None = None,
                      origin: str | None = None) -> ToolResult:
    if name == "system_admin" and args.get("action") in {"patch_sparkos", "patch_driver_config"}:
        content = args.get("content")
        if not isinstance(content, str):
            return ToolResult(False, "Системная правка отклонена: содержимое должно быть текстом.",
                              {"approval_blocked": True})
        if len(content) > MAX_APPROVAL_CONTENT_CHARS:
            return ToolResult(
                False,
                f"Системная правка не отправлена на подтверждение: для безопасного просмотра "
                f"лимит содержимого — {MAX_APPROVAL_CONTENT_CHARS} символов.",
                {"approval_blocked": True, "limit": MAX_APPROVAL_CONTENT_CHARS},
            )
    request_id = "approval-" + uuid.uuid4().hex[:12]
    job_key = str(isolated_job_id or "")[:128]
    # R-F11: approval DTO v2 — flow fields + idempotency content (8 keys).
    nonce = uuid.uuid4().hex
    idempotency_key = hashlib.sha256(
        (name + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False,
                                 default=str) + "|" + nonce).encode("utf-8")
    ).hexdigest()
    req = {
        "id": request_id,
        "name": name,
        "args": args,
        "preview": _approval_preview(name, args),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "status": "pending",
        "isolated_job_id": job_key,
        "execution": "isolated_retry" if job_key else "parent",
        "caller_id": caller_id,
        "task_id": task_id,
        "origin": origin,
        "capability_id": name,
        "policy_version": APPROVAL_POLICY_VERSION,
        "expires_at": int(time.time()) + APPROVAL_TTL_SECONDS,
        "nonce": nonce,
        "idempotency_key": idempotency_key,
    }
    newly_added = False
    with _APPROVAL_LOCK:
        data = _approval_read()
        # Dedup is scoped to the same authoritative execution context.  A chat
        # approval must never satisfy a scheduled job (or another job).
        for old in reversed(data):
            if old.get("status") == "pending" and old.get("name") == name \
                    and old.get("args") == args \
                    and str(old.get("isolated_job_id") or "") == job_key:
                req = old
                request_id = old["id"]
                break
        else:
            data.append(req)
            _approval_write(data)
            newly_added = True
    meta = {"approval_required": True, "approval_id": request_id,
            "preview": req["preview"]}
    if job_key:
        meta.update({"isolated_job_id": job_key, "isolated_retry_required": True})
    # D3: the approval-request audit is a security event; if the authoritative
    # host record cannot be written, the grant never becomes visible (rollback).
    try:
        _audit_event("approval_requested", name, args,
                     ToolResult(False, "approval required", {"approval_id": request_id}))
    except AuditError:
        if newly_added:
            with _APPROVAL_LOCK:
                data = _approval_read()
                data = [x for x in data if x.get("id") != request_id]
                _approval_write(data)
        return ToolResult(
            False,
            "Audit trail unavailable: заявка на подтверждение не записана "
            "(fail-closed, действие не выполнялось).",
            {"denied": True, "audit_unavailable": True, "approval_blocked": True},
        )
    return ToolResult(
        False,
        "Это опасное действие требует подтверждения человека. "
        "Проверьте команду и нажмите «Разрешить» в чате или «Отменить». "
        f"Заявка: {request_id}\nПревью: {req['preview']}",
        meta,
    )


def approval_list() -> list[dict]:
    """Список заявок без секретов UI может показать человеку."""
    out = []
    for req in _approval_read():
        item = {k: req.get(k) for k in (
            "id", "name", "preview", "created", "status", "output",
            "isolated_job_id", "execution")}
        out.append(item)
    return out


def isolated_approval_status(job_id: str, approval_id: str) -> str:
    """Return trusted in-memory state for a durable isolated job reference."""
    with _APPROVAL_LOCK:
        req = next((item for item in _APPROVALS
                    if item.get("id") == str(approval_id)
                    and str(item.get("isolated_job_id") or "") == str(job_id)), None)
        return str(req.get("status") or "missing") if req else "missing"


def isolated_approval_match(job_id: str, approval_id: str, name: str, args: dict,
                            *, consume: bool = False) -> dict | None:
    """Match exact approved call and optionally consume its one-time grant.

    The caller repeats policy preflight between match and consume.  Consume is
    atomic and succeeds only if the same request is still approved; a crash or
    uncertain outcome therefore never restores a replayable grant.
    """
    with _APPROVAL_LOCK:
        data = _approval_read()
        req = next((item for item in data
                    if item.get("id") == str(approval_id)
                    and str(item.get("isolated_job_id") or "") == str(job_id)
                    and item.get("name") == name and item.get("args") == args), None)
        if req is None or req.get("status") != "approved":
            return None
        if consume:
            req["status"] = "consumed"
            req["output"] = ("Одноразовое разрешение передано isolated worker; "
                             "результат и неопределённость смотрите в durable job.")
            _approval_write(data)
        return copy.deepcopy(req)


def reject_approval(request_id: str) -> ToolResult:
    with _APPROVAL_LOCK:
        data = _approval_read()
        req = next((x for x in data if x.get("id") == request_id), None)
        if not req:
            return ToolResult(False, "Заявка не найдена")
        if req.get("status") != "pending":
            return ToolResult(False, f"Заявка уже {req.get('status')}")
        req["status"] = "rejected"
        req["output"] = "отменено человеком"
        _approval_write(data)
    meta = {"approval_rejected": True}
    if req.get("isolated_job_id"):
        meta.update({"isolated_approval": True,
                     "isolated_job_id": req.get("isolated_job_id"),
                     "resume_required": False})
    result = ToolResult(True, f"Действие отменено: {req.get('preview', req.get('name'))}",
                        meta)
    _audit_event("approval_rejected", str(req.get("name") or ""), req.get("args") or {}, result)
    return result


def approve_request(request_id: str) -> ToolResult:
    """Единственный путь, который снимает approval-gate после нажатия кнопки."""
    with _APPROVAL_LOCK:
        data = _approval_read()
        req = next((x for x in data if x.get("id") == request_id), None)
        if not req:
            return ToolResult(False, "Заявка не найдена")
        if req.get("status") != "pending":
            return ToolResult(False, f"Заявка уже {req.get('status')}")
        name = str(req.get("name") or "")
        args = copy.deepcopy(req.get("args") or {})
        job_key = str(req.get("isolated_job_id") or "")
        if job_key:
            # An isolated approval is only a human decision.  It must never
            # fall through to the legacy parent-side call() execution path.
            tool = REGISTRY.get(TOOL_ALIASES.get(name.lower(), name))
            privileged = bool(tool and (tool.risk == "high"
                                        or tool.level in {"admin", "system"}))
            if privileged:
                try:
                    admin_gate.require_admin()
                except admin_gate.AdminRequired as exc:
                    return ToolResult(False, str(exc), {
                        "denied": True, "admin_required": True,
                        "isolated_approval": True,
                        "isolated_job_id": job_key,
                    }).preflight()
            req["status"] = "approved"
            req["output"] = ("Разрешение записано; инструмент ещё не выполнялся. "
                             "Явно возобновите durable job для одного isolated retry.")
            _approval_write(data)
            result = ToolResult(
                True,
                "Действие разрешено для одного isolated retry; ничего не выполнено в parent. "
                f"Теперь явно возобновите job {job_key}.",
                {"isolated_approval": True, "isolated_job_id": job_key,
                 "approval_id": str(request_id), "resume_required": True},
            ).preflight()
            _audit_event("isolated_approval_authorized", name, args, result)
            return result
        req["status"] = "executing"
        req["output"] = "выполняется"
        _approval_write(data)

    result = call(name, args, approved=True)
    with _APPROVAL_LOCK:
        data = _approval_read()
        req = next((x for x in data if x.get("id") == request_id), None)
        if req and req.get("status") == "executing":
            policy_gate = any((result.meta or {}).get(key) for key in
                              ("approval_required", "admin_required", "denied"))
            if policy_gate and getattr(result, "execution_started", None) is False:
                # The policy refused the call before tool.run().  Keep the
                # human decision retryable; no tool side effect has occurred.
                req["status"] = "pending"
                req["output"] = "policy denial; заявка сохранена"
            else:
                # Once tool.run() was entered, even a Denied result is an
                # execution outcome and must never be replayed automatically.
                req["status"] = "approved" if result.ok else "failed"
                req["output"] = result.text[-2000:]
            _approval_write(data)
    _audit_event("approval_executed", name, args, result)
    return result


def _tool_result_audit(name: str, args: dict, result: ToolResult) -> ToolResult | None:
    """D3: denied tool results are security events; audit failure is fail-closed.

    Returns None when the original result may be returned unchanged
    (authoritative audit written, or a non-security row that only degraded).
    """
    try:
        _audit_event("tool_result", name, args, result)
        return None
    except AuditError:
        fail = ToolResult(
            False,
            str(result.text or "Audit trail unavailable.")
            + " [audit unavailable: fail-closed]",
            {"denied": True, "audit_unavailable": True},
        )
        fail._execution_started = getattr(result, "_execution_started", None)
        return fail


def call(name: str, args: dict | None = None, approved: bool = False,
         human_initiated: bool = False, *,
         _preflight_only: bool = False, _isolated_job_id: str = "",
         _isolated_approval_granted: bool = False,
         caller_id: str | None = None, task_id: str | None = None,
         origin: str | None = None) -> ToolResult:
    """Вызвать инструмент по имени. Никаких исключений наружу — только ToolResult.

    ``_preflight_only`` — внутренняя IPC-граница scheduled worker: повторить
    registry/cloud/level/args/approval policy в parent, но никогда не входить
    в ``tool.run()``. Обычный approval-запрос возвращается до этой отсечки.
    ``caller_id``/``task_id``/``origin`` — R-F11 approval-flow metadata; они
    попадают только в DTO заявки и не меняют сопоставление name+args.
    """
    args = args or {}
    requested_name = str(name or "").strip()
    name = TOOL_ALIASES.get(requested_name.lower(), requested_name)
    if name in _DISABLED_MODEL_TOOLS:
        return _arbitrary_code_disabled().preflight()
    if cloud_restricted():
        if not human_initiated or name not in _CLOUD_ALLOWED:
            return ToolResult(
                False,
                "Внешний backend включён: model tools и локальные side effects "
                "запрещены по default-deny. Явный человеческий поиск доступен "
                "только через отдельный UI route.",
                {"denied": True, "cloud": True, "default_deny": True},
            ).preflight()
    tool = REGISTRY.get(name)
    if not agent_enabled():
        return ToolResult(False,
            "Режим агента выключен: сейчас это обычный чат без действий. "
            "Включите «Агент» в настройках, если нужно работать с файлами, "
            "системой или интернетом.", {"denied": True, "agent_mode": "chat"}
        ).preflight()
    if not tool:
        return ToolResult(False,
                          f"Инструмента «{name}» нет. Доступно: "
                          + ", ".join(t.name for t in REGISTRY.values()
                                      if level_allows(current_level(), t.level))
                          ).preflight()
    lvl = current_level()
    if not level_allows(lvl, tool.level):
        return ToolResult(
            False,
            f"«{tool.title}» недоступно на уровне «{LEVEL_NAMES.get(lvl, lvl)}». "
            f"Нужен уровень «{LEVEL_NAMES[tool.level]}». Скажи человеку об этом.",
            {"denied": True, "need": tool.level},
        ).preflight()
    # R-F11-2 / D4: неизвестные поля — явный отказ, а не тихая отбраковка.
    allowed = set(tool.args) | {"self"}
    unknown = sorted(k for k in args if k not in allowed)
    if unknown:
        return ToolResult(
            False,
            f"Неизвестные аргументы для «{name}»: {', '.join(unknown)}. "
            "Лишние поля запрещены — вызов не выполнялся.",
            {"denied": True, "reason": "unknown_args", "unknown_args": unknown},
        ).preflight()
    clean = {k: v for k, v in args.items() if k in allowed}
    if not approved and _approval_needed(tool, clean):
        requested = _request_approval(name, clean, isolated_job_id=_isolated_job_id,
                                      caller_id=caller_id, task_id=task_id,
                                      origin=origin)
        # The isolated child override may return an actual approved tool result.
        # Preserve its execution marker; ordinary approval requests remain
        # explicit preflight results.
        if requested.execution_started is True:
            return requested
        return requested.preflight()
    privileged = (tool.risk == "high" or tool.level in {"admin", "system"}
                  or name in {"run_script", "bash", "run_command"})
    if approved and privileged and not _isolated_approval_granted:
        try:
            admin_gate.require_admin()
        except admin_gate.AdminRequired as exc:
            return ToolResult(False, str(exc),
                              {"denied": True, "admin_required": True}).preflight()
    if _preflight_only:
        return ToolResult(
            False,
            "Preflight-only IPC: выполнение инструмента в parent запрещено.",
            {"preflight_only": True},
        ).preflight()
    # This is an internal, non-serialized execution boundary.  It lets the
    # pending routes distinguish a preflight policy refusal from a tool that
    # may already have performed a side effect before returning Denied.
    # Every exit after entering tool.run() is explicitly marked; keeping the
    # audit calls inside the original try also preserves prior error semantics.
    try:
        result = tool.run(**clean)
        result._execution_started = True
    except Denied as e:
        result = ToolResult(False, str(e), {"denied": True, "need": e.need})
        result._execution_started = True
    except TypeError as e:
        result = ToolResult(False, f"Неверные аргументы для «{name}»: {e}. "
                                 f"Ожидаются: {', '.join(tool.args) or 'нет'}")
        result._execution_started = True
    except Exception as e:  # noqa: BLE001 — инструмент не должен ронять сервер
        result = ToolResult(False, f"Ошибка в инструменте «{name}»: {e}")
        result._execution_started = True
    # D3: security events (denied results) fail closed; other rows degrade.
    audit_fail = _tool_result_audit(name, clean, result)
    return audit_fail if audit_fail is not None else result


def help_text() -> str:
    lvl = current_level()
    lines = [f"Уровень доступа: {LEVEL_NAMES.get(lvl, lvl)} — {LEVEL_DESC.get(lvl, '')}", ""]
    for t in REGISTRY.values():
        mark = "✓" if level_allows(lvl, t.level) else "✕"
        args = ", ".join(t.args) if t.args else "—"
        lines.append(f"  {mark} {t.name:<16} {t.title}")
        lines.append(f"      аргументы: {args}  (нужен уровень: {LEVEL_NAMES[t.level]})")
    return "\n".join(lines)
