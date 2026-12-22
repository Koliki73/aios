#!/usr/bin/env python3
"""Real queue/supervisor isolated-approval continuity probes (synthetic tools)."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import signal
import tempfile
import time
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
MODE = "exact"
COUNT = Path("")
TOOL_PID = Path("")


def high_tool(value: str = "") -> object:
    from sparkos import tools
    if MODE == "kill_on_execute":
        os.kill(os.getpid(), signal.SIGKILL)
    count = int(COUNT.read_text("utf-8")) + 1 if COUNT.exists() else 1
    COUNT.write_text(str(count), "utf-8")
    TOOL_PID.write_text(str(os.getpid()), "utf-8")
    return tools.ToolResult(True, f"executed:{value}")


def agent_run(engine, history, files=None, chat_id=""):
    from sparkos import tools
    value = "wrong" if MODE == "wrong" else "exact"
    result = tools.call("high", {"value": value})
    yield {"type": "tool_result", "name": "high", "args": {"value": value},
           "ok": result.ok, "text": result.text, "meta": result.meta,
           "_approval_result": result if result.meta.get("approval_required") else None}
    yield {"type": "token", "t": "continued"}
    yield {"type": "done"}


def wait_attempt(queue, scheduler):
    row = queue.run_once(scheduler._queue_worker)
    assert row is not None, "expected one durable attempt"
    return row


def expect_resume_denied(queue, job_id: str, needle: str = "") -> None:
    from sparkos import jobs
    try:
        queue.resume(job_id)
    except jobs.JobError as exc:
        if needle:
            assert needle in str(exc), exc
    else:
        raise AssertionError("unsafe isolated resume was allowed")
    assert queue.run_once(lambda job, ctx: (_ for _ in ()).throw(
        AssertionError("denied job executed"))) is None


def main() -> None:
    global MODE, COUNT, TOOL_PID
    with tempfile.TemporaryDirectory(prefix="sparkos-approval-continuity-") as home:
        os.environ["SPARKOS_HOME"] = home
        base = Path(home)
        COUNT = base / "count"
        TOOL_PID = base / "tool-pid"
        from sparkos import admin_gate, agent, jobs, scheduler, server, tools

        scheduler.SCHEDULE_PATH = base / "schedule.json"
        scheduler.HISTORY_PATH = base / "history.jsonl"
        scheduler.NOTIFY_PATH = base / "notifications.jsonl"
        tools.current_level = lambda: "read"
        tools.agent_enabled = lambda: True
        tools.cloud_restricted = lambda: False
        tools.level_allows = lambda level, needed: True
        tools._approval_needed = lambda tool, args: tool.risk == "high"
        tools.REGISTRY = {
            "high": tools.Tool("high", "high", "read", {"value": "value"},
                               high_tool, "high"),
        }
        tools.spec_for = lambda level=None: [tools.REGISTRY["high"].spec()]
        tools._APPROVALS = []
        admin_gate.require_admin = lambda: None
        server._admin_gate = lambda *args: None
        agent.run = agent_run
        scheduler.MAX_RUNTIME_SEC = 4
        scheduler._stop.clear()
        real_run_one = scheduler._run_one

        def run_one(task, ctx=None, *, approval_id=""):
            return real_run_one(task, ctx, start_method="fork",
                                approval_id=approval_id)

        scheduler._run_one = run_one
        task = {"id": "fake", "title": "fake", "prompt": "fake",
                "when": "every:1m", "rule": {"kind": "every", "seconds": 60},
                "enabled": True, "history": []}
        scheduler._save([task])

        def new_queue(name: str = "jobs.json"):
            queue = jobs.DurableJobQueue(base / name, max_jobs=30)
            jobs.QUEUE = queue
            return queue

        def enqueue(queue):
            return scheduler._enqueue_task(task, manual=True)["job"]["id"]

        def approve_http(approval_id: str):
            class Req:
                headers = {}
                async def json(self):
                    return {"id": approval_id}
            return asyncio.run(server.api_tool_approve(Req()))

        # Exact approve -> explicit resume -> one child execution.
        MODE = "exact"
        queue = new_queue()
        job_id = enqueue(queue)
        waiting = wait_attempt(queue, scheduler)
        assert waiting["status"] == "waiting", waiting
        approval_id = waiting["approval_id"]
        assert approval_id and waiting["wait"]["approval_id"] == approval_id, waiting
        assert waiting["result"]["approval_id"] == approval_id, waiting
        assert waiting["result"]["cleanup_complete"] is True, waiting
        assert tools.isolated_approval_status(job_id, approval_id) == "pending"
        assert not COUNT.exists()
        expect_resume_denied(queue, job_id, "не подтверждён")

        approved = approve_http(approval_id)
        assert approved.get("ok") is True and approved.get("resume_required") is True, approved
        assert approved.get("job_id") == job_id, approved
        assert tools.isolated_approval_status(job_id, approval_id) == "approved"
        assert not COUNT.exists(), "HTTP approve executed tool in parent"
        assert tools.approve_request(approval_id).ok is False
        assert not COUNT.exists()
        assert queue.resume(job_id)["job"]["status"] == "queued"
        finished = wait_attempt(queue, scheduler)
        assert finished["status"] == "succeeded", finished
        assert finished["attempts"] == 2 and COUNT.read_text() == "1", finished
        assert int(TOOL_PID.read_text()) != os.getpid()
        assert tools.isolated_approval_status(job_id, approval_id) == "consumed"
        expect_resume_denied(queue, job_id, "выполненную")
        assert COUNT.read_text() == "1"
        print("PASS exact HTTP approve + explicit isolated retry executes once in child")

        # Wrong args kill the retry before grant; no side effect and no consume.
        MODE = "exact"
        COUNT.unlink(missing_ok=True)
        queue = new_queue("wrong.json")
        wrong_id = enqueue(queue)
        waiting = wait_attempt(queue, scheduler)
        wrong_approval = waiting["approval_id"]
        assert tools.approve_request(wrong_approval).ok is True
        MODE = "wrong"
        queue.resume(wrong_id)
        wrong = wait_attempt(queue, scheduler)
        assert wrong["status"] == "failed" and not COUNT.exists(), wrong
        assert "не совпадает" in wrong["result"]["text"], wrong
        assert tools.isolated_approval_status(wrong_id, wrong_approval) == "approved"
        MODE = "exact"
        queue.resume(wrong_id)
        corrected = wait_attempt(queue, scheduler)
        assert corrected["status"] == "succeeded" and COUNT.read_text() == "1", corrected
        print("PASS wrong args fail closed without grant; corrected explicit retry runs once")

        # Reject never becomes runnable.
        COUNT.unlink(missing_ok=True)
        queue = new_queue("reject.json")
        reject_id = enqueue(queue)
        waiting = wait_attempt(queue, scheduler)
        rejected_id = waiting["approval_id"]
        rejected = tools.reject_approval(rejected_id)
        assert rejected.meta.get("approval_rejected") is True
        expect_resume_denied(queue, reject_id, "отклонён")
        assert not COUNT.exists()
        print("PASS rejected isolated approval cannot be resumed or executed")

        # A grant consumed by a crashing tool is never replayed automatically.
        queue = new_queue("crash.json")
        crash_id = enqueue(queue)
        waiting = wait_attempt(queue, scheduler)
        crash_approval = waiting["approval_id"]
        assert tools.approve_request(crash_approval).ok is True
        MODE = "kill_on_execute"
        queue.resume(crash_id)
        crashed = wait_attempt(queue, scheduler)
        assert crashed["status"] == "failed", crashed
        assert crashed["result"]["cleanup_complete"] is True, crashed
        assert tools.isolated_approval_status(crash_id, crash_approval) == "consumed"
        expect_resume_denied(queue, crash_id, "уже передано")
        assert queue.run_once(scheduler._queue_worker) is None
        print("PASS consumed grant + worker crash fails closed without automatic replay")

        # Confirmed-dead approved running row still needs explicit resume.
        MODE = "exact"
        COUNT.unlink(missing_ok=True)
        queue = new_queue("recovery.json")
        recovery_id = enqueue(queue)
        waiting = wait_attempt(queue, scheduler)
        recovery_approval = waiting["approval_id"]
        assert tools.approve_request(recovery_approval).ok is True
        queue.resume(recovery_id)
        claimed = queue._claim()
        assert claimed and claimed["id"] == recovery_id
        import subprocess
        import sys
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        raw = Path(f"/proc/{process.pid}/stat").read_text("utf-8")
        fields = raw[raw.rfind(")") + 2:].split()
        identity = {"pid": process.pid, "start_time": int(fields[19])}
        assert jobs.JobContext(queue, recovery_id).register_worker({
            **identity, "worker_processes": [identity]})
        process.kill(); process.wait()
        restarted = jobs.DurableJobQueue(base / "recovery.json", max_jobs=30)
        jobs.QUEUE = restarted
        assert restarted.recover() == []
        recovery_row = restarted.get(recovery_id)
        assert recovery_row["status"] == "waiting", recovery_row
        assert recovery_row["wait"]["reason"] == "approval_recovery", recovery_row
        assert restarted.run_once(scheduler._queue_worker) is None
        restarted.resume(recovery_id)
        recovered = wait_attempt(restarted, scheduler)
        assert recovered["status"] == "succeeded" and COUNT.read_text() == "1", recovered
        print("PASS confirmed-dead approved attempt waits for explicit resume, never auto-replays")

        # Process restart loses the non-authoritative disk snapshot's authority:
        # a durable ID alone must never restore an approved decision.
        queue = new_queue("restart.json")
        restart_id = enqueue(queue)
        waiting = wait_attempt(queue, scheduler)
        restart_approval = waiting["approval_id"]
        assert tools.approve_request(restart_approval).ok is True
        tools._APPROVALS = []  # simulate authoritative parent-memory loss
        restarted = jobs.DurableJobQueue(base / "restart.json", max_jobs=30)
        jobs.QUEUE = restarted
        expect_resume_denied(restarted, restart_id, "недоступен")
        assert not COUNT.exists() or COUNT.read_text() == "1"
        print("PASS restart without trusted approval authority denies resume")

        scheduler._run_one = real_run_one
        print("ISOLATED APPROVAL CONTINUITY PASS — synthetic tools, not privileged/runtime certification")


if __name__ == "__main__":
    main()
