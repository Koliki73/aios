"""
SparkOS — оболочка: запускает локальный сервер и открывает окно.

Порядок: bound loopback listener → готовый SparkOS UI → окно/браузер.
Окно никогда не открывается на непроверенный или чужой HTTP-сервис.
"""
from __future__ import annotations

import signal
import socket
import sys
import threading
import time
import webbrowser
from typing import Any


def _bind_loopback(port: int = 0) -> socket.socket:
    """Return a listening loopback socket; never close it before handoff.

    Port zero means automatic selection: prefer 7077, then ask the kernel for
    an ephemeral port.  An explicit nonzero port is strict and never falls back.
    """
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("port должен быть целым числом от 0 до 65535")
    candidates = (7077, 0) if port == 0 else (port,)
    last_error: OSError | None = None
    for candidate in candidates:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # SO_REUSEADDR helps restart after TIME_WAIT; it does not allow two
            # active listeners to bind the same loopback address/port.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", candidate))
            sock.listen(128)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise RuntimeError(f"не удалось занять loopback port {port}: {last_error}") from last_error


def _wait_up(url: str, timeout: float = 20.0, *, thread: Any = None,
             errors: list[BaseException] | None = None) -> bool:
    """Wait for the actual session-issuing SparkOS HTML, not just any HTTP 200."""
    from . import netsec

    deadline = time.monotonic() + max(0.0, float(timeout))
    while time.monotonic() < deadline:
        if errors:
            return False
        if thread is not None and not thread.is_alive():
            return False
        remaining = deadline - time.monotonic()
        try:
            # No environment proxy and no redirect following.  The response
            # quota also prevents an unrelated service from streaming forever.
            with netsec.open_url(url, allow_private=True,
                                 timeout=min(1.0, max(0.05, remaining)),
                                 max_response_bytes=256 * 1024) as response:
                if response.status == 200:
                    body = b"".join(response.iter_bytes(chunk_size=64 * 1024))
                    text = body.decode("utf-8", "replace")
                    if ("<title>SparkOS</title>" in text
                            and '<meta name="sparkos-session"' in text):
                        return True
        except Exception:
            pass
        if errors or (thread is not None and not thread.is_alive()):
            return False
        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
    return False


def _launch(no_window: bool = False, port: int = 0, kiosk: bool = False,
            cleanup_register: Any = None) -> None:
    # Bind before importing/starting the application.  The same listening
    # socket is handed to Uvicorn, eliminating the free-port check/bind race.
    listener = _bind_loopback(port)
    if cleanup_register is not None:
        cleanup_register(listener.close)
    port = int(listener.getsockname()[1])
    url = f"http://127.0.0.1:{port}"

    from .server import run

    errors: list[BaseException] = []
    servers: list[Any] = []
    stop_requested = threading.Event()

    def server_callback(server: Any) -> None:
        servers.append(server)
        if stop_requested.is_set():
            server.should_exit = True

    def server_target() -> None:
        try:
            run(host="127.0.0.1", port=port, listener=listener,
                server_callback=server_callback)
        except BaseException as exc:
            errors.append(exc)
        finally:
            try:
                listener.close()
            except OSError:
                pass

    th = threading.Thread(target=server_target, daemon=True)

    def stop_server() -> bool:
        stop_requested.set()
        for server in tuple(servers):
            try:
                server.should_exit = True
            except Exception:
                pass
        # Let the event loop stop gracefully before touching its socket.
        if th.is_alive():
            th.join(timeout=4.0)
        try:
            listener.close()
        except OSError:
            pass
        if th.is_alive():
            th.join(timeout=1.0)
        return not th.is_alive()

    if cleanup_register is not None:
        # Register before starting the worker: an early signal can unwind main
        # before _launch reaches its readiness try/finally.
        cleanup_register(stop_server)
    th.start()
    try:
        ready = _wait_up(url + "/", thread=th, errors=errors)
    except BaseException:
        stop_server()
        raise
    if not ready:
        stopped = stop_server()
        detail = str(errors[0]) if errors else "ready timeout или неверный SparkOS HTML"
        suffix = "сервер остановлен" if stopped else "сервер не остановился за 5 с"
        raise RuntimeError(f"SparkOS не готов на {url}: {detail}; {suffix}")

    print(f"  SparkOS: {url}", flush=True)
    if no_window:
        try:
            while th.is_alive():
                th.join(timeout=1.0)
            if errors:
                raise RuntimeError(f"сервер завершился: {errors[0]}") from errors[0]
        except KeyboardInterrupt:
            print("\n  SparkOS выключается.")
        finally:
            if not stop_server():
                print("  SparkOS: сервер не остановился за 5 с", file=sys.stderr)
        return

    try:
        opened = False
        try:
            import webview  # type: ignore
        except Exception:
            webview = None
        if webview is not None:
            try:
                webview.create_window("SparkOS", url, width=1280, height=820,
                                      min_size=(980, 640), background_color="#0e0f13",
                                      fullscreen=kiosk)
                webview.start()          # блокирует до закрытия окна
                opened = True
            except Exception:
                opened = False
        if opened:
            if errors:
                raise RuntimeError(f"сервер завершился: {errors[0]}") from errors[0]
            return

        if not webbrowser.open(url):
            raise RuntimeError("браузер не смог открыть " + url)
        print("  Открыл в браузере. Закрой это окно терминала, чтобы выключить SparkOS.")
        while th.is_alive():
            th.join(timeout=1.0)
        if errors:
            raise RuntimeError(f"сервер завершился: {errors[0]}") from errors[0]
    except KeyboardInterrupt:
        print("\n  SparkOS выключается.")
    finally:
        if not stop_server():
            print("  SparkOS: сервер не остановился за 5 с", file=sys.stderr)


