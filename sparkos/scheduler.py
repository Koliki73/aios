"""
SparkOS — планировщик: задачи, которые выполняются сами.

Задача — это инструкция на человеческом языке плюс правило «когда».
Например: «каждый день в 9:00 — проверь, что в рабочей папке появились
новые документы, и перечисли их».

Как это работает:

    поток-сторож (daemon) просыпается раз в 20 секунд и ставит запуск в
    durable queue. Worker родительского процесса supervises каждый агентный
    цикл в fresh Linux process; модель получает ту же инструкцию и инструменты,
    что в чате, но blocked inference/tool не может заблокировать queue.

Честные ограничения, о которых надо помнить (и которые видит человек):

  * watcher/queue живут внутри процесса SparkOS, а run изолирован в child
    process. Выключили компьютер — задачи не выполняются. Пропущенные запуски
    помечаются «пропущено», а не «выполнено»: врать про сделанное нельзя;
  * задача выполняется на текущем уровне доступа. Повысить себе уровень
    она не может — это проверяется в tools.py, а не здесь;
  * не чаще одного раза в минуту, не больше 50 задач, hard timeout 10 минут
    на выполнение. Persistent parent-side supervisor/subreaper завершает process
    group и observed descendant tree с одним bounded cleanup deadline, переживая
    exit/SIGKILL worker leader; escape, survivor или неизвестный /proc дают
    cleanup_complete=False и retryable=False. Isolation — fault containment,
    не sandbox против вредоносного native code и не exactly-once proof.

Хранение: ~/.sparkos/schedule.json — обычный JSON, который можно открыть
и поправить руками.
"""
from __future__ import annotations

import copy
import json
import re
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import config, jobs

SCHEDULE_PATH = config.DATA_DIR / "schedule.json"
HISTORY_PATH = config.DATA_DIR / "schedule_history.jsonl"
NOTIFY_PATH = config.DATA_DIR / "notifications.jsonl"

TICK_SECONDS = 20           # как часто сторож смотрит на часы
MIN_INTERVAL_SEC = 60       # чаще минуты — нельзя
MAX_TASKS = 50
MAX_RUNTIME_SEC = 600       # 10 минут на выполнение
MAX_HISTORY = 20            # сколько запусков хранить на задачу
STOP_TIMEOUT_SEC = 6.0      # общий bounded cleanup для queue + watcher

_lock = threading.Lock()
_worker: threading.Thread | None = None
_stop = threading.Event()

# Понедельник = 0, как в datetime.weekday()
_DAYS_RU = {
    "пн": 0, "пон": 0, "понедельник": 0, "понедельникам": 0, "понедельники": 0,
    "вт": 1, "втор": 1, "вторник": 1, "вторникам": 1, "вторники": 1,
    "ср": 2, "сред": 2, "среда": 2, "средам": 2, "среды": 2,
    "чт": 3, "чет": 3, "четверг": 3, "четвергам": 3, "четверги": 3,
    "пт": 4, "пят": 4, "пятница": 4, "пятницам": 4, "пятницы": 4,
    "сб": 5, "суб": 5, "суббота": 5, "субботам": 5, "субботы": 5,
    "вс": 6, "вос": 6, "воскресенье": 6, "воскресеньям": 6, "воскресенья": 6,
}


# ── расписание: разбор и вычисление следующего запуска ──────────────────────
def parse_when(when: str) -> dict:
    """
    Превратить человеческую фразу в правило расписания.

    Понимает:
      «каждый день в 9:00»      → {"kind": "daily", "at": "09:00"}
      «каждый час»              → {"kind": "every", "seconds": 3600}
      «каждые 30 минут»         → {"kind": "every", "seconds": 1800}
      «через 2 часа»            → {"kind": "once", "at": "2026-11-28T19:00"}
      «по понедельникам в 10»   → {"kind": "weekly", "days": [0], "at": "10:00"}
      «завтра в 8:30»           → {"kind": "once", ...}

    Бросает ValueError с понятным текстом, если не понял.
    """
    if not when or not str(when).strip():
        raise ValueError("не указано, когда выполнять")
    raw = str(when).strip().lower().replace("ё", "е")

    # уже структурированное: daily:09:00, every:30m, once:2026-11-29T10:00
    if ":" in raw and re.match(r"^(daily|weekly|every|once)\b", raw):
        return _parse_structured(raw)

    # «каждые N минут/часов/дней»
    m = re.search(r"каждые?\s+(\d+)\s*(минут|мин|час|ч|день|дн|сут)", raw)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        mult = 60 if unit.startswith(("минут", "мин")) else \
               3600 if unit.startswith(("час", "ч")) else 86400
        return _every(n * mult)

    # «каждый час», «каждый день в 9:00», «каждое утро в 8»
    if re.search(r"каждый\s+час\b", raw):
        return _every(3600)
    m = re.search(r"(?:каждый день|ежедневно|каждое утро|каждый вечер)\s*(?:в\s*)?"
                  r"(\d{1,2})(?:[:.](\d{2}))?", raw)
    if m:
        hh, mm = _hm(m.group(1), m.group(2))
        if "вечер" in raw and hh < 12:
            hh += 12
        if "утро" in raw and hh == 12:
            hh = 0
        return {"kind": "daily", "at": f"{hh:02d}:{mm:02d}"}
    if re.search(r"каждый день|ежедневно", raw):
        return {"kind": "daily", "at": "09:00"}

    # «по понедельникам в 10:00», «по будням в 9»
    if "по будням" in raw or "по будням" in raw:
        m = re.search(r"в\s*(\d{1,2})(?:[:.](\d{2}))?", raw)
        hh, mm = _hm(m.group(1), m.group(2)) if m else (9, 0)
        return {"kind": "weekly", "days": [0, 1, 2, 3, 4], "at": f"{hh:02d}:{mm:02d}"}
    m = re.search(r"по\s+([а-я,\s]+?)(?:\s+в\s+(\d{1,2})(?:[:.](\d{2}))?)?$", raw)
    if m and any(w in m.group(1) for w in _DAYS_RU):
        days = sorted({_DAYS_RU[w.strip()] for w in re.split(r"[,\s]+", m.group(1))
                       if w.strip() in _DAYS_RU})
        hh, mm = _hm(m.group(2), m.group(3)) if m.group(2) else (9, 0)
        if days:
            return {"kind": "weekly", "days": days, "at": f"{hh:02d}:{mm:02d}"}

    # «через N минут/часов»
    m = re.search(r"через\s+(\d+)\s*(минут|мин|час|ч|день|дн)", raw)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        delta = timedelta(minutes=n) if unit.startswith(("минут", "мин")) else \
                timedelta(hours=n) if unit.startswith(("час", "ч")) else \
                timedelta(days=n)
        at = datetime.now() + delta
        return {"kind": "once", "at": at.strftime("%Y-%m-%dT%H:%M")}

    # «завтра в 10:00», «сегодня в 18:00»
    m = re.search(r"(завтра|сегодня)\s*(?:в\s*)?(\d{1,2})(?:[:.](\d{2}))?", raw)
    if m:
        hh, mm = _hm(m.group(2), m.group(3))
        base = datetime.now() + (timedelta(days=1) if m.group(1) == "завтра" else timedelta())
        at = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if m.group(1) == "сегодня" and at < datetime.now():
            at += timedelta(days=1)
        return {"kind": "once", "at": at.strftime("%Y-%m-%dT%H:%M")}

    raise ValueError(
        f"Не понял, когда выполнять: «{when}». "
        "Примеры: «каждый день в 9:00», «каждый час», «каждые 30 минут», "
        "«по понедельникам в 10:00», «через 2 часа», «завтра в 8:30»."
    )


