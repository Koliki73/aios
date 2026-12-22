"""
SparkOS — durable job queue.

Это очередь фоновых задач, а не ещё один планировщик. Планировщик решает,
когда создать запуск; очередь сохраняет сам запуск на диске и отвечает за:

* атомарную запись JSON после каждого перехода состояния;
* recovery после перезапуска процесса;
* отмену queued/running задач;
* dedup активных одинаковых запусков;
* проверку результата встроенным verifier'ом без исполнения кода из JSON.

В очередь нельзя класть пароли, CAPTCHA, email-коды, 2FA, документы или
платёжные данные. Payload должен содержать только ссылку на локальную задачу
и безопасные параметры. Секретные поля с типичными именами автоматически
заменяются на «(скрыто)» перед сохранением, но это не замена запрету на
передачу секретов вызывающим кодом.

Хранилище: ~/.sparkos/jobs.json.

Generic running jobs сохраняют automatic recovery. Для isolated schedule runs
в row хранится allowlisted worker DTO (PID/start-time worker+persistent supervisor
observed tree, escape и truncated flags). Requeue после рестарта требуется
подтверждённо dead identities; live/unknown/missing/escape/truncated tree переходит
в waiting(isolation_recovery), и resume повторяет guard даже для failed row с DTO.
Cancel recovery не стирает identities до подтверждённой смерти. Это at-least-once
recovery, не exactly-once proof для внешних side effects.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
import time
import uuid

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock
    fcntl = None
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import config

# Публичные состояния. waiting означает «обработчик остановился и ждёт
# внешнего решения» — например, отдельного approval. Само решение не
# угадывается и не выполняется автоматически.
STATUSES = frozenset({
    "queued", "running", "waiting", "succeeded", "failed", "cancelled",
})
ACTIVE_STATUSES = frozenset({"queued", "running", "waiting"})
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})

JOB_PATH = config.DATA_DIR / "jobs.json"
MAX_JOBS = 500
MAX_PAYLOAD_CHARS = 32_000
MAX_RESULT_CHARS = 12_000
MAX_CHECKPOINT_CHARS = 4_000
MAX_WORKER_PROCESSES = 64
DEFAULT_POLL_SECONDS = 0.5

_SECRET_KEYS = frozenset({
    "password", "passwd", "passphrase", "token", "secret", "api_key",
    "apikey", "access_key", "private_key", "captcha", "otp", "code",
    "two_factor", "2fa", "document", "payment", "card_number",
})
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")


class JobError(ValueError):
    """Невалидная операция с durable queue."""


class JobCancelled(Exception):
    """Обработчик может бросить это исключение после проверки ctx.cancelled."""


@dataclass
class JobOutcome:
    """Безопасный результат обработчика.

    status: succeeded | failed | cancelled | waiting. Значения result/error
    проходят через ограничитель перед записью в jobs.json.
    """

    status: str = "succeeded"
    result: Any = None
    error: str = ""
    checkpoint: Any = None
    wait: dict | None = None
    retryable: bool = False

    @classmethod
    def success(cls, result: Any = None, checkpoint: Any = None) -> "JobOutcome":
        return cls("succeeded", result=result, checkpoint=checkpoint)

    @classmethod
    def failure(cls, error: str, result: Any = None,
                checkpoint: Any = None, retryable: bool = False) -> "JobOutcome":
        return cls("failed", result=result, error=str(error),
                   checkpoint=checkpoint, retryable=retryable)

    @classmethod
    def cancelled(cls, result: Any = None, checkpoint: Any = None) -> "JobOutcome":
        return cls("cancelled", result=result, checkpoint=checkpoint)

    @classmethod
    def waiting_for(cls, wait: dict, result: Any = None,
                    checkpoint: Any = None) -> "JobOutcome":
        return cls("waiting", result=result, checkpoint=checkpoint,
                   wait=wait if isinstance(wait, dict) else {"reason": str(wait)})


@dataclass
class JobContext:
    """Контекст, который получает обработчик одного запуска."""

    queue: "DurableJobQueue"
    job_id: str

    def cancelled(self) -> bool:
        job = self.queue._get_raw(self.job_id)
        return bool(job and (job.get("cancel_requested") or
                             job.get("status") == "cancelled"))

    def check_cancelled(self) -> None:
        if self.cancelled():
            raise JobCancelled("задача отменена человеком")

    def heartbeat(self, checkpoint: Any = None) -> bool:
        """Продлить lease и, при необходимости, сохранить безопасный checkpoint."""
        return self.queue.heartbeat(self.job_id, checkpoint)

    def checkpoint(self, value: Any) -> bool:
        return self.heartbeat(value)

    def register_worker(self, info: dict) -> bool:
        """Persist verified isolated-worker identity before agent code starts."""
        return self.queue.register_worker(self.job_id, info)


Handler = Callable[[dict, JobContext], JobOutcome | dict | None]


def _now() -> float:
    return time.time()


def _safe_value(value: Any, *, key: str = "", depth: int = 0,
                max_chars: int = MAX_RESULT_CHARS) -> Any:
    """Сделать JSON-совместимый bounded snapshot без секретных полей."""
    if depth > 5:
        return "…"
    if key.lower() in _SECRET_KEYS:
        return "(скрыто)"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:max_chars]
    if isinstance(value, dict):
        out = {}
        for index, (raw_key, raw_value) in enumerate(value.items()):
            if index >= 80:
                out["…"] = "ещё поля"
                break
            name = str(raw_key)[:120]
            out[name] = _safe_value(raw_value, key=name, depth=depth + 1,
                                    max_chars=max_chars)
        return out
    if isinstance(value, (list, tuple, set)):
        return [_safe_value(item, depth=depth + 1, max_chars=max_chars)
                for item in list(value)[:100]]
    return str(value)[:max_chars]


def _json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    except (TypeError, ValueError):
        raise JobError("payload должен быть JSON-совместимым")


def _worker_identity(value: Any) -> dict[str, int] | None:
    """Validate one persisted Linux PID/start-time pair."""
    if not isinstance(value, dict):
        return None
    try:
        pid = int(value.get("pid"))
        start_time = int(value.get("start_time"))
    except (TypeError, ValueError, OverflowError):
        return None
    if pid <= 0 or start_time < 0:
        return None
    return {"pid": pid, "start_time": start_time}


def _worker_snapshot(value: Any) -> dict[str, Any] | None:
    """Build the small, non-secret worker DTO used by crash recovery.

    The supervisor supplies either ready info (``pid``/``start_time``) or
    heartbeat info (``worker_start_time``/``worker_processes``).  No arbitrary
    checkpoint fields are copied into this security-relevant record.
    """
    if not isinstance(value, dict):
        return None
    root = _worker_identity(value)
    if root is None:
        root = _worker_identity({
            "pid": value.get("worker_pid", value.get("pid")),
            "start_time": value.get("worker_start_time", value.get("start_time")),
        })
    if root is None:
        return None
    raw_processes = value.get("processes", value.get("worker_processes"))
    if raw_processes is None:
        raw_processes = [root]
    if not isinstance(raw_processes, (list, tuple)):
        return None
    truncated = (value.get("worker_processes_truncated") is True
                 or value.get("truncated") is True or len(raw_processes) > MAX_WORKER_PROCESSES)
    processes: list[dict[str, int]] = []
    for raw in raw_processes[:MAX_WORKER_PROCESSES]:
        identity = _worker_identity(raw)
        if identity is None:
            return None
        if identity not in processes:
            processes.append(identity)
    if root not in processes:
        processes.insert(0, root)
    return {
        **root,
        "processes": processes,
        "escape_detected": value.get("escape_detected") is True,
        "truncated": truncated,
    }


def _isolated_row(row: dict) -> bool:
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    return (row.get("kind") == "schedule"
            or metadata.get("isolation") == "process"
            or isinstance(row.get("worker"), dict))


def _approval_reference(row: dict) -> str:
    """Return the durable approval reference, including legacy waiting rows."""
    direct = str(row.get("approval_id") or "")[:128]
    if direct:
        return direct
    wait = row.get("wait") if isinstance(row.get("wait"), dict) else {}
    result = row.get("result") if isinstance(row.get("result"), dict) else {}
    if wait.get("reason") == "approval" or result.get("waiting_approval") is True:
        return str(wait.get("approval_id") or result.get("approval_id") or "")[:128]
    return ""


def _isolated_approval_resume_error(row: dict) -> str:
    """Fail closed unless the exact trusted approval is still unused."""
    approval_id = _approval_reference(row)
    wait = row.get("wait") if isinstance(row.get("wait"), dict) else {}
    if not approval_id:
        return ("isolated approval reference отсутствует; resume запрещён"
                if wait.get("reason") == "approval" else "")
    try:
        from . import tools
        status = tools.isolated_approval_status(str(row.get("id") or ""), approval_id)
    except Exception as exc:  # pragma: no cover - authority failure fails closed
        return f"isolated approval authority недоступна: {exc}"
    if status == "approved":
        return ""
    if status == "pending":
        return "isolated approval ещё не подтверждён человеком; resume запрещён"
    if status == "rejected":
        return "isolated approval отклонён; создайте новый запуск"
    if status == "consumed":
        return ("одноразовое isolated approval уже передано worker; "
                "повтор запрещён, создайте новый запуск")
    return f"isolated approval недоступен после restart или повреждён ({status}); resume запрещён"


def _isolated_recovery_check(row: dict) -> tuple[bool, str]:
    """Return whether an interrupted isolated row is safe to requeue.

    This is an at-least-once queue recovery check, not an exactly-once proof
    for external side effects.  Unknown, live, escaped or truncated process
    identity always blocks automatic replay.
    """
    worker = _worker_snapshot(row.get("worker"))
    if worker is None:
        return False, "worker identity отсутствует или повреждена"
    if worker["escape_detected"]:
        return False, "worker descendant escape требует ручной recovery"
    if worker["truncated"]:
        return False, "worker process list усечён; cleanup не подтверждён"
    try:
        from .run_isolation import process_identity_state
    except Exception as exc:  # pragma: no cover - import failure fails closed
        return False, f"process identity check недоступен: {exc}"
    for identity in worker["processes"]:
        state = process_identity_state(identity["pid"], identity["start_time"])
        if state != "dead":
            return False, f"worker pid {identity['pid']} ещё {state}"
    return True, ""


def _canonical_hash(kind: str, payload: Any, verifier: Any) -> str:
    raw = json.dumps({"kind": kind, "payload": payload, "verifier": verifier},
                     ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _nested_get(value: Any, path: str) -> Any:
    current = value
    for part in str(path or "").split("."):
        if not part:
            continue
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return None
    return current


class _InterprocessRLock:
    """Thread-reentrant lock also serializing queue files across processes.

    ``flock`` is tied to an open file description, so a plain flock around
    every method would deadlock on nested calls such as start() -> recover().
    The small depth counter preserves the existing RLock call pattern while
    holding one lock file for the whole read-modify-write transaction.
    """

    def __init__(self, path: Path) -> None:
        self._lock_path = path.with_name(path.name + ".lock")
        self._thread_lock = threading.RLock()
        self._local = threading.local()

    def __enter__(self):
        self._thread_lock.acquire()
        fd = None
        try:
            depth = getattr(self._local, "depth", 0)
            if depth == 0:
                self._lock_path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(self._lock_path,
                             os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                             0o600)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                        raise JobError("небезопасный lock file очереди")
                    if fcntl is not None:
                        fcntl.flock(fd, fcntl.LOCK_EX)
                except Exception:
                    os.close(fd)
                    fd = None
                    raise
                self._local.fd = fd
                fd = None  # ownership moved to thread-local state
            self._local.depth = depth + 1
            return self
        finally:
            if fd is not None:
                os.close(fd)
            # If acquisition failed, release the thread lock as well.  The
            # depth marker is set only after the OS lock has been acquired.
            if not hasattr(self._local, "depth") or getattr(self._local, "depth", 0) == 0:
                self._thread_lock.release()

    def __exit__(self, *_args) -> None:
        depth = getattr(self._local, "depth", 0)
        if depth <= 1:
            fd = getattr(self._local, "fd", None)
            self._local.depth = 0
            self._local.fd = None
            try:
                if fd is not None and fcntl is not None:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
            finally:
                if fd is not None:
                    os.close(fd)
        else:
            self._local.depth = depth - 1
        self._thread_lock.release()


class DurableJobQueue:
    """Небольшая JSON-backed очередь с lease и одним worker thread.

    Очередь не знает, как выполнять конкретную задачу. Это намеренно: policy
    и права остаются в существующем агенте/tools.py, а queue отвечает только
    за жизненный цикл, сохранность и проверку результата.
    """

    def __init__(self, path: Path | str | None = None,
                 max_jobs: int = MAX_JOBS) -> None:
        self.path = Path(path) if path else JOB_PATH
        self.max_jobs = max(10, int(max_jobs))
        self._lock = _InterprocessRLock(self.path)
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._handler: Handler | None = None
        self._owner = "worker-" + uuid.uuid4().hex[:16]
        self._warning = ""
        self._recovery_blocked: list[str] = []

    # ── storage ──────────────────────────────────────────────────────────
    def _ensure_parent(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load_locked(self) -> list[dict]:
        self._ensure_parent()
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            # Не затираем повреждённый журнал молча. Перемещаем копию и
            # начинаем пустую очередь; предупреждение видит API status.
            self._warning = f"jobs.json не разобран: {exc}"
            try:
                bad = self.path.with_name(
                    self.path.name + f".corrupt-{int(_now())}")
                os.replace(self.path, bad)
            except OSError:
                pass
            return []
        if not isinstance(raw, list):
            self._warning = "jobs.json должен содержать список"
            return []
        return [row for row in raw if isinstance(row, dict) and row.get("id")]

    def _write_locked(self, rows: list[dict]) -> None:
        self._ensure_parent()
        # A unique inode avoids two writers (including a stale pre-flock
        # writer) sharing one temporary pathname.  The interprocess lock makes
        # the preceding read and this replace one transaction.
        tmp = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        data = json.dumps(rows, ensure_ascii=False, indent=1)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                     getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = -1
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            dir_fd = os.open(self.path.parent,
                             os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if fd >= 0:
                os.close(fd)
            tmp.unlink(missing_ok=True)

    def _get_raw(self, job_id: str) -> dict | None:
        with self._lock:
            return next((row for row in self._load_locked()
                         if row.get("id") == str(job_id)), None)

    def _find_locked(self, rows: list[dict], job_id: str) -> dict | None:
        return next((row for row in rows if row.get("id") == str(job_id)), None)

    def _prune_locked(self, rows: list[dict]) -> list[dict]:
        if len(rows) <= self.max_jobs:
            return rows
        active = [r for r in rows if r.get("status") in ACTIVE_STATUSES]
        terminal = [r for r in rows if r.get("status") not in ACTIVE_STATUSES]
        terminal.sort(key=lambda r: float(r.get("updated", 0)))
        keep_terminal = terminal[-max(0, self.max_jobs - len(active)):]
        return active + keep_terminal

    # ── public records ───────────────────────────────────────────────────
    @staticmethod
    def _public(row: dict, include_payload: bool = False) -> dict:
        fields = (
            "id", "kind", "title", "status", "created", "updated", "started",
            "finished", "heartbeat", "attempts", "max_attempts", "dedup_key",
            "cancel_requested", "checkpoint", "result", "error", "wait",
            "verification", "retryable", "metadata", "worker", "approval_id",
        )
        out = {key: row.get(key) for key in fields if key in row}
        if include_payload:
            out["payload"] = row.get("payload") or {}
        return out

    def get(self, job_id: str, include_payload: bool = False) -> dict | None:
        row = self._get_raw(job_id)
        return self._public(row, include_payload) if row else None

    def list(self, status: str = "", limit: int = 100,
             include_payload: bool = False) -> list[dict]:
        limit = max(1, min(int(limit or 100), 200))
        with self._lock:
            rows = self._load_locked()
            if status:
                if status not in STATUSES:
                    raise JobError(f"неизвестный status: {status}")
                rows = [row for row in rows if row.get("status") == status]
            rows.sort(key=lambda row: float(row.get("created", 0)), reverse=True)
            return [self._public(row, include_payload) for row in rows[:limit]]

    def status(self) -> dict:
        with self._lock:
            rows = self._load_locked()
            counts = {state: sum(1 for row in rows if row.get("status") == state)
                      for state in sorted(STATUSES)}
            return {
                "path": str(self.path),
                "counts": counts,
                "total": len(rows),
                "worker": bool(self._worker and self._worker.is_alive()),
                "owner": self._owner if self._worker and self._worker.is_alive() else None,
                "warning": self._warning,
                "recovery_blocked": list(self._recovery_blocked),
            }

    # ── lifecycle ────────────────────────────────────────────────────────
    def enqueue(self, kind: str, payload: dict | None = None, title: str = "",
                dedup_key: str = "", verifier: dict | None = None,
                metadata: dict | None = None, max_attempts: int = 3) -> dict:
        kind = str(kind or "").strip()
        if not _ID_RE.fullmatch(kind):
            raise JobError("неправильный kind задачи")
        payload = payload if isinstance(payload, dict) else {}
        safe_payload = _safe_value(payload, max_chars=MAX_PAYLOAD_CHARS)
        if _json_size(safe_payload) > MAX_PAYLOAD_CHARS:
            raise JobError(f"payload слишком большой: максимум {MAX_PAYLOAD_CHARS} символов")
        safe_verifier = _safe_value(verifier or {}, max_chars=4000)
        if not isinstance(safe_verifier, dict):
            raise JobError("verifier должен быть объектом")
        safe_metadata = _safe_value(metadata or {}, max_chars=4000)
        if not isinstance(safe_metadata, dict):
            safe_metadata = {}
        explicit = str(dedup_key or "").strip()
        if explicit and len(explicit) > 180:
            raise JobError("dedup_key слишком длинный")
        # В журнале хранится только отпечаток. Даже случайно переданный
        # email/токен не должен оказаться в jobs.json или UI.
        key = ("explicit:" + hashlib.sha256(explicit.encode("utf-8")).hexdigest()
               if explicit else _canonical_hash(kind, safe_payload, safe_verifier))
        now = _now()
        with self._lock:
            rows = self._load_locked()
            for old in rows:
                if old.get("dedup_key") == key and old.get("status") in ACTIVE_STATUSES:
                    return {"job": self._public(old), "deduplicated": True}
            active = sum(1 for row in rows if row.get("status") in ACTIVE_STATUSES)
            if active >= self.max_jobs:
                raise JobError(f"очередь переполнена: максимум {self.max_jobs} активных задач")
            max_attempts = max(1, min(int(max_attempts or 3), 20))
            row = {
                "id": "job-" + uuid.uuid4().hex[:16],
                "kind": kind,
                "title": (str(title or kind).strip() or kind)[:160],
                "status": "queued",
                "payload": safe_payload,
                "verifier": safe_verifier,
                "metadata": safe_metadata,
                "dedup_key": key,
                "created": now,
                "updated": now,
                "started": None,
                "finished": None,
                "heartbeat": None,
                "attempts": 0,
                "max_attempts": max_attempts,
                "cancel_requested": False,
                "checkpoint": None,
                "result": None,
                "error": "",
                "wait": None,
                "verification": None,
                "retryable": False,
                "owner": None,
                "worker": None,
                "approval_id": None,
            }
            rows.append(row)
            self._write_locked(self._prune_locked(rows))
            return {"job": self._public(row), "deduplicated": False}

    def cancel(self, job_id: str) -> dict:
        with self._lock:
            rows = self._load_locked()
            row = self._find_locked(rows, job_id)
            if not row:
                raise JobError("задача не найдена")
            state = row.get("status")
            if state in TERMINAL_STATUSES:
                return {"job": self._public(row), "changed": False}
            now = _now()
            if state in {"queued", "waiting"}:
                row["status"] = "cancelled"
                row["finished"] = now
                row["cancel_requested"] = False
                row["error"] = "отменено человеком"
            else:
                # running: обработчик увидит флаг через JobContext. Не
                # притворяемся, что работа остановилась мгновенно.
                row["cancel_requested"] = True
                row["error"] = "запрошена отмена человеком"
            row["updated"] = now
            self._write_locked(rows)
            return {"job": self._public(row), "changed": True}

    def resume(self, job_id: str) -> dict:
        with self._lock:
            rows = self._load_locked()
            row = self._find_locked(rows, job_id)
            if not row:
                raise JobError("задача не найдена")
            state = row.get("status")
            if state == "succeeded":
                raise JobError("выполненную задачу нельзя возобновить: создайте новый запуск")
            if state == "running":
                return {"job": self._public(row), "changed": False}
            if _isolated_row(row):
                wait = row.get("wait") if isinstance(row.get("wait"), dict) else {}
                worker_present = isinstance(row.get("worker"), dict)
                if ((state == "waiting" and wait.get("reason") == "isolation_recovery")
                        or worker_present):
                    safe, reason = _isolated_recovery_check(row)
                    if not safe:
                        raise JobError("isolated recovery запрещён: " + reason)
                approval_error = _isolated_approval_resume_error(row)
                if approval_error:
                    raise JobError(approval_error)
                result = row.get("result") if isinstance(row.get("result"), dict) else {}
                if result.get("cleanup_complete") is False:
                    raise JobError("isolated run cleanup не подтверждён; automatic resume запрещён")
                attempts = int(row.get("attempts") or 0)
                if (result.get("cleanup_complete") is not True and not worker_present
                        and attempts > 0 and result.get("execution_started") is not False):
                    raise JobError("isolated run cleanup status отсутствует; resume запрещён")
            # waiting/failed/cancelled -> новый попыток запуска у того же id.
            # Dedup сохраняется, поэтому параллельный дубль не появится.
            row.update({
                "status": "queued", "updated": _now(), "finished": None,
                "heartbeat": None, "owner": None, "cancel_requested": False, "error": "",
                "wait": None, "verification": None, "retryable": False,
            })
            self._write_locked(rows)
            return {"job": self._public(row), "changed": True}

    def recover(self) -> list[str]:
        """Recover old leases without blindly replaying an isolated worker.

        Generic durable jobs retain the original requeue behavior.  An
        isolated schedule row is requeued only after every persisted process
        identity is confirmed dead and no escape/truncation was recorded.
        Otherwise it becomes a visible waiting recovery item, not a runnable
        job; resume() repeats the same check before allowing a human retry.
        """
        recovered: list[str] = []
        blocked: list[str] = []
        with self._lock:
            rows = self._load_locked()
            changed = False
            now = _now()
            for row in rows:
                if row.get("status") != "running":
                    continue
                # owner — случайный lease текущего процесса. Любой другой
                # owner означает, что прежний процесс больше не держит задачу.
                if row.get("owner") == self._owner:
                    continue
                job_id = str(row.get("id"))
                if _isolated_row(row):
                    safe, reason = _isolated_recovery_check(row)
                    approval_id = _approval_reference(row)
                    if safe and row.get("cancel_requested"):
                        row["status"] = "cancelled"
                        row["finished"] = now
                        row["error"] = "отменено после подтверждённой остановки isolated worker"
                        row["wait"] = None
                        row["worker"] = None
                        recovered.append(job_id)
                    elif safe and approval_id:
                        # Death of the old worker is not permission to replay an
                        # approved attempt automatically.  The exact grant may
                        # already have been consumed before the crash.
                        row["status"] = "waiting"
                        row["finished"] = None
                        row["error"] = ("isolated approval attempt требует явного resume; "
                                        "automatic replay запрещён")
                        row["wait"] = {"reason": "approval_recovery",
                                       "approval_id": approval_id,
                                       "message": row["error"]}
                        row["retryable"] = False
                        blocked.append(job_id)
                        self._warning = (f"isolated approval recovery blocked for {job_id}")[:1500]
                    elif safe:
                        row["status"] = "queued"
                        row["error"] = "возобновлено после подтверждённой остановки isolated worker"
                        row["wait"] = None
                        recovered.append(job_id)
                    else:
                        # Cancellation does not prove process death.  Preserve
                        # the identity DTO and cancel flag until every recorded
                        # worker/supervisor identity is confirmed dead.
                        row["status"] = "waiting"
                        row["finished"] = None
                        row["error"] = "isolated recovery requires operator review: " + reason
                        row["wait"] = {"reason": "isolation_recovery",
                                       "message": row["error"][:1000]}
                        row["retryable"] = False
                        blocked.append(job_id)
                        self._warning = (f"isolated recovery blocked for {job_id}: {reason}")[:1500]
                elif row.get("cancel_requested"):
                    row["status"] = "cancelled"
                    row["finished"] = now
                    row["error"] = "отменено во время перезапуска"
                    row["wait"] = None
                    row["worker"] = None
                    recovered.append(job_id)
                else:
                    row["status"] = "queued"
                    row["error"] = "возобновлено после перезапуска"
                    recovered.append(job_id)
                row["owner"] = None
                row["heartbeat"] = None
                if row.get("status") != "cancelled":
                    row["finished"] = None
                row["updated"] = now
                changed = True
            if changed:
                self._write_locked(rows)
        self._recovery_blocked = blocked
        return recovered

    def _claim(self) -> dict | None:
        with self._lock:
            rows = self._load_locked()
            queued = [row for row in rows
                      if row.get("status") == "queued" and not row.get("cancel_requested")]
            queued.sort(key=lambda row: float(row.get("created", 0)))
            if not queued:
                # queued jobs cancelled while nobody was polling are finalized.
                changed = False
                now = _now()
                for row in rows:
                    if row.get("status") == "queued" and row.get("cancel_requested"):
                        row["status"] = "cancelled"
                        row["finished"] = now
                        row["updated"] = now
                        row["error"] = "отменено человеком"
                        changed = True
                if changed:
                    self._write_locked(rows)
                return None
            row = queued[0]
            now = _now()
            row["status"] = "running"
            row["owner"] = self._owner
            row["worker"] = None
            row["attempts"] = int(row.get("attempts") or 0) + 1
            row["started"] = row.get("started") or now
            row["heartbeat"] = now
            row["updated"] = now
            self._write_locked(rows)
            return dict(row)

    def register_worker(self, job_id: str, info: dict) -> bool:
        """Persist a bounded identity DTO for the currently claimed job."""
        snapshot = _worker_snapshot(info)
        if snapshot is None:
            raise JobError("некорректная isolated worker identity")
        with self._lock:
            rows = self._load_locked()
            row = self._find_locked(rows, str(job_id))
            if (not row or row.get("status") != "running"
                    or row.get("owner") != self._owner):
                return False
            row["worker"] = snapshot
            row["updated"] = _now()
            self._write_locked(rows)
            return True

    def heartbeat(self, job_id: str, checkpoint: Any = None) -> bool:
        with self._lock:
            rows = self._load_locked()
            row = self._find_locked(rows, job_id)
            if (not row or row.get("status") != "running"
                    or row.get("owner") != self._owner):
                return False
            row["heartbeat"] = _now()
            row["updated"] = row["heartbeat"]
            if isinstance(checkpoint, dict) and checkpoint.get("worker") is not None:
                worker = _worker_snapshot(checkpoint.get("worker"))
                if worker is None:
                    return False
                row["worker"] = worker
            if checkpoint is not None:
                safe = _safe_value(checkpoint, max_chars=MAX_CHECKPOINT_CHARS)
                if _json_size(safe) > MAX_CHECKPOINT_CHARS:
                    safe = {"truncated": True}
                row["checkpoint"] = safe
            self._write_locked(rows)
            return True

    # ── verifier ─────────────────────────────────────────────────────────
    def _verify(self, row: dict) -> dict:
        spec = row.get("verifier") or {}
        if not isinstance(spec, dict):
            return {"ok": False, "kind": "invalid", "message": "verifier не объект"}
        kind = str(spec.get("kind") or "none").strip().lower()
        result = row.get("result")
        if kind in {"none", "always"}:
            return {"ok": True, "kind": kind, "message": "проверка не требуется"}
        if kind in {"result_present", "result_required"}:
            ok = result is not None and result != ""
            return {"ok": ok, "kind": kind,
                    "message": "результат присутствует" if ok else "результат пуст"}
        if kind in {"result_contains", "text_contains"}:
            needle = str(spec.get("text") or "")
            hay = result if isinstance(result, str) else json.dumps(
                result, ensure_ascii=False, sort_keys=True)
            ok = bool(needle) and needle in hay
            return {"ok": ok, "kind": kind,
                    "message": "текст найден" if ok else "обязательный текст не найден"}
        if kind in {"result_field", "json_field"}:
            field = str(spec.get("field") or "")
            actual = _nested_get(result, field)
            expected = spec.get("equals")
            ok = bool(field) and actual == expected
            return {"ok": ok, "kind": kind, "field": field,
                    "expected": _safe_value(expected), "actual": _safe_value(actual),
                    "message": "поле совпало" if ok else "поле не совпало"}
        if kind == "file_exists":
            raw_path = str(spec.get("path") or "")
            try:
                path = Path(raw_path).expanduser().resolve()
                root = config.DATA_DIR.resolve()
                inside = path == root or root in path.parents
                ok = inside and path.is_file()
            except (OSError, RuntimeError):
                ok = False
            return {"ok": ok, "kind": kind,
                    "message": "файл существует внутри DATA_DIR" if ok else
                               "файл отсутствует или путь вне DATA_DIR"}
        if kind == "file_sha256":
            raw_path = str(spec.get("path") or "")
            expected = str(spec.get("sha256") or "").lower()
            try:
                path = Path(raw_path).expanduser().resolve()
                root = config.DATA_DIR.resolve()
                inside = path == root or root in path.parents
                digest = ""
                if inside and path.is_file():
                    hasher = hashlib.sha256()
                    with path.open("rb") as fh:
                        for chunk in iter(lambda: fh.read(1 << 20), b""):
                            hasher.update(chunk)
                    digest = hasher.hexdigest()
                ok = bool(expected) and digest == expected
            except (OSError, RuntimeError):
                digest = ""
                ok = False
            return {"ok": ok, "kind": kind,
                    "message": "SHA-256 совпал" if ok else "SHA-256 не совпал",
                    "sha256": digest}
        # Нельзя выполнять Python/команду из verifier, сохранённого на диске.
        return {"ok": False, "kind": kind, "message": "неизвестный verifier запрещён"}

    def verify(self, job_id: str) -> dict:
        with self._lock:
            rows = self._load_locked()
            row = self._find_locked(rows, job_id)
            if not row:
                raise JobError("задача не найдена")
            verdict = self._verify(row)
            verdict["checked_at"] = _now()
            row["verification"] = verdict
            if row.get("status") == "succeeded" and not verdict.get("ok"):
                row["status"] = "failed"
                row["error"] = "verifier: " + str(verdict.get("message") or "не прошла")
                row["finished"] = _now()
            row["updated"] = _now()
            self._write_locked(rows)
            return {"job": self._public(row), "verification": verdict}

    def _finish(self, job_id: str, outcome: JobOutcome) -> dict | None:
        with self._lock:
            rows = self._load_locked()
            row = self._find_locked(rows, job_id)
            # A recovered/fenced row must not be overwritten by a stale worker
            # which is still unwinding after another process took over recovery.
            if (not row or row.get("status") != "running"
                    or row.get("owner") != self._owner):
                return None
            now = _now()
            status = outcome.status if outcome.status in {
                "succeeded", "failed", "cancelled", "waiting"
            } else "failed"
            # Отмена, запрошенная человеком во время handler, всегда сильнее
            # «успешного» возврата: нельзя показать выполнено после cancel.
            if row.get("cancel_requested"):
                status = "cancelled"
            row["status"] = status
            row["updated"] = now
            row["finished"] = now if status in TERMINAL_STATUSES else None
            row["heartbeat"] = None
            row["owner"] = None
            # No live worker remains after a handler outcome.  Recovery-only
            # waiting rows are created by recover() and retain their identity.
            row["worker"] = None
            row["result"] = _safe_value(outcome.result, max_chars=MAX_RESULT_CHARS)
            row["error"] = str(outcome.error or "")[:4000]
            row["wait"] = _safe_value(outcome.wait, max_chars=3000) if outcome.wait else None
            row["retryable"] = bool(outcome.retryable)
            if status == "waiting" and isinstance(outcome.wait, dict) \
                    and outcome.wait.get("reason") == "approval":
                # Only the opaque ID is durable.  Trusted name/args/decision
                # remain in the parent-memory approval authority.
                row["approval_id"] = str(outcome.wait.get("approval_id") or "")[:128] or None
            if outcome.checkpoint is not None:
                row["checkpoint"] = _safe_value(outcome.checkpoint,
                                                  max_chars=MAX_CHECKPOINT_CHARS)
            if status == "succeeded":
                verdict = self._verify(row)
                verdict["checked_at"] = now
                row["verification"] = verdict
                if not verdict.get("ok"):
                    row["status"] = "failed"
                    row["finished"] = now
                    row["error"] = "verifier: " + str(verdict.get("message") or "не прошла")
            self._write_locked(rows)
            return self._public(row)

    # ── worker ────────────────────────────────────────────────────────────
    @staticmethod
    def _normalize_outcome(value: JobOutcome | dict | None) -> JobOutcome:
        if isinstance(value, JobOutcome):
            return value
        if value is None:
            return JobOutcome.success()
        if isinstance(value, dict):
            status = value.get("status")
            if status in {"waiting", "failed", "cancelled", "succeeded"}:
                return JobOutcome(
                    status=status,
                    result=value.get("result", value.get("text")),
                    error=str(value.get("error") or ""),
                    checkpoint=value.get("checkpoint"),
                    wait=value.get("wait"),
                    retryable=bool(value.get("retryable")),
                )
            if value.get("ok") is False:
                return JobOutcome.failure(str(value.get("error") or value.get("text") or "ошибка"), value)
            return JobOutcome.success(value)
        return JobOutcome.success(value)

    def run_once(self, handler: Handler) -> dict | None:
        job = self._claim()
        if not job:
            return None
        context = JobContext(self, str(job["id"]))
        try:
            outcome = self._normalize_outcome(handler(job, context))
        except JobCancelled as exc:
            outcome = JobOutcome.cancelled()
            outcome.error = str(exc)
        except Exception as exc:  # worker must survive one bad job
            outcome = JobOutcome.failure(f"{type(exc).__name__}: {exc}", retryable=True)
        return self._finish(str(job["id"]), outcome)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                if self._handler is not None:
                    self.run_once(self._handler)
            except Exception:
                # Состояние конкретной задачи уже записано до вызова handler;
                # ошибка worker не должна остановить очередь навсегда.
                pass
            self._stop.wait(DEFAULT_POLL_SECONDS)

    def start(self, handler: Handler) -> bool:
        if not callable(handler):
            raise JobError("worker handler должен быть callable")
        with self._lock:
            if self._worker and self._worker.is_alive():
                return False
            # Новый lease даже внутри одного процесса: stop/start после
            # тестового или сервисного перезапуска тоже должен вернуть
            # orphaned running jobs в очередь.
            self._owner = "worker-" + uuid.uuid4().hex[:16]
            self._handler = handler
            self.recover()
            self._stop.clear()
            self._worker = threading.Thread(target=self._loop,
                                            daemon=True, name="sparkos-job-queue")
            self._worker.start()
            return True

    def stop(self, timeout: float | None = None) -> bool:
        """Signal the worker and optionally wait for bounded termination.

        The return value reports observed termination, not merely that a stop
        flag was set.  ``timeout=None`` keeps the old non-blocking signal
        behavior and returns the current liveness result.
        """
        self._stop.set()
        worker = self._worker
        if worker is None or not worker.is_alive():
            return True
        if timeout is not None and worker is not threading.current_thread():
            worker.join(max(0.0, float(timeout)))
        return not worker.is_alive()


# Единственная очередь приложения. Импорт не запускает worker: сервер и
# scheduler явно делают start(), что удобно для unit/fake harness.
QUEUE = DurableJobQueue()


def queue() -> DurableJobQueue:
    return QUEUE


def enqueue(*args, **kwargs) -> dict:
    return QUEUE.enqueue(*args, **kwargs)


def list_jobs(*args, **kwargs) -> list[dict]:
    return QUEUE.list(*args, **kwargs)


def job_status() -> dict:
    return QUEUE.status()


__all__ = [
    "ACTIVE_STATUSES", "DurableJobQueue", "JobCancelled", "JobContext",
    "JobError", "JobOutcome", "QUEUE", "STATUSES", "TERMINAL_STATUSES",
    "enqueue", "job_status", "list_jobs", "queue",
]
