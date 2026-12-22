"""Bounded process isolation for scheduled agent runs.

A thread timeout cannot interrupt Python/C code blocked in ``next()``, model
iteration or a tool.  This module therefore runs the whole scheduled agent in
a fresh process and keeps the durable queue, cancellation and authoritative
approval preflight in the parent.

Linux process groups, a persistent parent-side supervisor/subreaper and an
observed descendant registry are used so parallel DAG workers, ordinary
children and observed ``setsid``/double-fork descendants are terminated
together.  The supervisor outlives the worker leader, so leader exit/SIGKILL
does not orphan descendants to init before discovery.  PID fds are used when
available, with start-time checked ``/proc`` fallback.  Cleanup has one shared
bounded deadline; an unkillable worker, incomplete ``/proc`` view or session
escape is reported as ``cleanup_complete=False`` and must never be presented
as a clean stop.  This is fault containment, not a security sandbox for
hostile native code: supervisor SIGKILL/power loss, unobserved namespace/clone
escapes and exactly-once external effects remain explicit limitations.
"""
from __future__ import annotations

import errno
import json
import math
import multiprocessing as mp
import os
import select
import signal
import struct
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

POLL_SECONDS = 0.10
HEARTBEAT_SECONDS = 1.0
TERM_GRACE_SECONDS = 0.40
KILL_GRACE_SECONDS = 2.0
MAX_TRACKED_PROCESSES = 64
MAX_IPC_BYTES = 256 * 1024
IPC_IO_TIMEOUT_SECONDS = 0.25
_MAX_IPC_DTO_NODES = 4096
_MAX_IPC_DTO_DEPTH = 32
_MAX_IPC_STRING_CHARS = MAX_IPC_BYTES
_MAX_IPC_INT_BITS = 4096
_IPC_READ_LOCK = threading.RLock()
_IPC_WRITE_LOCK = threading.RLock()
_MAX_ERROR_CHARS = 2000


class RunIsolationError(RuntimeError):
    """The isolation/IPC boundary failed; execution must not continue."""


class IPCTimeoutError(RunIsolationError):
    """One bounded wire operation exhausted its IO quantum."""


def _ipc_deadline(deadline: float | None = None) -> float:
    """Return a bounded IO quantum, never an unbounded wait.

    The caller checks its outer hard deadline after the operation.  A frame
    already in progress may use one small quantum beyond that deadline; this
    avoids turning a normal timeout into a partial-frame internal error while
    keeping the maximum overrun explicit and bounded.
    """
    now = time.monotonic()
    # Even an expired run deadline must not prevent a bounded startup/cleanup
    # control frame (ready, supervisor_exit, stopped) from being written.  The
    # caller still rejects late execution results and enforces its own deadline.
    return now + max(0.0, IPC_IO_TIMEOUT_SECONDS)


def _ipc_fd(conn) -> int:
    """Return a real Pipe fd; an object without one is not a safe transport."""
    fileno = getattr(conn, "fileno", None)
    if fileno is None:
        raise RunIsolationError("IPC connection has no bounded file descriptor")
    try:
        fd = int(fileno())
        if fd < 0:
            raise OSError("negative file descriptor")
        os.set_blocking(fd, False)
        return fd
    except (OSError, ValueError, TypeError) as exc:
        raise RunIsolationError(f"IPC connection fd is unavailable: {exc}") from exc


def _ipc_validate_dto(value: Any) -> None:
    """Restrict wire values to small JSON DTOs before encoder allocation."""
    stack = [(value, 0)]
    nodes = 0
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > _MAX_IPC_DTO_NODES or depth > _MAX_IPC_DTO_DEPTH:
            raise RunIsolationError("bounded IPC DTO depth/node limit exceeded")
        if item is None or isinstance(item, bool):
            continue
        if isinstance(item, str):
            # iterencode may emit one whole string as one chunk.  This cap
            # bounds that temporary chunk to a small constant multiple of the
            # wire limit even for non-ASCII text.
            if len(item) > _MAX_IPC_STRING_CHARS:
                raise RunIsolationError("bounded IPC DTO string limit exceeded")
            continue
        if isinstance(item, int):
            if item.bit_length() > _MAX_IPC_INT_BITS:
                raise RunIsolationError("bounded IPC DTO integer limit exceeded")
            continue
        if isinstance(item, float):
            if not math.isfinite(item):
                raise RunIsolationError("non-finite IPC DTO number")
            continue
        if isinstance(item, dict):
            if len(item) > 1024:
                raise RunIsolationError("bounded IPC DTO object limit exceeded")
            for key, child in item.items():
                if not isinstance(key, str):
                    raise RunIsolationError("IPC DTO object keys must be strings")
                stack.append((key, depth + 1))
                stack.append((child, depth + 1))
            continue
        if isinstance(item, (list, tuple)):
            if len(item) > 1024:
                raise RunIsolationError("bounded IPC DTO array limit exceeded")
            stack.extend((child, depth + 1) for child in item)
            continue
        raise RunIsolationError(f"unsupported IPC DTO type: {type(item).__name__}")


def _ipc_encode(message: Any) -> bytes:
    """Encode incrementally with a hard output cap, never a full pickle."""
    _ipc_validate_dto(message)
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"),
                               allow_nan=False)
    payload = bytearray()
    try:
        for chunk in encoder.iterencode(message):
            raw = chunk.encode("utf-8")
            if len(payload) + len(raw) > MAX_IPC_BYTES:
                raise RunIsolationError("bounded IPC limit exceeded")
            payload.extend(raw)
    except RunIsolationError:
        raise
    except BaseException as exc:
        raise RunIsolationError(f"IPC JSON serialization failed: {exc}") from exc
    if not payload:
        raise RunIsolationError("empty IPC JSON frame")
    return bytes(payload)