class _ShellSignal(BaseException):
    """Unwind the main thread through launch's cleanup path."""


class _ShellSignalGate:
    """Defer repeated SIGTERM while the launcher finishes cleanup."""

    def __init__(self) -> None:
        self.pending: list[int] = []
        self.previous: Any = signal.getsignal(signal.SIGTERM)
        self.armed = True

    def install(self) -> None:
        def defer_signal(signum: int, _frame: Any) -> None:
            self.pending.append(signum)
            if self.armed:
                self.armed = False
                raise _ShellSignal()

        self.previous = signal.signal(signal.SIGTERM, defer_signal)

    def disarm(self) -> None:
        self.armed = False

    def restore(self) -> None:
        signal.signal(signal.SIGTERM, self.previous)


def launch(no_window: bool = False, port: int = 0, kiosk: bool = False) -> None:
    """Run the launcher with cleanup before preserved SIGTERM semantics.

    The embedded Uvicorn server lives in a worker thread, so Uvicorn cannot
    install its own main-thread signal handlers there.  The outer gate covers
    startup as well as the ready loop.  Registered idempotent cleanup callbacks
    let the wrapper finish stop/join even when signal unwinds before _launch's
    readiness try.  SIGINT keeps the established KeyboardInterrupt behavior.
    """
    if threading.current_thread() is not threading.main_thread():
        _launch(no_window=no_window, port=port, kiosk=kiosk)
        return

    gate = _ShellSignalGate()
    cleanups: list[Any] = []
    cleanup_errors: list[Exception] = []
    try:
        try:
            gate.install()
            _launch(no_window=no_window, port=port, kiosk=kiosk,
                    cleanup_register=cleanups.append)
        except _ShellSignal:
            # The outer finally below runs registered cleanup even when the
            # signal arrived before _launch reached its own readiness try.
            pass
    finally:
        gate.disarm()
        try:
            if gate.pending or sys.exc_info()[0] is not None:
                for cleanup in reversed(cleanups):
                    try:
                        result = cleanup()
                        if result is False:
                            cleanup_errors.append(RuntimeError(
                                "SparkOS server did not stop within its bounded join"))
                    except Exception as exc:  # noqa: BLE001 — restore then report
                        cleanup_errors.append(exc)
        finally:
            gate.restore()
    if cleanup_errors:
        raise RuntimeError("SparkOS cleanup failed") from cleanup_errors[0]
    if gate.pending:
        # Cleanup is complete.  Preserve the original SIGTERM disposition and
        # coalesce repeated signals instead of interrupting cleanup midway.
        signal.raise_signal(gate.pending[0])


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(prog="sparkos", description="SparkOS — ИИ-операционная система")
    ap.add_argument("--no-window", action="store_true", help="только сервер, без окна")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--kiosk", action="store_true", help="на весь экран (режим ОС)")
    a = ap.parse_args()
    if sys.version_info < (3, 10):
        sys.exit("Нужен Python 3.10+")
    try:
        launch(no_window=a.no_window, port=a.port, kiosk=a.kiosk)
    except (RuntimeError, ValueError) as exc:
        sys.exit(f"SparkOS: {exc}")


if __name__ == "__main__":
    main()
