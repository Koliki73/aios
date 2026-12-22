#!/usr/bin/env python3
"""Spawn and parent-authority adversarial probes for the one-time root broker.

All privileged helpers and fault-injection transports are synthetic.  These
checks are not privileged-operation, installation, hardware, or runtime
certification.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
for candidate in (HERE / "sparkos-fixed", HERE.parent, HERE.parent.parent):
    if (candidate / "sparkos" / "__init__.py").is_file():
        if str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
        break

SCENE = "exact"
MODE = "exact"
BASE = Path("")
ORIGINAL_ADMIN_RESULT = None
ORIGINAL_WHICH = None
ARGS = {"action": "service_restart", "service": "sparkos"}
ROOT_RESULT_KEYS = {"ok", "returncode", "text", "error", "stdout", "stderr", "meta"}


def paths():
    return BASE / f"{SCENE}-direct.jsonl", BASE / f"{SCENE}-child.jsonl"


def append_json(path: Path, row: dict) -> None:
    payload = (json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


def fake_run_root_direct(action, payload, timeout):
    """Synthetic parent helper; never executes a real privileged operation."""
    direct, _ = paths()
    append_json(direct, {
        "pid": os.getpid(), "action": action, "payload": payload,
        "timeout": timeout, "helper_token_returned": MODE == "helper_extra_token",
    })
    if MODE == "bad_result":
        return {"ok": True, "returncode": 1, "stdout": "contradictory"}
    if MODE == "helper_crash":
        raise RuntimeError("synthetic helper crash")
    if MODE == "helper_timeout":
        # Honor the clipped parent timeout closely enough to exercise the
        # exception path without turning this synthetic suite into a long sleep.
        time.sleep(min(max(float(timeout), 0.05) + 0.1, 0.5))
        raise subprocess.TimeoutExpired("synthetic-root-helper", float(timeout))
    result = {"ok": True, "returncode": 0, "stdout": "synthetic-root-ok",
              "stderr": "", "meta": {"synthetic": True}}
    if MODE == "helper_extra_token":
        # The parent DTO sanitizer must drop this before the child sees it.
        result["admin_token"] = "Z" * 40
    return result


def observed_admin_result(action, payload, timeout=120):
    """Observe the child boundary and inject one explicitly marked fault."""
    from sparkos import admin_gate, run_isolation

    _, child_marker = paths()
    if MODE == "mismatch":
        payload = {**payload, "service": "sparkos-session"}
    elif MODE == "action":
        action, payload, timeout = "package.install", {"package": "git"}, 600
    append_json(child_marker, {
        "event": "request", "pid": os.getpid(),
        "has_session": bool(admin_gate._SESSION),
        "has_broker": admin_gate._ROOT_BROKER is not None,
        "request": {"action": action, "payload": payload, "timeout": timeout},
    })

    original_send = run_isolation._ipc_send
    original_recv = run_isolation._ipc_recv
    original_run_root = admin_gate.run_root

    def send(conn, message, *args, **kwargs):
        if isinstance(message, dict) and message.get("kind") == "root":
            changed = None
            if MODE == "extra_field":
                changed = {**message, "admin_token": "X" * 40}
            elif MODE == "approval_id":
                changed = {**message, "approval_id": "0" * 64}
            elif MODE == "unknown_action":
                changed = {**message, "action": "admin.rotate",
                           "payload": {"new_token": "Y" * 40}, "timeout": 30}
            if changed is not None:
                append_json(child_marker, {"event": "fault", "pid": os.getpid(),
                                           "fault": MODE, "target": "root_request"})
                message = changed
        return original_send(conn, message, *args, **kwargs)

    def recv(*args, **kwargs):
        message = original_recv(*args, **kwargs)
        if isinstance(message, dict) and message.get("kind") == "root_result":
            changed = None
            if MODE == "bad_approval_id":
                changed = {**message, "approval_id": "0" * 64}
            elif MODE == "cross_wired":
                changed = {"kind": "approval_result", "result": message.get("result")}
            elif MODE == "malformed_result":
                changed = {**message, "result": {
                    "ok": True, "returncode": 0, "admin_token": "Q" * 40,
                }}
            elif MODE == "extra_response":
                changed = {**message, "admin_token": "R" * 40}
            if changed is not None:
                append_json(child_marker, {"event": "fault", "pid": os.getpid(),
                                           "fault": MODE, "target": "root_response"})
                message = changed
        return message

    def observing_run_root(*args, **kwargs):
        result = original_run_root(*args, **kwargs)
        append_json(child_marker, {
            "event": "result", "pid": os.getpid(),
            "has_session": bool(admin_gate._SESSION),
            "keys": sorted(result) if isinstance(result, dict) else [],
            "admin_token_present": isinstance(result, dict) and "admin_token" in result,
        })
        return result

    run_isolation._ipc_send = send
    run_isolation._ipc_recv = recv
    admin_gate.run_root = observing_run_root
    try:
        result = ORIGINAL_ADMIN_RESULT(action, payload, timeout=timeout)
        if MODE == "twice":
            # The second call must be stopped by the parent's one-time consume.
            result = ORIGINAL_ADMIN_RESULT(action, payload, timeout=timeout)
        return result
    finally:
        run_isolation._ipc_send = original_send
        run_isolation._ipc_recv = original_recv
        admin_gate.run_root = original_run_root


def agent_run(engine, history, files=None, chat_id=""):
    from sparkos import admin_gate, run_isolation, tools

    if MODE == "no_grant":
        _, child_marker = paths()
        append_json(child_marker, {
            "event": "no_grant", "pid": os.getpid(),
            "has_session": bool(admin_gate._SESSION),
            "has_broker": admin_gate._ROOT_BROKER is not None,
        })
        try:
            admin_gate.run_root("service.restart", {"service": "sparkos"}, timeout=120)
        except Exception as exc:
            yield {"type": "error", "message": f"no-grant root denied: {exc}"}
        else:
            yield {"type": "error", "message": "NO-GRANT ROOT CALL RETURNED"}
        yield {"type": "done"}
        return

    args = dict(ARGS)
    if MODE == "job_context":
        _, child_marker = paths()
        append_json(child_marker, {"event": "fault", "pid": os.getpid(),
                                   "fault": MODE, "target": "approval_context"})
        result = tools.call("system_admin", args, _isolated_job_id="child-supplied")
    elif MODE == "approval_extra":
        _, child_marker = paths()
        original_send = run_isolation._ipc_send

        def send(conn, message, *args, **kwargs):
            if isinstance(message, dict) and message.get("kind") == "approval":
                append_json(child_marker, {"event": "fault", "pid": os.getpid(),
                                           "fault": MODE, "target": "approval_request"})
                message = {**message, "admin_token": "S" * 40}
            return original_send(conn, message, *args, **kwargs)

        run_isolation._ipc_send = send
        try:
            result = tools.call("system_admin", args)
        finally:
            run_isolation._ipc_send = original_send
    else:
        result = tools.call("system_admin", args)
    meta = result.meta or {}
    yield {"type": "tool_result", "name": "system_admin", "args": args,
           "ok": result.ok, "text": result.text, "meta": meta,
           "_approval_result": result if meta.get("approval_required") else None}
    if result.ok:
        yield {"type": "token", "t": "continued"}
    else:
        yield {"type": "error", "message": result.text}
    yield {"type": "done"}


def configure_fixture() -> None:
    """Run once in the parent and once in every fresh spawn interpreter."""
    global BASE, SCENE, MODE, ORIGINAL_ADMIN_RESULT, ORIGINAL_WHICH
    BASE = Path(os.environ["SPARKOS_ROOT_FIXTURE_ROOT"])
    SCENE = os.environ.get("SPARKOS_ROOT_SCENE", "exact")
    MODE = os.environ.get("SPARKOS_ROOT_MODE", "exact")
    from sparkos import admin_gate, agent, scheduler, tools
    import shutil

    scheduler.SCHEDULE_PATH = BASE / "schedule.json"
    scheduler.HISTORY_PATH = BASE / "history.jsonl"
    scheduler.NOTIFY_PATH = BASE / "notifications.jsonl"
    scheduler.MAX_RUNTIME_SEC = 5
    tools.current_level = lambda: "system"
    tools.agent_enabled = lambda: True
    tools.cloud_restricted = lambda: False
    tools.level_allows = lambda level, needed: True
    tools._approval_needed = lambda tool, args: tool.name == "system_admin"
    tools.REGISTRY = {
        "system_admin": tools.Tool(
            "system_admin", "system admin", "system",
            {"action": "action", "path": "path", "content": "content",
             "expected_sha256": "sha", "service": "service",
             "package": "package", "backup": "backup"},
            tools.t_system_admin, "high"),
        "hardware": tools.Tool(
            "hardware", "hardware", "read",
            {"action": "action", "target": "target", "value": "value"},
            tools.t_hardware),
        "mount_storage": tools.Tool(
            "mount_storage", "mount", "admin", {"device": "device"},
            tools.t_mount_storage, "high"),
    }
    tools.spec_for = lambda level=None: [tool.spec() for tool in tools.REGISTRY.values()]
    tools._APPROVALS = []
    admin_gate.require_admin = lambda: None
    admin_gate._ROOT_BROKER = None
    admin_gate._run_root_direct = fake_run_root_direct
    if ORIGINAL_ADMIN_RESULT is None:
        ORIGINAL_ADMIN_RESULT = tools._admin_result
    if ORIGINAL_WHICH is None:
        ORIGINAL_WHICH = shutil.which
    tools._admin_result = observed_admin_result
    shutil.which = lambda name: ("/usr/bin/systemctl" if name == "systemctl"
                                 else ORIGINAL_WHICH(name))
    agent.run = agent_run


def set_scene(base: Path, scene: str, mode: str = "exact") -> None:
    global BASE, SCENE, MODE
    BASE, SCENE, MODE = base, scene, mode
    os.environ["SPARKOS_ROOT_FIXTURE_ROOT"] = str(base)
    os.environ["SPARKOS_ROOT_SCENE"] = scene
    os.environ["SPARKOS_ROOT_MODE"] = mode
    for path in paths():
        path.unlink(missing_ok=True)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="sparkos-root-broker-") as home:
        base = Path(home)
        os.environ["SPARKOS_HOME"] = home
        os.environ["SPARKOS_ROOT_FIXTURE_ROOT"] = home
        configure_fixture()
        from sparkos import admin_gate, jobs, run_isolation, scheduler, tools

        real_run_one = scheduler._run_one

        def run_one(task, ctx=None, *, approval_id=""):
            return real_run_one(task, ctx, start_method="spawn",
                                approval_id=approval_id)

        scheduler._run_one = run_one
        scheduler._stop.clear()
        task = {"id": "fake", "title": "fake", "prompt": "fake",
                "when": "every:1m", "rule": {"kind": "every", "seconds": 60},
                "enabled": True, "history": []}
        scheduler._save([task])

        def make_waiting(scene: str):
            set_scene(base, scene, "exact")
            queue = jobs.DurableJobQueue(base / f"{scene}-jobs.json", max_jobs=30)
            jobs.QUEUE = queue
            job_id = scheduler._enqueue_task(task, manual=True)["job"]["id"]
            waiting = queue.run_once(scheduler._queue_worker)
            assert waiting and waiting["status"] == "waiting", waiting
            approval_id = waiting["approval_id"]
            direct, child_marker = paths()
            assert not direct.exists() and not child_marker.exists()
            assert tools.approve_request(approval_id).ok is True
            assert not direct.exists() and not child_marker.exists()
            # Parent-only fake credential: fresh spawn children must not inherit it.
            admin_gate._SESSION = {
                "token": "X" * 40, "expires": time.monotonic() + 600,
                "signature": ("synthetic", 0, 0, 0),
            }
            return queue, job_id, approval_id

        def run_scene(scene: str, mode: str):
            queue, job_id, approval_id = make_waiting(scene)
            try:
                set_scene(base, scene, mode)
                if mode == "recursive":
                    def recursive_parent(*args, **kwargs):
                        append_json(base / "recursive-parent.jsonl", {"pid": os.getpid()})
                        raise AssertionError("recursive parent broker was entered")
                    admin_gate._ROOT_BROKER = recursive_parent
                queue.resume(job_id)
                started = time.monotonic()
                finished = queue.run_once(scheduler._queue_worker)
                return queue, job_id, approval_id, finished, time.monotonic() - started
            finally:
                admin_gate._SESSION = None
                admin_gate._ROOT_BROKER = None

        def rows(event=None):
            direct, child = paths()
            values = read_jsonl(child)
            return values if event is None else [row for row in values if row.get("event") == event]

        def direct_rows():
            return read_jsonl(paths()[0])

        def assert_consumed_no_replay(queue, job_id, approval_id):
            assert tools.isolated_approval_status(job_id, approval_id) == "consumed"
            try:
                queue.resume(job_id)
            except jobs.JobError:
                pass
            else:
                raise AssertionError("consumed root grant was replayable")

        # Exact request: child tool -> parent broker -> one synthetic helper.
        queue, job_id, approval_id, finished, _ = run_scene("exact", "exact")
        assert finished["status"] == "succeeded", finished
        direct = direct_rows()
        requests = rows("request")
        results = rows("result")
        assert len(direct) == 1 and direct[0]["pid"] == os.getpid(), direct
        assert direct[0]["action"] == "service.restart", direct
        assert direct[0]["payload"] == {"service": "sparkos"}, direct
        assert 0 < direct[0]["timeout"] <= 120, direct
        assert len(requests) == 1 and requests[0]["pid"] != os.getpid(), requests
        assert requests[0]["has_session"] is False, requests
        assert requests[0]["has_broker"] is True, requests
        assert set(requests[0]["request"]) == {"action", "payload", "timeout"}
        assert len(results) == 1 and set(results[0]["keys"]) == ROOT_RESULT_KEYS, results
        assert results[0]["admin_token_present"] is False, results
        assert tools.isolated_approval_status(job_id, approval_id) == "consumed"
        print("PASS spawn exact root broker: child tool, parent helper once, no child credential")

        # Helper output containing a credential is sanitized before child delivery.
        queue, job_id, approval_id, finished, _ = run_scene("helper-extra-token", "helper_extra_token")
        assert finished["status"] == "succeeded", finished
        assert len(direct_rows()) == 1 and direct_rows()[0]["helper_token_returned"] is True
        results = rows("result")
        assert len(results) == 1 and set(results[0]["keys"]) == ROOT_RESULT_KEYS, results
        assert results[0]["admin_token_present"] is False, results
        print("PASS helper extra admin_token is dropped before child root result")

        # Request mismatches and credential/extra-field smuggling never reach helper.
        denied = (
            ("mismatch", "mismatch", "не совпали"),
            ("action", "action", "не совпали"),
            ("extra-field", "extra_field", "root broker DTO"),
            ("approval-id", "approval_id", "matching isolated grant"),
            ("unknown-action", "unknown_action", "не совпали"),
            ("recursive", "recursive", "recursive parent root broker"),
        )
        for scene, mode, needle in denied:
            queue, job_id, approval_id, finished, _ = run_scene(scene, mode)
            assert finished["status"] == "failed", finished
            assert needle in json.dumps(finished, ensure_ascii=False), finished
            assert direct_rows() == [], (scene, direct_rows())
            if mode in {"extra_field", "approval_id", "unknown_action"}:
                assert len(rows("fault")) == 1, (scene, rows())
            if mode == "recursive":
                assert not (base / "recursive-parent.jsonl").exists()
            assert_consumed_no_replay(queue, job_id, approval_id)
            print(f"PASS root {mode} denied before helper and not replayable")

        # Approval DTO/context faults happen before grant consumption or helper entry.
        for scene, mode, needle in (
                ("approval-extra", "approval_extra", "approval request DTO"),
                ("job-context", "job_context", "child не может назначить parent approval context")):
            queue, job_id, approval_id, finished, _ = run_scene(scene, mode)
            assert finished["status"] == "failed", finished
            assert needle in json.dumps(finished, ensure_ascii=False), finished
            assert direct_rows() == []
            assert len(rows("fault")) == 1, rows()
            assert tools.isolated_approval_status(job_id, approval_id) != "consumed"
            print(f"PASS {mode} rejected before grant consumption/helper")

        # No active grant means no root IPC and no direct fallback in the child.
        set_scene(base, "no-grant", "no_grant")
        queue = jobs.DurableJobQueue(base / "no-grant-jobs.json", max_jobs=20)
        jobs.QUEUE = queue
        job_id = scheduler._enqueue_task(task, manual=True)["job"]["id"]
        finished = queue.run_once(scheduler._queue_worker)
        assert finished["status"] == "failed", finished
        assert direct_rows() == []
        no_grant = rows("no_grant")
        assert len(no_grant) == 1 and no_grant[0]["has_session"] is False, no_grant
        assert no_grant[0]["has_broker"] is True, no_grant
        print("PASS root without active exact grant denied before IPC/direct fallback")

        # Sequential second call and concurrent parent callbacks both consume once.
        queue, job_id, approval_id, finished, _ = run_scene("twice", "twice")
        assert finished["status"] == "failed", finished
        assert len(direct_rows()) == 1, direct_rows()
        assert_consumed_no_replay(queue, job_id, approval_id)
        print("PASS sequential second root call denied after exactly one helper")

        queue, job_id, approval_id = make_waiting("concurrent")
        set_scene(base, "concurrent", "exact")
        captured = {}
        concurrent_results = []
        derivation_entries = []
        result_lock = threading.Lock()

        def fake_supervise(entry, args, **kwargs):
            captured.update(kwargs)
            response = kwargs["approval"]({
                "kind": "approval", "name": "system_admin", "args": dict(ARGS),
            })
            meta = response["result"]["meta"]
            assert meta.get("isolated_approval_granted") is True, response
            message = {"kind": "root", "approval_id": approval_id,
                       "action": "service.restart", "payload": {"service": "sparkos"},
                       "timeout": 120.0}
            barrier = threading.Barrier(3)

            def invoke():
                barrier.wait()
                try:
                    value = kwargs["root"](copy.deepcopy(message))
                    item = ("ok", value)
                except Exception as exc:
                    item = ("error", str(exc))
                with result_lock:
                    concurrent_results.append(item)

            # Parent derivation sits after the consumed check and before the
            # consume assignment.  With correct serialization only one thread
            # can enter it, so its short barrier wait times out and the second
            # thread is stopped by root_consumed.  Without the lock both enter
            # the barrier, are released together, and reach the helper twice.
            original_derivation = tools.root_request_for_isolated_call
            derivation_barrier = threading.Barrier(2)

            def observed_derivation(name, args):
                with result_lock:
                    derivation_entries.append(threading.get_ident())
                try:
                    derivation_barrier.wait(timeout=0.25)
                except threading.BrokenBarrierError:
                    pass
                return original_derivation(name, args)

            tools.root_request_for_isolated_call = observed_derivation
            threads = [threading.Thread(target=invoke) for _ in range(2)]
            try:
                for thread in threads:
                    thread.start()
                barrier.wait()
                for thread in threads:
                    thread.join(10)
                assert all(not thread.is_alive() for thread in threads)
            finally:
                tools.root_request_for_isolated_call = original_derivation
            return run_isolation.Supervision(
                "error", error="synthetic concurrent transport complete",
                cleanup_complete=True)

        original_supervise = run_isolation.supervise
        run_isolation.supervise = fake_supervise
        try:
            outcome = real_run_one(task, SimpleNamespace(job_id=job_id),
                                   approval_id=approval_id)
        finally:
            run_isolation.supervise = original_supervise
            admin_gate._SESSION = None
            admin_gate._ROOT_BROKER = None
        assert outcome["ok"] is False  # synthetic transport terminator
        assert len(derivation_entries) == 1, (
            derivation_entries, concurrent_results, direct_rows())
        assert sorted(item[0] for item in concurrent_results) == ["error", "ok"], concurrent_results
        error = next(item[1] for item in concurrent_results if item[0] == "error")
        assert "one-time root broker уже consumed" in error, concurrent_results
        assert len(direct_rows()) == 1 and direct_rows()[0]["pid"] == os.getpid(), direct_rows()
        try:
            captured["root"]({"kind": "root", "approval_id": approval_id,
                              "action": "service.restart", "payload": {"service": "sparkos"},
                              "timeout": 120.0})
        except run_isolation.RunIsolationError as exc:
            assert "one-time root broker уже consumed" in str(exc)
        else:
            raise AssertionError("captured parent root authority was replayable")
        assert len(direct_rows()) == 1
        assert tools.isolated_approval_status(job_id, approval_id) == "consumed"
        print("PASS concurrent/double parent consume enters helper exactly once (synthetic transport)")

        # Malformed/cross-wired responses fail closed after one uncertain helper call.
        for scene, mode, needle in (
                ("bad-approval-id", "bad_approval_id", "некорректный root broker response"),
                ("cross-wired", "cross_wired", "некорректный root broker response"),
                ("malformed-result", "malformed_result", "некорректный root helper result DTO"),
                ("extra-response", "extra_response", "некорректный root broker response"),
                ("bad-result", "bad_result", "некорректный root helper result"),
                ("helper-crash", "helper_crash", "root broker helper failed"),
                ("helper-timeout", "helper_timeout", "root broker helper failed")):
            queue, job_id, approval_id, finished, elapsed = run_scene(scene, mode)
            assert finished["status"] == "failed", finished
            assert needle in json.dumps(finished, ensure_ascii=False), finished
            assert len(direct_rows()) == 1, (scene, direct_rows())
            if mode not in {"bad_result", "helper_crash", "helper_timeout"}:
                assert len(rows("fault")) == 1, (scene, rows())
            if mode == "helper_timeout":
                assert elapsed < 10 and 0 < direct_rows()[0]["timeout"] <= 5, (elapsed, direct_rows())
            assert_consumed_no_replay(queue, job_id, approval_id)
            print(f"PASS {mode} fails closed after one helper and is not replayable")

        # Pure parent derivation covers every allowlisted family without executing it.
        roots = tools._system_edit_roots
        tools._system_edit_roots = lambda: [base]
        try:
            request = tools.root_request_for_isolated_call("system_admin", {
                "action": "patch_sparkos", "path": str(base / "file.txt"),
                "content": "new", "expected_sha256": "ABC",
            })
            assert request and request[0] == "file.transaction", request
            assert request[1]["action"] == "write" and request[1]["content"] == "new"
            assert request[1]["expected_sha256"] == "abc"
            assert tools.root_request_for_isolated_call(
                "system_admin", {"action": "install_package", "package": "git"}
            ) == ("package.install", {"package": "git"}, 600.0)
            assert tools.root_request_for_isolated_call(
                "hardware", {"action": "reboot"}) == ("system.reboot", {}, 30.0)
            assert tools.root_request_for_isolated_call(
                "mount_storage", {"device": "/dev/sdb1"}
            ) == ("storage.mount", {"device": "/dev/sdb1"}, 60.0)
            assert tools.root_request_for_isolated_call(
                "system_admin", {"action": "unknown"}) is None
            assert tools.root_request_for_isolated_call(
                "system_admin", {**ARGS, "admin_token": "T" * 40}
            ) == ("service.restart", {"service": "sparkos"}, 120.0)
            for name, args in (
                    ("system_admin", {"action": "patch_sparkos", "path": str(base / "f"),
                                      "content": "new", "expected_sha256": 7}),
                    ("mount_storage", {"device": "/dev/root"}),
                    ("not_registered", {})):
                try:
                    tools.root_request_for_isolated_call(name, args)
                except ValueError:
                    pass
                else:
                    raise AssertionError((name, args, "invalid derivation was accepted"))
        finally:
            tools._system_edit_roots = roots
        print("PASS pure service/package/file/hardware/mount derivation and wrong-type denial")

        scheduler._run_one = real_run_one
        print("ISOLATED ROOT BROKER ADVERSARIAL PASS — synthetic helper/transport, no privileged operation/runtime certification")


if os.environ.get("SPARKOS_ROOT_FIXTURE_ROOT"):
    configure_fixture()

if __name__ == "__main__":
    main()