def _ipc_decode(payload: bytes) -> Any:
    """Decode one bounded JSON frame and reject ambiguous DTOs."""
    def object_pairs(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError("duplicate IPC DTO key")
            out[key] = value
        return out

    def parse_int(raw: str) -> int:
        if len(raw) > 128:
            raise ValueError("IPC DTO integer is too long")
        return int(raw)

    try:
        text = payload.decode("utf-8")
        value = json.loads(text, object_pairs_hook=object_pairs,
                           parse_int=parse_int,
                           parse_constant=lambda raw: (_ for _ in ()).throw(
                               ValueError(f"invalid IPC number: {raw}")))
        _ipc_validate_dto(value)
        return value
    except BaseException as exc:
        raise RunIsolationError(f"invalid bounded IPC JSON payload: {exc}") from exc


def _ipc_read_exact(conn, fd: int, size: int, deadline: float) -> bytes:
    """Read exactly size bytes without an unbounded Connection._recv()."""
    data = bytearray()
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise IPCTimeoutError("bounded IPC read deadline exceeded")
        try:
            chunk = os.read(fd, size - len(data))
        except InterruptedError:
            continue
        except BlockingIOError:
            try:
                select.select([fd], [], [], min(remaining, POLL_SECONDS))
            except (OSError, ValueError) as exc:
                raise RunIsolationError(f"IPC read wait failed: {exc}") from exc
            continue
        except OSError as exc:
            raise RunIsolationError(f"IPC read failed: {exc}") from exc
        if not chunk:
            if not data:
                raise EOFError
            raise RunIsolationError("partial IPC frame at EOF")
        data.extend(chunk)
    return bytes(data)


def _ipc_recv(conn, deadline: float | None = None):
    """Receive one size-bounded JSON DTO frame from a real connection.

    The header is validated before payload allocation.  No pickle, arbitrary
    object construction, no-fileno fallback or unbounded Connection.recv() is
    used on this trust boundary.
    """
    with _IPC_READ_LOCK:
        fd = _ipc_fd(conn)
        end = _ipc_deadline(deadline)
        header = _ipc_read_exact(conn, fd, 4, end)
        size = struct.unpack("!I", header)[0]
        if size == 0 or size > MAX_IPC_BYTES:
            raise RunIsolationError("bounded IPC limit exceeded")
        payload = _ipc_read_exact(conn, fd, size, end)
        return _ipc_decode(payload)


def _ipc_write_all(conn, fd: int, data: bytes, deadline: float) -> None:
    offset = 0
    while offset < len(data):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise IPCTimeoutError("bounded IPC write deadline exceeded")
        try:
            written = os.write(fd, data[offset:])
        except InterruptedError:
            continue
        except BlockingIOError:
            try:
                select.select([], [fd], [], min(remaining, POLL_SECONDS))
            except (OSError, ValueError) as exc:
                raise RunIsolationError(f"IPC write wait failed: {exc}") from exc
            continue
        except OSError as exc:
            raise RunIsolationError(f"IPC write failed: {exc}") from exc
        if written <= 0:
            raise RunIsolationError("IPC write made no progress")
        offset += written


def _ipc_send(conn, message, deadline: float | None = None) -> None:
    """Send one bounded JSON frame with bounded backpressure wait."""
    with _IPC_WRITE_LOCK:
        if getattr(conn, "_sparkos_ipc_write_broken", False):
            raise RunIsolationError("IPC write stream is already broken")
        payload = _ipc_encode(message)
        fd = _ipc_fd(conn)
        frame = struct.pack("!I", len(payload)) + payload
        try:
            _ipc_write_all(conn, fd, frame, _ipc_deadline(deadline))
        except BaseException:
            # A partial frame cannot be followed by another valid frame on this
            # stream.  Disable further writes but keep the read side open: the peer
            # may already have sent supervisor_stopped before closing its end, and
            # that report is essential independent cleanup evidence.
            try:
                setattr(conn, "_sparkos_ipc_write_broken", True)
            except BaseException:
                pass
            raise


@dataclass
class Supervision:
    reason: str                 # completed | timeout | cancelled | error
    value: Any = None
    error: str = ""
    pid: int | None = None
    cleanup_complete: bool = True
    escape_detected: bool = False
    cleanup_error: str = ""
    survivor_pids: tuple[int, ...] = ()
    supervisor_pid: int | None = None

    @property
    def ok(self) -> bool:
        return (self.reason == "completed" and self.cleanup_complete
                and not self.escape_detected)


def _linux_parent_death_signal(parent_pid: int) -> None:
    """Ask the kernel to kill the child leader if its parent disappears."""
    if not sys.platform.startswith("linux"):
        raise RunIsolationError("supervised SparkOS runs require Linux")
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    prctl = libc.prctl
    prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                      ctypes.c_ulong, ctypes.c_ulong]
    prctl.restype = ctypes.c_int
    PR_SET_PDEATHSIG = 1
    if prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    # Close the fork/spawn race: the parent may have died before prctl().
    if os.getppid() != parent_pid:
        raise RunIsolationError("parent process disappeared during worker startup")


def _linux_child_subreaper() -> None:
    """Keep orphaned descendants attached to the persistent supervisor.

    The dedicated supervisor stays alive after worker leader exit/SIGKILL, so
    orphaned and setsid() descendants reparent to a known ancestry root instead
    of init.  It also reaps adopted children before reporting cleanup status.
    This does not contain SIGKILL/power loss of the supervisor itself.
    """
    if not sys.platform.startswith("linux"):
        raise RunIsolationError("supervised SparkOS runs require Linux")
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    prctl = libc.prctl
    prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                      ctypes.c_ulong, ctypes.c_ulong]
    prctl.restype = ctypes.c_int
    PR_SET_CHILD_SUBREAPER = 36
    if prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _process_main(conn, entry: Callable, args: tuple, supervisor_pid: int) -> None:
    """Worker entry; the persistent supervisor, not this leader, is subreaper."""
    try:
        # The supervisor already created a detached session/process group.
        # Keeping the worker in that group lets cleanup verify and signal each
        # member by identity; setsid by any descendant is an explicit escape.
        _linux_parent_death_signal(supervisor_pid)
        if os.getppid() != supervisor_pid:
            raise RunIsolationError("worker parent is not the persistent supervisor")
        _ipc_send(conn, {"kind": "ready", "pid": os.getpid(), "pgid": os.getpgrp(),
                         "sid": os.getsid(0), "supervisor_pid": supervisor_pid})
        # No agent/tool code runs before parent identity verification, durable
        # registration and explicit start authorization through the supervisor.
        message = _ipc_recv(conn)
        if not isinstance(message, dict) or message.get("kind") != "start":
            raise RunIsolationError("parent did not authorize worker start")
    except BaseException as exc:  # startup must fail closed
        try:
            _ipc_send(conn, {"kind": "startup_error",
                             "error": f"{type(exc).__name__}: {exc}"[:_MAX_ERROR_CHARS]})
        except BaseException:
            pass
        finally:
            conn.close()
        return

    try:
        value = entry(conn, *args)
        _ipc_send(conn, {"kind": "result", "value": value})
    except BaseException as exc:  # do not let a child failure kill the parent
        try:
            _ipc_send(conn, {"kind": "error", "error":
                             f"{type(exc).__name__}: {exc}"[:_MAX_ERROR_CHARS],
                             "traceback": traceback.format_exc()[-_MAX_ERROR_CHARS:]})
        except BaseException:
            pass
    finally:
        try:
            conn.close()
        except BaseException:
            pass


def _signal_identity(pid: int, start_time: int, sig: int, *,
                     expected_pgid: int | None = None) -> bool:
    """Signal one verified process identity, never a reused numeric PID.

    A pidfd pins the opened process after the start-time check.  The fallback
    repeats the check immediately before os.kill and retains only the small
    documented check/kill race; it never falls back to an unverified PID/PGID.
    """
    pid = int(pid)
    expected_start = int(start_time)
    opener = getattr(os, "pidfd_open", None)
    sender = getattr(signal, "pidfd_send_signal", None)
    fd = None
    try:
        if opener is not None and sender is not None:
            try:
                fd = opener(pid)
            except (ProcessLookupError, FileNotFoundError):
                return True
            except OSError:
                fd = None
        try:
            row = _read_proc_stat(pid)
        except FileNotFoundError:
            return True
        if int(row["start_time"]) != expected_start:
            return False
        if expected_pgid is not None and int(row["pgid"]) != int(expected_pgid):
            return False
        if row["state"] == "Z":
            return True
        if fd is not None:
            try:
                sender(fd, sig)
            except (ProcessLookupError, FileNotFoundError):
                pass
            return True
        try:
            # Revalidate after the optional pidfd open failed.  This is the
            # fallback's residual race, not a license to signal a reused PID.
            row = _read_proc_stat(pid)
            if (int(row["start_time"]) != expected_start
                    or (expected_pgid is not None
                        and int(row["pgid"]) != int(expected_pgid))):
                return False
            if row["state"] == "Z":
                return True
            os.kill(pid, sig)
        except (ProcessLookupError, FileNotFoundError):
            pass
        return True
    except (OSError, ValueError, IndexError, TypeError):
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _signal_tree(process, sig: int, *, expected_start_time: int | None = None) -> bool:
    """Signal verified members of one process group without numeric killpg.

    The dedicated supervisor's start time anchors the PGID.  Every member is
    then signaled by its own verified identity/pidfd.  If the anchor or proc
    snapshot is unknown, return False rather than risking an unrelated process.
    """
    try:
        pid = int(process.pid)
        expected_start = int(expected_start_time)
    except (TypeError, ValueError, OverflowError, AttributeError):
        return False
    if pid <= 1 or expected_start < 0:
        return False
    # Signal the anchor first when its identity can still be verified.  This
    # also gives a best-effort last-resort kill if the full snapshot fails.
    anchor_ok = _signal_identity(pid, expected_start, sig, expected_pgid=pid)
    snapshot = _proc_snapshot()
    if snapshot is None or not snapshot[1]:
        return False
    rows = snapshot[0]
    root = rows.get(pid)
    if root is None or int(root["start_time"]) != expected_start:
        return False
    if int(root["pgid"]) != pid:
        return False
    ok = anchor_ok
    for row in rows.values():
        member_pid = int(row["pid"])
        if member_pid == pid or int(row["pgid"]) != pid or row["state"] == "Z":
            continue
        ok = _signal_identity(member_pid, int(row["start_time"]), sig,
                              expected_pgid=pid) and ok
    return ok


