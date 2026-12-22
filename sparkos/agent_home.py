"""WP2 temporary agent home: containment, quotas, safe create/read.

Implements WP2-AGENT-HOME-SCOPE.md §2 (D1 d1-w0-based, D2
d2-authorize-implementation): a dedicated agent home root that is never the
real user home, lexical path containment before any filesystem call,
  operation-time re-checks (no symlink components, O_NOFOLLOW final opens,
  regular-file and single-link verification), per-home quotas that fail
  closed, and safe create/read/write/list/walk primitives (O_EXCL + 0600
  create, atomic overwrite and O_APPEND writes, bounded no-follow reads,
  no-follow directory listings and recursive walks).

Design notes:
- Import-time side effects: none. No product module is imported here; this
  module is standalone (stdlib only) so it can be reviewed and unit-tested
  in isolation before any integration decision.
- Deny by default: any path that does not resolve inside the home root is
  rejected with a machine-readable reason code; quota checks run before
  creation and never partially apply.
- Quota counters: the walk over the home is the source of truth; counters
  are persisted to an internal metadata file with atomic replace after each
  successful mutation (durable record, fail-closed decisions).
- This is synthetic-test-oriented infrastructure, not a security
  certification; real UID/GID, VM, hardware, network, root and production
  controllers remain separate gates (scope §3).
"""
from __future__ import annotations

import json
import os
import stat
import threading
from pathlib import Path, PurePosixPath

__all__ = ["AgentHomeError", "AgentHome"]

_METADATA_NAME = ".agent-home-quota.json"
_METADATA_VERSION = 1
_DEFAULT_MAX_BYTES = 64 * 1024 * 1024        # 64 MiB per home
_DEFAULT_MAX_FILES = 4096                     # regular files per home
_DEFAULT_MAX_FILE_BYTES = 16 * 1024 * 1024    # 16 MiB per file
_READ_CHUNK = 64 * 1024


