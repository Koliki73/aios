#!/usr/bin/env python3
"""Fake/isolated tests for SparkOS durable jobs and scheduler integration.

No FastAPI, uvicorn, browser, QEMU or model runtime is needed:

    python3 tools/test_jobs.py
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sparkos import agent, jobs, scheduler, tools


def test_queue(root: Path) -> None:
    path = root / "jobs.json"
    queue = jobs.DurableJobQueue(path, max_jobs=20)

    first = queue.enqueue(
        "fake", {"x": 1, "password": "must-not-be-saved"},
        verifier={"kind": "result_field", "field": "ok", "equals": True},
        dedup_key="private@example.test",
    )
    job_id = first["job"]["id"]
    duplicate = queue.enqueue(
        "fake", {"x": 1, "password": "another"},
        verifier={"kind": "result_field", "field": "ok", "equals": True},
        dedup_key="private@example.test",
    )
    assert duplicate["deduplicated"] and duplicate["job"]["id"] == job_id
    raw = path.read_text("utf-8")
    assert "must-not-be-saved" not in raw
    assert "private@example.test" not in raw

    done = queue.run_once(lambda job, ctx: jobs.JobOutcome.success({"ok": True}))
    assert done and done["status"] == "succeeded"
    assert done["verification"]["ok"]
    try:
        queue.resume(job_id)
    except jobs.JobError:
        pass
    else:
        raise AssertionError("succeeded job was resumed")

    waiting = queue.enqueue("fake", {"x": 2})
    waiting_id = waiting["job"]["id"]
    result = queue.run_once(
        lambda job, ctx: jobs.JobOutcome.waiting_for(
            {"reason": "approval"}, {"phase": "waiting"}
        )
    )
    assert result and result["status"] == "waiting"
    assert queue.get(waiting_id)["status"] == "waiting"
    assert queue.resume(waiting_id)["job"]["status"] == "queued"

    # A new queue object represents a process after restart. A running lease
    # owned by the old process must return to queued.
    rows = json.loads(path.read_text("utf-8"))
    for row in rows:
        if row["id"] == waiting_id:
            row["status"] = "running"
            row["owner"] = "old-process"
            row["heartbeat"] = time.time() - 100
    path.write_text(json.dumps(rows), "utf-8")
    recovered_queue = jobs.DurableJobQueue(path, max_jobs=20)
    assert waiting_id in recovered_queue.recover()
    assert recovered_queue.get(waiting_id)["status"] == "queued"
    assert recovered_queue.run_once(
        lambda job, ctx: jobs.JobOutcome.success({"recovered": True})
    )["status"] == "succeeded"

    cancellable = recovered_queue.enqueue(
        "fake", {"x": 3}, verifier={"kind": "result_contains", "text": "done"}
    )
    cancellable_id = cancellable["job"]["id"]

    def cancel_inside_handler(job, ctx):
        recovered_queue.cancel(job["id"])
        ctx.check_cancelled()
        return jobs.JobOutcome.success("done")

    cancelled = recovered_queue.run_once(cancel_inside_handler)
    assert cancelled and cancelled["status"] == "cancelled"
    assert recovered_queue.get(cancellable_id)["status"] == "cancelled"

    bad = recovered_queue.enqueue("fake", {"x": 4}, verifier={"kind": "python"})
    bad_result = recovered_queue.run_once(
        lambda job, ctx: jobs.JobOutcome.success("not enough")
    )
    assert bad_result and bad_result["id"] == bad["job"]["id"]
    assert bad_result["status"] == "failed"
    assert "verifier" in bad_result["error"]

    # File verifiers are restricted to DATA_DIR and use streaming SHA-256.
    old_data_dir = jobs.config.DATA_DIR
    jobs.config.DATA_DIR = root
    try:
        artifact = root / "artifact.txt"
        artifact.write_text("verified artifact", "utf-8")
        file_queue = jobs.DurableJobQueue(root / "file-jobs.json")
        exists = file_queue.enqueue("fake", {}, verifier={
            "kind": "file_exists", "path": str(artifact)
        })
        exists_result = file_queue.run_once(
            lambda job, ctx: jobs.JobOutcome.success("created")
        )
        assert exists_result["status"] == "succeeded"
        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        sha = file_queue.enqueue("fake", {"sha": True}, verifier={
            "kind": "file_sha256", "path": str(artifact), "sha256": digest
        })
        sha_result = file_queue.run_once(
            lambda job, ctx: jobs.JobOutcome.success("hashed")
        )
        assert sha_result["status"] == "succeeded"
        assert exists["job"]["id"] != sha["job"]["id"]
    finally:
        jobs.config.DATA_DIR = old_data_dir


def test_isolated_recovery(root: Path) -> None:
    """Interrupted isolated runs never blindly replay a live/unknown tree."""
    from sparkos import run_isolation

    recovery_root = root / "isolated-recovery"
    recovery_root.mkdir()

    def identity(process):
        row = run_isolation._read_proc_stat(process.pid)
        return {"pid": process.pid, "start_time": int(row["start_time"])}

    def make_row(name: str, worker):
        path = recovery_root / f"{name}.json"
        queue = jobs.DurableJobQueue(path, max_jobs=20)
        job_id = queue.enqueue(
            "schedule", {}, metadata={"isolation": "process"})["job"]["id"]
        rows = json.loads(path.read_text("utf-8"))
        for row in rows:
            if row["id"] == job_id:
                row.update({"status": "running", "owner": "old-owner",
                            "worker": worker, "heartbeat": time.time()})
        path.write_text(json.dumps(rows), "utf-8")
        return path, job_id

    def update_row(path: Path, job_id: str, **updates) -> None:
        rows = json.loads(path.read_text("utf-8"))
        for row in rows:
            if row["id"] == job_id:
                row.update(updates)
        path.write_text(json.dumps(rows), "utf-8")

    # A live recorded leader blocks both automatic recovery and explicit resume.
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    live_identity = identity(process)
    try:
        path, job_id = make_row("live", {
            **live_identity, "processes": [live_identity],
            "escape_detected": False, "truncated": False,
        })
        restarted = jobs.DurableJobQueue(path, max_jobs=20)
        assert restarted.recover() == []
        row = restarted.get(job_id)
        assert row["status"] == "waiting" and row["wait"]["reason"] == "isolation_recovery", row
        assert restarted.run_once(lambda job, ctx: jobs.JobOutcome.success({"replayed": True})) is None
        try:
            restarted.resume(job_id)
        except jobs.JobError:
            pass
        else:
            raise AssertionError("live isolated worker was resumed")
        stale = jobs.DurableJobQueue(path, max_jobs=20)
        stale._owner = "old-owner"
        assert stale._finish(job_id, jobs.JobOutcome.success({"stale": True})) is None
        assert restarted.get(job_id)["status"] == "waiting"

        failed_path, failed_id = make_row("failed-live", {
            **live_identity, "processes": [live_identity],
            "escape_detected": False, "truncated": False,
        })
        update_row(failed_path, failed_id, status="failed", wait=None,
                   result={"cleanup_complete": True, "execution_started": True})
        failed_queue = jobs.DurableJobQueue(failed_path, max_jobs=20)
        try:
            failed_queue.resume(failed_id)
        except jobs.JobError:
            pass
        else:
            raise AssertionError("failed row with live worker DTO was resumed")
        assert failed_queue.get(failed_id)["status"] == "failed"

        cancel_path, cancel_id = make_row("cancel-live", {
            **live_identity, "processes": [live_identity],
            "escape_detected": False, "truncated": False,
        })
        update_row(cancel_path, cancel_id, cancel_requested=True)
        cancel_queue = jobs.DurableJobQueue(cancel_path, max_jobs=20)
        assert cancel_queue.recover() == []
        cancel_row = cancel_queue.get(cancel_id)
        assert cancel_row["status"] == "waiting" and cancel_row["cancel_requested"] is True
        assert cancel_row["worker"]["processes"] == [live_identity]
    finally:
        process.kill()
        process.wait()

    # Once the exact identity is dead, a human resume is allowed and runs once.
    resumed = restarted.resume(job_id)
    assert resumed["job"]["status"] == "queued", resumed
    calls = []
    finished = restarted.run_once(
        lambda job, ctx: calls.append(job["id"]) or jobs.JobOutcome.success({"ok": True}))
    assert finished["status"] == "succeeded" and calls == [job_id], (finished, calls)

    # A confirmed-dead identity can use the normal automatic requeue path.
    dead_process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    dead_identity = identity(dead_process)
    dead_process.kill()
    dead_process.wait()
    dead_path, dead_id = make_row("dead", {
        **dead_identity, "processes": [dead_identity],
        "escape_detected": False, "truncated": False,
    })
    dead_queue = jobs.DurableJobQueue(dead_path, max_jobs=20)
    assert dead_queue.recover() == [dead_id]
    assert dead_queue.get(dead_id)["status"] == "queued"

    # A dead worker is not sufficient proof when its persistent supervisor is
    # still alive: adopted descendants may remain in that supervisor's tree.
    supervisor_process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"])
    supervisor_identity = identity(supervisor_process)
    try:
        supervisor_path, supervisor_id = make_row("live-supervisor", {
            **dead_identity,
            "processes": [dead_identity, supervisor_identity],
            "escape_detected": False, "truncated": False,
        })
        supervisor_queue = jobs.DurableJobQueue(supervisor_path, max_jobs=20)
        assert supervisor_queue.recover() == []
        assert supervisor_queue.get(supervisor_id)["status"] == "waiting"
        try:
            supervisor_queue.resume(supervisor_id)
        except jobs.JobError:
            pass
        else:
            raise AssertionError("live persistent supervisor was resumed")
    finally:
        supervisor_process.kill()
        supervisor_process.wait()

    # An entered isolated row without either cleanup proof or a recoverable
    # identity DTO fails closed instead of treating missing fields as success.
    unknown_path, unknown_id = make_row("missing-cleanup-proof", None)
    update_row(unknown_path, unknown_id, status="failed", attempts=1, wait=None,
               result={"execution_started": True})
    unknown_queue = jobs.DurableJobQueue(unknown_path, max_jobs=20)
    try:
        unknown_queue.resume(unknown_id)
    except jobs.JobError:
        pass
    else:
        raise AssertionError("entered row without cleanup proof was resumed")

    # Missing, escaped and truncated identities remain non-runnable waiting rows.
    for name, worker in (
        ("missing", None),
        ("escaped", {**dead_identity, "processes": [dead_identity],
                     "escape_detected": True, "truncated": False}),
        ("truncated", {**dead_identity, "processes": [dead_identity],
                       "escape_detected": False, "truncated": True}),
    ):
        path, job_id = make_row(name, worker)
        queue = jobs.DurableJobQueue(path, max_jobs=20)
        assert queue.recover() == [], name
        row = queue.get(job_id)
        assert row["status"] == "waiting" and row["wait"]["reason"] == "isolation_recovery", row
        assert queue.run_once(lambda job, ctx: jobs.JobOutcome.success({"replayed": True})) is None
        try:
            queue.resume(job_id)
        except jobs.JobError:
            pass
        else:
            raise AssertionError(f"unsafe isolated recovery resumed: {name}")

    # The persisted DTO is allowlisted: arbitrary checkpoint/admin fields do
    # not get copied into the security-relevant worker record or jobs.json.
    dto_path = recovery_root / "dto.json"
    dto_queue = jobs.DurableJobQueue(dto_path, max_jobs=20)
    dto_id = dto_queue.enqueue("schedule", {}, metadata={"isolation": "process"})["job"]["id"]
    dto_queue._claim()
    context = jobs.JobContext(dto_queue, dto_id)
    assert context.register_worker({
        **live_identity, "worker_processes": [live_identity],
        "admin_token": "must-not-be-persisted", "args": {"secret": "must-not-be-persisted"},
    })
    raw = dto_path.read_text("utf-8")
    assert "must-not-be-persisted" not in raw and "admin_token" not in raw
    assert set(dto_queue.get(dto_id)["worker"]) == {
        "pid", "start_time", "processes", "escape_detected", "truncated"}
    print("PASS isolated recovery guards live/missing/escape/truncated identities; dead recovery and DTO bounds")


def test_scheduler(root: Path) -> None:
    scheduler.SCHEDULE_PATH = root / "schedule.json"
    scheduler.HISTORY_PATH = root / "schedule_history.jsonl"
    scheduler.NOTIFY_PATH = root / "notifications.jsonl"
    queue = jobs.DurableJobQueue(root / "scheduler-jobs.json", max_jobs=20)
    jobs.QUEUE = queue

    original_run_one = scheduler._run_one
    scheduler._run_one = lambda task, ctx=None: {
        "ok": True, "status": "выполнено", "text": "fake completed", "seconds": 0.01
    }
    try:
        task = scheduler.add("fake scheduled task", "через 2 часа", "fake")
        ok, message, job_id = scheduler.run_now(task["id"])
        assert ok and job_id and queue.get(job_id)["status"] == "queued", message
        ok2, message2, job_id2 = scheduler.run_now(task["id"])
        assert ok2 and job_id2 == job_id and "Уже" in message2

        result = queue.run_once(scheduler._queue_worker)
        assert result and result["status"] == "succeeded"
        assert result["verification"]["ok"]
        row = scheduler.list_tasks()[0]
        assert row["last_job_id"] == job_id
        assert row["last_status"] == "выполнено"

        _, _, second_id = scheduler.run_now(task["id"])
        assert second_id != job_id
        assert queue.cancel(second_id)["job"]["status"] == "cancelled"
        assert queue.resume(second_id)["job"]["status"] == "queued"
    finally:
        scheduler._run_one = original_run_one


def test_scheduler_events() -> None:
    """An error event must never be rewritten as a successful scheduled run."""
    original_run = agent.run
    original_level = tools.current_level
    tools.current_level = lambda: "read"
    try:
        def error_then_done(*args, **kwargs):
            yield {"type": "token", "t": "partial"}
            yield {"type": "error", "message": "synthetic failure"}
            yield {"type": "done", "answer": "not success"}

        agent.run = error_then_done
        result = scheduler._run_one({"id": "fake", "prompt": "fake"}, start_method="fork")
        assert result["ok"] is False and result["status"] == "сбой"
        assert "synthetic failure" in result["text"]

        def not_ready(*args, **kwargs):
            yield {"type": "error", "message": "no model", "not_ready": True}

        agent.run = not_ready
        result = scheduler._run_one({"id": "fake", "prompt": "fake"}, start_method="fork")
        assert result["ok"] is False and result["status"] == "нет модели"

        def success(*args, **kwargs):
            yield {"type": "token", "t": "ok"}
            yield {"type": "done", "answer": "ok"}

        agent.run = success
        result = scheduler._run_one({"id": "fake", "prompt": "fake"}, start_method="fork")
        assert result["ok"] is True and result["status"] == "выполнено"
    finally:
        agent.run = original_run
        tools.current_level = original_level


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="sparkos-jobs-") as name:
        root = Path(name)
        test_queue(root)
        test_isolated_recovery(root)
        test_scheduler(root)
        test_scheduler_events()
    print("PASS durable jobs: persistence, recovery, cancel, dedup, waiting, verifier, scheduler, error events")


if __name__ == "__main__":
    main()