def _close_process(process) -> None:
    try:
        if not process.is_alive():
            process.close()
    except (ValueError, OSError):
        pass


def _read_proc_stat(pid: int) -> dict[str, int | str]:
    """Read and validate the Linux fields needed for identity and ancestry.

    ``comm`` may contain spaces and closing parentheses, so parsing starts
    after its final ``)``.  FileNotFoundError is deliberately allowed to
    propagate: it means that this particular process exited, unlike a permission
    or parsing failure which makes the snapshot unknown and fails closed.
    """
    raw = Path(f"/proc/{int(pid)}/stat").read_text("utf-8")
    end = raw.rfind(")")
    if end < 0:
        raise ValueError("malformed /proc stat")
    fields = raw[end + 2:].split()
    if len(fields) < 20:
        raise ValueError("short /proc stat")
    return {
        "pid": int(pid),
        "state": fields[0],
        "ppid": int(fields[1]),
        "pgid": int(fields[2]),
        "sid": int(fields[3]),
        # field 22 in proc(5), index 19 after removing pid/comm.
        "start_time": int(fields[19]),
    }


def process_identity_state(pid: int, start_time: int) -> str:
    """Return alive/dead/unknown for a persisted Linux process identity.

    Zombies are dead for execution purposes.  A start-time mismatch or an I/O
    error is ``unknown`` rather than permission to replay or signal a possibly
    reused PID.
    """
    try:
        row = _read_proc_stat(int(pid))
    except FileNotFoundError:
        # ENOENT can mean either exit or an unavailable/hidden procfs.  Only a
        # complete snapshot which positively lacks the PID proves death.
        snapshot = _proc_snapshot()
        if snapshot is None or not snapshot[1]:
            return "unknown"
        return "dead" if int(pid) not in snapshot[0] else "unknown"
    except (OSError, ValueError, IndexError, TypeError):
        return "unknown"
    try:
        if int(row["start_time"]) != int(start_time):
            return "unknown"
    except (TypeError, ValueError):
        return "unknown"
    return "dead" if row["state"] == "Z" else "alive"


def _proc_snapshot() -> tuple[dict[int, dict[str, int | str]], bool] | None:
    """Return ``(processes, complete)``; never turn I/O failure into empty.

    Processes can disappear between iterdir() and read(), so ENOENT for one
    entry is normal.  Other read/parse errors make the snapshot incomplete;
    callers must not interpret the remaining rows as proof that no survivor
    exists.
    """
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return None
    rows: dict[int, dict[str, int | str]] = {}
    complete = True
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            rows[pid] = _read_proc_stat(pid)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, IndexError):
            complete = False
    return rows, complete


def _group_members(pgid: int) -> list[int] | None:
    """Return non-zombie Linux process-group members, or None if unknown."""
    snapshot = _proc_snapshot()
    if snapshot is None:
        return None
    rows, complete = snapshot
    if not complete:
        return None
    return [pid for pid, row in rows.items()
            if row["pgid"] == pgid and row["state"] != "Z"]


def _wait_group_exit(pgid: int, timeout: float) -> bool:
    """Wait bounded for actual group exit; zombies cannot execute user code."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        members = _group_members(pgid)
        if members == []:
            return True
        if members is None or time.monotonic() >= deadline:
            return False
        time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))


@dataclass
class _ProcIdentity:
    pid: int
    start_time: int
    ppid: int
    pgid: int
    sid: int
    depth: int = 0


class _ProcessTree:
    """Best-effort Linux descendant registry with fail-closed uncertainty.

    The root is the persistent supervisor/subreaper, not the replaceable worker
    leader.  Orphans therefore remain discoverable after leader exit.  Every
    observed PID is paired with its /proc start time.  Where available, pidfd
    signals/waits avoid the PID-reuse race; the fallback checks start time
    immediately before kill and retains that smaller residual race.  This is
    not a hostile-kernel/cgroup sandbox: an unobserved clone/namespace escape
    or supervisor SIGKILL can still require operator cleanup.
    """

    def __init__(self, root_pid: int) -> None:
        self.root_pid = int(root_pid)
        self.root_identity: _ProcIdentity | None = None
        self.targets: dict[int, _ProcIdentity] = {}
        self.armed = False
        self.unknown = False
        self.escape_detected = False
        self.truncated = False
        self.last_survivors: tuple[int, ...] = ()
        self._pidfds: dict[int, int] = {}

    def _remember(self, identity: _ProcIdentity) -> bool:
        if identity.pid not in self.targets and len(self.targets) >= MAX_TRACKED_PROCESSES:
            self.truncated = True
            self.unknown = True
            return False
        self.targets[identity.pid] = identity
        if identity.pid in self._pidfds:
            return True
        opener = getattr(os, "pidfd_open", None)
        sender = getattr(signal, "pidfd_send_signal", None)
        if opener is None or sender is None:
            return True
        try:
            self._pidfds[identity.pid] = opener(identity.pid)
        except (OSError, ValueError):
            # start-time checked kill remains the fallback on older/restricted
            # Linux Python builds; uncertainty is still handled by wait_exit.
            pass
        return True

    def close(self) -> None:
        for fd in list(self._pidfds.values()):
            try:
                os.close(fd)
            except OSError:
                pass
        self._pidfds.clear()

    @staticmethod
    def _identity(row: dict[str, int | str], depth: int = 0) -> _ProcIdentity:
        return _ProcIdentity(
            pid=int(row["pid"]), start_time=int(row["start_time"]),
            ppid=int(row["ppid"]), pgid=int(row["pgid"]),
            sid=int(row["sid"]), depth=depth,
        )

    def observe(self) -> bool:
        """Refresh ancestry and return False when the view is incomplete."""
        snapshot = _proc_snapshot()
        if snapshot is None:
            self.unknown = True
            return False
        rows, complete = snapshot
        if not complete:
            self.unknown = True

        root_row = rows.get(self.root_pid)
        root_valid = False
        if root_row is not None:
            if (self.root_identity is None or
                    int(root_row["start_time"]) == self.root_identity.start_time):
                if self.root_identity is None:
                    self.root_identity = self._identity(root_row)
                    self._remember(self.root_identity)
                root_valid = True
            else:
                # The numeric PID now names a different process.
                self.unknown = True
        elif self.root_identity is None:
            self.unknown = True
        # A known root may already have exited after its authorized stopped
        # report.  Parent cleanup still requires that report; an unexpected
        # root crash without it can never satisfy complete_cleanup.

        # Only traverse through processes whose start-time identity still
        # matches.  Known targets remain in the registry after exit so cleanup
        # can verify them, but are not used as ancestry roots after PID reuse.
        valid: set[int] = set()
        if root_valid:
            valid.add(self.root_pid)
        for pid, identity in self.targets.items():
            row = rows.get(pid)
            if row is None:
                continue
            if int(row["start_time"]) != identity.start_time:
                self.unknown = True
                continue
            if pid != self.root_pid:
                valid.add(pid)

        changed = True
        while changed:
            changed = False
            for pid, row in rows.items():
                if pid in valid:
                    continue
                old = self.targets.get(pid)
                if old is not None:
                    if int(row["start_time"]) != old.start_time:
                        self.unknown = True
                    continue
                parent = int(row["ppid"])
                if parent not in valid:
                    continue
                parent_identity = self.targets.get(parent)
                depth = (parent_identity.depth + 1
                         if parent_identity is not None else 1)
                identity = self._identity(row, depth)
                if self._remember(identity):
                    valid.add(pid)
                    changed = True

        if self.armed:
            for pid, identity in self.targets.items():
                row = rows.get(pid)
                if row is None or int(row["start_time"]) != identity.start_time:
                    continue
                # The leader is expected to be session/group leader.  Any
                # descendant in another group/session is an explicit escape,
                # even if it is still visible through PPid ancestry.
                if int(row["pgid"]) != self.root_pid or int(row["sid"]) != self.root_pid:
                    self.escape_detected = True
        return not self.unknown

    def signal(self, sig: int, *, root_first: bool = False,
               exclude_root: bool = False) -> bool:
        """Signal observed identities, descendants first for kill operations."""
        ok = True
        identities = list(self.targets.values())
        identities.sort(key=lambda item: item.depth,
                        reverse=not root_first)
        for identity in identities:
            if exclude_root and identity.pid == self.root_pid:
                continue
            fd = self._pidfds.get(identity.pid)
            if fd is not None:
                try:
                    signal.pidfd_send_signal(fd, sig)
                except (ProcessLookupError, ValueError):
                    pass
                except OSError:
                    self.unknown = True
                    ok = False
                continue
            # Fallback for Python/Linux without pidfd: validate start time
            # immediately before kill.  The residual check/kill race is why
            # pidfd is preferred whenever the runtime provides it.
            try:
                row = _read_proc_stat(identity.pid)
            except FileNotFoundError:
                continue
            except (OSError, ValueError, IndexError):
                self.unknown = True
                ok = False
                continue
            if int(row["start_time"]) != identity.start_time:
                self.unknown = True
                ok = False
                continue
            if row["state"] == "Z":
                continue
            try:
                os.kill(identity.pid, sig)
            except ProcessLookupError:
                pass
            except OSError:
                self.unknown = True
                ok = False
        return ok

    def freeze(self, deadline: float | None = None, *,
               exclude_root: bool = False) -> bool:
        """Stop the worker and iteratively stop newly discovered descendants."""
        ok = True
        # A stopped parent cannot create new children.  Existing children may
        # race with the first pass, hence repeated observation/stop passes.
        for _ in range(5):
            if deadline is not None and time.monotonic() >= deadline:
                return False
            before = set(self.targets)
            ok = self.signal(signal.SIGSTOP, root_first=True,
                             exclude_root=exclude_root) and ok
            self.observe()
            if set(self.targets) == before:
                break
        return bool(ok and not self.unknown)

    def wait_exit(self, timeout: float, *, exclude_root: bool = False) -> bool:
        """Wait for observed identities and the original process group."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            alive: set[int] = set()
            for identity in self.targets.values():
                if exclude_root and identity.pid == self.root_pid:
                    continue
                fd = self._pidfds.get(identity.pid)
                if fd is not None:
                    try:
                        exited = bool(select.select([fd], [], [], 0)[0])
                    except (OSError, ValueError):
                        self.unknown = True
                        alive.add(identity.pid)
                        continue
                    if not exited:
                        alive.add(identity.pid)
                    continue
                try:
                    row = _read_proc_stat(identity.pid)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, IndexError):
                    self.unknown = True
                    alive.add(identity.pid)
                    continue
                if int(row["start_time"]) != identity.start_time:
                    # Do not signal or count the replacement as our worker;
                    # uncertainty itself still makes cleanup fail closed.
                    self.unknown = True
                    continue
                if row["state"] != "Z":
                    alive.add(identity.pid)
            members = _group_members(self.root_pid)
            if members is None:
                self.unknown = True
            else:
                if exclude_root:
                    members = [member for member in members
                               if member != self.root_pid]
                alive.update(members)
            self.last_survivors = tuple(sorted(alive))
            if not alive:
                return not self.unknown
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))


