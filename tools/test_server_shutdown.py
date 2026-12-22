#!/usr/bin/env python3
"""Red/green SIGTERM cleanup regression for direct and embedded server entry points.

The child uses disposable fakes only for Uvicorn, the scheduler, and the backup
lock.  It installs a real SIGTERM handler and is signaled by the parent after a
ready marker.  No model, network service, privileged helper, or persistent state
is used.  The real loopback HTTP/WS coverage lives in the external real-runtime
harness; this test isolates signal/finally ordering.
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


def events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            # A parent can observe a write between flush and the next line.
            continue
    return rows


def child(scene: str, marker: Path) -> None:
    sys.dont_write_bytecode = True
    root = Path(os.environ.get("SPARKOS_SHUTDOWN_ROOT", str(ROOT)))
    sys.path.insert(0, str(root))
    home = marker.parent / "home"
    home.mkdir()
    os.environ["SPARKOS_HOME"] = str(home)
    os.environ["SPARKOS_MODELS"] = str(home / "models")

    from sparkos import config, data_backup, scheduler, server

    def acquire(_root):
        record(marker, "acquire")
        return 42

    def release(fd):
        assert fd == 42, fd
        record(marker, "release")

    def stop():
        record(marker, "stop", result=True)
        return True

    data_backup._acquire_server_guard = acquire
    data_backup._release_operation_lock = release
    config.ensure_dirs = lambda: None
    scheduler.start = lambda: False
    scheduler.stop = stop
    server.WS_AVAILABLE = True
    server.HEALTH_PROBLEMS = []
    record(marker, "child_start", scene=scene)

    if scene == "direct":
        def fake_uvicorn_run(_app, **_kwargs):
            captured = []

            def capture(signum, _frame):
                captured.append(signum)

            # Mimic Uvicorn's capture/restore/re-raise sequence.  The previous
            # handler is SparkOS's deferral handler on fixed direct code, and
            # the default handler on the vulnerable revision.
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

    if scene == "shell":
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
                record(marker, "ready")
                while not self.should_exit:
                    time.sleep(0.01)
                record(marker, "uvicorn_exit")

        server.uvicorn.Config = FakeConfig
        server.uvicorn.Server = FakeServer
        from sparkos import shell
        shell._wait_up = lambda *args, **kwargs: True
        shell.launch(no_window=True, port=0)
        return

    raise ValueError(f"unknown scene: {scene}")


def wait_ready(proc: subprocess.Popen, marker: Path, output: list[str]) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if any(row.get("event") == "ready" for row in events(marker)):
            return
        if proc.poll() is not None:
            raise AssertionError(f"child exited before ready rc={proc.returncode}: {output}")
        time.sleep(0.02)
    raise AssertionError(f"child ready timeout: {events(marker)} {output}")


def run_scene(scene: str) -> None:
    with tempfile.TemporaryDirectory(prefix=f"sparkos-{scene}-signal-") as temporary:
        marker = Path(temporary) / "events.jsonl"
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["SPARKOS_SHUTDOWN_ROOT"] = os.environ.get("SPARKOS_SHUTDOWN_ROOT", str(ROOT))
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "child", scene, str(marker)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, env=env, start_new_session=True)
        output: list[str] = []
        try:
            wait_ready(proc, marker, output)
            proc.terminate()
            returncode = proc.wait(15)
            output.append(proc.communicate(timeout=2)[0])
        except BaseException:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(5)
            output.append(proc.communicate(timeout=2)[0])
            raise
        rows = events(marker)
        names = [row.get("event") for row in rows]
        text = "".join(output)
        assert returncode == -signal.SIGTERM, (scene, returncode, names, text)
        assert "Traceback" not in text, (scene, text)
        required = ["child_start", "acquire", "uvicorn_enter", "ready", "stop", "release"]
        positions = []
        for name in required:
            assert name in names, (scene, f"missing {name}", names, text)
            positions.append(names.index(name))
        assert positions == sorted(positions), (scene, names)
        assert names.count("stop") == 1 and names.count("release") == 1, (scene, names)
        stop_row = next(row for row in rows if row.get("event") == "stop")
        assert stop_row.get("result") is True, (scene, stop_row)
        if scene == "shell":
            assert "uvicorn_exit" in names and names.index("uvicorn_exit") < names.index("stop"), names
        print(f"PASS {scene} SIGTERM cleanup: rc=-15, scheduler stop before guard release")


def main() -> None:
    run_scene("direct")
    run_scene("shell")
    print("SERVER SIGNAL CLEANUP PASS — synthetic signal/Uvicorn fakes, not model or privileged certification")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "child":
        child(sys.argv[2], Path(sys.argv[3]))
    else:
        main()