def _hm(h, m) -> tuple[int, int]:
    hh = int(h or 0)
    mm = int(m or 0)
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"неверное время: {hh}:{mm:02d}")
    return hh, mm


def _every(seconds: int) -> dict:
    if seconds < MIN_INTERVAL_SEC:
        raise ValueError(f"слишком часто: минимальный интервал — {MIN_INTERVAL_SEC} с "
                         "(раз в минуту)")
    return {"kind": "every", "seconds": int(seconds)}


def _parse_structured(raw: str) -> dict:
    parts = raw.split(":")
    kind = parts[0]
    if kind == "daily":
        at = ":".join(parts[1:]) or "09:00"
        hh, _, mm = at.partition(":")
        hh, mm = _hm(hh, mm)
        return {"kind": "daily", "at": f"{hh:02d}:{mm:02d}"}
    if kind == "every":
        val = parts[1] if len(parts) > 1 else "1h"
        m = re.match(r"^(\d+)([smhd])$", val)
        if not m:
            raise ValueError("формат: every:30m, every:2h, every:1d")
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
        return _every(int(m.group(1)) * mult)
    if kind == "weekly":
        days_raw, _, at = (parts[1] if len(parts) > 1 else ""), None, ":".join(parts[2:])
        days = []
        for d in days_raw.split(","):
            d = d.strip().lower()
            if d.isdigit():
                days.append(int(d) % 7)
            elif d in _DAYS_RU:
                days.append(_DAYS_RU[d])
        if not days:
            raise ValueError("формат: weekly:mon,wed:18:00")
        hh, mm = _hm(*(at or "09:00").split(":")[:2])
        return {"kind": "weekly", "days": sorted(set(days)), "at": f"{hh:02d}:{mm:02d}"}
    if kind == "once":
        at = ":".join(parts[1:])
        return {"kind": "once", "at": at}
    raise ValueError(f"неизвестный тип расписания: {kind}")


def next_run(rule: dict, after: datetime | None = None) -> datetime | None:
    """Когда задача должна выполниться в следующий раз (после указанного момента)."""
    now = after or datetime.now()
    kind = rule.get("kind")
    if kind == "every":
        sec = max(int(rule.get("seconds") or 60), MIN_INTERVAL_SEC)
        return now + timedelta(seconds=sec)
    if kind == "daily":
        hh, mm = map(int, (rule.get("at") or "09:00").split(":"))
        at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if at <= now:
            at += timedelta(days=1)
        return at
    if kind == "weekly":
        hh, mm = map(int, (rule.get("at") or "09:00").split(":"))
        days = rule.get("days") or [0]
        for shift in range(0, 8):
            cand = (now + timedelta(days=shift)).replace(
                hour=hh, minute=mm, second=0, microsecond=0)
            if cand > now and cand.weekday() in days:
                return cand
        return None
    if kind == "once":
        try:
            return datetime.fromisoformat(str(rule.get("at")))
        except ValueError:
            return None
    return None


def describe(rule: dict) -> str:
    """Человеческое описание правила — чтобы человек видел, что настроил."""
    kind = rule.get("kind")
    if kind == "every":
        sec = int(rule.get("seconds") or 60)
        if sec % 3600 == 0:
            return f"каждые {sec // 3600} ч"
        if sec % 60 == 0:
            return f"каждые {sec // 60} мин"
        return f"каждые {sec} с"
    if kind == "daily":
        return f"каждый день в {rule.get('at')}"
    if kind == "weekly":
        names = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
        ds = ", ".join(names[d] for d in rule.get("days") or [])
        return f"по {ds} в {rule.get('at')}"
    if kind == "once":
        return f"один раз: {rule.get('at')}"
    return "неизвестно"