def _waitpid_after_waitid(pid: int) -> tuple[int, int]:
    """Consume one status which waitid(WNOWAIT) just reported.

    The peek guarantees an exited child, so WNOHANG must not block cleanup.
    EINTR is retried; a disappeared/inconsistent status is an isolation error,
    not permission to report a clean reap.
    """
    while True:
        try:
            waited_pid, status = os.waitpid(int(pid), os.WNOHANG)
        except InterruptedError:
            continue
        except ChildProcessError as exc:
            raise RunIsolationError(
                f"child {pid} disappeared before its reported status was reaped") from exc
        except OSError as exc:
            raise RunIsolationError(f"waitpid({pid}) failed: {exc}") from exc
        if waited_pid != int(pid):
            raise RunIsolationError(
                f"child {pid} exit status was not available after waitid")
        return waited_pid, status


def _reap_children(worker, worker_done: bool, worker_exitcode: int | None,
                   reaped_pids: list[int] | None = None):
    """Reap worker and adopted orphans without stealing multiprocessing status.

    waitid(WNOWAIT) identifies an exited child while leaving its status in place.
    The worker is then joined through its public multiprocessing API; adopted
    orphans are reaped by their specific PID.  There is only one reaper thread,
    and this function deliberately never uses waitpid(-1): a unified raw reap
    could consume the worker status before multiprocessing.Process.join().
    """
    if not all(hasattr(os, name) for name in ("waitid", "P_ALL", "WNOWAIT", "WEXITED")):
        raise RunIsolationError("Linux waitid/WNOWAIT required for supervisor reaping")

    def note_reaped(pid: int) -> None:
        if reaped_pids is not None:
            reaped_pids.append(int(pid))

    while True:
        try:
            info = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except InterruptedError:
            continue
        except ChildProcessError:
            break
        except OSError as exc:
            if exc.errno == errno.ECHILD:
                break
            raise RunIsolationError(f"supervisor waitid failed: {exc}") from exc
        child_pid = int(getattr(info, "si_pid", 0) or 0) if info is not None else 0
        if child_pid <= 0:
            break
        if worker is not None and child_pid == worker.pid and not worker_done:
            code = None
            try:
                # join() is intentional: Popen.poll() performs the specific
                # waitpid and stores returncode for later join()/exitcode users.
                worker.join(0)
                code = worker.exitcode
                if code is None:
                    worker.join(0.05)
                    code = worker.exitcode
            except InterruptedError:
                # Retry the public join once; the status remains waitable because
                # waitid used WNOWAIT and no other reaper thread exists.
                try:
                    worker.join(0.05)
                    code = worker.exitcode
                except (OSError, ValueError, AssertionError):
                    code = None
            except (OSError, ValueError, AssertionError):
                # Startup can fail after fork but before multiprocessing has a
                # complete Popen object.  The specific-PID fallback below retains
                # the status and mirrors it into Popen when that object exists.
                code = None
            if code is None:
                try:
                    code = worker.exitcode
                except (OSError, ValueError, AssertionError):
                    code = None
            if code is None:
                _, status = _waitpid_after_waitid(child_pid)
                code = int(os.waitstatus_to_exitcode(status))
                popen = getattr(worker, "_popen", None)
                if popen is not None:
                    popen.returncode = code
            worker_done = True
            worker_exitcode = int(code)
            note_reaped(child_pid)
        else:
            if worker is not None and child_pid == worker.pid:
                raise RunIsolationError("worker exit status was reported more than once")
            _waitpid_after_waitid(child_pid)
            note_reaped(child_pid)
    return worker_done, worker_exitcode