class AgentHomeError(RuntimeError):
    """Deny with a stable reason code; never partial-applies."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


class AgentHome:
    """Contained view over one temporary agent home directory."""

    def __init__(self, root: Path | str, *,
                 max_bytes: int = _DEFAULT_MAX_BYTES,
                 max_files: int = _DEFAULT_MAX_FILES,
                 max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES) -> None:
        if max_bytes <= 0 or max_files <= 0 or max_file_bytes <= 0:
            raise AgentHomeError("bad_quota_config", "limits must be positive")
        self.max_bytes = max_bytes
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self._lock = threading.Lock()
        raw = Path(root)
        # The root itself must never be a symlink and must live inside the
        # process working area chosen by the caller (fixture base dirs).
        if raw.is_symlink():
            raise AgentHomeError("symlink_denied", "home root is a symlink")
        created = not raw.exists()
        raw.mkdir(parents=True, exist_ok=True, mode=0o700)
        st = raw.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise AgentHomeError("bad_home_root", str(raw))
        if created:
            os.chmod(raw, 0o700)
        self.root = raw.resolve(strict=True)
        self._persist_usage(self._walk_usage())

    # ------------------------------------------------------------------
    # lexical containment
    # ------------------------------------------------------------------
    def _relpath(self, rel: Path | str) -> PurePosixPath:
        """Lexical check: deny absolute, empty, NUL, `..`, backslash tricks."""
        text = os.fspath(rel)
        if not isinstance(text, str) or not text:
            raise AgentHomeError("lexical_denied", "empty path")
        if "\x00" in text or "\n" in text or "\r" in text:
            raise AgentHomeError("lexical_denied", "control byte in path")
        if text.startswith("/") or text.startswith("\\"):
            raise AgentHomeError("lexical_denied", "absolute path")
        if "\\" in text:
            raise AgentHomeError("lexical_denied", "backslash path")
        pure = PurePosixPath(text)
        if any(part in ("..", "") for part in pure.parts):
            raise AgentHomeError("lexical_denied", "parent or empty segment")
        if pure.is_absolute():
            raise AgentHomeError("lexical_denied", "absolute path")
        # os.path.normpath as a second, OS-flavoured lexical gate
        norm = os.path.normpath(text)
        if norm.startswith("/") or norm == ".." or norm.startswith("../"):
            raise AgentHomeError("lexical_denied", f"normalizes outside: {norm}")
        return pure

    def _contained(self, candidate: Path) -> bool:
        try:
            candidate.relative_to(self.root)
        except ValueError:
            return False
        return True

    # ------------------------------------------------------------------
    # operation-time containment
    # ------------------------------------------------------------------
    def _walk_no_symlink_components(self, target: Path) -> None:
        """lstat every component from the home root down; deny symlinks."""
        rel = target.relative_to(self.root)
        current = self.root
        for part in rel.parts:
            current = current / part
            try:
                st = current.lstat()
            except FileNotFoundError:
                return  # absent tail: caller decides (create vs read)
            except OSError as exc:
                raise AgentHomeError("stat_failed", f"{current}: {exc}") from exc
            if stat.S_ISLNK(st.st_mode):
                raise AgentHomeError("symlink_denied", str(rel))

    def resolve_existing(self, rel: Path | str) -> Path:
        """Contained, symlink-free resolution of an EXISTING path."""
        pure = self._relpath(rel)
        target = self.root.joinpath(*pure.parts)
        if not self._contained(target):
            raise AgentHomeError("outside_home", str(pure))
        self._walk_no_symlink_components(target)
        if not target.exists():
            raise AgentHomeError("not_found", str(pure))
        st = target.lstat()
        if stat.S_ISLNK(st.st_mode):
            raise AgentHomeError("symlink_denied", str(pure))
        return target

    def resolve_for_create(self, rel: Path | str) -> Path:
        """Contained resolution for a path that must NOT exist yet."""
        pure = self._relpath(rel)
        target = self.root.joinpath(*pure.parts)
        if not self._contained(target):
            raise AgentHomeError("outside_home", str(pure))
        parent = target.parent
        if not parent.exists():
            raise AgentHomeError("no_parent", str(pure))
        self._walk_no_symlink_components(parent)
        if parent.is_symlink():
            raise AgentHomeError("symlink_denied", str(pure))
        if target.exists() or target.is_symlink():
            raise AgentHomeError("exists", str(pure))
        return target

    # ------------------------------------------------------------------
    # quotas
    # ------------------------------------------------------------------
    def _walk_usage(self) -> tuple[int, int]:
        """Source of truth: regular files only, never following symlinks."""
        total_bytes = 0
        file_count = 0
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames[:] = [d for d in dirnames
                           if not (Path(dirpath) / d).is_symlink()]
            for name in filenames:
                if name == _METADATA_NAME:
                    continue
                path = Path(dirpath) / name
                try:
                    st = path.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    file_count += 1
                    total_bytes += st.st_size
        return total_bytes, file_count

    def _persist_usage(self, usage: tuple[int, int]) -> None:
        total_bytes, file_count = usage
        payload = json.dumps(
            {"version": _METADATA_VERSION, "bytes": total_bytes,
             "files": file_count, "max_bytes": self.max_bytes,
             "max_files": self.max_files, "max_file_bytes": self.max_file_bytes},
            ensure_ascii=False, sort_keys=True) + "\n"
        meta = self.root / _METADATA_NAME
        tmp = self.root / ("." + _METADATA_NAME + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, meta)

    def usage(self) -> dict:
        with self._lock:
            total_bytes, file_count = self._walk_usage()
            self._persist_usage((total_bytes, file_count))
        return {"bytes": total_bytes, "files": file_count,
                "max_bytes": self.max_bytes, "max_files": self.max_files,
                "max_file_bytes": self.max_file_bytes}

    # ------------------------------------------------------------------
    # safe primitives
    # ------------------------------------------------------------------
    def ensure_dir(self, rel: Path | str) -> Path:
        """Create one contained directory (parents must already exist)."""
        with self._lock:
            pure = self._relpath(rel)
            target = self.root.joinpath(*pure.parts)
            if not self._contained(target):
                raise AgentHomeError("outside_home", str(pure))
            parent = target.parent
            if parent != self.root and not parent.exists():
                raise AgentHomeError("no_parent", str(pure))
            if parent != self.root:
                self._walk_no_symlink_components(parent)
            if target.exists():
                if target.is_dir() and not target.is_symlink():
                    return target
                raise AgentHomeError("exists", str(pure))
            try:
                target.mkdir(mode=0o700)
            except OSError as exc:
                raise AgentHomeError("create_failed", str(exc)) from exc
            return target

    def safe_create(self, rel: Path | str, data: bytes) -> dict:
        """O_EXCL + 0600 create; quota-checked before opening; fsynced."""
        if not isinstance(data, (bytes, bytearray)):
            raise AgentHomeError("bad_type", "data must be bytes")
        data = bytes(data)
        if len(data) > self.max_file_bytes:
            raise AgentHomeError("quota_exceeded", "file exceeds max_file_bytes")
        with self._lock:
            target = self.resolve_for_create(rel)
            total_bytes, file_count = self._walk_usage()
            if file_count + 1 > self.max_files:
                self._persist_usage((total_bytes, file_count))
                raise AgentHomeError("quota_exceeded", "max_files")
            if total_bytes + len(data) > self.max_bytes:
                self._persist_usage((total_bytes, file_count))
                raise AgentHomeError("quota_exceeded", "max_bytes")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            try:
                fd = os.open(target, flags, 0o600)
            except FileExistsError as exc:
                raise AgentHomeError("exists", str(target.name)) from exc
            except OSError as exc:
                raise AgentHomeError("create_failed", str(exc)) from exc
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                target.unlink(missing_ok=True)
                raise
            st = target.lstat()
            self._persist_usage((total_bytes + len(data), file_count + 1))
        return {"path": str(target.relative_to(self.root)),
                "bytes": st.st_size, "mode": stat.S_IMODE(st.st_mode)}

    def safe_read(self, rel: Path | str, *, max_bytes: int | None = None) -> bytes:
        """Bounded no-follow read; denies symlinks, hardlinks, non-regulars."""
        limit = self.max_file_bytes if max_bytes is None else max_bytes
        if limit <= 0:
            raise AgentHomeError("bad_type", "max_bytes must be positive")
        with self._lock:
            target = self.resolve_existing(rel)
            flags = os.O_RDONLY | os.O_NOFOLLOW
            try:
                fd = os.open(target, flags)
            except OSError as exc:
                raise AgentHomeError("open_denied", str(exc)) from exc
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise AgentHomeError("not_regular", str(target.name))
                if st.st_nlink > 1:
                    raise AgentHomeError("hardlink_denied", str(target.name))
                if st.st_size > limit:
                    raise AgentHomeError("read_limit",
                                         f"{st.st_size} > {limit}")
                chunks: list[bytes] = []
                read_so_far = 0
                while True:
                    chunk = os.read(fd, min(_READ_CHUNK, limit - read_so_far))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    read_so_far += len(chunk)
                    if read_so_far > limit:
                        raise AgentHomeError("read_limit", str(target.name))
                return b"".join(chunks)
            finally:
                os.close(fd)

    def safe_write(self, rel: Path | str, data: bytes, *,
                   append: bool = False) -> dict:
        """Create, atomic overwrite, or append inside the home; fail-closed.

        Overwrite goes through tmp + os.replace (a target swapped to a
        symlink between check and replace is itself replaced, never
        followed); append opens O_APPEND|O_NOFOLLOW on a verified regular
        single-link file. Quotas use the walk as source of truth and are
        checked before any open; the home metadata file is reserved and
        cannot be written through this call.
        """
        if not isinstance(data, (bytes, bytearray)):
            raise AgentHomeError("bad_type", "data must be bytes")
        data = bytes(data)
        with self._lock:
            pure = self._relpath(rel)
            if len(pure.parts) == 1 and pure.parts[0] == _METADATA_NAME:
                raise AgentHomeError("reserved_metadata", str(pure))
            target = self.root.joinpath(*pure.parts)
            if not self._contained(target):
                raise AgentHomeError("outside_home", str(pure))
            parent = target.parent
            if not parent.exists():
                raise AgentHomeError("no_parent", str(pure))
            self._walk_no_symlink_components(parent)
            try:
                st0 = target.lstat()
            except FileNotFoundError:
                st0 = None
            except OSError as exc:
                raise AgentHomeError("stat_failed", str(exc)) from exc
            old_size = 0
            existed = False
            if st0 is not None:
                if stat.S_ISLNK(st0.st_mode):
                    raise AgentHomeError("symlink_denied", str(pure))
                if not stat.S_ISREG(st0.st_mode):
                    raise AgentHomeError("not_regular", str(target.name))
                if st0.st_nlink > 1:
                    raise AgentHomeError("hardlink_denied", str(target.name))
                existed = True
                old_size = st0.st_size
            if append and not existed:
                raise AgentHomeError("not_found", str(pure))
            final_size = (old_size + len(data)) if append else len(data)
            if final_size > self.max_file_bytes:
                raise AgentHomeError("quota_exceeded", "file exceeds max_file_bytes")
            total_bytes, file_count = self._walk_usage()
            if existed:
                projected_total = total_bytes - old_size + final_size
                projected_count = file_count
            else:
                projected_total = total_bytes + len(data)
                projected_count = file_count + 1
            if projected_count > self.max_files:
                self._persist_usage((total_bytes, file_count))
                raise AgentHomeError("quota_exceeded", "max_files")
            if projected_total > self.max_bytes:
                self._persist_usage((total_bytes, file_count))
                raise AgentHomeError("quota_exceeded", "max_bytes")
            if append:
                try:
                    fd = os.open(target,
                                 os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
                except OSError as exc:
                    raise AgentHomeError("open_denied", str(exc)) from exc
                try:
                    with os.fdopen(fd, "ab") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                except OSError as exc:
                    raise AgentHomeError("write_failed", str(exc)) from exc
                op = "append"
            elif existed:
                tmp = parent / (f".{target.name}.wp2tmp-" + os.urandom(6).hex())
                try:
                    fd = os.open(tmp,
                                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600)
                except OSError as exc:
                    raise AgentHomeError("create_failed", str(exc)) from exc
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(tmp, target)
                except BaseException:
                    tmp.unlink(missing_ok=True)
                    raise
                op = "overwrite"
            else:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                try:
                    fd = os.open(target, flags, 0o600)
                except FileExistsError as exc:
                    raise AgentHomeError("exists", str(target.name)) from exc
                except OSError as exc:
                    raise AgentHomeError("create_failed", str(exc)) from exc
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                except BaseException:
                    target.unlink(missing_ok=True)
                    raise
                op = "create"
            st = target.lstat()
            self._persist_usage((projected_total, projected_count))
        return {"path": str(target.relative_to(self.root)),
                "bytes": st.st_size, "mode": stat.S_IMODE(st.st_mode), "op": op}

    def safe_list(self, rel: Path | str = ".") -> list[dict]:
        """No-follow directory listing inside the home; never follows links."""
        with self._lock:
            target = self.resolve_existing(rel)
            try:
                st = target.lstat()
            except OSError as exc:
                raise AgentHomeError("stat_failed", str(exc)) from exc
            if stat.S_ISLNK(st.st_mode):
                raise AgentHomeError("symlink_denied", str(rel))
            if not stat.S_ISDIR(st.st_mode):
                raise AgentHomeError("not_a_dir", str(rel))
            rows: list[dict] = []
            try:
                with os.scandir(target) as iterator:
                    for entry in iterator:
                        try:
                            est = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        rows.append({
                            "name": entry.name,
                            "dir": stat.S_ISDIR(est.st_mode),
                            "symlink": stat.S_ISLNK(est.st_mode),
                            "size": est.st_size,
                        })
            except OSError as exc:
                raise AgentHomeError("list_failed", str(exc)) from exc
        rows.sort(key=lambda row: (not row["dir"], row["name"].lower()))
        return rows

    def safe_walk(self, *, skip_names: tuple[str, ...] = (),
                  skip_prefixes: tuple[str, ...] = (),
                  max_entries: int = 100_000) -> list[dict]:
        """Recursive no-follow file enumeration inside the home.

        Symlinked directories are never traversed (and symlinked files are
        not reported); directory names in ``skip_names`` are not descended
        into (caller-supplied product policy, e.g. .git), nor names starting
        with any of ``skip_prefixes`` (e.g. .Trash). The walk fails closed
        with ``walk_limit`` beyond ``max_entries``.
        """
        rows: list[dict] = []
        with self._lock:
            queue: list[tuple[Path, str]] = [(self.root, "")]
            while queue:
                current, rel_dir = queue.pop()
                try:
                    with os.scandir(current) as iterator:
                        for entry in iterator:
                            try:
                                est = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if stat.S_ISLNK(est.st_mode):
                                continue  # never follow, never report
                            rel = f"{rel_dir}{entry.name}" if rel_dir else entry.name
                            if stat.S_ISDIR(est.st_mode):
                                skip = (entry.name in skip_names
                                        or any(entry.name.startswith(p)
                                               for p in skip_prefixes))
                                if not skip:
                                    queue.append((Path(entry.path), rel + "/"))
                            elif stat.S_ISREG(est.st_mode):
                                if not rel_dir and entry.name == _METADATA_NAME:
                                    continue  # internal counters, never listed
                                if len(rows) >= max_entries:
                                    raise AgentHomeError(
                                        "walk_limit",
                                        f"more than {max_entries} files")
                                rows.append({"rel": rel, "name": entry.name,
                                             "size": est.st_size})
                except OSError as exc:
                    raise AgentHomeError("list_failed", str(exc)) from exc
        rows.sort(key=lambda row: row["rel"])
        return rows
