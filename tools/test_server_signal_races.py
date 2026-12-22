#!/usr/bin/env python3
"""Deterministic startup/repeated-SIGTERM cleanup regressions.

Disposable subprocesses and fake Uvicorn/scheduler/guard functions isolate
signal ordering. No model, external network, privileged helper, persistent
state, or destructive operation is used. Real loopback coverage is separate.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent


def record(path: Path, event: str, **fields) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"event": event, **fields}, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    result = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            result.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return result


def child(scene: str, marker: Path) -> None:
    sys.dont_write_bytecode = True
    root = Path(os.environ.get("SPARKOS_SIGNAL_RACE_ROOT", str(ROOT)))
    sys.path.insert(0, str(root))
    home = marker.parent / "home"
    home.mkdir()
    os.environ["SPARKOS_HOME"] = str(home)
    os.environ["SPARKOS_MODELS"] = str(home / "models")
    from sparkos import config, data_backup, scheduler, server

    finish = marker.parent / "finish"

    def acquire(_root):
        record(marker, "acquire")
        return 42

    def release(fd):
        assert fd == 42
        record(marker, "release")

    def stop():
        record(marker, "stop_enter")
        if scene in {"direct_repeated", "shell_repeated"}:
            record(marker, "cleanup_enter")
            while not finish.exists():
                time.sleep(0.01)
        record(marker, "stop", result=True)
        return True

    data_backup._acquire_server_guard = acquire
    data_backup._release_operation_lock = release
    scheduler.start = lambda: False
    scheduler.stop = stop
    server.WS_AVAILABLE = True
    server.HEALTH_PROBLEMS = []
    record(marker, "child_start", scene=scene)

    if scene == "direct_startup":
        def ensure_dirs():
            record(marker, "startup_enter")
            record(marker, "ready")
            while not finish.exists():
                time.sleep(0.01)
            record(marker, "startup_exit")

        config.ensure_dirs = ensure_dirs
        server.uvicorn.run = lambda *args, **kwargs: record(marker, "uvicorn_enter")
        server.run("127.0.0.1", 7077)
        return

    if scene == "direct_repeated":
        config.ensure_dirs = lambda: None

        def fake_uvicorn_run(_app, **_kwargs):
            captured = []

            def capture(signum, _frame):
                captured.append(signum)

            previous = signal.signal(signal.SIGTERM, capture)
            record(marker, "uvicorn_enter")
            record(marker, "ready")
            try:
                while not captured:
                    time.sleep(0.01)
            finally:
                signal.signal(signal.SIGTERM, previous)
            for signum in captured:
                signal.raise_signal(signum)

        server.uvicorn.run = fake_uvicorn_run
        server.run("127.0.0.1", 7077)
        return

    if scene in {"shell_startup", "shell_repeated"}:
        import threading
        from sparkos import shell

        config.ensure_dirs = lambda: None

        class FakeConfig:
            def __init__(self, app, **kwargs):
                self.app = app
                self.kwargs = kwargs

        class FakeServer:
            def __init__(self, _config):
                self.should_exit = False
                self.force_exit = False

            def run(self, sockets=None):
                record(marker, "uvicorn_enter", sockets=len(sockets or []))
                record(marker, "worker_ready" if scene == "shell_startup" else "ready")
                while not self.should_exit:
                    time.sleep(0.01)
                record(marker, "uvicorn_exit")

        server.uvicorn.Config = FakeConfig
        server.uvicorn.Server = FakeServer
        shell._wait_up = lambda *args, **kwargs: True

        if scene == "shell_startup":
            original_start = threading.Thread.start

            def observed_start(thread):
                original_start(thread)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    names = [row.get("event") for row in rows(marker)]
                    if all(event in names for event in
                           ("acquire", "uvicorn_enter", "worker_ready")):
                        break
                    time.sleep(0.01)
                else:
                    raise AssertionError("worker did not enter Uvicorn")
                # Main is paused after Thread.start but before _launch enters
                # its readiness try/finally.  The worker already owns the guard.
                record(marker, "ready")
                while not finish.exists():
                    time.sleep(0.01)

            threading.Thread.start = observed_start

        shell.launch(no_window=True, port=0)
        return

    raise ValueError(scene)


def wait_for(proc: subprocess.Popen, marker: Path, event: str, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(row.get("event") == event for row in rows(marker)):
            return
        if proc.poll() is not None:
            raise AssertionError(f"child exited before {event}: rc={proc.returncode}, rows={rows(marker)}")
        time.sleep(0.01)
    raise AssertionError(f"timeout waiting for {event}: {rows(marker)}")


def run_scene(scene: str) -> None:
    with tempfile.TemporaryDirectory(prefix=f"sparkos-{scene}-") as temporary:
        marker = Path(temporary) / "events.jsonl"
        finish = marker.parent / "finish"
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["SPARKOS_SIGNAL_RACE_ROOT"] = os.environ.get("SPARKOS_SIGNAL_RACE_ROOT", str(ROOT))
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "child", scene, str(marker)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, env=env, start_new_session=True)
        try:
            if scene in {"direct_startup", "shell_startup"}:
                wait_for(proc, marker, "ready")
                proc.terminate()
                time.sleep(0.15)
                finish.touch()
            else:
                wait_for(proc, marker, "ready")
                proc.terminate()
                wait_for(proc, marker, "cleanup_enter")
                proc.terminate()
                time.sleep(0.15)
                finish.touch()
            returncode = proc.wait(10)
            output = proc.communicate(timeout=2)[0]
        except BaseException:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(5)
            output = proc.communicate(timeout=2)[0]
            print(output, end="")
            raise
        names = [row.get("event") for row in rows(marker)]
        assert returncode == -signal.SIGTERM, (scene, returncode, names, output)
        assert "Traceback" not in output, (scene, output)
        required = ["child_start", "acquire", "stop", "release"]
        if scene == "direct_startup":
            required.insert(2, "startup_enter")
        elif scene == "shell_startup":
            required[2:2] = ["uvicorn_enter", "worker_ready", "ready", "stop_enter"]
        else:
            required[2:2] = ["uvicorn_enter", "ready", "stop_enter", "cleanup_enter"]
        positions = []
        for event in required:
            assert event in names, (scene, f"missing {event}", names, output)
            positions.append(names.index(event))
        assert positions == sorted(positions), (scene, names)
        assert names.count("stop") == 1 and names.count("release") == 1, (scene, names)
        print(f"PASS {scene}: rc=-15 with complete ordered cleanup: {names}")


def main() -> None:
    failures = 0
    for scene in ("direct_startup", "direct_repeated", "shell_startup", "shell_repeated"):
        try:
            run_scene(scene)
        except BaseException as exc:
            failures += 1
            print(f"FAIL {scene}: {exc}")
    print(f"SIGNAL_RACE_FAILURES={failures}")
    raise SystemExit(bool(failures))


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "child":
        child(sys.argv[2], Path(sys.argv[3]))
    else:
        main()