def _observed_zombies(tree: _ProcessTree) -> tuple[tuple[int, ...], bool]:
    """Return observed unreaped zombies and whether the proc snapshot is complete.

    Execution-oriented wait_exit() quite correctly treats Z as unable to run
    user code.  Cleanup needs a stronger proof: a zombie still consumes a PID
    and must be reaped by the supervisor before it exits.  Include the original
    process group as well as known escaped descendants; unknown proc data fails
    closed rather than becoming an empty zombie list.
    """
    snapshot = _proc_snapshot()
    if snapshot is None:
        return (), False
    rows, complete = snapshot
    zombies: set[int] = set()
    for pid, row in rows.items():
        if pid == tree.root_pid or row.get("state") != "Z":
            continue
        try:
            in_group = int(row["pgid"]) == tree.root_pid
            direct_child = int(row["ppid"]) == tree.root_pid
        except (TypeError, ValueError, KeyError):
            complete = False
            continue
        if in_group or direct_child or pid in tree.targets:
            zombies.add(int(pid))
    for pid, identity in tree.targets.items():
        if pid == tree.root_pid or pid in zombies:
            continue
        row = rows.get(pid)
        if row is None:
            continue
        try:
            if int(row["start_time"]) != identity.start_time:
                complete = False
            elif row.get("state") == "Z":
                zombies.add(int(pid))
        except (TypeError, ValueError, KeyError):
            complete = False
    return tuple(sorted(zombies)), complete


def _cleanup_supervisor_tree(worker, worker_done: bool, worker_exitcode: int | None):
    """Supervisor-local bounded cleanup; never signals the supervisor root.

    Killing a process is not the same as reaping it.  After the execution-oriented
    wait, drain waitable children and inspect procfs for zombies until the view is
    stable or the shared deadline expires.  Any remaining zombie makes the stopped
    report fail closed and is also visible to the parent.
    """
    tree = _ProcessTree(os.getpid())
    tree.armed = True
    deadline = time.monotonic() + KILL_GRACE_SECONDS
    error = ""
    complete = False
    zombies: tuple[int, ...] = ()
    snapshot_complete = False
    survivors: tuple[int, ...] = ()
    try:
        tree.observe()
        ok = tree.freeze(deadline, exclude_root=True)
        ok = tree.signal(signal.SIGKILL, exclude_root=True) and ok
        exited = True
        while True:
            reaped: list[int] = []
            worker_done, worker_exitcode = _reap_children(
                worker, worker_done, worker_exitcode, reaped)
            exited = tree.wait_exit(max(0.0, deadline - time.monotonic()),
                                    exclude_root=True) and exited
            tree.observe()
            zombies, snapshot_complete = _observed_zombies(tree)
            if not snapshot_complete:
                tree.unknown = True
            if not zombies:
                # Close the small wait/exit race with one final nonblocking drain
                # and snapshot before declaring the local tree clean.
                reaped = []
                worker_done, worker_exitcode = _reap_children(
                    worker, worker_done, worker_exitcode, reaped)
                tree.observe()
                zombies, snapshot_complete = _observed_zombies(tree)
                if not snapshot_complete:
                    tree.unknown = True
                if not zombies:
                    break
            if time.monotonic() >= deadline:
                break
            # waitid may have run just before the exit transition even though
            # the following proc snapshot already shows Z.  Keep draining while
            # the zombie is visible; an actually unreapable child exhausts the
            # shared deadline and remains a fail-closed report.
            time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
        exited = tree.wait_exit(0, exclude_root=True) and exited
        survivors = tuple(tree.last_survivors[:20])
        if zombies and not error:
            error = ("supervisor local cleanup: unreaped zombie children: "
                     + ",".join(map(str, zombies[:20])))
        complete = bool(ok and exited and not tree.unknown and not survivors
                        and not tree.escape_detected and not zombies
                        and snapshot_complete)
    except BaseException as exc:
        error = f"supervisor local cleanup: {type(exc).__name__}: {exc}"[:_MAX_ERROR_CHARS]
        survivors = tuple(tree.last_survivors[:20])
    report = {
        "kind": "supervisor_stopped", "pid": os.getpid(),
        "start_time": (tree.root_identity.start_time
                       if tree.root_identity is not None else None),
        "cleanup_complete": complete,
        "escape_detected": bool(tree.escape_detected),
        "survivor_pids": list(survivors),
        "zombie_pids": list(zombies[:20]),
        "error": error,
    }
    tree.close()
    return report, worker_done, worker_exitcode


def _supervisor_main(conn, entry: Callable, args: tuple, deadline: float,
                     start_method: str) -> None:
    """Persistent session leader/subreaper and bounded IPC forwarding proxy."""
    worker = None
    worker_conn = None
    child_conn = None
    worker_done = False
    worker_exitcode: int | None = None
    worker_eof = False
    exit_sent = False

    def send_supervisor(message: dict, deadline: float | None = None) -> None:
        tagged = dict(message)
        tagged["_origin"] = "supervisor"
        _ipc_send(conn, tagged, deadline)

    def send_worker(message: dict, deadline: float | None = None) -> None:
        # Overwrite, never trust, an origin field supplied by the worker.
        tagged = dict(message)
        tagged["_origin"] = "worker"
        _ipc_send(conn, tagged, deadline)

    def deadline_expired() -> bool:
        if time.monotonic() < deadline:
            return False
        try:
            send_supervisor({"kind": "supervisor_timeout",
                             "error": "persistent supervisor hard timeout"})
        except BaseException:
            pass
        return True

    try:
        os.setsid()
        _linux_child_subreaper()
        send_supervisor({"kind": "supervisor_ready", "pid": os.getpid(),
                         "pgid": os.getpgrp(), "sid": os.getsid(0)}, deadline)
        context = mp.get_context(start_method)
        worker_conn, child_conn = context.Pipe(duplex=True)
        worker = context.Process(
            target=_process_main,
            args=(child_conn, entry, tuple(args), os.getpid()),
            name="sparkos-scheduled-worker", daemon=False)
        worker.start()
        child_conn.close()
        child_conn = None

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                try:
                    send_supervisor({"kind": "supervisor_timeout",
                                     "error": "persistent supervisor hard timeout"})
                except BaseException:
                    pass
                break
            readers = [conn] if worker_eof or worker_conn is None else [conn, worker_conn]
            try:
                readable = select.select(readers, [], [], min(POLL_SECONDS, remaining))[0]
            except (OSError, ValueError):
                break
            if conn in readable:
                try:
                    message = _ipc_recv(conn, deadline)
                except EOFError:
                    # Parent crash/SIGKILL: retain the subreaper long enough to
                    # kill and reap the complete observed tree before exiting.
                    break
                if deadline_expired():
                    break
                if not isinstance(message, dict) or not isinstance(message.get("kind"), str):
                    raise RunIsolationError("некорректная parent supervisor command")
                kind = message["kind"]
                if kind in {"start", "approval_result", "root_result"}:
                    if worker_eof or worker_conn is None:
                        raise RunIsolationError("worker pipe закрыт до parent command")
                    _ipc_send(worker_conn, message, deadline)
                elif kind == "supervisor_exit":
                    break
                else:
                    raise RunIsolationError(f"неизвестная supervisor command: {kind}")
            if worker_conn is not None and not worker_eof and worker_conn in readable:
                try:
                    message = _ipc_recv(worker_conn, deadline)
                except EOFError:
                    worker_eof = True
                    try:
                        worker_conn.close()
                    except BaseException:
                        pass
                else:
                    if deadline_expired():
                        break
                    # Ordering is significant: result/error is forwarded before
                    # the later worker_exit notification generated below.
                    send_worker(message, deadline)
            worker_done, worker_exitcode = _reap_children(
                worker, worker_done, worker_exitcode)
            if worker_eof and worker_done and not exit_sent:
                send_supervisor({"kind": "worker_exit", "pid": worker.pid,
                                 "exitcode": worker_exitcode}, deadline)
                exit_sent = True
    except IPCTimeoutError as exc:
        try:
            if time.monotonic() >= deadline:
                send_supervisor({"kind": "supervisor_timeout",
                                 "error": "persistent supervisor hard timeout"})
            else:
                send_supervisor({"kind": "supervisor_error", "error":
                                 f"{type(exc).__name__}: {exc}"[:_MAX_ERROR_CHARS]})
        except BaseException:
            pass
    except BaseException as exc:
        try:
            send_supervisor({"kind": "supervisor_error", "error":
                             f"{type(exc).__name__}: {exc}"[:_MAX_ERROR_CHARS]})
        except BaseException:
            pass
    finally:
        report, worker_done, worker_exitcode = _cleanup_supervisor_tree(
            worker, worker_done, worker_exitcode)
        try:
            send_supervisor(report)
        except BaseException:
            pass
        for connection in (worker_conn, child_conn, conn):
            try:
                if connection is not None:
                    connection.close()
            except BaseException:
                pass


