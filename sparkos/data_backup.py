"""Full user-data backup and offline restore for SparkOS.

The archive is an uncompressed POSIX tar with an embedded manifest and a
SHA-256 sidecar. It is intentionally unencrypted. Export to an external path
must be explicitly confirmed by the caller on every operation.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import pwd
import secrets
import shutil
import stat
import sys
import tarfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from . import config

FORMAT = "sparkos-home-backup-v1"
MAX_ENTRIES = 200_000
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
COPY_BLOCK = 1024 * 1024


class BackupError(RuntimeError):
    """Expected, user-facing backup/restore failure."""


@dataclass
class Entry:
    rel: str
    kind: str
    mode: int
    size: int
    mtime_ns: int
    dev: int
    ino: int
    ctime_ns: int
    link_target: str = ""
    sha256: str = ""

    def signature(self) -> tuple:
        return (self.rel, self.kind, self.mode, self.size, self.mtime_ns,
                self.dev, self.ino, self.ctime_ns, self.link_target)

    def manifest(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "path": self.rel, "type": self.kind, "mode": self.mode,
            "size": self.size, "mtime_ns": self.mtime_ns,
        }
        if self.kind == "file":
            row["sha256"] = self.sha256
        elif self.kind == "symlink":
            row["link_target"] = self.link_target
        return row


class _HashingReader:
    def __init__(self, fp: BinaryIO):
        self.fp = fp
        self.digest = hashlib.sha256()
        self.count = 0

    def read(self, size: int = -1) -> bytes:
        data = self.fp.read(size)
        self.digest.update(data)
        self.count += len(data)
        return data


def _absolute_path(value: str | Path) -> Path:
    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raise BackupError("Нужен абсолютный путь.")
    if ".." in raw.parts:
        raise BackupError("Компонент '..' в пути запрещён.")
    return Path(os.path.normpath(str(raw)))


def _check_no_symlink_components(path: Path, *, allow_missing: bool = False) -> None:
    cursor = Path("/")
    for part in path.parts[1:]:
        cursor = cursor / part
        try:
            st = os.lstat(cursor)
        except FileNotFoundError:
            if allow_missing:
                continue
            raise BackupError(f"Путь не найден: {cursor}")
        except OSError as exc:
            raise BackupError(f"Не удалось проверить путь {cursor}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise BackupError(f"Symlink в пути запрещён: {cursor}")


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _check_safe_directory_chain(path: Path) -> None:
    cursor = Path("/")
    for part in path.parts[1:]:
        cursor = cursor / part
        try:
            st = os.lstat(cursor)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise BackupError(f"Не удалось проверить родительский каталог {cursor}: {exc}") from exc
        if not stat.S_ISDIR(st.st_mode):
            raise BackupError(f"Компонент пути не является каталогом: {cursor}")
        if (stat.S_IMODE(st.st_mode) & 0o022
                and not (st.st_uid == 0 and st.st_mode & stat.S_ISVTX)):
            raise BackupError(f"Небезопасный доступ на запись к родительскому каталогу: {cursor}")


def _secure_mkdir(path: Path) -> None:
    """Create local backup destination without following symlinks."""
    path = _absolute_path(path)
    _check_no_symlink_components(path, allow_missing=True)
    _check_safe_directory_chain(path.parent)
    missing: list[Path] = []
    cursor = path
    while not cursor.exists():
        missing.append(cursor)
        cursor = cursor.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        _check_no_symlink_components(directory)
        st = os.lstat(directory)
        if not stat.S_ISDIR(st.st_mode):
            raise BackupError(f"Это не каталог: {directory}")
        if st.st_uid == os.geteuid():
            os.chmod(directory, 0o700)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise BackupError("Локальный каталог backup должен принадлежать текущему пользователю.")
    os.chmod(path, 0o700)
    _check_safe_directory_chain(path)
    if not os.access(path, os.W_OK | os.X_OK):
        raise BackupError(f"Нет прав записи в {path}.")


def _source_root() -> Path:
    if os.geteuid() == 0:
        raise BackupError(
            "Запустите sparkos-backup от учётной записи SparkOS без sudo: у root другой HOME/lock-path, "
            "и команда может выбрать не тот SPARKOS_HOME."
        )
    root = _absolute_path(config.DATA_DIR)
    _check_no_symlink_components(root)
    _check_safe_directory_chain(root.parent)
    st = os.lstat(root)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise BackupError("SPARKOS_HOME должен быть обычным каталогом текущего пользователя.")
    if stat.S_IMODE(st.st_mode) & 0o022:
        raise BackupError("SPARKOS_HOME доступен на запись группе/остальным; сначала исправьте права.")
    return root


def _safe_rel(value: str) -> str:
    if (not isinstance(value, str) or not value or "\x00" in value or "\\" in value
            or value.startswith("/") or value.endswith("/") or "//" in value):
        raise BackupError("Недопустимый путь внутри архива.")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise BackupError(f"Небезопасный путь внутри архива: {value!r}")
    return "/".join(parts)


def _validate_link(rel: str, target: str) -> None:
    if not target or "\x00" in target or os.path.isabs(target) or "\\" in target:
        raise BackupError(f"Symlink должен быть относительным и оставаться внутри SPARKOS_HOME: {rel}")
    stack = list(PurePosixPath(rel).parent.parts)
    for part in PurePosixPath(target).parts:
        if part in {"", "."}:
            continue
        if part == "..":
            if not stack:
                raise BackupError(f"Symlink выходит за SPARKOS_HOME: {rel} -> {target}")
            stack.pop()
        else:
            stack.append(part)


def _entry_for(path: Path, root: Path) -> Entry:
    rel = _safe_rel(path.relative_to(root).as_posix())
    st = os.lstat(path)
    mode = stat.S_IMODE(st.st_mode)
    if st.st_mode & 0o7000:
        raise BackupError(f"Файл с SUID/SGID/sticky-битом не копируется: {rel}")
    if stat.S_ISDIR(st.st_mode):
        return Entry(rel, "dir", mode, 0, st.st_mtime_ns, st.st_dev, st.st_ino,
                     st.st_ctime_ns)
    if stat.S_ISREG(st.st_mode):
        return Entry(rel, "file", mode, st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino,
                     st.st_ctime_ns)
    if stat.S_ISLNK(st.st_mode):
        target = os.readlink(path)
        _validate_link(rel, target)
        return Entry(rel, "symlink", mode, 0, st.st_mtime_ns, st.st_dev, st.st_ino,
                     st.st_ctime_ns, target)
    raise BackupError(f"Неподдерживаемый специальный файл в SPARKOS_HOME: {rel}")


def _inventory(root: Path) -> list[Entry]:
    entries: list[Entry] = []

    def onerror(exc: OSError) -> None:
        raise BackupError(f"Не удалось просканировать SPARKOS_HOME: {exc}")

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False,
                                                 onerror=onerror):
        base = Path(dirpath)
        dirnames.sort()
        filenames.sort()
        for name in list(dirnames):
            item = base / name
            entry = _entry_for(item, root)
            entries.append(entry)
            if len(entries) > MAX_ENTRIES:
                raise BackupError(f"Слишком много объектов (лимит {MAX_ENTRIES}).")
            if entry.kind != "dir":
                dirnames.remove(name)
        for name in filenames:
            entries.append(_entry_for(base / name, root))
            if len(entries) > MAX_ENTRIES:
                raise BackupError(f"Слишком много объектов (лимит {MAX_ENTRIES}).")
    entries.sort(key=lambda item: item.rel)
    if len(entries) > MAX_ENTRIES:
        raise BackupError(f"Слишком много объектов (лимит {MAX_ENTRIES}).")
    return entries


def _root_metadata(root: Path) -> dict[str, int]:
    st = os.lstat(root)
    return {"mode": stat.S_IMODE(st.st_mode) & 0o777, "mtime_ns": st.st_mtime_ns}


def _root_signature(root: Path) -> tuple[int, ...]:
    st = os.lstat(root)
    return (st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid,
            st.st_mtime_ns, st.st_ctime_ns)


def _same_inventory(before: list[Entry], after: list[Entry]) -> bool:
    return ([x.signature() for x in before] == [x.signature() for x in after])


def _mtime_matches(value: float, expected_ns: int) -> bool:
    try:
        return abs(float(value) - expected_ns / 1_000_000_000) <= 0.000001
    except (TypeError, ValueError, OverflowError):
        return False


def _tarinfo(name: str, entry: Entry) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.mode = entry.mode & 0o777
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.mtime = entry.mtime_ns / 1_000_000_000
    if entry.kind == "dir":
        info.type = tarfile.DIRTYPE
        info.size = 0
    elif entry.kind == "symlink":
        info.type = tarfile.SYMTYPE
        info.linkname = entry.link_target
        info.size = 0
    else:
        info.type = tarfile.REGTYPE
        info.size = entry.size
    return info


def _open_regular_beneath(root: Path, rel: str) -> int:
    """Open a file relative to a pinned root without following any symlink."""
    parts = _safe_rel(rel).split("/")
    directory_flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                       | getattr(os, "O_NOFOLLOW", 0))
    root_fd = os.open(root, directory_flags)
    current_fd = root_fd
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, directory_flags, dir_fd=current_fd)
            if current_fd != root_fd:
                os.close(current_fd)
            current_fd = next_fd
        return os.open(parts[-1], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                       | getattr(os, "O_NONBLOCK", 0), dir_fd=current_fd)
    finally:
        if current_fd != root_fd:
            os.close(current_fd)
        os.close(root_fd)


def _read_file_stable(root: Path, expected: Entry) -> tuple[int, os.stat_result]:
    fd = _open_regular_beneath(root, expected.rel)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_dev != expected.dev
                or st.st_ino != expected.ino
                or stat.S_IMODE(st.st_mode) != expected.mode
                or st.st_size != expected.size or st.st_mtime_ns != expected.mtime_ns
                or st.st_ctime_ns != expected.ctime_ns):
            raise BackupError(f"Файл изменился перед чтением backup: {expected.rel}")
        return fd, st
    except Exception:
        os.close(fd)
        raise


def _stat_signature(st: os.stat_result) -> tuple[int, ...]:
    return (st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid,
            st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _sha256_fd(fd: int) -> tuple[str, int]:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise BackupError("Ожидался обычный файл.")
    h = hashlib.sha256()
    size = 0
    offset = 0
    while True:
        if hasattr(os, "pread"):
            chunk = os.pread(fd, COPY_BLOCK, offset)
        else:
            current = os.lseek(fd, 0, os.SEEK_CUR)
            os.lseek(fd, offset, os.SEEK_SET)
            chunk = os.read(fd, COPY_BLOCK)
            os.lseek(fd, current, os.SEEK_SET)
        if not chunk:
            break
        h.update(chunk)
        size += len(chunk)
        offset += len(chunk)
    return h.hexdigest(), size


def _sha256_file(path: Path) -> tuple[str, int]:
    _check_no_symlink_components(path)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0))
    try:
        before = os.fstat(fd)
        digest, size = _sha256_fd(fd)
        after = os.fstat(fd)
        if _stat_signature(before) != _stat_signature(after):
            raise BackupError(f"Файл изменился во время проверки: {path}")
        return digest, size
    finally:
        os.close(fd)


def _renameat2(source: Path, destination: Path, flags: int) -> None:
    if source.parent != destination.parent:
        raise BackupError("Атомарная операция требует один каталог назначения.")
    dir_fd = os.open(source.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is None:
            raise BackupError("Ядро/библиотека не поддерживает безопасный renameat2.")
        renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p,
                              ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        renameat2.restype = ctypes.c_int
        rc = renameat2(dir_fd, os.fsencode(source.name), dir_fd,
                       os.fsencode(destination.name), flags)
        if rc != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(destination))
    except OSError as exc:
        raise BackupError(f"Атомарная операция с {destination} не выполнена: {exc}") from exc
    finally:
        os.close(dir_fd)


def _rename_dir_noreplace(source: Path, destination: Path) -> None:
    """Move a directory without replacing any existing destination."""
    _renameat2(source, destination, 1)  # RENAME_NOREPLACE


def _rename_exchange(left: Path, right: Path) -> None:
    """Atomically exchange two same-filesystem directory entries."""
    _renameat2(left, right, 2)  # RENAME_EXCHANGE


def _copy_publish_noreplace(source_name: str, destination_name: str,
                            dir_fd: int) -> None:
    """Portable no-clobber fallback for filesystems without RENAME_NOREPLACE."""
    source_fd = os.open(source_name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                        | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd)
    destination_fd: int | None = None
    destination_created = False
    try:
        before = os.fstat(source_fd)
        if not stat.S_ISREG(before.st_mode):
            raise BackupError("Публикуемый временный объект должен быть обычным файлом.")
        fs = os.fstatvfs(dir_fd)
        available = fs.f_bavail * fs.f_frsize
        if available < before.st_size:
            raise BackupError(
                "Filesystem не поддерживает RENAME_NOREPLACE, а для безопасной "
                "публикации временного архива не хватает дополнительного места."
            )
        destination_fd = os.open(
            destination_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            stat.S_IMODE(before.st_mode), dir_fd=dir_fd,
        )
        destination_created = True
        os.fchmod(destination_fd, stat.S_IMODE(before.st_mode))
        total = 0
        while True:
            chunk = os.read(source_fd, COPY_BLOCK)
            if not chunk:
                break
            total += len(chunk)
            view = memoryview(chunk)
            while view:
                written = os.write(destination_fd, view)
                if written <= 0:
                    raise OSError("короткая запись при безопасной публикации")
                view = view[written:]
        after = os.fstat(source_fd)
        if total != before.st_size or _stat_signature(before) != _stat_signature(after):
            raise BackupError("Временный файл изменился во время публикации.")
        os.fsync(destination_fd)
        os.close(destination_fd)
        destination_fd = None
    except Exception:
        if destination_fd is not None:
            os.close(destination_fd)
        if destination_created:
            try:
                os.unlink(destination_name, dir_fd=dir_fd)
            except OSError:
                pass
        raise
    finally:
        os.close(source_fd)
    try:
        os.unlink(source_name, dir_fd=dir_fd)
    except OSError:
        try:
            os.unlink(destination_name, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def _rename_noreplace(source: Path, destination: Path) -> None:
    """Publish a same-directory file without replacing an existing target."""
    if source.parent != destination.parent:
        raise BackupError("Атомарная публикация требует один каталог назначения.")
    dir_fd = os.open(source.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is not None:
            renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p,
                                  ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
            renameat2.restype = ctypes.c_int
            rc = renameat2(dir_fd, os.fsencode(source.name), dir_fd,
                           os.fsencode(destination.name), 1)  # RENAME_NOREPLACE
            if rc == 0:
                return
            error = ctypes.get_errno()
            if error not in {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP}:
                raise OSError(error, os.strerror(error), str(destination))
        _copy_publish_noreplace(source.name, destination.name, dir_fd)
    except FileExistsError as exc:
        raise BackupError(f"Файл назначения уже существует: {destination}") from exc
    except OSError as exc:
        raise BackupError(f"Не удалось безопасно опубликовать {destination}: {exc}") from exc
    finally:
        os.close(dir_fd)


def _write_text_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                 getattr(os, "O_NOFOLLOW", 0), 0o600)
    published = False
    success = False
    try:
        os.fchmod(fd, 0o600)
        payload = text.encode("utf-8")
        view = memoryview(payload)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise OSError("короткая запись sidecar")
            view = view[n:]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        _rename_noreplace(tmp, path)
        published = True
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                         | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        success = True
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if published and not success:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _make_archive(root: Path, destination: Path) -> tuple[Path, str, dict[str, Any]]:
    initial_root = _root_metadata(root)
    initial_root_signature = _root_signature(root)
    entries = _inventory(root)
    total_bytes = sum(e.size for e in entries if e.kind == "file")
    free = shutil.disk_usage(destination).free
    if free < total_bytes + 32 * 1024 * 1024:
        raise BackupError(
            f"Недостаточно места: нужно примерно {total_bytes + 32 * 1024 * 1024} байт, "
            f"свободно {free}."
        )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_name = f"sparkos-home-{stamp}-{uuid.uuid4().hex[:12]}.tar"
    final = destination / archive_name
    tmp = destination / f".{archive_name}.partial-{secrets.token_hex(6)}"
    if final.exists() or final.is_symlink():
        raise BackupError("Коллизия имени архива; повторите создание.")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                 getattr(os, "O_NOFOLLOW", 0), 0o600)
    published = False
    sidecar_written = False
    sidecar = Path(str(final) + ".sha256")
    try:
        with os.fdopen(fd, "w+b", closefd=True) as output:
            with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as archive:
                root_info = tarfile.TarInfo("home")
                root_info.type = tarfile.DIRTYPE
                root_info.mode = initial_root["mode"]
                root_info.uid = 0
                root_info.gid = 0
                root_info.mtime = initial_root["mtime_ns"] / 1_000_000_000
                archive.addfile(root_info)
                for entry in entries:
                    name = "home/" + entry.rel
                    info = _tarinfo(name, entry)
                    if entry.kind == "file":
                        file_fd, before = _read_file_stable(root, entry)
                        with os.fdopen(file_fd, "rb", closefd=True) as source:
                            reader = _HashingReader(source)
                            archive.addfile(info, reader)
                            after = os.fstat(source.fileno())
                        if _stat_signature(before) != _stat_signature(after):
                            raise BackupError(f"Файл изменился во время backup: {entry.rel}")
                        if reader.count != entry.size:
                            raise BackupError(f"Размер изменился во время backup: {entry.rel}")
                        entry.sha256 = reader.digest.hexdigest()
                    else:
                        archive.addfile(info)
                manifest = {
                    "format": FORMAT,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "encrypted": False,
                    "root": initial_root,
                    "total_bytes": total_bytes,
                    "entry_count": len(entries),
                    "entries": [entry.manifest() for entry in entries],
                }
                manifest_data = (json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                            separators=(",", ":")) + "\n").encode("utf-8")
                if len(manifest_data) > MAX_MANIFEST_BYTES:
                    raise BackupError("Manifest больше допустимого лимита.")
                info = tarfile.TarInfo("manifest.json")
                info.size = len(manifest_data)
                info.mode = 0o600
                info.uid = 0
                info.gid = 0
                info.mtime = time.time()
                import io
                archive.addfile(info, io.BytesIO(manifest_data))
            output.flush()
            os.fsync(output.fileno())
        if (not _same_inventory(entries, _inventory(root))
                or initial_root_signature != _root_signature(root)
                or initial_root != _root_metadata(root)):
            raise BackupError("SPARKOS_HOME изменился во время backup; архив удалён, повторите позже.")
        digest, size = _sha256_file(tmp)
        _rename_noreplace(tmp, final)
        published = True
        dir_fd = os.open(destination, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                         | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        _write_text_atomic(sidecar, f"{digest}  {final.name}\n")
        sidecar_written = True
        verified = verify_backup(final)
        if verified["sha256"] != digest or verified["size"] != size:
            raise BackupError("Проверка созданного локального архива не совпала.")
        return final, digest, {"size": size, "entry_count": len(entries), "total_bytes": total_bytes}
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if sidecar_written:
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass
        if published:
            try:
                final.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _state_root(root: Path) -> Path:
    root = _absolute_path(root)
    # Use the account database home, not HOME/XDG_STATE_HOME: systemd's
    # session and a TTY backup command must always lock the same inode even
    # when their inherited environment differs.
    home = _absolute_path(pwd.getpwuid(os.geteuid()).pw_dir)
    candidates = (home / ".local" / "state" / "sparkos",
                  home / ".cache" / "sparkos")
    for candidate in candidates:
        try:
            candidate = _absolute_path(candidate)
            if _inside(candidate, root):
                continue
            _secure_mkdir(candidate)
            return candidate
        except (BackupError, OSError):
            continue
    raise BackupError("Не найдено приватное состояние вне SPARKOS_HOME для backup.")


def _local_backup_dir(root: Path) -> Path:
    destination = _state_root(root) / "backups"
    _secure_mkdir(destination)
    return destination


def _acquire_operation_lock(local_backup_dir: Path) -> int:
    lock_path = local_backup_dir.parent / ".operation.lock"
    fd: int | None = None
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT |
                     getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                or st.st_nlink != 1):
            raise BackupError("Файл блокировки backup имеет неверный тип, владельца или hardlink.")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError as exc:
        if fd is not None:
            os.close(fd)
        raise BackupError("Другой backup/restore уже выполняется; дождитесь его завершения.") from exc
    except Exception as exc:
        if fd is not None:
            os.close(fd)
        if isinstance(exc, BackupError):
            raise
        raise BackupError(f"Не удалось получить блокировку backup: {exc}") from exc


def _acquire_server_guard(root: Path) -> int:
    state = _state_root(root)
    lock_path = state / ".operation.lock"
    fd: int | None = None
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT |
                     getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                or st.st_nlink != 1):
            raise BackupError("Файл блокировки SparkOS имеет неверный тип, владельца или hardlink.")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_SH)
        return fd
    except Exception as exc:
        if fd is not None:
            os.close(fd)
        if isinstance(exc, BackupError):
            raise
        raise BackupError(f"Не удалось заблокировать состояние SparkOS: {exc}") from exc


def _release_operation_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _external_dir(value: str, root: Path, local_backup_dir: Path) -> Path:
    destination = _absolute_path(value)
    _check_no_symlink_components(destination)
    _check_safe_directory_chain(destination.parent)
    if not destination.is_dir() or not os.access(destination, os.W_OK | os.X_OK):
        raise BackupError("Внешняя папка должна существовать и быть доступна для записи.")
    if _inside(destination, root):
        raise BackupError("Внешний backup нельзя сохранять внутри SPARKOS_HOME.")
    destination_dev = os.stat(destination).st_dev
    if destination_dev in {os.stat(root).st_dev, os.stat(local_backup_dir).st_dev}:
        raise BackupError("Указанный путь на том же filesystem, что SPARKOS_HOME или локальная копия.")
    return destination


def _copy_verified(source: Path, destination_dir: Path, expected_sha: str) -> Path:
    dest = destination_dir / source.name
    sidecar = Path(str(dest) + ".sha256")
    if dest.exists() or dest.is_symlink() or sidecar.exists() or sidecar.is_symlink():
        raise BackupError(f"Файл уже существует на внешнем носителе: {dest.name}")
    tmp = destination_dir / f".{source.name}.partial-{secrets.token_hex(6)}"
    source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                        | getattr(os, "O_NONBLOCK", 0))
    try:
        source_before = os.fstat(source_fd)
        if not stat.S_ISREG(source_before.st_mode):
            raise BackupError("Локальный backup перед копированием не является обычным файлом.")
        if shutil.disk_usage(destination_dir).free < source_before.st_size:
            raise BackupError("На внешнем носителе недостаточно места для полной копии архива.")
        output_fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                            getattr(os, "O_NOFOLLOW", 0), 0o600)
    except Exception:
        os.close(source_fd)
        raise
    h = hashlib.sha256()
    published = False
    sidecar_written = False
    try:
        with os.fdopen(output_fd, "wb", closefd=True) as output:
            with os.fdopen(source_fd, "rb", closefd=True) as input_file:
                while True:
                    chunk = input_file.read(COPY_BLOCK)
                    if not chunk:
                        break
                    output.write(chunk)
                    h.update(chunk)
                output.flush()
                os.fsync(output.fileno())
                source_after = os.fstat(input_file.fileno())
        if (_stat_signature(source_before) != _stat_signature(source_after)
                or h.hexdigest() != expected_sha):
            raise BackupError("Локальный архив изменился или SHA-256 не совпал при копировании.")
        _rename_noreplace(tmp, dest)
        published = True
        copied_sha, copied_size = _sha256_file(dest)
        source_sha, source_size = _sha256_file(source)
        if (copied_sha != expected_sha or source_sha != expected_sha
                or copied_size != source_size):
            raise BackupError("Внешняя копия не прошла повторное чтение и SHA-256.")
        _write_text_atomic(sidecar, f"{expected_sha}  {dest.name}\n")
        sidecar_written = True
        if _archive_sidecar(dest) != expected_sha:
            raise BackupError("Sidecar внешней копии не совпадает с ожидаемым SHA-256.")
        dir_fd = os.open(destination_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                         | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return dest
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if published:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
        if sidecar_written:
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def create_full_backup(external_dir: str = "", confirm_unencrypted: bool = False) -> dict[str, Any]:
    """Create a full backup while SparkOS is stopped.

    The caller must obtain a fresh human confirmation before setting
    confirm_unencrypted=True. This decision is never persisted here.
    """
    root = _source_root()
    if _data_writer_is_running():
        raise BackupError(
            "Backup не запущен: перейдите в Ctrl+Alt+F2, выполните `sudo systemctl stop "
            "sparkos-session.service sparkos-model.service sparkos-setup.service`, "
            "затем снова запустите `sparkos-backup create`. "
            "Это останавливает писателей SPARKOS_HOME."
        )
    external: Path | None = None
    if external_dir and not confirm_unencrypted:
        raise BackupError(
            "Экспорт не запущен: копия незашифрована и может содержать ключи, "
            "чаты и личные файлы. Покажите предупреждение и получите отдельное подтверждение."
        )
    local = _local_backup_dir(root)
    if external_dir:
        external = _external_dir(external_dir, root, local)
    lock_fd = _acquire_operation_lock(local)
    try:
        # Recheck after acquiring the cross-process operation lock. Current
        # SparkOS server/model writers hold a shared lock for their lifetime.
        if _data_writer_is_running():
            raise BackupError("Сервер SparkOS или загрузчик данных запустился параллельно; backup отменён.")
        archive, digest, summary = _make_archive(root, local)
        result: dict[str, Any] = {
            "ok": True, "local_archive": str(archive), "sha256": digest,
            "encrypted": False, **summary,
        }
        if external is not None:
            try:
                external_copy = _copy_verified(archive, external, digest)
                result["external_archive"] = str(external_copy)
                result["warning"] = (
                    "Внешняя копия НЕ ЗАШИФРОВАНА; её может прочитать любой, у кого есть доступ к носителю."
                )
            except Exception as exc:
                result["ok"] = False
                result["external_error"] = str(exc)
                result["warning"] = "Локальная копия готова; внешняя копия не прошла проверку."
        return result
    finally:
        _release_operation_lock(lock_fd)


def _archive_sidecar(path: Path) -> str:
    sidecar = Path(str(path) + ".sha256")
    _check_no_symlink_components(sidecar)
    try:
        fd = os.open(sidecar, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0))
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_size > 512:
                raise BackupError("SHA-256 sidecar повреждён или имеет неверный тип.")
            chunks: list[bytes] = []
            total = 0
            while total <= 512:
                chunk = os.read(fd, 513 - total)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b"".join(chunks)
            after = os.fstat(fd)
            if (_stat_signature(before) != _stat_signature(after)
                    or total != before.st_size or total > 512):
                raise BackupError("SHA-256 sidecar изменился во время чтения.")
        finally:
            os.close(fd)
        text = raw.decode("ascii")
    except OSError as exc:
        raise BackupError(f"Не удалось прочитать SHA-256 sidecar: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise BackupError("SHA-256 sidecar не является ASCII.") from exc
    if text.endswith("\n"):
        text = text[:-1]
    if "\n" in text or "\r" in text:
        raise BackupError("Некорректный SHA-256 sidecar.")
    digest, separator, filename = text.partition("  ")
    if (not separator or filename != path.name or len(digest) != 64
            or any(ch not in "0123456789abcdefABCDEF" for ch in digest)):
        raise BackupError("Некорректный SHA-256 sidecar.")
    return digest.lower()


def _member_rel(name: str) -> tuple[str, bool]:
    if name in {"home", "home/"}:
        return "", True
    if not name.startswith("home/"):
        raise BackupError(f"Неожиданный путь в tar: {name!r}")
    rel = name[5:]
    # tar may spell a directory with one trailing slash; accept only that
    # canonical form, never trim arbitrary separators or dot components.
    if rel.endswith("/"):
        rel = rel[:-1]
    return _safe_rel(rel), False


def _entry_map(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if manifest.get("format") != FORMAT or manifest.get("encrypted") is not False:
        raise BackupError("Неподдерживаемый формат или неизвестный статус шифрования.")
    entries = manifest.get("entries")
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        raise BackupError("Некорректный список объектов в manifest.")
    mapped: dict[str, dict[str, Any]] = {}
    total = 0
    for row in entries:
        if not isinstance(row, dict):
            raise BackupError("Некорректная запись в manifest.")
        rel = _safe_rel(row.get("path"))
        kind = row.get("type")
        mode = row.get("mode")
        size = row.get("size")
        mtime_ns = row.get("mtime_ns")
        if rel in mapped or kind not in {"file", "dir", "symlink"}:
            raise BackupError("Повторный путь или неизвестный тип в manifest.")
        if (type(mode) is not int or mode < 0 or mode & ~0o777
                or mode & 0o7000 or type(size) is not int or size < 0
                or type(mtime_ns) is not int):
            raise BackupError(f"Некорректные метаданные в manifest: {rel}")
        if kind == "file":
            digest = row.get("sha256")
            if (not isinstance(digest, str) or len(digest) != 64
                    or any(ch not in "0123456789abcdef" for ch in digest)):
                raise BackupError(f"Некорректный SHA-256 файла в manifest: {rel}")
            total += size
        elif kind == "dir":
            if size != 0:
                raise BackupError(f"Размер каталога в manifest не нулевой: {rel}")
        else:
            target = row.get("link_target")
            if not isinstance(target, str) or size != 0:
                raise BackupError(f"Некорректный symlink в manifest: {rel}")
            _validate_link(rel, target)
        mapped[rel] = row
    if (type(manifest.get("entry_count")) is not int
            or manifest.get("entry_count") != len(mapped)
            or type(manifest.get("total_bytes")) is not int
            or manifest.get("total_bytes") != total):
        raise BackupError("Счётчики manifest не совпадают с его содержимым.")
    for rel in mapped:
        parent = PurePosixPath(rel).parent
        while parent.as_posix() not in {".", ""}:
            parent_rel = parent.as_posix()
            parent_entry = mapped.get(parent_rel)
            if not parent_entry or parent_entry.get("type") != "dir":
                raise BackupError(f"Родительский каталог отсутствует или не является каталогом: {rel}")
            parent = parent.parent
    return mapped


def _verify_archive_fd(fd: int, archive_path: Path) -> dict[str, Any]:
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode):
        raise BackupError("Backup должен быть обычным tar-файлом.")
    expected_archive_sha = _archive_sidecar(archive_path)
    actual_sha, archive_size = _sha256_fd(fd)
    if archive_size != before.st_size:
        raise BackupError("Размер архива изменился во время чтения.")
    if actual_sha != expected_archive_sha:
        raise BackupError("SHA-256 архива не совпадает с sidecar; восстановление запрещено.")

    try:
        with os.fdopen(os.dup(fd), "rb") as archive_file:
            archive_file.seek(0)
            with tarfile.open(fileobj=archive_file, mode="r:") as archive:
                members: list[tarfile.TarInfo] = []
                for member in archive:
                    members.append(member)
                    if len(members) > MAX_ENTRIES + 2:
                        raise BackupError("В архиве слишком много объектов.")
                manifest_member = None
                root_member = None
                seen: set[str] = set()
                for member in members:
                    if member.name == "manifest.json":
                        if manifest_member is not None or not member.isfile():
                            raise BackupError("В архиве должен быть ровно один обычный manifest.json.")
                        if member.size > MAX_MANIFEST_BYTES:
                            raise BackupError("Manifest слишком велик.")
                        manifest_member = member
                        continue
                    rel, is_root = _member_rel(member.name)
                    key = "" if is_root else rel
                    if key in seen:
                        raise BackupError(f"В архиве повторяется путь: {member.name}")
                    seen.add(key)
                    if is_root:
                        if not member.isdir() or member.size != 0:
                            raise BackupError("Корень home в архиве не является каталогом.")
                        root_member = member
                if manifest_member is None or root_member is None:
                    raise BackupError("В архиве отсутствует home/ или manifest.json.")
                raw = archive.extractfile(manifest_member)
                if raw is None:
                    raise BackupError("Manifest невозможно прочитать.")
                manifest_data = raw.read(MAX_MANIFEST_BYTES + 1)
                if len(manifest_data) > MAX_MANIFEST_BYTES:
                    raise BackupError("Manifest слишком велик.")
                manifest = json.loads(manifest_data.decode("utf-8"))
                if not isinstance(manifest, dict):
                    raise BackupError("Manifest должен быть JSON-объектом.")
                mapped = _entry_map(manifest)
                if seen != {""} | set(mapped):
                    raise BackupError("Список путей в tar не совпадает с manifest.")
                root_meta = manifest.get("root")
                if (not isinstance(root_meta, dict)
                        or type(root_meta.get("mode")) is not int
                        or root_meta["mode"] < 0 or root_meta["mode"] & ~0o777
                        or type(root_meta.get("mtime_ns")) is not int
                        or root_meta["mode"] != stat.S_IMODE(root_member.mode)
                        or not _mtime_matches(root_member.mtime, root_meta["mtime_ns"])):
                    raise BackupError("Метаданные корня home не совпадают с manifest.")
                for member in members:
                    if member.name in {"manifest.json", "home", "home/"}:
                        continue
                    rel, _ = _member_rel(member.name)
                    row = mapped.get(rel)
                    if row is None:
                        raise BackupError(f"В tar есть незаявленный объект: {rel}")
                    if stat.S_IMODE(member.mode) != row["mode"]:
                        raise BackupError(f"Режим объекта не совпадает с manifest: {rel}")
                    if not _mtime_matches(member.mtime, row["mtime_ns"]):
                        raise BackupError(f"Время объекта не совпадает с manifest: {rel}")
                    kind = row["type"]
                    if kind == "dir":
                        if not member.isdir() or member.size != 0:
                            raise BackupError(f"Тип объекта не совпадает с manifest: {rel}")
                    elif kind == "symlink":
                        if not member.issym() or member.linkname != row.get("link_target"):
                            raise BackupError(f"Symlink не совпадает с manifest: {rel}")
                        _validate_link(rel, member.linkname)
                    else:
                        if (member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE}
                                or member.size != row["size"]):
                            raise BackupError(f"Файл не совпадает с manifest: {rel}")
                        stream = archive.extractfile(member)
                        if stream is None:
                            raise BackupError(f"Не удалось прочитать файл: {rel}")
                        digest = hashlib.sha256()
                        count = 0
                        while True:
                            chunk = stream.read(COPY_BLOCK)
                            if not chunk:
                                break
                            digest.update(chunk)
                            count += len(chunk)
                        if count != row["size"] or digest.hexdigest() != row["sha256"]:
                            raise BackupError(f"Содержимое файла не совпадает с manifest: {rel}")
        after = os.fstat(fd)
        if _stat_signature(before) != _stat_signature(after):
            raise BackupError("Архив изменился во время проверки.")
        return {
            "ok": True, "archive": str(archive_path), "sha256": actual_sha,
            "size": archive_size, "entry_count": len(mapped),
            "total_bytes": manifest["total_bytes"],
            "created_at": manifest.get("created_at"), "encrypted": False,
            "_manifest": manifest, "_mapped": mapped,
            "_source_signature": _stat_signature(before),
        }
    except BackupError:
        raise
    except (tarfile.TarError, OSError, json.JSONDecodeError,
            UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
        raise BackupError(f"Архив повреждён или не читается: {exc}") from exc


def verify_backup(path: str | Path) -> dict[str, Any]:
    archive_path = _absolute_path(path)
    _check_no_symlink_components(archive_path)
    try:
        fd = os.open(archive_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise BackupError(f"Не удалось открыть backup: {exc}") from exc
    try:
        result = _verify_archive_fd(fd, archive_path)
        return {key: value for key, value in result.items() if not key.startswith("_")}
    finally:
        os.close(fd)


def _data_writer_is_running() -> bool:
    if os.environ.get("SPARKOS_SERVER") == "1":
        return True
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return False
    for item in proc_root.iterdir():
        if not item.name.isdigit() or int(item.name) == os.getpid():
            continue
        try:
            command = (item / "cmdline").read_bytes()
            owner_uid = item.stat().st_uid
        except OSError:
            continue
        # First-boot setup runs as root and writes SPARKOS_HOME before the
        # spark account's server/model writer is started.
        if b"sparkos-oobe" in command:
            return True
        if owner_uid != os.geteuid():
            continue
        if b"sparkos.server" in command:
            return True
        if b"sparkos_launch.py" in command:
            return True
        if b"-m sparkos" in command and b"sparkos.data_backup" not in command:
            return True
    return False


def _mkdir_staging(path: Path) -> None:
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)


def _restore_to_stage(archive_fd: int, stage: Path, mapped: dict[str, dict[str, Any]],
                      root_meta: dict[str, Any]) -> None:
    directories: list[tuple[Path, dict[str, Any]]] = []
    symlinks: list[tuple[Path, dict[str, Any]]] = []
    seen: set[str] = set()
    root_seen = False
    manifest_seen = False
    with os.fdopen(os.dup(archive_fd), "rb") as archive_file:
        archive_file.seek(0)
        with tarfile.open(fileobj=archive_file, mode="r:") as archive:
            member_count = 0
            for member in archive:
                member_count += 1
                if member_count > MAX_ENTRIES + 2:
                    raise BackupError("В архиве слишком много объектов при восстановлении.")
                if member.name == "manifest.json":
                    if manifest_seen or not member.isfile() or member.size > MAX_MANIFEST_BYTES:
                        raise BackupError("Manifest изменился после проверки архива.")
                    manifest_seen = True
                    continue
                rel, is_root = _member_rel(member.name)
                if is_root:
                    if root_seen or not member.isdir() or member.size != 0:
                        raise BackupError("Корень home изменился после проверки архива.")
                    root_seen = True
                    continue
                if rel in seen:
                    raise BackupError(f"Путь повторяется при восстановлении: {rel}")
                seen.add(rel)
                row = mapped.get(rel)
                if row is None or stat.S_IMODE(member.mode) != row["mode"]:
                    raise BackupError(f"Путь или режим изменился после проверки архива: {rel}")
                destination = stage / rel
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if row["type"] == "dir":
                    if not member.isdir() or member.size != 0:
                        raise BackupError(f"Тип каталога изменился после проверки: {rel}")
                    destination.mkdir(exist_ok=True, mode=0o700)
                    directories.append((destination, row))
                elif row["type"] == "symlink":
                    if not member.issym() or member.linkname != row["link_target"]:
                        raise BackupError(f"Symlink изменился после проверки: {rel}")
                    _validate_link(rel, member.linkname)
                    symlinks.append((destination, row))
                else:
                    if (member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE}
                            or member.size != row["size"]):
                        raise BackupError(f"Тип или размер файла изменился после проверки: {rel}")
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise BackupError(f"Не удалось распаковать файл: {rel}")
                    mode = stat.S_IMODE(row["mode"]) & ~0o022
                    if rel in {"config.json", "approvals.json"}:
                        mode = 0o600
                    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                                 getattr(os, "O_NOFOLLOW", 0), 0o600)
                    digest = hashlib.sha256()
                    count = 0
                    try:
                        with os.fdopen(fd, "wb", closefd=True) as output:
                            while True:
                                chunk = stream.read(COPY_BLOCK)
                                if not chunk:
                                    break
                                output.write(chunk)
                                digest.update(chunk)
                                count += len(chunk)
                            output.flush()
                            os.fchmod(output.fileno(), mode)
                            os.utime(destination, ns=(row["mtime_ns"], row["mtime_ns"]))
                            os.fsync(output.fileno())
                    except Exception:
                        try:
                            destination.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
                    if count != row["size"] or digest.hexdigest() != row["sha256"]:
                        raise BackupError(f"Проверка после распаковки не прошла: {rel}")
    if not manifest_seen or not root_seen or seen != set(mapped):
        raise BackupError("Состав tar изменился после проверки; staging удаляется.")

    # Links are created last, after every regular path exists.
    for destination, row in symlinks:
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.symlink(row["link_target"], destination)
        os.utime(destination, ns=(row["mtime_ns"], row["mtime_ns"]),
                 follow_symlinks=False)
    for directory, row in reversed(directories):
        mode = (stat.S_IMODE(row["mode"]) & 0o755) | 0o700
        os.chmod(directory, mode)
        os.utime(directory, ns=(row["mtime_ns"], row["mtime_ns"]))
    root_mode = (stat.S_IMODE(int(root_meta["mode"])) & 0o755) | 0o700
    os.chmod(stage, root_mode)
    os.utime(stage, ns=(int(root_meta["mtime_ns"]), int(root_meta["mtime_ns"])))
    # Persist staged directory entries bottom-up before the rename commit.
    stage_dirs = [stage, *(directory for directory, _ in directories)]
    for directory in sorted(stage_dirs, key=lambda item: len(item.parts), reverse=True):
        dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                         | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def restore_backup(path: str | Path, *, confirmed: bool = False) -> dict[str, Any]:
    """Restore a full archive offline; never replace a live SparkOS session."""
    if not confirmed:
        raise BackupError("Восстановление не выполнено: требуется отдельное подтверждение пользователя.")
    if _data_writer_is_running():
        raise BackupError(
            "Сервер SparkOS или загрузчик данных ещё запущен. В Ctrl+Alt+F2 выполните `sudo systemctl stop "
            "sparkos-session.service sparkos-model.service sparkos-setup.service`, "
            "затем повторите `sparkos-backup restore`."
        )
    archive_path = _absolute_path(path)
    source = _source_root()
    if _inside(archive_path, source):
        raise BackupError("Архив восстановления не должен лежать внутри заменяемого SPARKOS_HOME.")
    local = _local_backup_dir(source)
    lock_fd = _acquire_operation_lock(local)
    archive_fd: int | None = None
    try:
        if _data_writer_is_running():
            raise BackupError("Сервер SparkOS или загрузчик данных запустился параллельно; восстановление отменено.")
        _check_no_symlink_components(archive_path)
        try:
            archive_fd = os.open(archive_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                                 | getattr(os, "O_NONBLOCK", 0))
        except OSError as exc:
            raise BackupError(f"Не удалось открыть backup: {exc}") from exc
        verified = _verify_archive_fd(archive_fd, archive_path)
        manifest = verified["_manifest"]
        mapped = verified["_mapped"]
        source_stat = os.lstat(source)
        source_identity = (source_stat.st_dev, source_stat.st_ino)
        source_parent = source.parent
        _check_no_symlink_components(source_parent)
        if not source_parent.is_dir() or not os.access(source_parent, os.W_OK | os.X_OK):
            raise BackupError("Нет прав на staging рядом с SPARKOS_HOME.")
        needed = int(manifest["total_bytes"]) + 32 * 1024 * 1024
        free = shutil.disk_usage(source_parent).free
        if free < needed:
            raise BackupError(f"Недостаточно места для безопасного restore: нужно {needed}, свободно {free}.")
        stage = source_parent / f".sparkos-restore-{uuid.uuid4().hex}"
        old_path = source_parent / f".sparkos.pre-restore-{uuid.uuid4().hex}"
        if os.path.lexists(old_path):
            raise BackupError("Коллизия имени pre-restore copy; повторите восстановление.")
        _mkdir_staging(stage)
        exchanged = False
        preserve_stage = False
        try:
            _restore_to_stage(archive_fd, stage, mapped, manifest["root"])
            if _stat_signature(os.fstat(archive_fd)) != verified["_source_signature"]:
                raise BackupError("Архив изменился во время восстановления; staging удаляется.")
            if _data_writer_is_running():
                raise BackupError(
                    "Процесс записи запустился во время подготовки restore; commit отменён, "
                    "текущий SPARKOS_HOME не заменён. Остановите службы и повторите операцию."
                )
            # Do not commit over a different directory if SPARKOS_HOME was swapped.
            _check_no_symlink_components(source)
            current = os.lstat(source)
            if (not stat.S_ISDIR(current.st_mode)
                    or (current.st_dev, current.st_ino) != source_identity):
                raise BackupError("SPARKOS_HOME изменился до commit восстановления.")
            # RENAME_EXCHANGE is one atomic operation: the live path is never
            # absent. The old tree first lands at stage, then is moved to a
            # unique pre-restore name without overwriting any existing path.
            _rename_exchange(stage, source)
            exchanged = True
            # Persist the exchange before moving the old tree to its final name.
            # If this fsync fails, keep stage intact so the original tree remains
            # available even if the caller or machine stops immediately.
            try:
                parent_fd = os.open(source_parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                                    | getattr(os, "O_NOFOLLOW", 0))
                try:
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
            except OSError as exc:
                preserve_stage = True
                raise BackupError(
                    f"Atomic exchange выполнен, но fsync родителя не прошёл ({exc}); "
                    f"старое дерево сохранено по адресу {stage}, новое находится по {source}."
                ) from exc
            _rename_dir_noreplace(stage, old_path)
            parent_fd = os.open(source_parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                                | getattr(os, "O_NOFOLLOW", 0))
            try:
                try:
                    os.fsync(parent_fd)
                except OSError as exc:
                    raise BackupError(
                        f"Каталог уже заменён, но fsync после публикации pre-restore copy "
                        f"не прошёл ({exc}); копия сейчас сохранена в {old_path}."
                    ) from exc
            finally:
                os.close(parent_fd)
            return {
                "ok": True, "restored_from": str(archive_path),
                "pre_restore_copy": str(old_path), "sha256": verified["sha256"],
                "entry_count": verified["entry_count"], "total_bytes": verified["total_bytes"],
                "note": "Перезапустите SparkOS после восстановления.",
            }
        except Exception:
            if exchanged and not preserve_stage and os.path.lexists(stage):
                try:
                    # Roll back the exchange if the old tree has not yet been
                    # safely moved to its durable pre-restore name.
                    _rename_exchange(stage, source)
                    parent_fd = os.open(source_parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                                        | getattr(os, "O_NOFOLLOW", 0))
                    try:
                        os.fsync(parent_fd)
                    finally:
                        os.close(parent_fd)
                    exchanged = False
                except Exception as rollback_exc:
                    preserve_stage = True
                    raise BackupError(
                        f"Не удалось завершить или надёжно отменить atomic exchange: {rollback_exc}. "
                        f"Проверьте оба пути: stage={stage}, SPARKOS_HOME={source}; "
                        "не удаляйте их до ручной проверки."
                    ) from rollback_exc
            raise
        finally:
            if os.path.lexists(stage) and not preserve_stage:
                shutil.rmtree(stage, ignore_errors=True)
    finally:
        if archive_fd is not None:
            os.close(archive_fd)
        _release_operation_lock(lock_fd)


def _prompt_exact(prompt: str, expected: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        return input(prompt).strip() == expected
    except (EOFError, KeyboardInterrupt):
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SparkOS full user-data backup/verify/restore")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", help="создать локальную копию и, optionally, внешнюю незашифрованную")
    create.add_argument("--destination", default="", help="смонтированный внешний каталог; нужен ввод UNENCRYPTED")
    verify = sub.add_parser("verify", help="проверить архив, manifest и SHA-256")
    verify.add_argument("archive", help="абсолютный путь к .tar")
    restore = sub.add_parser("restore", help="offline restore; replaces SPARKOS_HOME")
    restore.add_argument("archive")
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            confirmed = False
            if args.destination:
                print("ВНИМАНИЕ: внешний backup НЕ ЗАШИФРОВАН и может содержать API-ключи/токены, чаты, вложения, модели и generated-файлы.")
                confirmed = _prompt_exact("Для продолжения введите UNENCRYPTED: ", "UNENCRYPTED")
                if not confirmed:
                    raise BackupError("Внешний экспорт отменён.")
            result = create_full_backup(args.destination, confirm_unencrypted=confirmed)
        elif args.command == "verify":
            result = verify_backup(args.archive)
        else:
            plan = verify_backup(args.archive)
            print("ПЛАН OFFLINE RESTORE")
            print(f"Архив: {plan['archive']}")
            print(f"Создан: {plan.get('created_at') or 'не указан'}")
            print(f"SHA-256: {plan['sha256']}")
            print(f"Объектов: {plan['entry_count']}; данных файлов: {plan['total_bytes']} байт")
            print(f"Цель: {config.DATA_DIR} (будет заменён весь SPARKOS_HOME)")
            print("Текущее дерево будет сохранено рядом как pre-restore copy.")
            print("Перед подтверждением в Ctrl+Alt+F2 остановите службы записи: sudo systemctl stop sparkos-session.service sparkos-model.service sparkos-setup.service.")
            print("Сам sparkos-backup запускайте от spark без sudo.")
            print("ВНИМАНИЕ: backup НЕ ЗАШИФРОВАН и может содержать ключи/токены, чаты, вложения, модели и generated-файлы.")
            if not _prompt_exact("Для продолжения введите RESTORE: ", "RESTORE"):
                raise BackupError("Restore отменён.")
            result = restore_backup(args.archive, confirmed=True)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok", True) else 2
    except Exception as exc:
        print(f"SparkOS backup: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
