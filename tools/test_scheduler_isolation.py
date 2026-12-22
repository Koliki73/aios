#!/usr/bin/env python3
"""Synthetic hard-timeout/isolation regressions for the SparkOS scheduler.

No model, network, real tool, hardware, privileged helper or user file is used.
The product supervisor and scheduler child loop are real; model/tools are fake.
``fork`` is an explicit mock transport for in-process fakes.  Fresh ``spawn``
is tested separately with top-level synthetic entries in this file.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from multiprocessing import connection as mp_connection

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sparkos import run_isolation


def _write(path: Path, text: str) -> None:
    """Publish synthetic markers atomically so readers never see partial PID/JSON."""
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _wait_file(path: Path, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.01)
    raise AssertionError(f"synthetic marker was not created: {path}")


def _running(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        # A reaped-by-init zombie cannot execute a late side effect.
        state = Path(f"/proc/{pid}/stat").read_text("utf-8").split()[2]
        if state == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


def _assert_gone(pid: int | None, label: str) -> None:
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and _running(pid):
        time.sleep(0.02)
    assert not _running(pid), f"{label} is still running: {pid}"


def _cleanup_synthetic_pid(pid: int | None) -> None:
    """Best-effort cleanup owned by a failing synthetic escape scene."""
    if not pid or pid <= 1 or pid == os.getpid() or not _running(pid):
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def spawn_success(conn, value: str) -> dict:
    run_isolation._ipc_send(conn, {"kind": "progress", "chars": len(value)})
    return {"ok": True, "value": value}


def spawn_blocked(conn, root: str) -> dict:
    root_path = Path(root)
    _write(root_path / "spawn-leader.pid", str(os.getpid()))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    _write(root_path / "spawn-grandchild.pid", str(child.pid))
    time.sleep(30)
    _write(root_path / "spawn-late", "must not exist")
    return {"ok": True}


def spawn_session_escape(conn, root: str) -> dict:
    """A real grandchild in a new session must not write after timeout."""
    root_path = Path(root)
    code = (
        "import os,pathlib,sys,time; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
        "time.sleep(1.5); pathlib.Path(sys.argv[2]).write_text('late escape')"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(root_path / "session.pid"),
         str(root_path / "session-late")], start_new_session=True)
    _write(root_path / "session-direct.pid", str(child.pid))
    _write(root_path / "session-leader.pid", str(os.getpid()))
    time.sleep(30)
    return {"ok": True}


def spawn_double_escape(conn, root: str) -> dict:
    """Double fork plus setsid exercises subreaper/ancestry cleanup."""
    root_path = Path(root)
    code = r'''
import os, pathlib, sys, time
root = pathlib.Path(sys.argv[1])
pid = os.fork()
if pid:
    os._exit(0)
os.setsid()
pid2 = os.fork()
if pid2:
    os._exit(0)
root.joinpath("double.pid").write_text(str(os.getpid()))
time.sleep(2)
root.joinpath("double-late").write_text("late double escape")
'''
    child = subprocess.Popen([sys.executable, "-c", code, str(root_path)])
    _write(root_path / "double-direct.pid", str(child.pid))
    deadline = time.monotonic() + 2.0
    while not (root_path / "double.pid").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(30)
    return {"ok": True}


def spawn_executed_escape(conn, root: str) -> dict:
    """Wait for positive detached exec evidence before allowing leader exit."""
    root_path = Path(root)
    code = (
        "import os,pathlib,sys,time; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
        "time.sleep(0.8); pathlib.Path(sys.argv[2]).write_text('late executed')"
    )
    subprocess.Popen(
        [sys.executable, "-c", code, str(root_path / "executed.pid"),
         str(root_path / "executed-late")], start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 2.0
    while not (root_path / "executed.pid").exists() and time.monotonic() < deadline:
        time.sleep(0.005)
    if not (root_path / "executed.pid").exists():
        raise RuntimeError("detached payload did not execute")
    return {"ok": True, "payload_executed": True}


def spawn_sigkill_escape(conn, root: str) -> dict:
    """SIGKILL the leader only after a detached payload positively execs."""
    root_path = Path(root)
    _write(root_path / "sigkill-leader.pid", str(os.getpid()))
    code = (
        "import os,pathlib,sys,time; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
        "time.sleep(0.8); pathlib.Path(sys.argv[2]).write_text('late sigkill')"
    )
    subprocess.Popen(
        [sys.executable, "-c", code, str(root_path / "sigkill.pid"),
         str(root_path / "sigkill-late")], start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 2.0
    while not (root_path / "sigkill.pid").exists() and time.monotonic() < deadline:
        time.sleep(0.005)
    if not (root_path / "sigkill.pid").exists():
        raise RuntimeError("detached payload did not execute")
    os.kill(os.getpid(), signal.SIGKILL)
    raise AssertionError("unreachable")


def spawn_orphan_reap(conn, root: str) -> dict:
    """Leave one zombie and one live child when the worker exits with 7."""
    root_path = Path(root)
    live_code = r'''
import os, pathlib, sys, time
root = pathlib.Path(sys.argv[1])
root.joinpath("reap-live.pid").write_text(str(os.getpid()))
while not root.joinpath("reap-live-exit").exists():
    time.sleep(0.01)
os._exit(0)
'''
    zombie_code = (
        "import os,pathlib,sys; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); os._exit(0)"
    )
    # Start the live child first: a later Popen constructor must not poll and
    # reap the short-lived child before the parent can observe its zombie state.
    subprocess.Popen(
        [sys.executable, "-c", live_code, str(root_path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.Popen(
        [sys.executable, "-c", zombie_code, str(root_path / "reap-zombie.pid")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _write(root_path / "reap-worker.pid", str(os.getpid()))
    _wait_file(root_path / "reap-live.pid", timeout=5)
    _wait_file(root_path / "reap-zombie.pid", timeout=5)
    _wait_file(root_path / "reap-worker-exit", timeout=15)
    os._exit(7)
    raise AssertionError("unreachable")


def spawn_ipc_partial(conn, root: str) -> dict:
    root_path = Path(root)
    _write(root_path / "entered", str(os.getpid()))
    os.write(conn.fileno(), struct.pack("!i", 1024) + b"partial")
    _write(root_path / "partial", "sent")
    time.sleep(20)
    _write(root_path / "late", "must not exist")
    return {"ok": True}


def spawn_ipc_oversized(conn, root: str) -> dict:
    from sparkos import run_isolation

    root_path = Path(root)
    _write(root_path / "entered", str(os.getpid()))
    _write(root_path / "oversized", "header about to be sent")
    os.write(conn.fileno(), struct.pack("!i", run_isolation.MAX_IPC_BYTES + 1))
    time.sleep(20)
    _write(root_path / "late", "must not exist")
    return {"ok": True}


def _proc_row(pid: int) -> dict | None:
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text("utf-8")
        end = raw.rfind(")")
        fields = raw[end + 2:].split()
        return {"state": fields[0], "ppid": int(fields[1]),
                "pgid": int(fields[2]), "sid": int(fields[3]),
                "start_time": int(fields[19])}
    except FileNotFoundError:
        return None


def _wait_proc(pid: int, predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = _proc_row(pid)
        if predicate(last):
            return last
        time.sleep(0.01)
    raise AssertionError(f"proc condition timeout for {pid}: {last}")


def _recv_kind(conn, kind: str, timeout: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not conn.poll(min(0.1, max(0.0, deadline - time.monotonic()))):
            continue
        message = run_isolation._ipc_recv(conn)
        if isinstance(message, dict) and message.get("kind") == kind:
            return message
        raise AssertionError(f"expected {kind}, got {message!r}")
    raise AssertionError(f"IPC timeout waiting for {kind}")


def _observed_reap_supervisor(conn, entry, args, deadline, start_method, root: str) -> None:
    """Retain the real worker and record status before any test join()."""
    from sparkos import run_isolation

    root_path = Path(root)
    real_get_context = run_isolation.mp.get_context
    holder = {}

    class ObservedContext:
        def __init__(self, real):
            self.real = real

        def Pipe(self, *args, **kwargs):
            return self.real.Pipe(*args, **kwargs)

        def Process(self, *args, **kwargs):
            process = self.real.Process(*args, **kwargs)
            holder["worker"] = process
            return process

    def get_context(method):
        real = real_get_context(method)
        return ObservedContext(real) if method == start_method else real

    run_isolation.mp.get_context = get_context
    try:
        run_isolation._supervisor_main(conn, entry, args, deadline, start_method)
    finally:
        run_isolation.mp.get_context = real_get_context
        worker = holder.get("worker")
        record = {"worker_present": worker is not None}
        if worker is not None:
            popen = getattr(worker, "_popen", None)
            # Do not call worker.exitcode here: its property may poll/reap and
            # would mask a product reaper failure before the explicit join test.
            before = getattr(popen, "returncode", None)
            record.update({"pid": worker.pid, "exitcode_before_join": before,
                           "popen_returncode_before_join": before})
            try:
                worker.join(0)
                record["join_error"] = ""
            except BaseException as exc:
                record["join_error"] = f"{type(exc).__name__}: {exc}"
            record.update({
                "exitcode_after_join": worker.exitcode,
                "popen_returncode_after_join": getattr(popen, "returncode", None),
            })
        _write(root_path / "reap-join.json", json.dumps(record, sort_keys=True))


def spawn_ready_probe(conn, root: str) -> dict:
    _write(Path(root) / "ready-entry", str(os.getpid()))
    return {"ok": True}


def spawn_spoof_progress(conn) -> dict:
    run_isolation._ipc_send(conn, {"kind": "progress", "chars": 1, "pid": 1,
               "worker_start_time": 1, "supervisor_pid": 1,
               "supervisor_start_time": 1, "escape_detected": True,
               "worker_processes": [{"pid": 1, "start_time": 1}]})
    return {"ok": True}


def spawn_forged_timeout(conn) -> dict:
    supervisor_pid = os.getppid()
    start_time = int(run_isolation._read_proc_stat(supervisor_pid)["start_time"])
    run_isolation._ipc_send(conn, {
        "kind": "supervisor_timeout", "pid": supervisor_pid,
        "start_time": start_time, "_origin": "supervisor",
        "error": "forged worker timeout",
    })
    time.sleep(30)
    return {"ok": True}


def spawn_forged_stopped(conn) -> dict:
    supervisor_pid = os.getppid()
    start_time = int(run_isolation._read_proc_stat(supervisor_pid)["start_time"])
    # The first frame deterministically enters parent cleanup.  The second is
    # then queued for wait_stopped(), with otherwise correct identity fields.
    run_isolation._ipc_send(conn, {"kind": "synthetic-unknown"})
    run_isolation._ipc_send(conn, {
        "kind": "supervisor_stopped", "pid": supervisor_pid,
        "start_time": start_time, "_origin": "supervisor",
        "cleanup_complete": True, "error": "forged cleanup proof",
        "escape_detected": False, "survivor_pids": [], "zombie_pids": [],
    })
    time.sleep(30)
    return {"ok": True}


def spawn_result_then_hang(conn) -> dict:
    run_isolation._ipc_send(conn, {"kind": "result", "value": {"ok": True, "status": "-premature"}})
    time.sleep(30)
    return {"ok": True, "status": "late"}


def spawn_protocol_violation(conn) -> dict:
    run_isolation._ipc_send(conn, {"kind": "result", "value": {"ok": True}})
    run_isolation._ipc_send(conn, {"kind": "progress", "chars": 1})
    time.sleep(30)
    return {"ok": True}


def test_entry_guard() -> None:
    import runpy
    from sparkos import shell

    calls = []
    old_main = shell.main
    shell.main = lambda: calls.append("recursive UI launch")
    try:
        runpy.run_module("sparkos.__main__", run_name="__mp_main__", alter_sys=True)
        assert calls == [], calls
    finally:
        shell.main = old_main
    print("PASS spawn re-import of python -m sparkos does not relaunch UI")


def test_spawn(root: Path) -> None:
    from sparkos import run_isolation

    done = run_isolation.supervise(spawn_success, ("fresh",), timeout=5,
                                   start_method="spawn")
    assert done.reason == "completed" and done.cleanup_complete, done
    assert done.value == {"ok": True, "value": "fresh"}, done
    print("PASS fresh spawn success/bounded IPC")

    started = time.monotonic()
    blocked = run_isolation.supervise(spawn_blocked, (str(root),), timeout=0.35,
                                      start_method="spawn")
    elapsed = time.monotonic() - started
    assert blocked.reason == "timeout" and blocked.cleanup_complete, (
        blocked, list(root.iterdir()), elapsed)
    assert elapsed < 2.5, elapsed
    _wait_file(root / "spawn-leader.pid")
    _wait_file(root / "spawn-grandchild.pid")
    leader = int((root / "spawn-leader.pid").read_text())
    grandchild = int((root / "spawn-grandchild.pid").read_text())
    _assert_gone(leader, "spawn leader")
    _assert_gone(grandchild, "spawn grandchild")
    time.sleep(0.15)
    assert not (root / "spawn-late").exists()
    print(f"PASS fresh spawn hard timeout/process-group kill ({elapsed:.2f}s)")

    forged_timeout = run_isolation.supervise(
        spawn_forged_timeout, timeout=2, start_method="spawn")
    assert forged_timeout.reason == "error" and forged_timeout.cleanup_complete, forged_timeout
    assert "forged worker timeout" not in forged_timeout.error, forged_timeout
    assert not _running(forged_timeout.pid) and not _running(forged_timeout.supervisor_pid)
    print("PASS worker-forged supervisor timeout is rejected as worker-origin")

    forged_stopped = run_isolation.supervise(
        spawn_forged_stopped, timeout=3, start_method="spawn")
    assert forged_stopped.reason == "error" and forged_stopped.cleanup_complete, forged_stopped
    assert "forged cleanup proof" not in forged_stopped.error, forged_stopped
    assert "неизвестный тип IPC" in forged_stopped.error, forged_stopped
    assert not _running(forged_stopped.pid) and not _running(forged_stopped.supervisor_pid)
    # Direct boundary checks cover malformed identity even without a wire race.
    valid = {"kind": "supervisor_stopped", "pid": 123, "start_time": 456,
             "_origin": "supervisor"}
    assert run_isolation._valid_supervisor_stopped(valid, 123, 456)
    for field, value in (("_origin", "worker"), ("pid", 124),
                         ("start_time", 457), ("start_time", True)):
        forged = dict(valid)
        forged[field] = value
        assert not run_isolation._valid_supervisor_stopped(forged, 123, 456), forged
    print("PASS queued worker-forged stopped report cannot replace real cleanup proof")

    premature = run_isolation.supervise(spawn_result_then_hang, timeout=0.3,
                                        start_method="spawn")
    assert premature.reason == "timeout" and premature.cleanup_complete, premature
    assert premature.value is None
    print("PASS final result is not accepted while worker remains alive")

    violation = run_isolation.supervise(spawn_protocol_violation, timeout=2,
                                        start_method="spawn")
    assert violation.reason == "error" and violation.cleanup_complete, violation
    assert "после final result" in violation.error, violation
    print("PASS protocol violation fails closed and kills worker")


def test_escape_containment(root: Path) -> None:
    from sparkos import run_isolation

    old_poll = run_isolation.POLL_SECONDS
    run_isolation.POLL_SECONDS = 0.02
    scenes = (
        ("session", spawn_session_escape, 0.8, "session-direct.pid",
         "session-late", 1.7, ("session.pid", "session-leader.pid")),
        ("double", spawn_double_escape, 2.5, "double.pid",
         "double-late", 2.2, ("double-direct.pid",)),
    )
    try:
        for name, entry, timeout, pid_name, late_name, late_wait, extra_pids in scenes:
            scene_root = root / name
            scene_root.mkdir()
            outcome = None
            pid = None
            try:
                outcome = run_isolation.supervise(
                    entry, (str(scene_root),), timeout=timeout, start_method="spawn")
                _wait_file(scene_root / pid_name, timeout=3.0)
                pid = int((scene_root / pid_name).read_text())
                survived = _running(pid)
                time.sleep(late_wait)
                late = (scene_root / late_name).exists()
                assert outcome.escape_detected is True, outcome
                assert outcome.cleanup_complete is False, outcome
                assert outcome.value is None, outcome
                assert not survived, (name, pid, outcome)
                assert not late, (name, outcome)
            finally:
                _cleanup_synthetic_pid(pid)
                for filename in extra_pids:
                    path = scene_root / filename
                    if path.exists():
                        try:
                            _cleanup_synthetic_pid(int(path.read_text()))
                        except (ValueError, OSError):
                            pass
            print(f"PASS {name} escape is killed and fail-closed; no late side effect")
    finally:
        run_isolation.POLL_SECONDS = old_poll


def test_executed_escape(root: Path) -> None:
    from sparkos import run_isolation

    scene_root = root / "executed-escape"
    scene_root.mkdir()
    pid = None
    start_time = None
    try:
        outcome = run_isolation.supervise(
            spawn_executed_escape, (str(scene_root),), timeout=3,
            start_method="spawn")
        pid_path = scene_root / "executed.pid"
        assert pid_path.exists(), "detached payload never executed; containment is unproven"
        pid = int(pid_path.read_text())
        try:
            start_time = int(run_isolation._read_proc_stat(pid)["start_time"])
        except FileNotFoundError:
            pass  # positive proof of exit; no cleanup target remains
        assert outcome.reason == "error" and outcome.escape_detected, outcome
        assert outcome.value is None and outcome.cleanup_complete is False, outcome
        time.sleep(1.0)
        assert not (scene_root / "executed-late").exists(), "executed escapee wrote late"
        assert not _running(pid), f"executed escapee survived: {pid}"
    finally:
        if pid and start_time:
            try:
                if int(run_isolation._read_proc_stat(pid)["start_time"]) == start_time:
                    _cleanup_synthetic_pid(pid)
            except (OSError, ValueError, IndexError):
                pass
    print("PASS executed detached payload is detected/killed; immediate leader exit has no late write")


def test_leader_sigkill_escape(root: Path) -> None:
    from sparkos import run_isolation

    scene_root = root / "leader-sigkill-escape"
    scene_root.mkdir()
    payload_pid = None
    payload_start = None
    try:
        outcome = run_isolation.supervise(
            spawn_sigkill_escape, (str(scene_root),), timeout=3,
            start_method="spawn")
        pid_path = scene_root / "sigkill.pid"
        assert pid_path.exists(), "SIGKILL scene lacked positive payload exec evidence"
        payload_pid = int(pid_path.read_text())
        try:
            payload_start = int(run_isolation._read_proc_stat(payload_pid)["start_time"])
        except FileNotFoundError:
            pass
        assert outcome.reason == "error" and outcome.escape_detected, outcome
        assert outcome.value is None and outcome.cleanup_complete is False, outcome
        assert outcome.pid and outcome.supervisor_pid, outcome
        time.sleep(1.0)
        assert not (scene_root / "sigkill-late").exists(), "leader-SIGKILL orphan wrote late"
        assert not _running(payload_pid), f"leader-SIGKILL orphan survived: {payload_pid}"
        assert not _running(outcome.pid), "worker leader survived"
        assert not _running(outcome.supervisor_pid), "persistent supervisor survived"
    finally:
        if payload_pid and payload_start:
            try:
                if int(run_isolation._read_proc_stat(payload_pid)["start_time"]) == payload_start:
                    _cleanup_synthetic_pid(payload_pid)
            except (OSError, ValueError, IndexError):
                pass
    print("PASS leader SIGKILL cannot orphan executed payload to init; no late side effect")


def test_orphan_reaping(root: Path) -> None:
    """Real adopted zombies are reaped without stealing worker join status."""
    scene_root = root / "orphan-reaping"
    scene_root.mkdir()
    context = mp.get_context("spawn")
    parent_conn, child_conn = context.Pipe(duplex=True)
    supervisor = context.Process(
        target=_observed_reap_supervisor,
        args=(child_conn, spawn_orphan_reap, (str(scene_root),),
              time.monotonic() + 20, "spawn", str(scene_root)),
        name="sparkos-orphan-reap-test-supervisor")
    supervisor.start()
    child_conn.close()
    supervisor_pid = supervisor.pid
    worker_pid = None
    live_pid = None
    zombie_pid = None
    try:
        ready = _recv_kind(parent_conn, "supervisor_ready")
        assert ready["pid"] == supervisor_pid, ready
        worker_ready = _recv_kind(parent_conn, "ready")
        worker_pid = worker_ready["pid"]
        run_isolation._ipc_send(parent_conn, {"kind": "start"})
        _wait_file(scene_root / "reap-live.pid")
        _wait_file(scene_root / "reap-zombie.pid")
        live_pid = int((scene_root / "reap-live.pid").read_text())
        zombie_pid = int((scene_root / "reap-zombie.pid").read_text())
        _wait_proc(zombie_pid, lambda row: row is not None
                   and row["state"] == "Z" and row["ppid"] == worker_pid)

        # The worker exits without a result.  The live child is adopted by the
        # persistent subreaper; the already-zombie child must be drained too.
        _write(scene_root / "reap-worker-exit", "go")
        exited = _recv_kind(parent_conn, "worker_exit")
        assert exited["pid"] == worker_pid and exited["exitcode"] == 7, exited
        _wait_proc(live_pid, lambda row: row is not None
                   and row["ppid"] == supervisor_pid)
        _wait_proc(zombie_pid, lambda row: row is None)
        _wait_proc(worker_pid, lambda row: row is None)
        assert supervisor.is_alive(), "supervisor exited before orphan checks"

        # Reap the second orphan while the supervisor is still alive, not via
        # interpreter shutdown or reparenting to init after supervisor exit.
        _write(scene_root / "reap-live-exit", "go")
        _wait_proc(live_pid, lambda row: row is None)
        assert supervisor.is_alive(), "supervisor exited before live orphan reap"
        run_isolation._ipc_send(parent_conn, {"kind": "supervisor_exit"})
        stopped = _recv_kind(parent_conn, "supervisor_stopped")
        assert stopped["cleanup_complete"] is True, stopped
        assert not stopped.get("zombie_pids"), stopped
        supervisor.join(5)
        assert not supervisor.is_alive(), "supervisor did not join"
        record = json.loads((scene_root / "reap-join.json").read_text("utf-8"))
        assert record["pid"] == worker_pid, record
        assert record["exitcode_before_join"] == 7, record
        assert record["popen_returncode_before_join"] == 7, record
        assert record["join_error"] == "", record
        assert record["exitcode_after_join"] == 7, record
        assert record["popen_returncode_after_join"] == 7, record
    finally:
        for filename in ("reap-worker-exit", "reap-live-exit"):
            try:
                _write(scene_root / filename, "go")
            except OSError:
                pass
        if supervisor.is_alive():
            try:
                run_isolation._ipc_send(parent_conn, {"kind": "supervisor_exit"})
            except BaseException:
                pass
            supervisor.join(2)
        if supervisor.is_alive():
            supervisor.kill()
            supervisor.join(2)
        parent_conn.close()
        for pid in (live_pid, zombie_pid, worker_pid):
            _cleanup_synthetic_pid(pid)
    print("PASS adopted orphan/zombie reaping preserves worker exit code and join()")


def test_reap_error_reporting() -> None:
    from sparkos import run_isolation

    old_waitid = run_isolation.os.waitid
    old_waitpid = run_isolation.os.waitpid

    class Info:
        def __init__(self, pid):
            self.si_pid = pid

    class Popen:
        returncode = None

    class Worker:
        pid = 4343
        exitcode = None

        def __init__(self):
            self._popen = Popen()
            self.joins = []

        def join(self, timeout):
            self.joins.append(timeout)
            self.exitcode = 7
            self._popen.returncode = 7

    try:
        # EINTR is retryable; an adopted orphan is consumed by its specific PID.
        waitid_calls = [0]

        def orphan_waitid(*args):
            waitid_calls[0] += 1
            if waitid_calls[0] == 1:
                raise InterruptedError()
            if waitid_calls[0] == 2:
                return Info(4242)
            return None

        def orphan_waitpid(pid, options):
            assert pid == 4242 and options == os.WNOHANG
            return pid, 0

        run_isolation.os.waitid = orphan_waitid
        run_isolation.os.waitpid = orphan_waitpid
        reaped = []
        done, code = run_isolation._reap_children(None, False, None, reaped)
        assert not done and code is None and reaped == [4242], (done, code, reaped)

        # The worker must go through join(), not a unified/raw waitpid reaper.
        worker = Worker()
        worker_waitid_calls = [0]

        def worker_waitid(*args):
            worker_waitid_calls[0] += 1
            return Info(worker.pid) if worker_waitid_calls[0] == 1 else None

        def forbidden_waitpid(*args):
            raise AssertionError("raw waitpid stole the multiprocessing worker status")

        run_isolation.os.waitid = worker_waitid
        run_isolation.os.waitpid = forbidden_waitpid
        reaped = []
        done, code = run_isolation._reap_children(worker, False, None, reaped)
        assert done and code == 7 and reaped == [worker.pid], (done, code, reaped)
        assert worker.joins and worker._popen.returncode == 7, worker.joins

        def broken_waitid(*args):
            raise OSError("synthetic waitid failure")

        run_isolation.os.waitid = broken_waitid
        try:
            run_isolation._reap_children(None, False, None)
        except run_isolation.RunIsolationError:
            pass
        else:
            raise AssertionError("waitid failure was silently treated as a clean reap")
    finally:
        run_isolation.os.waitid = old_waitid
        run_isolation.os.waitpid = old_waitpid
    print("PASS reaper EINTR/specific-PID/join semantics and wait errors fail closed")


def test_ipc_wire_bounds(root: Path) -> None:
    from sparkos import run_isolation

    old_timeout = run_isolation.IPC_IO_TIMEOUT_SECONDS
    run_isolation.IPC_IO_TIMEOUT_SECONDS = 0.08

    def expect_error(call, label: str) -> float:
        started = time.monotonic()
        try:
            call()
        except run_isolation.RunIsolationError as exc:
            elapsed = time.monotonic() - started
            assert "IPC" in str(exc) or "bounded" in str(exc), (label, exc)
            return elapsed
        raise AssertionError(f"expected IPC error: {label}")

    try:
        context = mp.get_context("fork")
        left, right = context.Pipe(duplex=True)
        try:
            os.write(left.fileno(), struct.pack("!i", run_isolation.MAX_IPC_BYTES + 1))
            assert expect_error(lambda: run_isolation._ipc_recv(right),
                                "oversized header") < 0.5
        finally:
            left.close(); right.close()

        left, right = context.Pipe(duplex=True)
        try:
            os.write(left.fileno(), struct.pack("!i", 1024) + b"partial")
            elapsed = expect_error(lambda: run_isolation._ipc_recv(right), "partial frame")
            assert 0.04 <= elapsed < 0.6, elapsed
        finally:
            left.close(); right.close()

        # Valid JSON may be fragmented; old pickle is data, never code.
        left, right = context.Pipe(duplex=True)
        try:
            payload = run_isolation._ipc_encode({"kind": "fragmented", "value": [1, 2]})
            frame = struct.pack("!I", len(payload)) + payload
            for byte in frame:
                os.write(left.fileno(), bytes([byte]))
            assert run_isolation._ipc_recv(right) == {
                "kind": "fragmented", "value": [1, 2]}
        finally:
            left.close(); right.close()

        import pickle
        marker = root / "pickle-executed"
        class Evil:
            def __reduce__(self):
                return (os.system, (f"touch {marker}",))
        left, right = context.Pipe(duplex=True)
        try:
            payload = pickle.dumps(Evil())
            os.write(left.fileno(), struct.pack("!I", len(payload)) + payload)
            expect_error(lambda: run_isolation._ipc_recv(right), "legacy pickle")
            assert not marker.exists()
        finally:
            left.close(); right.close()

        left, right = context.Pipe(duplex=True)
        try:
            payload = b'{"kind":"first","kind":"second"}'
            os.write(left.fileno(), struct.pack("!I", len(payload)) + payload)
            expect_error(lambda: run_isolation._ipc_recv(right), "duplicate DTO key")
            expect_error(lambda: run_isolation._ipc_send(left, {"bad": object()}),
                         "non-DTO send")
            expect_error(lambda: run_isolation._ipc_send(left, {"bad": list(range(5000))}),
                         "DTO node bound")
            run_isolation._ipc_send(left, {"kind": "after-dto-reject", "value": 11})
            assert run_isolation._ipc_recv(right)["value"] == 11
        finally:
            left.close(); right.close()

        class NoFileno:
            def send(self, value):
                raise AssertionError("unsafe fallback send called")
            def recv(self):
                raise AssertionError("unsafe fallback recv called")
        fake = NoFileno()
        expect_error(lambda: run_isolation._ipc_send(fake, {"kind": "fake"}),
                     "no-fileno send")
        expect_error(lambda: run_isolation._ipc_recv(fake), "no-fileno recv")

        left, right = context.Pipe(duplex=True)
        try:
            expect_error(lambda: run_isolation._ipc_send(
                left, {"data": "x" * run_isolation.MAX_IPC_BYTES}), "oversized send")
            run_isolation._ipc_send(left, {"kind": "after-reject", "value": 7})
            assert run_isolation._ipc_recv(right)["value"] == 7
        finally:
            left.close(); right.close()

        left_socket, right_socket = socket.socketpair()
        left = mp_connection.Connection(left_socket.detach())
        try:
            fd = left.fileno()
            os.set_blocking(fd, False)
            while True:
                try:
                    os.write(fd, b"x" * 65536)
                except BlockingIOError:
                    break
            assert expect_error(lambda: run_isolation._ipc_send(left, {"kind": "blocked"}),
                                "write backpressure") < 0.6
            payload = run_isolation._ipc_encode(
                {"kind": "read-still-open", "value": 9})
            right_socket.sendall(struct.pack("!I", len(payload)) + payload)
            assert run_isolation._ipc_recv(left)["value"] == 9
            expect_error(lambda: run_isolation._ipc_send(left, {"kind": "after-broken"}),
                         "broken write stream")
        finally:
            left.close(); right_socket.close()
    finally:
        run_isolation.IPC_IO_TIMEOUT_SECONDS = old_timeout
    print("PASS bounded IPC header/payload/partial-frame/write-backpressure limits")


def _ipc_fault_scene(root: Path, entry, marker: str) -> None:
    from sparkos import run_isolation

    root.mkdir()
    started = time.monotonic()
    outcome = run_isolation.supervise(entry, (str(root),), timeout=3,
                                      start_method="spawn")
    elapsed = time.monotonic() - started
    _wait_file(root / "entered")
    _wait_file(root / marker)
    assert outcome.reason == "error" and outcome.value is None, outcome
    assert "bounded IPC" in outcome.error, outcome
    assert outcome.cleanup_complete is True and not outcome.survivor_pids, outcome
    assert elapsed < 4.0, (elapsed, outcome)
    assert outcome.pid and outcome.supervisor_pid, outcome
    _wait_proc(outcome.pid, lambda row: row is None)
    _wait_proc(outcome.supervisor_pid, lambda row: row is None)
    time.sleep(0.1)
    assert not (root / "late").exists(), outcome


def test_ipc_fault_containment(root: Path) -> None:
    _ipc_fault_scene(root / "ipc-partial", spawn_ipc_partial, "partial")
    _ipc_fault_scene(root / "ipc-oversized", spawn_ipc_oversized, "oversized")
    print("PASS real partial/oversized worker IPC is bounded and contained without late write")


def test_ready_handshake(root: Path) -> None:
    from sparkos import run_isolation

    accepted_root = root / "ready-accepted"
    accepted_root.mkdir()
    seen = []

    def ready(info):
        # The wrapper must not have entered entry() before parent authorization.
        assert not (accepted_root / "ready-entry").exists()
        seen.append(info)

    outcome = run_isolation.supervise(
        spawn_ready_probe, (str(accepted_root),), timeout=3,
        on_ready=ready, start_method="spawn")
    assert outcome.reason == "completed" and outcome.cleanup_complete, outcome
    assert seen and isinstance(seen[0].get("start_time"), int), seen
    assert seen[0]["supervisor_pid"] == outcome.supervisor_pid, seen
    ready_pids = {item["pid"] for item in seen[0]["worker_processes"]}
    assert {outcome.pid, outcome.supervisor_pid} <= ready_pids, seen
    assert (accepted_root / "ready-entry").exists()

    refused_root = root / "ready-refused"
    refused_root.mkdir()

    def refuse(info):
        raise RuntimeError("synthetic recovery registration failure")

    refused = run_isolation.supervise(
        spawn_ready_probe, (str(refused_root),), timeout=3,
        on_ready=refuse, start_method="spawn")
    assert refused.reason == "error" and refused.value is None, refused
    assert not (refused_root / "ready-entry").exists(), refused
    print("PASS ready handshake persists identity before entry and refuses startup cleanly")


def test_heartbeat_identity() -> None:
    from sparkos import run_isolation

    old_heartbeat = run_isolation.HEARTBEAT_SECONDS
    run_isolation.HEARTBEAT_SECONDS = 0
    seen = []
    try:
        outcome = run_isolation.supervise(
            spawn_spoof_progress, timeout=3, heartbeat=seen.append,
            start_method="spawn")
    finally:
        run_isolation.HEARTBEAT_SECONDS = old_heartbeat
    assert outcome.reason == "completed" and outcome.cleanup_complete, outcome
    assert seen, "no heartbeat captured"
    for info in seen:
        assert info["pid"] == outcome.pid, info
        assert info["worker_start_time"] != 1, info
        assert info["escape_detected"] is False, info
        assert info["worker_processes"][0]["pid"] == outcome.pid, info
        assert info["worker_processes"][0]["start_time"] != 1, info
        assert info["supervisor_pid"] == outcome.supervisor_pid, info
        assert info["supervisor_start_time"] != 1, info
        assert outcome.supervisor_pid in {
            item["pid"] for item in info["worker_processes"]}, info
    print("PASS child progress cannot spoof parent worker identity/recovery DTO")


def test_proc_fail_closed() -> None:
    from sparkos import run_isolation

    old_snapshot = run_isolation._proc_snapshot
    old_read = run_isolation._read_proc_stat
    old_group = run_isolation._group_members
    try:
        bounded = run_isolation._ProcessTree(12345)
        bounded.targets = {
            pid: run_isolation._ProcIdentity(pid, 1, 1, pid, pid)
            for pid in range(1, run_isolation.MAX_TRACKED_PROCESSES + 1)
        }
        overflow = run_isolation._ProcIdentity(999999, 1, 1, 999999, 999999)
        assert bounded._remember(overflow) is False
        assert bounded.truncated and bounded.unknown
        assert len(bounded.targets) == run_isolation.MAX_TRACKED_PROCESSES

        run_isolation._proc_snapshot = lambda: None
        assert run_isolation._group_members(12345) is None
        tree = run_isolation._ProcessTree(12345)
        assert tree.observe() is False and tree.unknown

        run_isolation._proc_snapshot = lambda: ({}, False)
        assert run_isolation._group_members(12345) is None

        def missing_pid(pid):
            raise FileNotFoundError(pid)

        run_isolation._read_proc_stat = missing_pid
        run_isolation._proc_snapshot = lambda: None
        assert run_isolation.process_identity_state(12345, 777) == "unknown"
        run_isolation._proc_snapshot = lambda: ({}, True)
        assert run_isolation.process_identity_state(12345, 777) == "dead"

        identity = run_isolation._ProcIdentity(
            pid=12345, start_time=777, ppid=1, pgid=12345, sid=12345)
        tree = run_isolation._ProcessTree(12345)
        tree.root_identity = identity
        tree.targets[12345] = identity
        run_isolation._read_proc_stat = lambda pid: {
            "pid": pid, "state": "S", "ppid": 1, "pgid": 12345,
            "sid": 12345, "start_time": 777,
        }
        run_isolation._group_members = lambda pgid: [12345]
        assert tree.wait_exit(0.01) is False
        assert tree.last_survivors == (12345,), tree.last_survivors
    finally:
        run_isolation._proc_snapshot = old_snapshot
        run_isolation._read_proc_stat = old_read
        run_isolation._group_members = old_group
    print("PASS /proc failure/incomplete snapshot and survivor wait fail closed")


def test_cleanup_exception_containment(root: Path) -> None:
    from sparkos import run_isolation

    scene_root = root / "cleanup-exception"
    scene_root.mkdir()
    old_snapshot = run_isolation._proc_snapshot

    def broken_snapshot():
        raise RuntimeError("synthetic procfs failure")

    run_isolation._proc_snapshot = broken_snapshot
    try:
        outcome = run_isolation.supervise(
            spawn_ready_probe, (str(scene_root),), timeout=2,
            start_method="spawn")
    finally:
        run_isolation._proc_snapshot = old_snapshot
    assert outcome.reason == "error" and outcome.cleanup_complete is False, outcome
    assert outcome.value is None
    assert not (scene_root / "ready-entry").exists()
    print("PASS exception inside /proc cleanup is contained and reported fail-closed")


def test_start_failure_cleanup() -> None:
    from sparkos import run_isolation

    calls = []
    alive = [True]

    class Conn:
        def send(self, message):
            raise OSError("synthetic startup IPC failure")

        def poll(self, timeout):
            raise OSError("synthetic startup IPC failure")

        def close(self):
            pass

    class Process:
        pid = 999999

        def start(self):
            raise OSError("synthetic start failure")

        def is_alive(self):
            return alive[0]

        def join(self, timeout):
            calls.append(("join", timeout))

        def close(self):
            calls.append(("close", None))

    class Context:
        def Pipe(self, duplex=True):
            return Conn(), Conn()

        def Process(self, **kwargs):
            return Process()

    old_context = run_isolation.mp.get_context
    old_signal = run_isolation._signal_tree
    old_wait = run_isolation._wait_group_exit
    old_snapshot = run_isolation._proc_snapshot
    old_group = run_isolation._group_members
    run_isolation.mp.get_context = lambda method: Context()

    def fake_signal(process, sig, **kwargs):
        calls.append(("signal", sig))
        if sig == signal.SIGKILL:
            alive[0] = False
        return True

    run_isolation._signal_tree = fake_signal
    run_isolation._wait_group_exit = lambda pid, timeout: True
    run_isolation._proc_snapshot = lambda: ({}, True)
    run_isolation._group_members = lambda pgid: []
    try:
        outcome = run_isolation.supervise(spawn_success, ("x",), timeout=1,
                                          start_method="spawn")
    finally:
        run_isolation.mp.get_context = old_context
        run_isolation._signal_tree = old_signal
        run_isolation._wait_group_exit = old_wait
        run_isolation._proc_snapshot = old_snapshot
        run_isolation._group_members = old_group
    assert outcome.reason == "error" and outcome.cleanup_complete is False, outcome
    assert any(call[0] == "signal" and call[1] == signal.SIGKILL for call in calls), calls
    assert any(call[0] == "join" for call in calls), calls
    print("PASS process.start failure performs bounded kill/join and fails closed")


def test_post_exec_start_failure(root: Path) -> None:
    from sparkos import run_isolation

    scene_root = root / "post-exec-start"
    scene_root.mkdir()
    real_get_context = run_isolation.mp.get_context
    real_process_main = run_isolation._process_main

    class PostExecContext:
        def __init__(self, real_context):
            self.real = real_context

        def Pipe(self, *args, **kwargs):
            return self.real.Pipe(*args, **kwargs)

        def Process(self, *args, **kwargs):
            process = self.real.Process(*args, **kwargs)
            original_start = process.start

            def start_and_fail():
                original_start()
                raise OSError("synthetic post-exec start failure")

            process.start = start_and_fail
            return process

    def observed_process_main(conn, entry, args, supervisor_pid):
        _write(scene_root / "worker-startup.pid", str(os.getpid()))
        return real_process_main(conn, entry, args, supervisor_pid)

    run_isolation.mp.get_context = lambda method: PostExecContext(real_get_context(method))
    run_isolation._process_main = observed_process_main
    old_term = run_isolation.TERM_GRACE_SECONDS
    old_kill = run_isolation.KILL_GRACE_SECONDS
    run_isolation.TERM_GRACE_SECONDS = 0.1
    run_isolation.KILL_GRACE_SECONDS = 0.5
    try:
        outcome = run_isolation.supervise(
            spawn_ready_probe, (str(scene_root),), timeout=5, start_method="fork")
    finally:
        run_isolation.mp.get_context = real_get_context
        run_isolation._process_main = real_process_main
        run_isolation.TERM_GRACE_SECONDS = old_term
        run_isolation.KILL_GRACE_SECONDS = old_kill
    time.sleep(0.1)
    worker_path = scene_root / "worker-startup.pid"
    worker_pid = int(worker_path.read_text()) if worker_path.exists() else None
    try:
        assert outcome.reason == "error" and "post-exec" in outcome.error, outcome
        assert not (scene_root / "ready-entry").exists(), "entry ran before authorization"
        assert not _running(worker_pid), "post-exec worker survived"
        assert not _running(outcome.supervisor_pid), "post-exec supervisor survived"
    finally:
        _cleanup_synthetic_pid(worker_pid)
        _cleanup_synthetic_pid(outcome.supervisor_pid)
    print("PASS real post-exec start failure cleans supervisor/worker before entry")


def test_signal_identity_reuse() -> None:
    from sparkos import run_isolation

    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        start_time = int(run_isolation._read_proc_stat(process.pid)["start_time"])
        assert run_isolation._signal_tree(
            process, signal.SIGKILL, expected_start_time=start_time + 1) is False
        assert process.poll() is None, "mismatched identity signaled a live process"
        assert run_isolation._signal_tree(process, signal.SIGKILL) is False
        assert process.poll() is None, "missing identity signaled a live process"
        assert run_isolation._signal_tree(
            process, signal.SIGKILL, expected_start_time=start_time) is True
        process.wait(timeout=2)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    print("PASS numeric PID/PGID reuse checks refuse wrong/missing identity before signaling")


def test_cleanup_reporting() -> None:
    from sparkos import run_isolation

    class FakeConn:
        def close(self):
            pass

        def poll(self, timeout):
            time.sleep(min(float(timeout), 0.01))
            return False

        def recv(self):
            raise EOFError

        def send(self, value):
            pass

    class FakeProcess:
        pid = 999999
        exitcode = None

        def __init__(self, **kwargs):
            self.signals = []

        def start(self):
            pass

        def is_alive(self):
            return True

        def join(self, timeout):
            time.sleep(min(float(timeout), 0.03))

        def send_signal(self, sig):
            self.signals.append(sig)

        def close(self):
            raise AssertionError("running fake process must not be closed")

    class FakeContext:
        def Pipe(self, duplex=True):
            return FakeConn(), FakeConn()

        def Process(self, **kwargs):
            return FakeProcess(**kwargs)

    old_context = run_isolation.mp.get_context
    old_signal = run_isolation._signal_tree
    old_term = run_isolation.TERM_GRACE_SECONDS
    old_kill = run_isolation.KILL_GRACE_SECONDS
    run_isolation.mp.get_context = lambda method: FakeContext()
    run_isolation._signal_tree = lambda process, sig, **kwargs: True
    run_isolation.TERM_GRACE_SECONDS = 0.03
    run_isolation.KILL_GRACE_SECONDS = 0.03
    try:
        started = time.monotonic()
        outcome = run_isolation.supervise(spawn_success, ("x",), timeout=0.05,
                                          start_method="spawn")
        elapsed = time.monotonic() - started
        assert outcome.reason == "timeout" and not outcome.cleanup_complete, outcome
        assert elapsed < 0.5, elapsed
    finally:
        run_isolation.mp.get_context = old_context
        run_isolation._signal_tree = old_signal
        run_isolation.TERM_GRACE_SECONDS = old_term
        run_isolation.KILL_GRACE_SECONDS = old_kill
    print("PASS bounded cleanup reports cleanup_complete=False honestly")


def test_scheduler_faults(root: Path) -> None:
    from sparkos import agent, agent_runtime, jobs, scheduler, tools, run_isolation
    import sparkos.engine as engine_module

    parent_engine = engine_module.engine
    with parent_engine._lock:
        engine_state = {name: getattr(parent_engine, name) for name in (
            "_llm", "_loaded_id", "_busy", "_unload_requested", "_state",
            "_last_error", "_state_at", "_generation")}
        engine_cancelled = parent_engine._cancel.is_set()

    originals = {
        "agent_run": agent.run,
        "registry": tools.REGISTRY,
        "agent_enabled": tools.agent_enabled,
        "cloud_restricted": tools.cloud_restricted,
        "current_level": tools.current_level,
        "level_allows": tools.level_allows,
        "approval_needed": tools._approval_needed,
        "spec_for": tools.spec_for,
        "run_one": scheduler._run_one,
        "approvals": tools._APPROVALS,
        "queue": jobs.QUEUE,
        "schedule_path": scheduler.SCHEDULE_PATH,
        "history_path": scheduler.HISTORY_PATH,
        "notify_path": scheduler.NOTIFY_PATH,
        "timeout": scheduler.MAX_RUNTIME_SEC,
        "poll": run_isolation.POLL_SECONDS,
        "heartbeat": run_isolation.HEARTBEAT_SECONDS,
        "term": run_isolation.TERM_GRACE_SECONDS,
        "kill": run_isolation.KILL_GRACE_SECONDS,
    }
    run_isolation.POLL_SECONDS = 0.02
    run_isolation.HEARTBEAT_SECONDS = 0.05
    run_isolation.TERM_GRACE_SECONDS = 0.10
    run_isolation.KILL_GRACE_SECONDS = 0.50
    scheduler._stop.clear()
    tools.current_level = lambda: "read"
    tools.agent_enabled = lambda: True
    tools.cloud_restricted = lambda: False
    tools.level_allows = lambda level, needed: True
    tools._approval_needed = lambda tool, args: tool.risk == "high"
    release = threading.Event()

    try:
        # Parent engine exclusion happens before any child or tool side effect.
        busy_marker = root / "busy-child"

        def busy_agent(*args, **kwargs):
            _write(busy_marker, "must not start")
            yield {"type": "done"}

        agent.run = busy_agent
        with parent_engine._lock:
            parent_engine._busy = True
        busy = scheduler._run_one({"id": "fake", "prompt": "fake"},
                                  start_method="fork")
        assert busy["status"] == "движок занят" and busy["engine_busy"] is True, busy
        assert busy["worker_pid"] is None and busy["execution_started"] is False, busy
        assert not busy_marker.exists()
        with parent_engine._lock:
            parent_engine._busy = False
        print("PASS busy parent rejects scheduled run before child/tool execution")

        # A real reservation drops the idle parent model reference and keeps
        # new parent inference out while the synthetic child is blocked.
        release.clear()
        reserved_entered = root / "reserved-entered"
        reserved_results = []

        def reserved_agent(*args, **kwargs):
            _write(reserved_entered, str(os.getpid()))
            release.wait(20)
            yield {"type": "done"}

        agent.run = reserved_agent
        scheduler.MAX_RUNTIME_SEC = 0.40
        with parent_engine._lock:
            parent_engine._llm = object()  # synthetic idle model reference
            parent_engine._loaded_id = "synthetic"
        thread = threading.Thread(target=lambda: reserved_results.append(
            scheduler._run_one({"id": "fake", "prompt": "fake"}, start_method="fork")),
            daemon=True)
        thread.start()
        _wait_file(reserved_entered)
        with parent_engine._lock:
            assert parent_engine._busy is True and parent_engine._llm is None
        busy_events = list(parent_engine.stream([], []))
        assert busy_events[0].get("engine_state") == "busy", busy_events
        thread.join(2.5)
        assert not thread.is_alive() and reserved_results, reserved_results
        assert reserved_results[0]["status"] == "таймаут", reserved_results
        with parent_engine._lock:
            assert parent_engine._busy is False and parent_engine._llm is None
        release.set()
        print("PASS parent model reservation excludes concurrent inference/RAM copy")

        # Fork is only a mock transport: the child must reset inherited busy
        # state before using its own engine.  No model is configured here.
        def real_engine_agent(engine, *args, **kwargs):
            for event in engine.stream([], []):
                yield event

        agent.run = real_engine_agent
        scheduler.MAX_RUNTIME_SEC = 3
        child_engine = scheduler._run_one({"id": "fake", "prompt": "fake"},
                                          start_method="fork")
        assert child_engine["status"] == "нет модели", child_engine
        assert "уже занят" not in child_engine["text"], child_engine
        print("PASS isolated child resets fork-inherited engine state")

        # 1. Blocked generator/inference: old code could not even check time.
        release.clear()
        entered = root / "inference-entered"
        late = root / "inference-late"

        def blocked_inference(*args, **kwargs):
            _write(entered, str(os.getpid()))
            release.wait(20)
            _write(late, "late")
            yield {"type": "done"}

        agent.run = blocked_inference
        scheduler.MAX_RUNTIME_SEC = 0.25
        started = time.monotonic()
        result = scheduler._run_one({"id": "fake", "prompt": "fake"},
                                    start_method="fork")
        elapsed = time.monotonic() - started
        _wait_file(entered)
        assert result["status"] == "таймаут" and result["timeout"] is True, result
        assert result["cleanup_complete"] is True and result["retryable"] is False, result
        assert elapsed < 2.0, elapsed
        _assert_gone(result["worker_pid"], "blocked inference")
        release.set()
        time.sleep(0.10)
        assert not late.exists()
        print(f"PASS blocked inference hard timeout ({elapsed:.2f}s), no late success")

        def large_answer(*args, **kwargs):
            yield {"type": "token", "t": "x" * (jobs.MAX_RESULT_CHARS + 5000)}
            yield {"type": "done"}

        agent.run = large_answer
        scheduler.MAX_RUNTIME_SEC = 3
        large = scheduler._run_one({"id": "fake", "prompt": "fake"},
                                   start_method="fork")
        assert large["ok"] is True and large["cleanup_complete"] is True, large
        assert len(large["text"]) == jobs.MAX_RESULT_CHARS, len(large["text"])
        print("PASS child answer is bounded before parent IPC/queue storage")

        # 2. Real tools.call enters a synthetic blocking tool.
        release.clear()
        tool_entered = root / "tool-entered"
        tool_late = root / "tool-late"

        def blocking_tool(mode: str = "block") -> object:
            _write(tool_entered, str(os.getpid()))
            release.wait(20)
            _write(tool_late, "late")
            return tools.ToolResult(True, "late")

        tools.REGISTRY = {
            "fake": tools.Tool("fake", "fake", "read", {"mode": "mode"},
                               blocking_tool, "low"),
        }
        tools.spec_for = lambda level=None: [tools.REGISTRY["fake"].spec()]

        def tool_agent(*args, **kwargs):
            call_result = tools.call("fake", {"mode": "block"})
            yield {"type": "tool_result", "name": "fake", "args": {},
                   "ok": call_result.ok, "text": call_result.text,
                   "meta": call_result.meta, "_approval_result": None}
            yield {"type": "done"}

        agent.run = tool_agent
        result = scheduler._run_one({"id": "fake", "prompt": "fake"},
                                    start_method="fork")
        _wait_file(tool_entered)
        assert result["status"] == "таймаут" and result["cleanup_complete"], result
        _assert_gone(result["worker_pid"], "blocked tool")
        release.set()
        time.sleep(0.10)
        assert not tool_late.exists()
        print("PASS blocked tools.call killed at execution boundary")

        # 3. Real parallel DAG plus a synthetic grandchild in the same group.
        release.clear()
        dag_entered = root / "dag-entered"
        dag_child = root / "dag-child.pid"
        dag_late = root / "dag-late"
        dependent = root / "dag-dependent"

        def dag_tool(mode: str = "block") -> object:
            if mode == "dependent":
                _write(dependent, "must not run")
                return tools.ToolResult(True, "dependent")
            if mode == "quick":
                return tools.ToolResult(True, "quick")
            _write(dag_entered, str(os.getpid()))
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            _write(dag_child, str(child.pid))
            release.wait(20)
            _write(dag_late, "late")
            return tools.ToolResult(True, "late")

        tools.REGISTRY = {
            "fake": tools.Tool("fake", "fake", "read", {"mode": "mode"},
                               dag_tool, "low"),
        }
        tools.spec_for = lambda level=None: [tools.REGISTRY["fake"].spec()]

        def dag_agent(*args, **kwargs):
            plan = agent.PlanGraph([
                agent_runtime.PlanNode("a", "fake", {"mode": "block"}),
                agent_runtime.PlanNode("b", "fake", {"mode": "quick"}),
                agent_runtime.PlanNode("c", "fake", {"mode": "dependent"}, ["a", "b"]),
            ])
            plan.validate()
            harness = agent.AgentHarness(agent_runtime.RunLimits(max_seconds=30))
            for event in agent.execute_plan(plan, harness, "sched-fake", "read"):
                yield event

        agent.run = dag_agent
        scheduler.MAX_RUNTIME_SEC = 0.40
        result = scheduler._run_one({"id": "fake", "prompt": "fake"},
                                    start_method="fork")
        _wait_file(dag_entered)
        _wait_file(dag_child)
        assert result["status"] == "таймаут" and result["cleanup_complete"], result
        _assert_gone(result["worker_pid"], "DAG leader")
        _assert_gone(int(dag_child.read_text()), "DAG grandchild")
        release.set()
        time.sleep(0.15)
        assert not dag_late.exists() and not dependent.exists()
        print("PASS parallel DAG/grandchild killed; dependent node never replayed")

        # Scheduler propagates escape/cleanup metadata and never turns it into
        # a successful durable result, even when the mock transport is fork.
        release.clear()
        scheduler_escape_pid = root / "scheduler-escape.pid"
        scheduler_escape_late = root / "scheduler-escape-late"

        def scheduler_escape_agent(*args, **kwargs):
            code = (
                "import os,pathlib,sys,time; "
                "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
                "time.sleep(1.5); pathlib.Path(sys.argv[2]).write_text('late')"
            )
            child = subprocess.Popen(
                [sys.executable, "-c", code, str(scheduler_escape_pid),
                 str(scheduler_escape_late)], start_new_session=True)
            _write(root / "scheduler-escape-direct.pid", str(child.pid))
            release.wait(20)
            yield {"type": "done"}

        agent.run = scheduler_escape_agent
        scheduler.MAX_RUNTIME_SEC = 0.8
        escaped_result = None
        escaped_pid = None
        try:
            escaped_result = scheduler._run_one(
                {"id": "fake", "prompt": "fake"}, start_method="fork")
            _wait_file(root / "scheduler-escape-direct.pid")
            escaped_pid = int((root / "scheduler-escape-direct.pid").read_text())
            escaped_survived = _running(escaped_pid)
            time.sleep(1.7)
            assert escaped_result["escape_detected"] is True, escaped_result
            assert escaped_result["cleanup_complete"] is False, escaped_result
            assert escaped_result["retryable"] is False, escaped_result
            assert not escaped_survived and not scheduler_escape_late.exists(), escaped_result
        finally:
            _cleanup_synthetic_pid(escaped_pid)
            release.set()
        print("PASS scheduler escape metadata fails closed without late side effect")

        # 4. Parent heartbeat and cancellation remain live during blocked next().
        release.clear()
        cancel_entered = root / "cancel-entered"
        cancel_event = threading.Event()
        heartbeats = []

        class Context:
            def cancelled(self):
                return cancel_event.is_set()

            def heartbeat(self, value):
                heartbeats.append((time.monotonic(), value))
                return True

        def cancel_agent(*args, **kwargs):
            _write(cancel_entered, str(os.getpid()))
            release.wait(20)
            yield {"type": "done"}

        agent.run = cancel_agent
        scheduler.MAX_RUNTIME_SEC = 5
        cancelled_result = []

        def run_cancel():
            cancelled_result.append(scheduler._run_one(
                {"id": "fake", "prompt": "fake"}, Context(), start_method="fork"))

        thread = threading.Thread(target=run_cancel, daemon=True)
        thread.start()
        _wait_file(cancel_entered)
        time.sleep(0.18)
        assert len(heartbeats) >= 2, heartbeats
        cancel_event.set()
        thread.join(2.5)
        assert not thread.is_alive() and cancelled_result, cancelled_result
        result = cancelled_result[0]
        assert result["status"] == "отменено" and result["cancelled"] is True, result
        assert result["cleanup_complete"] is True
        _assert_gone(result["worker_pid"], "cancelled worker")
        release.set()
        print("PASS blocked-run heartbeat and prompt cancellation")

        # 5. Approval is created in parent; preflight-only cannot execute tools.
        release.clear()
        approved_execution = root / "approved-execution"
        continued = root / "approval-continued"

        def high_tool(content: str = "") -> object:
            _write(approved_execution, "must not execute before human decision")
            return tools.ToolResult(True, "executed")

        def low_tool() -> object:
            _write(approved_execution, "preflight executed low tool")
            return tools.ToolResult(True, "low")

        tools.REGISTRY = {
            "high": tools.Tool("high", "high", "read", {"content": "content"},
                               high_tool, "high"),
            "low": tools.Tool("low", "low", "read", {}, low_tool, "low"),
        }
        tools.spec_for = lambda level=None: [item.spec() for item in tools.REGISTRY.values()]
        tools._APPROVALS = []

        def approval_agent(*args, **kwargs):
            call_result = tools.call("high", {})
            yield {"type": "tool_result", "name": "high", "args": {},
                   "ok": call_result.ok, "text": call_result.text,
                   "meta": call_result.meta,
                   "_approval_result": call_result if call_result.meta.get("approval_required") else None}
            _write(continued, "must not continue")
            yield {"type": "done"}

        agent.run = approval_agent
        scheduler.MAX_RUNTIME_SEC = 3
        result = scheduler._run_one({"id": "fake", "prompt": "fake"},
                                    start_method="fork")
        assert result.get("waiting_approval") is True, result
        approval_id = result.get("approval_id")
        assert approval_id and tools.approval_list()[0]["status"] == "pending", tools.approval_list()
        assert not approved_execution.exists() and not continued.exists()
        _assert_gone(result["worker_pid"], "approval waiter")
        rejected = tools.reject_approval(approval_id)
        assert rejected.meta.get("approval_rejected") is True
        assert not approved_execution.exists()

        low = tools.call("low", {}, _preflight_only=True)
        assert low.meta.get("preflight_only") is True
        assert low.execution_started is False and not approved_execution.exists()
        try:
            scheduler._parent_approval({"kind": "approval", "name": "low", "args": {}})
        except run_isolation.RunIsolationError:
            pass
        else:
            raise AssertionError("parent accepted non-approval IPC request")
        assert not approved_execution.exists()
        print("PASS parent authoritative approval + no-preflight-side-effect/no auto-continue")

        approval_count = len(tools._APPROVALS)

        def oversized_approval(*args, **kwargs):
            tools.call("high", {"content": "x" * (jobs.MAX_PAYLOAD_CHARS + 1)})
            yield {"type": "done"}

        agent.run = oversized_approval
        oversized = scheduler._run_one({"id": "fake", "prompt": "fake"},
                                       start_method="fork")
        assert oversized["status"] == "сбой" and not oversized["ok"], oversized
        assert "bounded IPC limit" in oversized["text"], oversized
        assert len(tools._APPROVALS) == approval_count
        assert not approved_execution.exists()
        print("PASS oversized approval args rejected before IPC/queue/execution")

        # 6. Durable queue records one failed, non-retryable attempt; polling
        # again cannot replay the entered tool automatically.
        release.clear()
        queue_entered = root / "queue-entered"
        queue_count = root / "queue-count"
        queue_identity = root / "queue-worker.json"

        def queue_tool() -> object:
            count = int(queue_count.read_text()) + 1 if queue_count.exists() else 1
            _write(queue_count, str(count))
            _write(queue_entered, str(os.getpid()))
            try:
                rows = json.loads((root / "jobs.json").read_text("utf-8"))
                running = next(row for row in rows if row.get("status") == "running")
                _write(queue_identity, json.dumps(running.get("worker")))
            except Exception as exc:  # synthetic marker must expose the failure
                _write(queue_identity, json.dumps({"error": str(exc)}))
            release.wait(20)
            return tools.ToolResult(True, "late")

        tools.REGISTRY = {
            "fake": tools.Tool("fake", "fake", "read", {}, queue_tool, "low"),
        }
        tools.spec_for = lambda level=None: [tools.REGISTRY["fake"].spec()]

        def queue_agent(*args, **kwargs):
            call_result = tools.call("fake", {})
            yield {"type": "tool_result", "name": "fake", "ok": call_result.ok,
                   "text": call_result.text, "meta": call_result.meta,
                   "_approval_result": None}
            yield {"type": "done"}

        agent.run = queue_agent
        scheduler.MAX_RUNTIME_SEC = 0.25
        scheduler.SCHEDULE_PATH = root / "schedule.json"
        scheduler.HISTORY_PATH = root / "schedule-history.jsonl"
        scheduler.NOTIFY_PATH = root / "notifications.jsonl"
        task = {"id": "fake", "title": "fake", "prompt": "fake",
                "when": "every:1m", "rule": {"kind": "every", "seconds": 60},
                "enabled": True, "history": []}
        scheduler._save([task])
        queue = jobs.DurableJobQueue(root / "jobs.json", max_jobs=20)
        jobs.QUEUE = queue
        real_run_one = originals["run_one"]
        scheduler._run_one = lambda task, ctx=None: real_run_one(
            task, ctx, start_method="fork")
        queued = scheduler._enqueue_task(task, manual=True)
        job_id = queued["job"]["id"]
        finished = queue.run_once(scheduler._queue_worker)
        _wait_file(queue_entered)
        assert finished and finished["status"] == "failed", finished
        assert finished["attempts"] == 1 and finished["retryable"] is False, finished
        assert finished["result"]["status"] == "таймаут", finished
        persisted_identity = json.loads(queue_identity.read_text("utf-8"))
        assert persisted_identity.get("pid") == finished["result"]["worker_pid"], persisted_identity
        assert persisted_identity.get("start_time", 0) > 0, persisted_identity
        assert "admin_token" not in persisted_identity and "args" not in persisted_identity
        assert queue.run_once(scheduler._queue_worker) is None
        release.set()
        time.sleep(0.15)
        assert queue_count.read_text() == "1"
        assert queue.get(job_id)["attempts"] == 1
        print("PASS durable timeout is terminal/non-retryable; no automatic replay")

        # 7. Real queue worker + scheduler.stop(): shutdown cancels a blocked
        # run and joins the worker within one shared bounded deadline.
        release.clear()
        shutdown_entered = root / "shutdown-entered"
        shutdown_late = root / "shutdown-late"

        def shutdown_agent(*args, **kwargs):
            _write(shutdown_entered, str(os.getpid()))
            release.wait(20)
            _write(shutdown_late, "late")
            yield {"type": "done"}

        agent.run = shutdown_agent
        scheduler.MAX_RUNTIME_SEC = 30
        scheduler._stop.clear()
        assert queue.start(scheduler._queue_worker)
        second = scheduler._enqueue_task(task, manual=True)
        second_id = second["job"]["id"]
        _wait_file(shutdown_entered, timeout=4)
        stopped = scheduler.stop(timeout=2.0)
        assert stopped is True
        assert queue._worker is None or not queue._worker.is_alive()
        second_row = queue.get(second_id)
        assert second_row["status"] == "cancelled", second_row
        assert second_row["result"]["cleanup_complete"] is True, second_row
        _assert_gone(second_row["result"]["worker_pid"], "shutdown worker")
        release.set()
        time.sleep(0.10)
        assert not shutdown_late.exists()
        print("PASS scheduler.stop kills blocked run and joins durable worker")
    finally:
        release.set()
        agent.run = originals["agent_run"]
        tools.REGISTRY = originals["registry"]
        tools.agent_enabled = originals["agent_enabled"]
        tools.cloud_restricted = originals["cloud_restricted"]
        tools.current_level = originals["current_level"]
        tools.level_allows = originals["level_allows"]
        tools._approval_needed = originals["approval_needed"]
        tools.spec_for = originals["spec_for"]
        scheduler._run_one = originals["run_one"]
        tools._APPROVALS = originals["approvals"]
        jobs.QUEUE = originals["queue"]
        scheduler.SCHEDULE_PATH = originals["schedule_path"]
        scheduler.HISTORY_PATH = originals["history_path"]
        scheduler.NOTIFY_PATH = originals["notify_path"]
        scheduler.MAX_RUNTIME_SEC = originals["timeout"]
        run_isolation.POLL_SECONDS = originals["poll"]
        run_isolation.HEARTBEAT_SECONDS = originals["heartbeat"]
        run_isolation.TERM_GRACE_SECONDS = originals["term"]
        run_isolation.KILL_GRACE_SECONDS = originals["kill"]
        parent_engine.release_isolated_run()
        with parent_engine._lock:
            for name, value in engine_state.items():
                setattr(parent_engine, name, value)
            if engine_cancelled:
                parent_engine._cancel.set()
            else:
                parent_engine._cancel.clear()
        scheduler._stop.clear()


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="sparkos-scheduler-isolation-") as name:
        root = Path(name)
        home = root / "home"
        home.mkdir()
        os.environ["SPARKOS_HOME"] = str(home)
        test_entry_guard()
        test_spawn(root)
        test_escape_containment(root)
        test_executed_escape(root)
        test_leader_sigkill_escape(root)
        test_orphan_reaping(root)
        test_reap_error_reporting()
        test_ipc_wire_bounds(root)
        test_ipc_fault_containment(root)
        test_ready_handshake(root)
        test_heartbeat_identity()
        test_proc_fail_closed()
        test_cleanup_exception_containment(root)
        test_start_failure_cleanup()
        test_post_exec_start_failure(root)
        test_signal_identity_reuse()
        test_cleanup_reporting()
        test_scheduler_faults(root)
    print("SCHEDULER HARD ISOLATION SYNTHETIC PASS — not real model/runtime certification")


if __name__ == "__main__":
    main()