def _valid_supervisor_stopped(message: Any, supervisor_pid: int,
                              supervisor_start_time: int | None) -> bool:
    """Accept cleanup proof only from the authenticated supervisor control path."""
    return bool(
        isinstance(message, dict)
        and message.get("kind") == "supervisor_stopped"
        and type(message.get("pid")) is int
        and message.get("pid") == supervisor_pid
        and message.get("_origin") == "supervisor"
        and type(supervisor_start_time) is int
        and type(message.get("start_time")) is int
        and message.get("start_time") == supervisor_start_time)


def supervise(entry: Callable, args: tuple = (), *, timeout: float,
              cancel: Callable[[], bool] | None = None,
              heartbeat: Callable[[dict], Any] | None = None,
              approval: Callable[[dict], Any] | None = None,
              root: Callable[[dict], Any] | None = None,
              on_ready: Callable[[dict], Any] | None = None,
              start_method: str = "spawn") -> Supervision:
    """Run entry under a hard deadline and a persistent Linux subreaper.

    The direct child is a dedicated supervisor/session leader.  It spawns the
    actual worker in the same process group and remains alive after worker exit
    so orphaned descendants cannot reparent to init unnoticed.  Production uses
    spawn at both levels; explicit fork is only the synthetic mock transport.
    """
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        return Supervision("error", error="некорректный timeout isolation")
    if not math.isfinite(timeout) or timeout <= 0:
        return Supervision("error", error="timeout isolation должен быть положительным")
    if not sys.platform.startswith("linux") or os.name != "posix":
        return Supervision("error", error="hard process isolation поддерживается только на Linux")

    deadline = time.monotonic() + timeout
    process = None
    parent_conn = None
    child_conn = None
    tree: _ProcessTree | None = None
    supervisor_pid: int | None = None
    supervisor_start_time: int | None = None
    pid: int | None = None
    worker_start_time: int | None = None
    supervisor_ready = False
    group_ready = False
    final: tuple[str, Any, str] | None = None
    last_heartbeat = time.monotonic()

    def supervisor_alive() -> bool:
        if process is None:
            return False
        try:
            return bool(process.is_alive())
        except (OSError, ValueError):
            return True

    def join_supervisor(timeout: float) -> bool:
        if process is None:
            return True
        try:
            process.join(max(0.0, timeout))
            return True
        except (OSError, ValueError, AssertionError):
            return False

    def force_supervisor_kill() -> bool:
        if process is None or supervisor_pid is None:
            return False
        expected = (tree.root_identity.start_time
                    if tree is not None and tree.root_identity is not None else None)
        return _signal_tree(process, signal.SIGKILL, expected_start_time=expected)

    def wait_stopped(timeout: float) -> dict | None:
        # A post-exec start fault can happen before supervisor_ready.  Cleanup
        # has already observed the root through /proc, so use that independent
        # parent identity rather than requiring a handshake that never ran.
        expected_start = supervisor_start_time
        if (type(expected_start) is not int and tree is not None
                and tree.root_identity is not None
                and tree.root_identity.pid == supervisor_pid):
            expected_start = tree.root_identity.start_time
        end = time.monotonic() + max(0.0, timeout)
        while parent_conn is not None:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return None
            try:
                if not parent_conn.poll(min(POLL_SECONDS, remaining)):
                    if not supervisor_alive():
                        return None
                    continue
                message = _ipc_recv(parent_conn, end)
            except BaseException:
                return None
            if _valid_supervisor_stopped(
                    message, supervisor_pid, expected_start):
                return message
        return None

    def cleanup(reason: str, value: Any, error: str, *, graceful: bool) -> Supervision:
        nonlocal parent_conn
        cleanup_deadline = time.monotonic() + max(
            0.0, (TERM_GRACE_SECONDS if graceful else 0.0) + KILL_GRACE_SECONDS)

        def remaining() -> float:
            return max(0.0, cleanup_deadline - time.monotonic())

        tree_ok = True
        group_ok = True
        cleanup_fault = ""
        stopped: dict | None = None
        supervisor_exited = False
        nonroot_exited = False
        group_exited = False
        zombie_pids: tuple[int, ...] = ()
        zombies_complete = True

        if process is None:
            complete_cleanup = True
        elif supervisor_pid is None:
            try:
                complete_cleanup = not bool(process.is_alive())
            except (OSError, ValueError):
                complete_cleanup = False
            _close_process(process)
        else:
            try:
                if tree is not None:
                    tree.observe()
                    tree_ok = not tree.unknown and tree_ok
                    if graceful:
                        tree_ok = tree.signal(signal.SIGTERM, exclude_root=True) and tree_ok
                        tree.wait_exit(min(TERM_GRACE_SECONDS, remaining()),
                                       exclude_root=True)
                    # Stop non-root creators before the final snapshot/kill.
                    # The persistent root remains alive to adopt and reap.
                    tree_ok = tree.freeze(cleanup_deadline, exclude_root=True) and tree_ok
                    tree_ok = tree.signal(signal.SIGKILL, exclude_root=True) and tree_ok

                if supervisor_alive() and parent_conn is not None:
                    try:
                        _ipc_send(parent_conn, {"kind": "supervisor_exit"},
                                  cleanup_deadline)
                    except BaseException:
                        group_ok = False
                stopped = wait_stopped(remaining())
                group_ok = join_supervisor(remaining()) and group_ok
                supervisor_exited = not supervisor_alive()
                if not supervisor_exited:
                    group_ok = force_supervisor_kill() and group_ok
                    group_ok = join_supervisor(remaining()) and group_ok
                    supervisor_exited = not supervisor_alive()

                if tree is not None:
                    nonroot_exited = tree.wait_exit(remaining(), exclude_root=True)
                else:
                    nonroot_exited = False
                group_exited = (_wait_group_exit(supervisor_pid, remaining())
                                if supervisor_exited else False)
                if tree is not None:
                    # The parent cannot reap these children itself.  Recheck
                    # after supervisor join so a zombie left at supervisor exit
                    # cannot be hidden by execution-oriented wait_exit().  Do
                    # not rediscover ancestry after root exit: a numeric PID may
                    # already have been reused; existing identities plus the
                    # complete snapshot and stopped report are sufficient here.
                    zombie_pids, zombies_complete = _observed_zombies(tree)
                    if not zombies_complete:
                        tree.unknown = True
                else:
                    zombies_complete = False
                raw_zombies = (stopped.get("zombie_pids", ())
                               if stopped is not None else ())
                if not isinstance(raw_zombies, (list, tuple)):
                    zombies_complete = False
                    raw_zombies = ()
                try:
                    reported_zombies = tuple(
                        int(item) for item in raw_zombies[:20]
                        if isinstance(item, int) and item > 0)
                except (TypeError, ValueError, OverflowError):
                    zombies_complete = False
                    reported_zombies = ()
                zombie_pids = tuple(sorted(set(zombie_pids + reported_zombies))[:20])
                stopped_ok = bool(
                    stopped is not None
                    and stopped.get("cleanup_complete") is True
                    and not stopped.get("error")
                    and not stopped.get("zombie_pids"))
                # IPC send success is not a cleanup proof.  The supervisor may
                # already have exited after its own timeout report, making a
                # final supervisor_exit send fail with EPIPE even though all
                # actual process waits and its stopped report are clean.
                complete_cleanup = bool(
                    supervisor_exited and nonroot_exited and group_exited
                    and stopped_ok and tree_ok and tree is not None
                    and not tree.unknown and not tree.escape_detected
                    and not stopped.get("escape_detected")
                    and zombies_complete and not zombie_pids)
                if supervisor_exited:
                    _close_process(process)
            except BaseException as exc:
                complete_cleanup = False
                cleanup_fault = f"cleanup exception: {type(exc).__name__}: {exc}"[:500]
                supervisor_exited = not supervisor_alive()
                nonroot_exited = False
                group_exited = False
                # An IPC or procfs fault must not bypass the final direct kill.
                try:
                    if tree is not None:
                        tree.signal(signal.SIGKILL, exclude_root=True)
                except BaseException:
                    pass
                try:
                    force_supervisor_kill()
                except BaseException:
                    pass
                try:
                    join_supervisor(KILL_GRACE_SECONDS)
                except BaseException:
                    pass

        escape = bool((tree is not None and tree.escape_detected)
                      or (stopped is not None and stopped.get("escape_detected")))
        unknown = bool(tree is not None and tree.unknown)
        survivor_list = list(tree.last_survivors if tree is not None else ())
        if stopped is not None:
            raw_survivors = stopped.get("survivor_pids")
            if isinstance(raw_survivors, (list, tuple)):
                survivor_list.extend(int(item) for item in raw_survivors[:20]
                                     if isinstance(item, int) and item > 0)
        survivors = tuple(sorted(set(survivor_list))[:20])
        details = [error] if error else []
        if cleanup_fault:
            details.append(cleanup_fault)
        if escape:
            details.append("worker descendant escaped its process group/session; result rejected")
        if unknown:
            details.append("process-tree state is unknown; cleanup cannot be certified")
        if zombie_pids:
            details.append("unreaped zombie pids: " + ",".join(map(str, zombie_pids)))
        if stopped is None and process is not None and supervisor_pid is not None:
            details.append("persistent supervisor did not confirm bounded cleanup")
        elif stopped is not None and stopped.get("error"):
            details.append(str(stopped.get("error"))[:500])
        if not group_ok and not complete_cleanup:
            # EPIPE/join noise is suppressed only after the origin- and
            # start-time-checked stopped report plus every independent process
            # wait proves complete cleanup.  Any real containment gap retains
            # the direct-kill/IPC diagnostic.
            details.append("supervisor IPC/direct-kill path reported an error")
        if process is not None and supervisor_pid is not None and not supervisor_exited:
            details.append("persistent supervisor exit was not confirmed")
        if process is not None and supervisor_pid is not None and not nonroot_exited:
            details.append("worker descendant exit was not confirmed")
        if process is not None and supervisor_pid is not None and not group_exited:
            details.append("supervisor process-group exit was not confirmed")
        if (stopped is not None and not stopped.get("cleanup_complete")
                and not stopped.get("error")):
            details.append("supervisor local cleanup was not confirmed")
        if survivors:
            details.append("surviving worker pids: " + ",".join(map(str, survivors)))
        if not complete_cleanup and not details:
            details.append("worker cleanup was not confirmed")
        detail = "; ".join(details)[:_MAX_ERROR_CHARS]
        result_reason = reason if graceful or complete_cleanup else "error"
        try:
            if parent_conn is not None:
                parent_conn.close()
        except BaseException:
            pass
        parent_conn = None
        if tree is not None:
            tree.close()
        return Supervision(
            result_reason, value=value if complete_cleanup else None,
            error=detail, pid=pid, cleanup_complete=complete_cleanup,
            escape_detected=escape, cleanup_error=detail,
            survivor_pids=survivors, supervisor_pid=supervisor_pid)

    def stop(reason: str, error: str = "") -> Supervision:
        return cleanup(reason, None, error, graceful=True)

    def complete(final_value: tuple[str, Any, str]) -> Supervision:
        reason, value, error = final_value
        return cleanup(reason, value, error, graceful=False)

    def ordered_identities() -> list[_ProcIdentity]:
        if tree is None:
            return []
        values = list(tree.targets.values())
        values.sort(key=lambda item: (item.pid != pid, item.depth, item.pid))
        return values

    def beat(info: dict | None = None) -> None:
        nonlocal last_heartbeat
        if heartbeat is None or not group_ready:
            return
        now = time.monotonic()
        if now - last_heartbeat < HEARTBEAT_SECONDS:
            return
        payload = dict(info or {})
        payload.setdefault("phase", "agent")
        # Every security-relevant identity field is parent-authoritative.
        payload["pid"] = pid
        payload["worker_start_time"] = worker_start_time
        payload["supervisor_pid"] = supervisor_pid
        payload["supervisor_start_time"] = supervisor_start_time
        if tree is not None:
            payload["worker_processes"] = [
                {"pid": identity.pid, "start_time": identity.start_time}
                for identity in ordered_identities()[:MAX_TRACKED_PROCESSES]
            ]
            payload["worker_processes_truncated"] = (
                tree.truncated or len(tree.targets) > MAX_TRACKED_PROCESSES)
            payload["escape_detected"] = tree.escape_detected
        heartbeat(payload)
        last_heartbeat = now

    def handle(message: Any) -> tuple[str, Any, str] | None:
        nonlocal supervisor_ready, group_ready, pid, worker_start_time
        nonlocal supervisor_start_time, final, last_heartbeat
        if not isinstance(message, dict) or not isinstance(message.get("kind"), str):
            raise RunIsolationError("некорректное IPC-сообщение supervisor")
        kind = message["kind"]
        origin = message.get("_origin")
        expected_origins = {
            "supervisor_ready": {"supervisor"},
            "ready": {"worker"},
            "startup_error": {"worker"},
            "supervisor_error": {"supervisor"},
            "worker_exit": {"supervisor"},
            "progress": {"worker"},
            "approval": {"worker"},
            "root": {"worker"},
            "result": {"worker"},
            "error": {"worker"},
        }
        if origin not in {"supervisor", "worker"} or (
                kind in expected_origins and origin not in expected_origins[kind]):
            raise RunIsolationError("некорректный IPC message origin")
        if kind == "supervisor_ready":
            if supervisor_ready or message.get("pid") != supervisor_pid:
                raise RunIsolationError("некорректный supervisor ready handshake")
            if message.get("pgid") != supervisor_pid or message.get("sid") != supervisor_pid:
                raise RunIsolationError("supervisor не стал лидером session/process group")
            if tree is None:
                raise RunIsolationError("supervisor process tree недоступен")
            tree.observe()
            if tree.unknown or tree.root_identity is None:
                raise RunIsolationError("невозможно подтвердить supervisor identity через /proc")
            supervisor_start_time = tree.root_identity.start_time
            supervisor_ready = True
            return None
        if kind == "ready":
            if not supervisor_ready or group_ready:
                raise RunIsolationError("worker ready вне supervisor handshake")
            worker_pid = message.get("pid")
            if (not isinstance(worker_pid, int) or worker_pid <= 0
                    or worker_pid == supervisor_pid
                    or message.get("supervisor_pid") != supervisor_pid
                    or message.get("pgid") != supervisor_pid
                    or message.get("sid") != supervisor_pid):
                raise RunIsolationError("worker не находится в supervisor process group/session")
            pid = worker_pid
            if tree is None:
                raise RunIsolationError("worker process tree недоступен")
            tree.armed = True
            tree.observe()
            identity = tree.targets.get(pid)
            if (tree.unknown or tree.escape_detected or identity is None
                    or tree.root_identity is None):
                raise RunIsolationError("невозможно подтвердить worker process identity через /proc")
            worker_start_time = identity.start_time
            supervisor_start_time = tree.root_identity.start_time
            ready_info = {
                "pid": pid, "start_time": worker_start_time,
                "pgid": supervisor_pid, "sid": supervisor_pid,
                "supervisor_pid": supervisor_pid,
                "supervisor_start_time": supervisor_start_time,
                "worker_processes": [
                    {"pid": item.pid, "start_time": item.start_time}
                    for item in ordered_identities()[:MAX_TRACKED_PROCESSES]
                ],
                "worker_processes_truncated": tree.truncated,
                "escape_detected": tree.escape_detected,
            }
            if on_ready is not None:
                on_ready(ready_info)
            # Entry remains paused until durable registration has succeeded.
            _ipc_send(parent_conn, {"kind": "start"}, deadline)
            group_ready = True
            last_heartbeat = 0.0
            beat()
            return None
        if kind in {"startup_error", "supervisor_error"}:
            raise RunIsolationError(str(message.get("error") or "ошибка запуска worker"))
        if kind == "supervisor_stopped":
            raise RunIsolationError("supervisor вышел вне authorized cleanup")
        if kind == "worker_exit":
            if not group_ready or message.get("pid") != pid:
                raise RunIsolationError("некорректный worker_exit identity")
            return ("worker_exit", message.get("exitcode"), "")
        if final is not None:
            raise RunIsolationError("worker отправил данные после final result")
        if not group_ready:
            raise RunIsolationError("worker отправил данные до ready handshake")
        if kind == "progress":
            beat(message)
            return None
        if kind == "approval":
            if approval is None:
                raise RunIsolationError("worker запросил approval без parent callback")
            # Origin is transport metadata, not part of the application DTO.
            # Strip only our authenticated tag; every worker-supplied extra
            # field remains visible to the strict parent callback.
            callback_message = {key: value for key, value in message.items()
                                if key != "_origin"}
            response = approval(callback_message)
            _ipc_send(parent_conn, {"kind": "approval_result", "result": response},
                      deadline)
            return None
        if kind == "root":
            if root is None:
                raise RunIsolationError("worker запросил root broker без parent callback")
            callback_message = {key: value for key, value in message.items()
                                if key != "_origin"}
            response = root(callback_message)
            _ipc_send(parent_conn, {
                "kind": "root_result",
                "approval_id": callback_message.get("approval_id"),
                "result": response,
            }, deadline)
            return None
        if kind == "result":
            return ("completed", message.get("value"), "")
        if kind == "error":
            detail = str(message.get("error") or "ошибка worker")
            trace = str(message.get("traceback") or "")
            return ("error", None, (detail + (("\n" + trace[-500:]) if trace else ""))[:_MAX_ERROR_CHARS])
        raise RunIsolationError(f"неизвестный тип IPC-сообщения: {kind}")

    try:
        if cancel is not None:
            try:
                if cancel():
                    return Supervision("cancelled")
            except BaseException as exc:
                return Supervision("error", error=f"ошибка проверки отмены: {exc}"[:_MAX_ERROR_CHARS])
        try:
            context = mp.get_context(start_method)
            parent_conn, child_conn = context.Pipe(duplex=True)
            process = context.Process(
                target=_supervisor_main,
                args=(child_conn, entry, tuple(args), deadline, start_method),
                name="sparkos-run-supervisor", daemon=False)
            process.start()
            supervisor_pid = process.pid
            if supervisor_pid is not None:
                tree = _ProcessTree(supervisor_pid)
        except BaseException as exc:
            # start() may raise after the OS child already exists.  Preserve
            # that identity before cleanup instead of treating it as no process.
            if process is not None and supervisor_pid is None:
                try:
                    supervisor_pid = process.pid
                except BaseException:
                    supervisor_pid = None
                if supervisor_pid is not None and tree is None:
                    tree = _ProcessTree(supervisor_pid)
            return stop("error", f"не удалось запустить isolated run: {exc}"[:_MAX_ERROR_CHARS])
        try:
            child_conn.close()
        except BaseException:
            pass
        child_conn = None

        while True:
            now = time.monotonic()
            if cancel is not None:
                try:
                    if cancel():
                        return stop("cancelled")
                except BaseException as exc:
                    return stop("error", f"ошибка проверки отмены: {exc}")
            remaining = deadline - now
            if remaining <= 0:
                return stop("timeout", f"превышен hard timeout {timeout:g} сек")
            beat()
            if group_ready and supervisor_alive() and tree is not None:
                tree.observe()
                if tree.unknown:
                    return stop("error", "невозможно проверить worker process tree через /proc")
                if tree.escape_detected:
                    return stop("error", "worker descendant escaped process group/session")
            if not supervisor_alive():
                return stop("error", "persistent supervisor вышел до authorized cleanup")
            try:
                readable = parent_conn.poll(min(POLL_SECONDS, remaining))
            except (OSError, ValueError) as exc:
                return stop("error", f"ошибка ожидания IPC: {exc}")
            if not readable:
                continue
            try:
                message = _ipc_recv(parent_conn, deadline)
            except IPCTimeoutError as exc:
                if time.monotonic() >= deadline:
                    return stop("timeout", f"превышен hard timeout {timeout:g} сек")
                return stop("error", f"ошибка чтения IPC: {exc}")
            except EOFError:
                return stop("error", "supervisor IPC закрыт неожиданно")
            except (OSError, ValueError) as exc:
                return stop("error", f"ошибка чтения IPC: {exc}")
            if (time.monotonic() >= deadline
                    and not (isinstance(message, dict)
                             and message.get("kind") == "supervisor_timeout"
                             and message.get("_origin") == "supervisor")):
                return stop("timeout", f"превышен hard timeout {timeout:g} сек")
            if (isinstance(message, dict)
                    and message.get("kind") == "supervisor_timeout"
                    and message.get("_origin") == "supervisor"):
                return stop("timeout", str(message.get("error")
                                           or "persistent supervisor hard timeout"))
            try:
                produced = handle(message)
            except IPCTimeoutError as exc:
                if time.monotonic() >= deadline:
                    return stop("timeout", f"превышен hard timeout {timeout:g} сек")
                return stop("error", str(exc))
            except BaseException as exc:
                return stop("error", str(exc))
            if produced is not None:
                if produced[0] == "worker_exit":
                    if final is not None:
                        return complete(final)
                    return stop("error", f"worker вышел без result (exitcode={produced[1]})")
                final = produced
    except IPCTimeoutError as exc:
        if time.monotonic() >= deadline:
            return stop("timeout", f"превышен hard timeout {timeout:g} сек")
        return stop("error", f"внутренняя ошибка supervisor: {exc}")
    except BaseException as exc:
        try:
            return stop("error", f"внутренняя ошибка supervisor: {exc}")
        except BaseException as cleanup_exc:
            return Supervision(
                "error", error=(f"внутренняя ошибка supervisor: {exc}; "
                                f"cleanup error: {cleanup_exc}")[:_MAX_ERROR_CHARS],
                pid=pid, cleanup_complete=False,
                escape_detected=bool(tree is not None and tree.escape_detected),
                cleanup_error="supervisor cleanup raised; worker state is unknown",
                survivor_pids=(tree.last_survivors[:20] if tree is not None else ()),
                supervisor_pid=supervisor_pid)
    finally:
        # Last-resort containment only when normal cleanup did not finish.
        if parent_conn is not None and process is not None and supervisor_pid is not None:
            try:
                if tree is not None:
                    tree.signal(signal.SIGKILL, exclude_root=True)
                force_supervisor_kill()
                process.join(KILL_GRACE_SECONDS)
            except BaseException:
                pass
        for connection in (parent_conn, child_conn):
            try:
                if connection is not None:
                    connection.close()
            except BaseException:
                pass
        if tree is not None:
            tree.close()