# ── хранилище ───────────────────────────────────────────────────────────────
def _load() -> list[dict]:
    if not SCHEDULE_PATH.exists():
        return []
    try:
        data = json.loads(SCHEDULE_PATH.read_text("utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def _save(tasks: list[dict]) -> None:
    # папка данных может не существовать (первый запуск) — создаём здесь,
    # иначе os.replace падает с FileNotFoundError
    SCHEDULE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SCHEDULE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(tasks, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(SCHEDULE_PATH)


def list_tasks() -> list[dict]:
    """Все задачи с человеческим описанием и понятным статусом."""
    out = []
    for t in _load():
        rule = t.get("rule") or {}
        nxt = next_run(rule) if t.get("enabled", True) else None
        out.append({
            "id": t.get("id"),
            "title": t.get("title") or (t.get("prompt") or "")[:60],
            "prompt": t.get("prompt"),
            "when": t.get("when"),
            "human": describe(rule),
            "enabled": bool(t.get("enabled", True)),
            "next": nxt.strftime("%d.%m %H:%M") if nxt else "—",
            "next_ts": nxt.timestamp() if nxt else None,
            "last": t.get("last_run"),
            "last_status": t.get("last_status"),
            "last_job_id": t.get("last_job_id"),
            "runs": len(t.get("history") or []),
        })
    return out


def add(prompt: str, when: str, title: str = "") -> dict:
    """Создать задачу. Возвращает её описание или бросает ValueError."""
    prompt = (prompt or "").strip()
    if not prompt:
        raise ValueError("не указано, что делать")
    if len(prompt) > 2000:
        raise ValueError("инструкция слишком длинная (до 2000 символов)")
    rule = parse_when(when)
    with _lock:
        tasks = _load()
        if len(tasks) >= MAX_TASKS:
            raise ValueError(f"уже {MAX_TASKS} задач — больше нельзя. Удалите лишние.")
        for t in tasks:
            if (t.get("prompt") or "").strip() == prompt and t.get("when") == when:
                raise ValueError("точно такая задача уже есть")
        task = {
            "id": uuid.uuid4().hex[:8],
            "title": (title or "").strip() or prompt[:60],
            "prompt": prompt,
            "when": when,
            "rule": rule,
            "enabled": True,
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "last_run": None,
            "last_status": None,
            "history": [],
        }
        tasks.append(task)
        _save(tasks)
    return write_notice("schedule_created", f"Задача создана: {task['title']} — {describe(rule)}") or task


def remove(task_id: str) -> tuple[bool, str]:
    with _lock:
        tasks = _load()
        for i, t in enumerate(tasks):
            if t.get("id") == task_id:
                gone = tasks.pop(i)
                _save(tasks)
                return True, f"Задача удалена: {gone.get('title')}"
        return False, "Задача не найдена"


def toggle(task_id: str) -> tuple[bool, str, bool]:
    with _lock:
        tasks = _load()
        for t in tasks:
            if t.get("id") == task_id:
                t["enabled"] = not t.get("enabled", True)
                _save(tasks)
                state = "включена" if t["enabled"] else "выключена"
                return True, f"Задача {state}: {t.get('title')}", t["enabled"]
        return False, "Задача не найдена", False


# ── уведомления (человек должен узнать о результате) ─────────────────────────
def write_notice(kind: str, text: str, task_id: str = "") -> None:
    try:
        NOTIFY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(NOTIFY_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "ts": time.time(), "kind": kind, "text": text, "task": task_id,
                "seen": False,
            }, ensure_ascii=False) + "\n")
    except OSError:
        pass


def notifications(since: float = 0) -> list[dict]:
    if not NOTIFY_PATH.exists():
        return []
    out = []
    try:
        for line in NOTIFY_PATH.read_text("utf-8").splitlines()[-200:]:
            try:
                n = json.loads(line)
            except json.JSONDecodeError:
                continue
            if float(n.get("ts") or 0) > since:
                out.append(n)
    except OSError:
        return []
    return out


def clear_notifications() -> None:
    try:
        NOTIFY_PATH.unlink(missing_ok=True)
    except OSError:
        pass


# ── выполнение ──────────────────────────────────────────────────────────────
def _result_to_ipc(result) -> dict:
    """Serialize a ToolResult without pickling arbitrary tool objects."""
    from . import jobs as jobmod
    data = jobmod._safe_value(result.to_dict(), max_chars=jobmod.MAX_RESULT_CHARS)
    return {"result": data, "execution_started": result.execution_started}


def _root_result_to_ipc(result: dict) -> dict:
    """Return only a small validated root-helper DTO, never a raw process object."""
    from . import run_isolation
    from .run_isolation import RunIsolationError
    if (not isinstance(result, dict) or type(result.get("ok")) is not bool
            or type(result.get("returncode")) is not int
            or result["ok"] != (result["returncode"] == 0)
            or any(key in result and not isinstance(result[key], str)
                   for key in ("text", "error", "stdout", "stderr"))
            or ("meta" in result and not isinstance(result["meta"], dict))):
        raise RunIsolationError("некорректный root helper result")
    allowed = {
        "ok": bool(result.get("ok")),
        "returncode": result.get("returncode"),
        "text": str(result.get("text") or "")[:4000],
        "error": str(result.get("error") or "")[:4000],
        "stdout": str(result.get("stdout") or "")[:4000],
        "stderr": str(result.get("stderr") or "")[:4000],
        "meta": result.get("meta") if isinstance(result.get("meta"), dict) else {},
    }
    data = jobs._safe_value(allowed, max_chars=2000)
    run_isolation._ipc_encode(data)  # preflight the actual bounded wire DTO
    return data


def _result_from_ipc(payload: dict):
    """Rebuild only the bounded ToolResult DTO received from the parent."""
    from . import tools
    from .run_isolation import RunIsolationError
    if (not isinstance(payload, dict)
            or set(payload) != {"result", "execution_started"}
            or not isinstance(payload.get("result"), dict)
            or type(payload.get("execution_started")) is not bool):
        raise RunIsolationError("повреждённый approval result от parent")
    data = payload["result"]
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    result = tools.ToolResult(bool(data.get("ok")), str(data.get("text") or ""), dict(meta))
    marker = payload.get("execution_started")
    if marker is False:
        result.preflight()
    elif marker is True:
        result._execution_started = True
    return result


def _parent_approval(message: dict, *, job_id: str = "",
                     approval_id: str = "") -> dict:
    """Create or consume an isolated approval after parent-side preflight.

    No path in this callback enters ``tool.run()`` in the parent.  A retry is
    valid only for the exact durable job, approval ID, tool name and arguments.
    """
    from . import run_isolation, tools
    from .run_isolation import RunIsolationError
    if (not isinstance(message, dict) or set(message) != {"kind", "name", "args"}
            or message.get("kind") != "approval"):
        raise RunIsolationError("некорректный approval request DTO")
    name = message.get("name")
    args = message.get("args")
    if (not isinstance(name, str) or not name or len(name) > 128
            or not isinstance(args, dict)):
        raise RunIsolationError("некорректный approval request от worker")
    args_size = len(run_isolation._ipc_encode(args))
    if args_size > jobs.MAX_PAYLOAD_CHARS:
        raise RunIsolationError("approval args превышают bounded IPC limit")
    if len(str(job_id)) > 128 or len(str(approval_id)) > 128:
        raise RunIsolationError("некорректный isolated approval context")
    if approval_id:
        if not job_id:
            raise RunIsolationError("isolated retry без durable job identity")
        matched = tools.isolated_approval_match(
            job_id, approval_id, name, args, consume=False)
        if matched is None:
            raise RunIsolationError(
                "isolated approval не совпадает с job/name/args или уже использован")
        # Policy and admin authority are repeated in the parent before the
        # one-time grant.  _preflight_only still prohibits parent tool.run().
        preflight = tools.call(name, args, approved=True, _preflight_only=True)
        meta = preflight.meta or {}
        if (preflight.execution_started is not False
                or not meta.get("preflight_only")
                or any(meta.get(key) for key in
                       ("approval_required", "admin_required", "denied"))):
            raise RunIsolationError("повторный parent preflight отклонил isolated retry")
        granted = tools.isolated_approval_match(
            job_id, approval_id, name, args, consume=True)
        if granted is None:
            raise RunIsolationError("isolated approval было consumed параллельно")
        result = tools.ToolResult(
            True, "Одноразовое разрешение выдано isolated worker",
            {"isolated_approval_granted": True, "approval_id": str(approval_id),
             "isolated_job_id": str(job_id)}).preflight()
        return _result_to_ipc(result)
    result = tools.call(name, args, _preflight_only=True,
                        _isolated_job_id=str(job_id))
    meta = result.meta or {}
    if not meta.get("approval_required") or not meta.get("approval_id"):
        raise RunIsolationError("parent preflight не подтвердил approval request; worker остановлен")
    return _result_to_ipc(result)


def _run_one_child_loop(conn, task: dict) -> dict:
    """Run the existing agent loop inside the supervised child process."""
    from . import admin_gate, agent, run_isolation, tools
    from .engine import engine
    from .run_isolation import RunIsolationError

    engine.prepare_isolated_child()
    t0 = time.time()
    monotonic_start = time.monotonic()
    prompt = task.get("prompt") or ""
    history = [{"role": "user", "content":
                f"[Запланированная задача]\n{prompt}\n\n"
                "Выполни это. Если нужно — используй инструменты. "
                "В конце коротко отчитайся: что сделано и что получилось."}]
    answer: list[str] = []
    saw_error = False
    level = tools.current_level()
    original_request = tools._request_approval
    request_lock = threading.RLock()
    local = threading.local()

    def approval_via_parent_locked(name: str, args: dict, *, isolated_job_id: str = ""):
        if isolated_job_id:
            raise RunIsolationError("child не может назначить parent approval context")
        args_size = len(run_isolation._ipc_encode(args))
        if args_size > jobs.MAX_PAYLOAD_CHARS:
            raise RunIsolationError("approval args превышают bounded IPC limit")
        run_isolation._ipc_send(conn, {"kind": "approval", "name": name, "args": args})
        message = run_isolation._ipc_recv(conn)
        if (not isinstance(message, dict)
                or set(message) != {"kind", "result"}
                or message.get("kind") != "approval_result"):
            raise RunIsolationError("parent закрыл approval IPC")
        result = _result_from_ipc(message.get("result") or {})
        meta = result.meta or {}
        if meta.get("isolated_approval_granted") is True:
            approval_id = str(meta.get("approval_id") or "")
            if not approval_id or len(approval_id) > 128:
                raise RunIsolationError("некорректный isolated approval grant")
            # Parent already repeated policy/admin preflight and consumed the
            # exact grant.  Only this child-side call may enter tool.run().
            local.approval_id = approval_id
            try:
                executed = tools.call(name, args, approved=True,
                                      _isolated_approval_granted=True)
            finally:
                local.approval_id = ""
            executed.meta = {**(executed.meta or {}),
                             "isolated_approval_id": approval_id,
                             "isolated_approval_granted": True}
            return executed
        return result

    def approval_via_parent(name: str, args: dict, *, isolated_job_id: str = ""):
        # A single duplex stream carries request/response pairs.  Serialize the
        # whole transaction so parallel tools cannot consume each other's reply.
        with request_lock:
            return approval_via_parent_locked(
                name, args, isolated_job_id=isolated_job_id)

    def root_via_parent(action: str, payload: dict, timeout: float) -> dict:
        approval_id = str(getattr(local, "approval_id", "") or "")
        if not approval_id:
            raise admin_gate.AdminRequired(
                "root broker требует активный exact isolated approval grant")
        with request_lock:
            run_isolation._ipc_send(conn, {
                "kind": "root", "approval_id": approval_id,
                "action": action, "payload": payload, "timeout": timeout,
            })
            remaining_run = max(
                0.05, monotonic_start + MAX_RUNTIME_SEC - time.monotonic())
            end = time.monotonic() + min(float(timeout) + 2.0, remaining_run)
            while True:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise run_isolation.IPCTimeoutError(
                        "bounded root broker response deadline exceeded")
                try:
                    readable = conn.poll(min(run_isolation.POLL_SECONDS, remaining))
                except (OSError, ValueError) as exc:
                    raise RunIsolationError(f"root broker poll failed: {exc}") from exc
                if readable:
                    message = run_isolation._ipc_recv(conn)
                    break
            if (not isinstance(message, dict)
                    or set(message) != {"kind", "approval_id", "result"}
                    or message.get("kind") != "root_result"
                    or message.get("approval_id") != approval_id
                    or not isinstance(message.get("result"), dict)):
                raise RunIsolationError("некорректный root broker response")
            result = message["result"]
            if (set(result) != {"ok", "returncode", "text", "error",
                                "stdout", "stderr", "meta"}
                    or type(result.get("ok")) is not bool
                    or type(result.get("returncode")) is not int
                    or not isinstance(result.get("meta"), dict)
                    or any(not isinstance(result.get(key), str)
                           for key in ("text", "error", "stdout", "stderr"))):
                raise RunIsolationError("некорректный root helper result DTO")
            return result

    previous_root_broker = admin_gate._set_isolated_root_broker(root_via_parent)
    tools._request_approval = approval_via_parent
    try:
        for ev in agent.run(engine, history, [], chat_id=f"sched-{task.get('id')}"):
            kind = ev.get("type")
            if kind == "token":
                answer.append(ev.get("t") or "")
            run_isolation._ipc_send(conn, {
                "kind": "progress", "event": str(kind or "")[:40],
                "chars": len("".join(answer))})
            if kind == "error":
                saw_error = True
                answer.append(f"\n[ошибка: {ev.get('message')}]")
                if ev.get("not_ready"):
                    return {"ok": False, "status": "нет модели",
                            "text": "Модель не выбрана — задача не выполнена."}
            elif kind == "tool_result" and ev.get("_approval_result") is not None:
                # The child never approves on behalf of a person.  The parent
                # owns the authoritative in-memory approval queue.
                result = ev.get("_approval_result")
                meta = result.meta if result is not None else ev.get("meta") or {}
                return {
                    "ok": False,
                    "status": "ожидает подтверждения",
                    "waiting_approval": True,
                    "approval_id": meta.get("approval_id"),
                    "text": result.text if result is not None else ev.get("text", ""),
                    "seconds": round(time.time() - t0, 1),
                    "level": level,
                }
            elif kind == "done":
                break
            # Cooperative check remains as defense in depth; the parent-side
            # process deadline is authoritative even when next() is blocked.
            if time.time() - t0 > MAX_RUNTIME_SEC:
                return {"ok": False, "status": "таймаут", "timeout": True,
                        "retryable": False,
                        "text": f"Задача прервана: hard timeout {MAX_RUNTIME_SEC:g} сек."}
    except RunIsolationError:
        raise
    except jobs.JobCancelled as exc:
        return {"ok": False, "status": "отменено", "cancelled": True,
                "text": str(exc)}
    except Exception as e:  # noqa: BLE001 — планировщик не должен падать
        return {"ok": False, "status": "сбой",
                "text": f"Сбой выполнения: {e}\n{traceback.format_exc()[-500:]}"}
    finally:
        tools._request_approval = original_request
        admin_gate._set_isolated_root_broker(previous_root_broker)

    text = "".join(answer).strip()
    dt = round(time.time() - t0, 1)
    if saw_error:
        return {"ok": False, "status": "сбой",
                "text": text or "Задача завершилась с ошибкой.",
                "seconds": dt, "level": level}
    return {"ok": True, "status": "выполнено", "text": text or "(пустой ответ)",
            "seconds": dt, "level": level}


def _run_one_child(conn, task: dict) -> dict:
    """Bound the child DTO before the JSON IPC frame reaches the parent."""
    result = _run_one_child_loop(conn, task)
    return jobs._safe_value(result, max_chars=jobs.MAX_RESULT_CHARS)


def _run_one(task: dict, ctx: jobs.JobContext | None = None, *,
             start_method: str = "spawn", approval_id: str = "") -> dict:
    """Execute one scheduled run behind a hard process deadline.

    ``start_method`` is an explicit embedding/test hook.  Production uses
    ``spawn`` so a multithreaded server never forks with held locks.  Synthetic
    fault-injection tests may select ``fork`` to carry their mocks into the
    same real supervisor; they do not bypass process kill or deadline logic.
    """
    from . import admin_gate, run_isolation, tools
    from .engine import engine as parent_engine
    from .run_isolation import RunIsolationError, Supervision, supervise

    t0 = time.time()
    monotonic_start = time.monotonic()
    level = tools.current_level()
    try:
        acquired = parent_engine.acquire_isolated_run()
    except Exception as exc:  # config/engine failure must not start a child
        return {"ok": False, "status": "сбой",
                "text": f"Не удалось зарезервировать model engine: {exc}",
                "seconds": round(time.time() - t0, 1), "level": level,
                "worker_pid": None, "cleanup_complete": False,
                "execution_started": False, "retryable": False}
    if not acquired:
        return {"ok": False, "status": "движок занят", "engine_busy": True,
                "text": "Модель уже используется чатом или другим запуском; scheduled run не начат.",
                "seconds": round(time.time() - t0, 1), "level": level,
                "worker_pid": None, "cleanup_complete": True,
                "execution_started": False, "retryable": False}

    def cancelled() -> bool:
        if ctx is None:
            return False
        return _stop.is_set() or bool(ctx.cancelled())

    def heartbeat(info: dict) -> None:
        if ctx is not None:
            # Keep the human-readable checkpoint small, and pass the separate
            # bounded identity DTO to the queue for crash-recovery checks.
            ctx.heartbeat({"phase": "agent", "task_id": task.get("id"),
                           "chars": int(info.get("chars") or 0),
                           "worker_pid": info.get("pid"),
                           "worker": info})

    def ready(info: dict) -> None:
        if ctx is None:
            return
        register = getattr(ctx, "register_worker", None)
        if register is not None and not register(info):
            raise RunIsolationError("durable queue не подтвердил worker identity")

    job_key = str(getattr(ctx, "job_id", "") or
                  f"detached:{task.get('id') or 'run'}")[:128]
    grant_lock = threading.RLock()
    granted: dict[str, Any] = {}
    root_consumed = False

    def parent_approval(message: dict) -> dict:
        response = _parent_approval(message, job_id=job_key,
                                    approval_id=str(approval_id))
        data = response.get("result") if isinstance(response, dict) else {}
        meta = data.get("meta") if isinstance(data, dict) else {}
        if isinstance(meta, dict) and meta.get("isolated_approval_granted") is True:
            with grant_lock:
                if granted:
                    raise RunIsolationError("multiple isolated grants in one attempt")
                granted.update({
                    "approval_id": str(meta.get("approval_id") or ""),
                    "name": str(message.get("name") or ""),
                    "args": copy.deepcopy(message.get("args") or {}),
                })
        return response

    def parent_root(message: dict) -> dict:
        nonlocal root_consumed
        if (not isinstance(message, dict) or set(message) != {
                "kind", "approval_id", "action", "payload", "timeout"}
                or message.get("kind") != "root"):
            raise RunIsolationError("некорректный root broker DTO")
        action = message.get("action")
        payload = message.get("payload")
        raw_timeout = message.get("timeout")
        if (not isinstance(action, str) or not isinstance(payload, dict)
                or isinstance(raw_timeout, bool)
                or not isinstance(raw_timeout, (int, float))):
            raise RunIsolationError("некорректные root broker parameters")
        with grant_lock:
            if (not granted
                    or message.get("approval_id") != granted.get("approval_id")):
                raise RunIsolationError("root broker без matching isolated grant")
            if root_consumed:
                raise RunIsolationError("one-time root broker уже consumed")
            try:
                expected = tools.root_request_for_isolated_call(
                    str(granted.get("name") or ""), granted.get("args") or {})
            except Exception as exc:
                raise RunIsolationError(f"root request вне approved allowlist: {exc}") from exc
            if expected is None:
                raise RunIsolationError("approved tool не имеет root operation")
            expected_action, expected_payload, expected_timeout = expected
            try:
                run_isolation._ipc_validate_dto(payload)
                run_isolation._ipc_validate_dto(expected_payload)
                actual_wire = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":"), allow_nan=False)
                expected_wire = json.dumps(expected_payload, ensure_ascii=False,
                                           sort_keys=True, separators=(",", ":"),
                                           allow_nan=False)
                actual_timeout = float(raw_timeout)
            except (TypeError, ValueError, OverflowError) as exc:
                raise RunIsolationError("некорректный canonical root request") from exc
            if (action != expected_action or actual_wire != expected_wire
                    or actual_timeout != float(expected_timeout)):
                raise RunIsolationError("root action/payload/timeout не совпали с approval")
            # Consume before entering the helper: timeout/crash/uncertain output
            # must never make the same privileged operation replayable.
            root_consumed = True
            remaining = monotonic_start + MAX_RUNTIME_SEC - time.monotonic()
            if remaining <= 0:
                raise run_isolation.IPCTimeoutError("root broker run deadline exceeded")
            if admin_gate._ROOT_BROKER is not None:
                raise RunIsolationError("recursive parent root broker запрещён")
            try:
                result = admin_gate.run_root(
                    expected_action, expected_payload,
                    timeout=min(float(expected_timeout), remaining))
            except Exception as exc:
                raise RunIsolationError(f"root broker helper failed: {exc}") from exc
            return _root_result_to_ipc(result)

    outcome = None
    try:
        outcome = supervise(
            _run_one_child, (dict(task),), timeout=MAX_RUNTIME_SEC,
            cancel=cancelled if ctx is not None else None,
            heartbeat=heartbeat if ctx is not None else None,
            approval=parent_approval,
            root=parent_root,
            on_ready=ready if ctx is not None else None,
            start_method=start_method,
        )
    except Exception as exc:  # supervisor normally contains its own errors
        outcome = Supervision("error", error=f"ошибка supervisor: {exc}")
    finally:
        try:
            parent_engine.release_isolated_run()
        except Exception as exc:
            outcome = Supervision("error", pid=outcome.pid if outcome is not None else None,
                                  error=f"ошибка освобождения parent engine: {exc}",
                                  cleanup_complete=False)
    dt = round(time.time() - t0, 1)
    base = {"seconds": dt, "level": level, "worker_pid": outcome.pid,
            "supervisor_pid": outcome.supervisor_pid,
            "cleanup_complete": outcome.cleanup_complete,
            "escape_detected": outcome.escape_detected,
            "cleanup_error": outcome.cleanup_error[:2000],
            "survivor_pids": list(outcome.survivor_pids[:20])}

    if (outcome.reason == "completed" and outcome.cleanup_complete
            and isinstance(outcome.value, dict)):
        # Bound again at the trust boundary; never store arbitrary objects
        # received from the child in queue/history storage.
        result = jobs._safe_value(outcome.value, max_chars=jobs.MAX_RESULT_CHARS)
        result.update(base)
        result["seconds"] = dt
        result.setdefault("level", level)
        return result

    if not outcome.cleanup_complete:
        status = "сбой"
        text = (outcome.error or "Worker не остановлен корректно") + \
               "; cleanup parent/worker не подтверждён, повтор запрещён."
    elif outcome.reason == "timeout":
        status = "таймаут"
        text = (f"Задача прервана: hard timeout {MAX_RUNTIME_SEC:g} сек "
                f"(лимит {MAX_RUNTIME_SEC // 60} мин); worker остановлен.")
    elif outcome.reason == "cancelled":
        status = "отменено"
        text = "Задача отменена человеком; worker остановлен."
    else:
        status = "сбой"
        text = f"Сбой изолированного выполнения: {outcome.error or 'worker не вернул result'}"
    return {"ok": False, "status": status, "text": text,
            "cancelled": outcome.reason == "cancelled",
            "timeout": outcome.reason == "timeout",
            "execution_started": outcome.pid is not None,
            "retryable": False, **base}


