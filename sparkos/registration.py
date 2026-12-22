"""Безопасный контур регистрации на внешних сайтах.

Пока этот модуль создаёт локальный черновик и открывает только проверенный
HTTPS-адрес после подтверждения. Он намеренно не принимает пароль, CAPTCHA,
код почты, 2FA, паспортные данные и платёжные реквизиты. Эти шаги выполняет
человек в видимой браузерной сессии.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import config

STATES = {"draft", "opened", "verification_pending", "completed", "cancelled"}
MAX_ROWS = 100


def _path() -> Path:
    config.ensure_dirs()
    return config.DATA_DIR / "registrations.json"


def _read() -> list[dict]:
    try:
        data = json.loads(_path().read_text("utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _write(rows: list[dict]) -> None:
    path = _path()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows[-MAX_ROWS:], ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, path)


def _domain(url: str) -> str:
    return (urlsplit(url).hostname or "").casefold().rstrip(".")


def validate_url(url: str) -> dict:
    raw = str(url or "").strip()
    try:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").casefold().rstrip(".")
        if parsed.scheme.casefold() != "https":
            raise ValueError("разрешены только HTTPS-сайты")
        if not host or parsed.username or parsed.password:
            raise ValueError("адрес не должен содержать логин или пароль")
        if parsed.port not in (None, 443):
            raise ValueError("нестандартный порт запрещён")
        if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
            raise ValueError("локальные адреса не являются внешней площадкой")
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise ValueError("частные и служебные IP-адреса запрещены")
            raise ValueError("регистрация по raw IP запрещена: укажите домен площадки")
        except ValueError as exc:
            # ValueError от ipaddress означает обычное доменное имя; остальные
            # сообщения выше должны пройти наружу.
            if str(exc).startswith(("частные", "регистрация")):
                raise
        clean = urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))
    except ValueError as exc:
        raise ValueError(str(exc) or "адрес площадки не разрешён") from exc
    return {"url": clean, "domain": host}


def _public(row: dict) -> dict:
    return {
        "id": row.get("id", ""),
        "site_name": row.get("site_name", ""),
        "url": row.get("url", ""),
        "domain": row.get("domain", ""),
        "display_name": row.get("display_name", ""),
        "state": row.get("state", "draft"),
        "created": row.get("created", 0),
        "updated": row.get("updated", 0),
        "requires_user_steps": list(row.get("requires_user_steps") or []),
        "manual_only": True,
    }


def list_rows() -> list[dict]:
    return [_public(row) for row in reversed(_read()) if row.get("state") != "cancelled"]


def start(url: str, site_name: str = "", display_name: str = "") -> dict:
    info = validate_url(url)
    now = time.time()
    row = {
        "id": "reg-" + uuid.uuid4().hex[:12],
        "site_name": str(site_name or info["domain"])[:160],
        "url": info["url"],
        "domain": info["domain"],
        "display_name": str(display_name or "")[:160],
        "state": "draft",
        "created": now,
        "updated": now,
        "requires_user_steps": [
            "ввести email и пароль вручную",
            "пройти CAPTCHA, если она появится",
            "прочитать условия и политику конфиденциальности",
            "подтвердить email и 2FA вручную",
            "выполнить платёж только самостоятельно, если он нужен",
        ],
    }
    rows = _read()
    rows.append(row)
    _write(rows)
    return _public(row)


def get(reg_id: str) -> dict | None:
    key = str(reg_id or "")
    for row in _read():
        if row.get("id") == key and row.get("state") != "cancelled":
            return _public(row)
    return None


def open_draft(reg_id: str) -> dict:
    key = str(reg_id or "")
    rows = _read()
    for row in rows:
        if row.get("id") != key:
            continue
        if row.get("state") == "cancelled":
            raise ValueError("Черновик регистрации отменён")
        info = validate_url(row.get("url", ""))
        row["state"] = "opened"
        row["updated"] = time.time()
        _write(rows)
        result = _public(row)
        result.update({"open_url": info["url"], "requires_confirmation": True})
        return result
    raise ValueError("Черновик регистрации не найден")


def cancel(reg_id: str) -> dict:
    key = str(reg_id or "")
    rows = _read()
    for row in rows:
        if row.get("id") == key:
            row["state"] = "cancelled"
            row["updated"] = time.time()
            _write(rows)
            return {"ok": True, "id": key, "state": "cancelled"}
    raise ValueError("Черновик регистрации не найден")


def mark_state(reg_id: str, state: str) -> dict:
    if state not in STATES - {"draft", "opened", "cancelled"}:
        raise ValueError("Недопустимое состояние регистрации")
    key = str(reg_id or "")
    rows = _read()
    for row in rows:
        if row.get("id") == key and row.get("state") != "cancelled":
            row["state"] = state
            row["updated"] = time.time()
            _write(rows)
            return _public(row)
    raise ValueError("Черновик регистрации не найден")