def _task(task_id: str) -> dict | None:
    return next((t for t in _load() if t.get("id") == task_id), None)


def _enqueue_task(task: dict, manual: bool = False, slot: str = "") -> dict:
    """Создать ровно один durable run для задачи расписания."""
    task_id = str(task.get("id") or "")
    if not task_id:
        raise ValueError("у задачи нет id")
    dedup = f"schedule:{task_id}:{'manual' if manual else slot}"
    return jobs.enqueue(
        "schedule",
        {"task_id": task_id, "manual": bool(manual), "slot": slot},
        title=str(task.get("title") or task.get("prompt") or task_id)[:160],
        dedup_key=dedup,
        verifier={"kind": "result_field", "field": "status", "equals": "выполнено"},
        metadata={"task_id": task_id, "manual": bool(manual),
                  "isolation": "process"},
        max_attempts=3,
    )


def _store_result(task_id: str, task: dict, res: dict,
                  manual: bool = False, job_id: str = "") -> None:
    """Записать историю расписания после завершения durable job."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        tasks = _load()
        for current in tasks:
            if current.get("id") != task_id:
                continue
            current["last_run"] = stamp
            current["last_status"] = res.get("status")
            if job_id:
                current["last_job_id"] = job_id
            rule = current.get("rule") or {}
            # «один раз» после успешного выполнения выключается. Если job
            # ждёт approval/упал, человек может явно возобновить его.
            if rule.get("kind") == "once" and res.get("ok"):
                current["enabled"] = False
            hist = list(current.get("history") or [])
            hist.append({
                "at": stamp,
                "status": res.get("status"),
                "seconds": res.get("seconds"),
                "text": (res.get("text") or "")[:2000],
                "manual": manual,
                "job_id": job_id or None,
            })
            current["history"] = hist[-MAX_HISTORY:]
            break
        _save(tasks)

    head = (res.get("text") or "").strip().splitlines()
    brief = head[0][:200] if head else "(нет ответа)"
    kind = "schedule_run" if res.get("ok") else "schedule_failed"
    if res.get("waiting_approval"):
        kind = "schedule_waiting"
    if res.get("cancelled"):
        kind = "schedule_cancelled"
    suffix = f" · job {job_id}" if job_id else ""
    write_notice(kind, f"{task.get('title')}: {res.get('status')} — {brief}{suffix}", task_id)

    try:
        from . import agent as agent_mod
        agent_mod.journal({"event": "schedule_run", "task": task_id,
                           "job": job_id, "status": res.get("status"),
                           "text": (res.get("text") or "")[:1000]})
    except Exception:  # noqa: BLE001
        pass


def _queue_worker(job: dict, ctx: jobs.JobContext) -> jobs.JobOutcome:
    """Общий обработчик durable queue: расписание и image-generation."""
    if str(job.get("kind") or "") == "image_generation":
        from . import imagegen
        return imagegen.run_job(job, ctx)
    if str(job.get("kind") or "") == "image_model_install":
        return jobs.JobOutcome.waiting_for(
            {"reason": "manual_model_install", "message": "Установка тяжёлой image-модели подтверждена, но каталог нужно положить вручную."},
            {"status": "approved_manual"},
        )
    payload = job.get("payload") or {}
    task_id = str(payload.get("task_id") or "")
    task = _task(task_id)
    if not task:
        return jobs.JobOutcome.failure("задача расписания больше не существует")
    if ctx.cancelled():
        result = {"ok": False, "status": "отменено", "cancelled": True,
                  "text": "Задача отменена до запуска."}
        _store_result(task_id, task, result, bool(payload.get("manual")), job.get("id", ""))
        return jobs.JobOutcome.cancelled(result)

    retry_approval_id = str(job.get("approval_id") or "")
    if retry_approval_id:
        result = _run_one(task, ctx, approval_id=retry_approval_id)
    else:
        # Keep the original embedding/test hook signature for first attempts.
        result = _run_one(task, ctx)
    if ctx.cancelled() and result.get("ok"):
        result = {"ok": False, "status": "отменено", "cancelled": True,
                  "text": "Задача отменена человеком до фиксации результата.",
                  "seconds": result.get("seconds"), "level": result.get("level")}
    manual = bool(payload.get("manual"))
    job_id = str(job.get("id") or "")
    _store_result(task_id, task, result, manual, job_id)
    if result.get("waiting_approval"):
        return jobs.JobOutcome.waiting_for(
            {"reason": "approval", "approval_id": result.get("approval_id"),
             "message": "нужно явное подтверждение человека; после него возобновите job"},
            result=result,
        )
    if result.get("cancelled"):
        return jobs.JobOutcome.cancelled(result)
    if result.get("ok"):
        return jobs.JobOutcome.success(result)
    return jobs.JobOutcome.failure(result.get("text") or result.get("status") or "ошибка",
                                  result=result, retryable=False)


def run_now(task_id: str) -> tuple[bool, str, str | None]:
    """Поставить задачу в durable queue немедленно — кнопка «Выполнить сейчас»."""
    task = _task(task_id)
    if not task:
        return False, "Задача не найдена", None
    try:
        queued = _enqueue_task(task, manual=True, slot="manual")
    except (ValueError, jobs.JobError) as exc:
        return False, str(exc), None
    job = queued.get("job") or {}
    job_id = str(job.get("id") or "")
    with _lock:
        tasks = _load()
        for current in tasks:
            if current.get("id") == task_id:
                current["last_job_id"] = job_id
                _save(tasks)
                break
    if queued.get("deduplicated"):
        return True, f"Уже запущено: {job_id}", job_id
    return True, f"Поставлено в очередь: {job_id}", job_id


# ── сторож ──────────────────────────────────────────────────────────────────
def _loop() -> None:
    while not _stop.is_set():
        try:
            now = datetime.now()
            with _lock:
                tasks = _load()
                changed = False
                for t in tasks:
                    if not t.get("enabled", True):
                        continue
                    rule = t.get("rule") or {}
                    nxt = next_run(rule)
                    if not nxt:
                        continue
                    # Храним вычисленное время, чтобы не потерять момент.
                    if "next_at" not in t:
                        t["next_at"] = nxt.strftime("%Y-%m-%dT%H:%M:%S")
                        changed = True
                        continue
                    try:
                        due_at = datetime.fromisoformat(t["next_at"])
                    except (TypeError, ValueError):
                        t["next_at"] = nxt.strftime("%Y-%m-%dT%H:%M:%S")
                        changed = True
                        continue
                    if now < due_at:
                        continue

                    # Одноразовый запуск, пропущенный из-за выключенного
                    # компьютера, не ставим задним числом в очередь.
                    if rule.get("kind") == "once" and (now - due_at) > timedelta(hours=1):
                        t["last_status"] = "пропущено (был выключен)"
                        t["last_run"] = now.strftime("%Y-%m-%d %H:%M:%S")
                        t["enabled"] = False
                        changed = True
                        write_notice("schedule_missed",
                                     f"{t.get('title')}: пропущено — "
                                     "компьютер был выключен", t.get("id", ""))
                        continue

                    # Slot входит в dedup key. Если старый процесс успел
                    # создать этот запуск, второй проход не создаст дубль.
                    slot = str(t.get("next_at") or due_at.isoformat())
                    try:
                        queued = _enqueue_task(dict(t), manual=False, slot=slot)
                    except (ValueError, jobs.JobError) as exc:
                        write_notice("schedule_queue_error",
                                     f"{t.get('title')}: не поставлено в очередь — {exc}",
                                     t.get("id", ""))
                        continue
                    job = queued.get("job") or {}
                    t["last_job_id"] = job.get("id")
                    # Для once сразу выключаем расписание: очередь уже
                    # содержит единственный запуск, а resume делается явно.
                    if rule.get("kind") == "once":
                        t["enabled"] = False
                    else:
                        nxt2 = next_run(rule, after=now)
                        t["next_at"] = nxt2.strftime("%Y-%m-%dT%H:%M:%S") if nxt2 else ""
                    changed = True
                if changed:
                    _save(tasks)
        except Exception:  # noqa: BLE001 — сторож не должен умирать
            pass
        _stop.wait(TICK_SECONDS)


def start() -> bool:
    """Запустить сторож и durable worker. Возвращает True при новом старте."""
    global _worker
    if _worker and _worker.is_alive():
        return False
    # Generic running jobs возвращаются в queued до запуска worker. Isolated
    # schedule rows проходят worker+supervisor identity/escape recovery guard:
    # неопределённые или живые trees остаются waiting(isolation_recovery).
    # Approval waiting jobs также намеренно остаются waiting.
    jobs.queue().start(_queue_worker)
    _stop.clear()
    _worker = threading.Thread(target=_loop, daemon=True, name="sparkos-scheduler")
    _worker.start()
    return True


def stop(timeout: float = STOP_TIMEOUT_SEC) -> bool:
    """Stop watcher/queue and report whether both actually terminated.

    Active scheduled runs observe ``_stop`` in the parent supervisor, which
    kills their process group before the queue worker can exit.  One shared
    deadline bounds both joins; a busy non-isolated job is reported honestly.
    """
    _stop.set()
    deadline = time.monotonic() + max(0.0, float(timeout))

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    queue_stopped = jobs.queue().stop(timeout=remaining())
    worker = _worker
    if worker is not None and worker.is_alive() \
            and worker is not threading.current_thread():
        worker.join(remaining())
    watcher_stopped = worker is None or not worker.is_alive()
    return bool(queue_stopped and watcher_stopped)


def status() -> dict:
    n = [t for t in _load() if t.get("enabled", True)]
    nxt = [next_run(t.get("rule") or {}) for t in n]
    nxt = [x for x in nxt if x]
    return {
        "running": bool(_worker and _worker.is_alive()),
        "tasks": len(_load()),
        "enabled": len(n),
        "next": min(nxt).strftime("%d.%m %H:%M") if nxt else None,
        "tick": TICK_SECONDS,
        "queue": jobs.job_status(),
    }

