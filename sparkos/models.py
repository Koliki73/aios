"""
SparkOS — менеджер моделей: каталог, загрузка с прогрессом, отмена, удаление,
пользовательские .gguf-файлы и подбор под железо.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import shutil
import stat
import struct
import threading
import time
import uuid
from pathlib import Path

import requests

from . import config

_progress: dict[str, dict] = {}      # download_id -> {..., "_stop": Event}
_lock = threading.Lock()


def _model_root() -> Path:
    config.ensure_dirs()
    return config.MODELS_DIR.resolve(strict=True)


def _safe_model_filename(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 255:
        raise ValueError("некорректное имя модели")
    if (value in {".", ".."} or value != Path(value).name
            or "/" in value or "\\" in value or "\x00" in value
            or any(ord(char) < 32 for char in value)
            or not value.lower().endswith(".gguf")
            or not re.fullmatch(r"[\w][\w.-]*", value, re.UNICODE)):
        raise ValueError("имя модели должно быть обычным .gguf basename")
    return value


def _model_path_in_root(filename: str, *, must_exist: bool = False) -> Path:
    name = _safe_model_filename(filename)
    root = _model_root()
    candidate = root / name
    if candidate.is_symlink():
        raise ValueError("symlink модели запрещён")
    resolved = candidate.resolve(strict=must_exist)
    if resolved.parent != root or resolved.name != name:
        raise ValueError("путь модели выходит за MODELS_DIR")
    if must_exist:
        st = resolved.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("модель должна быть обычным файлом без hardlink")
    return resolved


def _file_for(model_id: str) -> Path:
    if not isinstance(model_id, str) or model_id not in config.MODEL_REGISTRY:
        raise ValueError("Неизвестная модель")
    url = config.MODEL_REGISTRY[model_id]["url"]
    return _model_path_in_root(url.rsplit("/", 1)[-1])


def publish_new_file(temp: Path, destination: Path) -> None:
    """Publish a complete temporary inode without replacing an existing name.

    ``os.replace`` is atomic but *does* clobber, so a check-then-replace race
    between two imports/uploads could overwrite the other request's model.
    A hard link is an atomic create-if-absent operation on the target Linux
    filesystems; unlinking the temporary name afterwards leaves one link and
    makes the complete inode visible under its final name.  There is deliberately
    no insecure fallback to ``os.replace`` when no-clobber cannot be provided.
    """
    temp = Path(temp)
    destination = Path(destination)
    if temp.parent.resolve(strict=True) != destination.parent.resolve(strict=True):
        raise ValueError("temporary и final model file должны быть в одном каталоге")
    st = temp.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or temp.is_symlink():
        raise ValueError("небезопасный temporary model file")
    # link(2), unlike rename(2), fails with EEXIST rather than replacing the
    # destination.  follow_symlinks=False also avoids following a source link.
    os.link(temp, destination, follow_symlinks=False)
    try:
        temp.unlink()
    except Exception:
        # Do not remove a directory entry another actor may have replaced.
        # Normally this branch is only an unusual filesystem/ permission error.
        try:
            current = destination.lstat()
            if (current.st_dev, current.st_ino) == (st.st_dev, st.st_ino):
                destination.unlink()
        except OSError:
            pass
        raise


# ── МОДЕЛИ ИЗ НЕСКОЛЬКИХ ФАЙЛОВ ─────────────────────────────────────────────
# Большие модели публикуют шардами: «...-00001-of-00002.gguf» и
# «...-00002-of-00002.gguf». llama.cpp умеет их склеивать, но ему надо дать
# ПЕРВЫЙ файл — остальные он найдёт сам по имени.
#
# ── ПОЧЕМУ ЭТО ВАЖНО ──────────────────────────────────────────────────────
# Владелец 12.12.2026 спросил про Qwen4-35B-A3B: она идёт именно шардами
# (23 МБ таблиц + веса). Без этой поддержки SparkOS видела бы два разных
# «файла модели» и не смогла бы загрузить ни один.
_SHARD = re.compile(r"^(?P<stem>.+)-(?P<idx>\d{5})-of-(?P<total>\d{5})\.gguf$", re.I)


def _shard_info(path: Path) -> dict | None:
    match = _SHARD.match(path.name)
    if not match:
        return None
    info = {"stem": match.group("stem"), "idx": int(match.group("idx")),
            "total": int(match.group("total"))}
    if not (1 <= info["idx"] <= info["total"] <= 64) or not info["stem"]:
        raise ValueError("некорректный номер или количество GGUF-шардов")
    # Validate the complete generated basename, not only the suffix.
    _safe_model_filename(path.name)
    return info


def shard_group(path: Path) -> list[Path]:
    """Return existing direct, regular shard files; never follow links."""
    path = Path(path)
    info = _shard_info(path)
    if not info:
        _safe_model_filename(path.name)
        return [path]
    parent = path.parent.resolve(strict=True)
    out = []
    for index in range(1, info["total"] + 1):
        name = f"{info['stem']}-{index:05d}-of-{info['total']:05d}.gguf"
        _safe_model_filename(name)
        candidate = path.parent / name
        if candidate.is_symlink():
            raise ValueError("symlink среди GGUF-шардов запрещён")
        if not candidate.exists():
            continue
        resolved = candidate.resolve(strict=True)
        st = resolved.lstat()
        if (resolved.parent != parent or not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1):
            raise ValueError("небезопасный GGUF-shard path")
        out.append(resolved)
    return out or [path]


def is_first_shard(path: Path) -> bool:
    """llama.cpp надо давать ПЕРВЫЙ файл; второй сам по себе не грузится."""
    info = _shard_info(path)
    return info is None or info["idx"] == 1


# GGUF value types (the metadata encoding, not tensor quantization types).
_GGUF_TYPES = {
    0: ("B", 1), 1: ("b", 1), 2: ("H", 2), 3: ("h", 2),
    4: ("I", 4), 5: ("i", 4), 6: ("f", 4), 7: ("?", 1),
    10: ("Q", 8), 11: ("q", 8), 12: ("d", 8),
}

# (block size, bytes per block), from gguf-py's GGML_QUANT_SIZES.  The
# numeric enum is the GGUF enum (Q4_K=12), not the similarly named C enum.
_QK_K = 256
_TENSOR_TYPES = {
    0: (1, 4), 1: (1, 2), 2: (32, 18), 3: (32, 20),
    6: (32, 22), 7: (32, 24), 8: (32, 34), 9: (32, 36),
    10: (256, 2 + 2 + _QK_K // 16 + _QK_K // 4),
    11: (256, 2 + _QK_K // 4 + _QK_K // 8 + 12),
    12: (256, 2 + 2 + _QK_K // 2 + 12),
    13: (256, 2 + 2 + _QK_K // 2 + _QK_K // 8 + 12),
    14: (256, 2 + _QK_K // 2 + _QK_K // 4 + _QK_K // 16),
    15: (256, 4 + _QK_K + _QK_K // 8),
    16: (256, 2 + _QK_K // 4),
    17: (256, 2 + _QK_K // 4 + _QK_K // 32),
    18: (256, 2 + _QK_K // 4 + _QK_K // 8),
    19: (256, 2 + _QK_K // 8 + _QK_K // 16),
    20: (32, 18),
    21: (256, 2 + _QK_K // 4 + _QK_K // 8 + _QK_K // 32 + 4),
    22: (256, 2 + _QK_K // 4 + _QK_K // 16),
    23: (256, 2 + 2 + _QK_K // 2 + _QK_K // 64),
    24: (1, 1), 25: (1, 2), 26: (1, 4), 27: (1, 8), 28: (1, 8),
    29: (256, _QK_K // 8 + _QK_K // 16 + _QK_K // 32),
    30: (1, 2), 34: (256, 2 + 4 * 13), 35: (256, 2 + 64),
    39: (32, 1 + 16), 40: (64, 4 + 32), 41: (128, 2 + 16),
    42: (64, 2 + 16), 43: (1, 1), 143: (128, 2 + 24 + 2),
}
# 22.12.2026 (грабля 92): лимиты подняты — легитимный Qwen2.5 GGUF имеет
# tokenizer.vocab ≈152k и merges ≈275k элементов, что старый лимит
# MAX_GGUF_ARRAY=100_000 отвергал после успешного sha256 (валидация
# «слишком большой массив» уничтожала правильно скачанный файл).
# Остаемся ограниченными: бюджет чтения и размер массива по-прежнему
# константы, DoS-защита сохраняется.
MAX_GGUF_METADATA_BYTES = 64 * 1024 * 1024
MAX_GGUF_DESCRIPTOR_BYTES = 16 * 1024 * 1024
MAX_GGUF_STRING = 1024 * 1024
MAX_GGUF_ARRAY = 2_000_000
MAX_MODEL_BYTES = 64 * 1024**3


class _BoundedGGUFReader:
    """Small streaming reader with absolute file and per-section budgets."""
    def __init__(self, fh, file_size: int, pos: int = 0, budget: int = MAX_GGUF_METADATA_BYTES):
        self.fh = fh
        self.file_size = file_size
        self.pos = pos
        self.budget = budget

    def read(self, count: int) -> bytes:
        if type(count) is not int or count < 0 or count > MAX_GGUF_METADATA_BYTES:
            raise ValueError("некорректный размер GGUF field")
        if self.pos > self.file_size or count > self.file_size - self.pos:
            raise ValueError("файл оборван внутри GGUF")
        if count > self.budget:
            raise ValueError("превышен budget GGUF metadata/descriptors")
        data = self.fh.read(count)
        if len(data) != count:
            raise ValueError("файл оборван внутри GGUF")
        self.pos += count
        self.budget -= count
        return data

    def u32(self) -> int:
        return struct.unpack("<I", self.read(4))[0]

    def u64(self) -> int:
        return struct.unpack("<Q", self.read(8))[0]

    def string(self) -> str:
        size = self.u64()
        if size > MAX_GGUF_STRING:
            raise ValueError("слишком длинное поле GGUF")
        return self.read(size).decode("utf-8", "strict")

    def value(self, value_type: int, depth: int = 0):
        if value_type == 8:
            return self.string()
        if value_type == 9:
            if depth >= 4:
                raise ValueError("слишком вложенный массив GGUF")
            subtype = self.u32()
            count = self.u64()
            if subtype == 9 or count > MAX_GGUF_ARRAY:
                raise ValueError("слишком большой или вложенный массив GGUF")
            values = []
            for index in range(count):
                value = self.value(subtype, depth + 1)
                if index < 32:
                    values.append(value)
            return values
        spec = _GGUF_TYPES.get(value_type)
        if not spec:
            raise ValueError(f"неизвестный тип метаданных GGUF: {value_type}")
        fmt, size = spec
        return struct.unpack("<" + fmt, self.read(size))[0]


def _read_exact(fh, count: int) -> bytes:
    """Compatibility helper for callers outside the bounded parser."""
    if type(count) is not int or count < 0 or count > MAX_GGUF_STRING:
        raise ValueError("некорректный размер GGUF field")
    data = fh.read(count)
    if len(data) != count:
        raise ValueError("файл оборван внутри GGUF-заголовка")
    return data


def _read_u64(fh) -> int:
    return struct.unpack("<Q", _read_exact(fh, 8))[0]


def _read_gguf_string(fh) -> str:
    size = _read_u64(fh)
    if size > MAX_GGUF_STRING:
        raise ValueError("слишком длинное поле GGUF")
    return _read_exact(fh, size).decode("utf-8", "strict")


def _read_gguf_value(fh, value_type: int, depth: int = 0):
    # Kept for compatibility with old external callers.  inspect_gguf uses
    # _BoundedGGUFReader so arrays cannot bypass its cumulative byte budget.
    if value_type == 8:
        return _read_gguf_string(fh)
    if value_type == 9:
        if depth >= 4:
            raise ValueError("слишком вложенный массив GGUF")
        subtype = struct.unpack("<I", _read_exact(fh, 4))[0]
        count = _read_u64(fh)
        if subtype == 9 or count > MAX_GGUF_ARRAY:
            raise ValueError("слишком большой массив GGUF")
        values = []
        for index in range(count):
            value = _read_gguf_value(fh, subtype, depth + 1)
            if index < 32:
                values.append(value)
        return values
    spec = _GGUF_TYPES.get(value_type)
    if not spec:
        raise ValueError(f"неизвестный тип метаданных GGUF: {value_type}")
    fmt, size = spec
    return struct.unpack("<" + fmt, _read_exact(fh, size))[0]


def inspect_gguf(path: Path, include_metadata: bool = True) -> dict:
    """Validate the complete GGUF container without mapping tensor data.

    ``valid`` is structural validity only.  ``load_verified`` is deliberately
    false: only an isolated/native engine load can establish loadability.
    """
    path = Path(path)
    result = {
        "path": str(path), "exists": False, "gguf": False, "valid": False,
        "ready": False, "runtime_compatible": False, "reason": "",
        "backend": "", "backend_available": False, "architecture": "",
        "file_type": None, "metadata": {}, "size": 0,
        "load_verified": False, "tensors_verified": 0,
    }
    fd = None
    try:
        lst = path.lstat()
        if not stat.S_ISREG(lst.st_mode) or stat.S_ISLNK(lst.st_mode) or lst.st_nlink != 1:
            result["reason"] = "GGUF должен быть обычным файлом без symlink/hardlink"
            return result
        result["exists"] = True
        result["size"] = lst.st_size
        if lst.st_size < 24 or lst.st_size > MAX_MODEL_BYTES:
            result["reason"] = "недопустимый размер GGUF"
            return result
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                or st.st_dev != lst.st_dev or st.st_ino != lst.st_ino
                or st.st_size != lst.st_size):
            raise ValueError("GGUF изменился во время открытия")
        with os.fdopen(fd, "rb") as fh:
            fd = None
            reader = _BoundedGGUFReader(fh, st.st_size, budget=MAX_GGUF_METADATA_BYTES)
            if reader.read(4) != b"GGUF":
                result["reason"] = "нет сигнатуры GGUF"
                return result
            result["gguf"] = True
            version = reader.u32()
            tensor_count = reader.u64()
            kv_count = reader.u64()
            result.update(version=version, tensor_count=tensor_count,
                          metadata_count=kv_count)
            if version not in {2, 3}:
                result["reason"] = f"неподдерживаемая версия GGUF: {version}"
                return result
            if not (0 < tensor_count <= 100_000) or kv_count > 100_000:
                result["reason"] = "недостоверные размеры таблиц GGUF"
                return result
            metadata = {}
            all_metadata = {}
            for _ in range(kv_count):
                key = reader.string()
                if not key or key in all_metadata:
                    raise ValueError("пустой или дублированный GGUF metadata key")
                value_type = reader.u32()
                value = reader.value(value_type)
                all_metadata[key] = value
                if include_metadata and (key == "general.architecture" or
                        key == "general.file_type" or
                        key == "general.quantization_version" or
                        key == "general.alignment" or
                        key.endswith(".block_count") or
                        key.endswith(".embedding_length") or
                        key.endswith(".context_length") or
                        key.endswith(".attention.head_count") or
                        key.endswith(".attention.head_count_kv")):
                    metadata[key] = value
            alignment = all_metadata.get("general.alignment", 32)
            if (type(alignment) is not int or alignment <= 0
                    or alignment > 4096 or alignment & (alignment - 1)):
                raise ValueError("некорректный general.alignment")
            # Tensor descriptors have their own cumulative budget.
            reader.budget = MAX_GGUF_DESCRIPTOR_BYTES
            descriptors = []
            names = set()
            for _ in range(tensor_count):
                name = reader.string()
                if not name or len(name) > 4096 or name in names:
                    raise ValueError("пустое/дублированное имя tensor")
                names.add(name)
                n_dims = reader.u32()
                if not 1 <= n_dims <= 4:
                    raise ValueError("некорректное число измерений tensor")
                dims = [reader.u64() for _ in range(n_dims)]
                if any(type(dim) is not int or dim <= 0 for dim in dims):
                    raise ValueError("нулевое измерение tensor")
                tensor_type = reader.u32()
                offset = reader.u64()
                descriptors.append((name, dims, tensor_type, offset))
            data_start = ((reader.pos + alignment - 1) // alignment) * alignment
            if data_start > st.st_size:
                raise ValueError("GGUF data start вне файла")
            intervals = []
            for name, dims, tensor_type, offset in descriptors:
                spec = _TENSOR_TYPES.get(tensor_type)
                if not spec:
                    raise ValueError(f"неподдерживаемый тип tensor {tensor_type}")
                block_size, type_size = spec
                elements = 1
                for dim in dims:
                    elements *= dim
                    if elements > (1 << 63) - 1:
                        raise ValueError("переполнение числа элементов tensor")
                numerator = elements * type_size
                if numerator % block_size:
                    raise ValueError(f"tensor {name} не выровнен по block size")
                n_bytes = numerator // block_size
                if offset % alignment:
                    raise ValueError(f"tensor {name} имеет неверный alignment")
                start = data_start + offset
                end = start + n_bytes
                if start < data_start or end < start or end > st.st_size:
                    raise ValueError(f"tensor {name} выходит за размер файла")
                intervals.append((start, end, name))
            intervals.sort()
            for previous, current in zip(intervals, intervals[1:]):
                if current[0] < previous[1]:
                    raise ValueError("пересекающиеся tensor data ranges")
            result["metadata"] = metadata
            result["architecture"] = str(all_metadata.get("general.architecture") or "").lower()
            result["file_type"] = all_metadata.get("general.file_type")
            result["data_offset"] = data_start
            result["tensors_verified"] = len(descriptors)
            result["valid"] = True
    except (OSError, ValueError, UnicodeError, struct.error, OverflowError) as exc:
        result["reason"] = f"GGUF не разобран: {exc}"
        result["valid"] = False
        return result
    finally:
        if fd is not None:
            os.close(fd)

    lower_name = path.name.lower()
    tq_quant = "tq1_0" in lower_name or "tq2_0" in lower_name
    if tq_quant:
        result["reason"] = "TQ-квантизация требует patched llama.cpp/TQ runtime"
    elif not result["architecture"]:
        result["reason"] = "в GGUF нет general.architecture"
    elif result["architecture"] not in {
            "llama", "qwen2", "qwen2moe", "qwen3", "phi3", "gemma",
            "gemma2", "mistral", "mixtral", "mpt", "gpt2", "starcoder",
            "starcoder2", "falcon", "deepseek", "deepseek2", "command-r",
            "baichuan", "bert", "bloom", "internlm2", "jais", "rwkv6",
    }:
        result["reason"] = f"архитектура {result['architecture']} не входит в проверенный список"
    else:
        try:
            import llama_cpp  # noqa: F401
            result["backend"] = "llama.cpp"
            result["backend_available"] = True
        except Exception:
            result["backend"] = "llama.cpp"
            result["reason"] = "llama_cpp backend не установлен; структура проверена, запуск не подтверждён"
        result["runtime_compatible"] = bool(result["backend_available"])
    try:
        hw = config.hardware_info()
        ram = float(hw.get("ram_total_gb") or 0)
        required = result["size"] * 1.20 / (1024 ** 3) + 0.5
        result["required_ram_gb"] = round(required, 1)
        result["resource_ok"] = not ram or required <= ram * 0.9
        if not result["resource_ok"]:
            result["reason"] = (f"для файла нужно примерно {required:.1f} ГБ RAM, "
                                f"доступно физически {ram:.1f} ГБ")
    except Exception:
        result["resource_ok"] = True
    # Compatibility name for UI eligibility, not a claim of native load.
    result["ready"] = bool(result["valid"] and result["runtime_compatible"] and
                            result.get("resource_ok", True))
    result["load_note"] = ("структура проверена; фактическая загрузка будет проверена engine"
                           if result["ready"] else result.get("reason", ""))
    return result


def model_profile(path: Path) -> dict:
    """Профиль полной модели с учётом шарда и доступности backend."""
    info = _shard_info(path)
    parts = shard_group(path)
    profile = inspect_gguf(path)
    if info:
        if info["idx"] != 1:
            profile["ready"] = False
            profile["runtime_compatible"] = False
            profile["reason"] = "выбран не первый шард GGUF; нужен файл ...-00001-of-xxxxx.gguf"
        complete = len(parts) == info["total"]
        profile["shards"] = len(parts)
        profile["shards_total"] = info["total"]
        profile["shards_complete"] = complete
        profile["size"] = sum(p.stat().st_size for p in parts if p.exists())
        if complete:
            try:
                hw = config.hardware_info()
                required = profile["size"] * 1.20 / (1024 ** 3) + 0.5
                profile["required_ram_gb"] = round(required, 1)
                profile["resource_ok"] = not hw.get("ram_total_gb") or required <= float(hw["ram_total_gb"]) * 0.9
                if not profile["resource_ok"]:
                    profile["reason"] = (f"для полного набора нужно примерно {required:.1f} ГБ RAM")
                    profile["ready"] = False
            except Exception:
                pass
        if not complete:
            profile["ready"] = False
            profile["runtime_compatible"] = False
            profile["reason"] = f"неполный набор GGUF-шардов: {len(parts)} из {info['total']}"
        if info["idx"] != 1:
            profile["ready"] = False
            profile["runtime_compatible"] = False
            profile["reason"] = "выбран не первый шард GGUF; нужен файл ...-00001-of-xxxxx.gguf"
    else:
        profile["shards"] = 1
        profile["shards_total"] = 1
        profile["shards_complete"] = True
    return profile


def _model_row(path: Path, name: str, desc: str, tags: list[str],
               ram: float = 0, model_id: str | None = None) -> dict:
    profile = model_profile(path)
    size = sum(p.stat().st_size for p in shard_group(path) if p.exists())
    row = {
        "id": model_id or path.name, "name": name, "desc": desc,
        "size": size, "ram": ram, "tags": tags,
        "downloaded": bool(profile.get("exists") and profile.get("shards_complete", True)),
        "downloaded_bytes": size, "fits": bool(profile.get("resource_ok", True)),
        "valid": bool(profile.get("valid")), "gguf": bool(profile.get("gguf")),
        "compatible": bool(profile.get("runtime_compatible")),
        "ready": bool(profile.get("ready")),
        "validation": profile.get("reason") or profile.get("load_note") or "профиль проверен",
        "architecture": profile.get("architecture", ""),
        "backend": profile.get("backend", ""),
        "backend_available": bool(profile.get("backend_available")),
        "shards": profile.get("shards", 1),
        "shards_total": profile.get("shards_total", 1),
    }
    return row


def list_models() -> list[dict]:
    config.ensure_dirs()
    hw = config.hardware_info()
    out: list[dict] = []
    for mid, meta in config.MODEL_REGISTRY.items():
        f = _file_for(mid)
        if f.exists():
            row = _model_row(f, meta["name"], meta["desc"], meta["tags"], meta["ram"], mid)
            row["size"] = meta["size"]
            row["fits"] = hw["ram_total_gb"] == 0 or meta["ram"] <= hw["ram_total_gb"]
        else:
            row = {
                "id": mid, "name": meta["name"], "desc": meta["desc"],
                "size": meta["size"], "ram": meta["ram"], "tags": meta["tags"],
                "downloaded": False, "downloaded_bytes": 0,
                "fits": hw["ram_total_gb"] == 0 or meta["ram"] <= hw["ram_total_gb"],
                "valid": False, "gguf": False, "compatible": False,
                "ready": False, "validation": "ещё не скачана",
                "architecture": "", "backend": "", "backend_available": False,
                "shards": 1, "shards_total": 1,
            }
        row["recommended"] = hw["recommended"] == mid
        out.append(row)

    # Пользовательские модели (.gguf, импортированные или скопированные
    # вручную). Каждая модель сначала проходит структурную проверку.
    reg_files = {_file_for(m) for m in config.MODEL_REGISTRY}
    seen_stems: set[str] = set()
    for f in sorted(config.MODELS_DIR.glob("*.gguf")):
        if f in reg_files:
            continue
        info = _shard_info(f)
        if info:
            if info["stem"] in seen_stems:
                continue
            seen_stems.add(info["stem"])
            first = f.parent / f"{info['stem']}-00001-of-{info['total']:05d}.gguf"
            profile_path = first if first.exists() else f
            row = _model_row(profile_path, info["stem"],
                             f"Ваша модель из {info['total']} файлов.",
                             ["локальная"], model_id=first.name)
            parts = shard_group(profile_path)
            complete = len(parts) == info["total"] and first.exists()
            row["size"] = sum(p.stat().st_size for p in parts if p.exists())
            row["downloaded"] = complete
            row["downloaded_bytes"] = row["size"]
            row["desc"] = (f"Ваша модель из {info['total']} файлов."
                           if complete else
                           f"Ваша модель: не хватает файлов ({len(parts)} из {info['total']}).")
            row["tags"] = ["локальная"] + ([] if complete else ["неполная"])
            row["shards"] = len(parts)
            row["shards_total"] = info["total"]
            if not complete:
                row["ready"] = False
                row["compatible"] = False
                row["validation"] = f"неполный набор GGUF-шардов: {len(parts)} из {info['total']}"
            out.append(row)
            continue
        out.append(_model_row(f, f.stem, "Ваш собственный GGUF-файл.", ["локальная"]))
    return out


def start_download(model_id: str) -> dict:
    if model_id not in config.MODEL_REGISTRY:
        raise ValueError("Неизвестная модель")
    meta = config.MODEL_REGISTRY[model_id]
    expected_size = meta.get("size")
    expected_sha = meta.get("sha256", "")
    if (type(expected_size) is not int or expected_size <= 0
            or not re.fullmatch(r"[0-9a-f]{64}", expected_sha)):
        raise ValueError("для модели не задан pinned size/SHA-256")
    destination = _file_for(model_id)
    if destination.exists():
        raise ValueError("Модель уже скачана")
    root = _model_root()
    if shutil.disk_usage(root).free < expected_size + 16 * 1024 * 1024:
        raise ValueError("Недостаточно свободного места для модели и временного файла")
    dl_id = uuid.uuid4().hex[:12]
    stop = threading.Event()
    with _lock:
        _progress[dl_id] = {
            "id": dl_id, "model": model_id, "done": False, "error": None,
            "downloaded": 0, "total": expected_size,
            "speed": 0, "_stop": stop,
        }
    threading.Thread(target=_download, args=(dl_id, model_id, destination, stop),
                     daemon=True).start()
    return {"download_id": dl_id}


def _download(dl_id: str, model_id: str, dest: Path, stop: threading.Event) -> None:
    st = _progress[dl_id]
    meta = config.MODEL_REGISTRY[model_id]
    expected_size = int(meta["size"])
    expected_sha = str(meta["sha256"])
    tmp = dest.with_name(f".{dest.name}.{dl_id}.part")
    url = str(meta["url"])
    digest = hashlib.sha256()
    try:
        from urllib.parse import urlsplit
        from . import netsec
        if urlsplit(url).scheme != "https":
            raise ValueError("model download требует pinned HTTPS URL")
        config.ensure_dirs()
        done = 0
        last_t = 0.0
        with netsec.open_url(url, allow_private=False, timeout=60,
                             headers={"User-Agent": "SparkOS/15-fixed",
                                      "Accept": "application/octet-stream"},
                             max_response_bytes=expected_size) as response:
            if response.status != 200:
                raise IOError(f"HTTP {response.status} при загрузке модели")
            length = response.headers.get("content-length")
            if length is not None and (not length.isdigit() or int(length) != expected_size):
                raise IOError("Content-Length не совпадает с pinned size")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(tmp, flags, 0o600)
            with os.fdopen(fd, "wb") as out:
                for chunk in response.iter_bytes(1 << 20):
                    if stop.is_set():
                        raise InterruptedError("cancelled")
                    done += len(chunk)
                    if done > expected_size:
                        raise IOError("модель превысила pinned size")
                    digest.update(chunk)
                    out.write(chunk)
                    now = time.time()
                    if last_t:
                        instant = len(chunk) / max(now - last_t, 1e-6)
                        st["speed"] = int(st["speed"] * 0.7 + instant * 0.3) if st["speed"] else int(instant)
                    last_t = now
                    st["downloaded"] = done
                out.flush()
                os.fsync(out.fileno())
        if done != expected_size:
            raise IOError(f"скачано {done} байт вместо {expected_size}")
        if not hmac.compare_digest(digest.hexdigest(), expected_sha):
            raise IOError("SHA-256 модели не совпадает с pinned lock")
        # Validate the temporary inode before it becomes visible as a model.
        profile = inspect_gguf(tmp)
        if not profile.get("valid"):
            raise IOError("скачанный файл не прошёл полную проверку GGUF: "
                          + str(profile.get("reason") or "неизвестная структура"))
        publish_new_file(tmp, dest)
        dir_fd = os.open(dest.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        st["done"] = True
        st["downloaded"] = done
        st["sha256"] = digest.hexdigest()
    except InterruptedError:
        st["error"] = "cancelled"
        tmp.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001
        st["error"] = str(exc)
        tmp.unlink(missing_ok=True)


def progress(dl_id: str) -> dict:
    st = _progress.get(dl_id)
    if not st:
        return {"error": "not_found"}
    return {k: v for k, v in st.items() if not k.startswith("_")}


def cancel_download(dl_id: str) -> dict:
    st = _progress.get(dl_id)
    if st and not st["done"]:
        st["_stop"].set()
    return {"ok": True}


def cancel_all() -> None:
    for st in list(_progress.values()):
        if not st["done"]:
            st["_stop"].set()


def delete_model(model_id: str) -> dict:
    if model_id in config.MODEL_REGISTRY:
        path = _file_for(model_id)
    else:
        path = _model_path_in_root(_safe_model_filename(model_id), must_exist=False)
    if path.is_symlink():
        raise ValueError("symlink модели запрещён")
    path.unlink(missing_ok=True)
    # Only this model's unique temporary files may be removed.
    for candidate in path.parent.glob(f".{path.name}.*.part"):
        if candidate.is_symlink() or not candidate.is_file():
            continue
        candidate.unlink(missing_ok=True)
    cfg = config.load_config()
    if cfg.get("active_model") == model_id:
        cfg["active_model"] = None
        config.save_config(cfg)
    return {"ok": True}


def external_model_files(max_files: int = 40) -> list[dict]:
    """Найти GGUF на смонтированных съёмных накопителях.

    Сканируем только точки монтирования, которые ОС пометила съёмными
    (/media, /run/media, /mnt), и ограничиваем глубину/число файлов. Это не
    «поиск по всему диску» и не монтирование: устройство должно уже быть
    подключено и доступно пользователю.
    """
    from . import hardware

    roots: list[Path] = []
    for device in hardware.storage_inventory():
        for mount in device.get("mountpoints") or []:
            p = Path(str(mount)).expanduser()
            text = str(p)
            if not (p in {Path('/media'), Path('/run/media'), Path('/mnt')} or
                    text.startswith('/media/') or text.startswith('/run/media/') or
                    text.startswith('/mnt/')):
                continue
            try:
                if p.is_dir() and p not in roots:
                    roots.append(p)
            except OSError:
                continue
    found: list[dict] = []
    for root in roots:
        try:
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                rel_depth = len(Path(dirpath).relative_to(root).parts)
                if rel_depth >= 4:
                    dirnames[:] = []
                else:
                    dirnames[:] = [d for d in dirnames
                                   if d not in {".git", "System Volume Information",
                                                "$RECYCLE.BIN", "node_modules"}
                                   and not d.startswith(".")]
                for name in filenames:
                    if not name.lower().endswith(".gguf"):
                        continue
                    path = Path(dirpath) / name
                    try:
                        st = path.stat()
                    except OSError:
                        continue
                    profile = model_profile(path)
                    found.append({"path": str(path), "name": name,
                                  "size": st.st_size, "mount": str(root),
                                  "valid": bool(profile.get("valid")),
                                  "gguf": bool(profile.get("gguf")),
                                  "compatible": bool(profile.get("runtime_compatible")),
                                  "ready": bool(profile.get("ready")),
                                  "architecture": profile.get("architecture", ""),
                                  "backend": profile.get("backend", ""),
                                  "backend_available": bool(profile.get("backend_available")),
                                  "validation": profile.get("reason") or profile.get("load_note") or "профиль проверен",
                                  "shards": profile.get("shards", 1),
                                  "shards_total": profile.get("shards_total", 1),
                                  "shards_complete": profile.get("shards_complete", True),
                                  "first_shard": is_first_shard(path)})
                    if len(found) >= max(1, min(int(max_files), 200)):
                        return found
        except OSError:
            continue
    return found


def _import_roots() -> list[Path]:
    """Roots from which an explicitly admin-confirmed local import may read."""
    candidates = [_model_root(), Path.home() / "Documents" / "SparkOS",
                  Path.home() / "Документы" / "SparkOS"]
    try:
        from . import hardware
        for device in hardware.storage_inventory():
            for value in device.get("mountpoints") or []:
                mount = Path(str(value))
                text = str(mount)
                if text.startswith(("/media/", "/run/media/", "/mnt/")):
                    candidates.append(mount)
    except Exception:
        # Inventory failure must not turn into permission to read arbitrary paths.
        pass
    roots = []
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
            if resolved.is_dir() and resolved not in roots:
                roots.append(resolved)
        except OSError:
            continue
    return roots


def _approved_import_file(path: Path, roots: list[Path]) -> Path:
    if not path.is_absolute():
        raise ValueError("для import нужен абсолютный путь внутри approved root")
    _safe_model_filename(path.name)
    if path.is_symlink():
        raise ValueError("symlink при import запрещён")
    resolved = path.resolve(strict=True)
    if not any(resolved == root or root in resolved.parents for root in roots):
        raise ValueError("import разрешён только из Models, Documents/SparkOS или обнаруженного removable mount")
    # Reject a symlink in the portion below the approved root as well as the
    # final component; resolved containment alone is not enough for audit.
    for root in roots:
        if resolved == root or root in resolved.parents:
            current = Path(os.path.abspath(path))
            while current != root and root in current.parents:
                if current.is_symlink():
                    raise ValueError("symlink в пути import запрещён")
                current = current.parent
            break
    st = resolved.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError("import требует обычный файл без hardlink")
    return resolved


def _copy_model_verified(source: Path, destination: Path) -> tuple[str, Path]:
    """Copy one file to a unique temporary inode and return its SHA-256."""
    digest = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    source_fd = os.open(source, flags)
    try:
        before = os.fstat(source_fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("source модели изменился или небезопасен")
        temp = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.part")
        out_fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                         getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(source_fd, "rb") as src, os.fdopen(out_fd, "wb") as out:
                source_fd = -1
                out_fd = -1
                total = 0
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_MODEL_BYTES:
                        raise ValueError("модель превышает 64 GiB")
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            after = os.stat(source, follow_symlinks=False)
            if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                    before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
                raise ValueError("source модели изменился во время копирования")
            if total != before.st_size:
                raise ValueError("размер source модели изменился во время копирования")
            profile = inspect_gguf(temp)
            if not profile.get("valid"):
                raise ValueError("копия не прошла полную проверку GGUF: "
                                 + str(profile.get("reason") or ""))
            return digest.hexdigest(), temp
        finally:
            if out_fd >= 0:
                os.close(out_fd)
    finally:
        if source_fd >= 0:
            os.close(source_fd)


def _register_local_file(path: str, roots: list[Path]) -> dict:
    """Copy an approved GGUF set into the user's model library.

    ``roots`` is supplied by the public entry point so a removable-storage
    install can be restricted to currently mounted USB/RM partitions without
    weakening the older, admin-gated manual import route.
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Нужен путь к существующему .gguf файлу")
    source = Path(path.strip()).expanduser()
    source = _approved_import_file(source, roots)
    if not is_first_shard(source):
        raise ValueError("Указан не первый шард модели. Выберите файл ...-00001-of-xxxxx.gguf")
    sources = shard_group(source)
    sources = [_approved_import_file(one, roots) for one in sources]
    profile = model_profile(source)
    if not profile.get("valid") or not profile.get("shards_complete", True):
        raise ValueError("Файл не прошёл проверку GGUF или набор шардов неполон: "
                         + str(profile.get("reason") or ""))
    total_size = sum(one.stat().st_size for one in sources)
    if total_size > MAX_MODEL_BYTES:
        raise ValueError("набор моделей превышает 64 GiB")
    root = _model_root()
    if shutil.disk_usage(root).free < total_size + 16 * 1024 * 1024:
        raise ValueError("Недостаточно свободного места для import")
    destinations = [_model_path_in_root(one.name) for one in sources]
    if any(one.exists() for one in destinations):
        raise ValueError("модель с таким именем уже существует; перезапись запрещена")

    temporary = []
    published = []
    hashes = {}
    try:
        for one, destination in zip(sources, destinations):
            digest, temp = _copy_model_verified(one, destination)
            temporary.append((temp, destination))
            hashes[destination.name] = digest
        # All temporary inodes have passed structural validation. Publish only
        # new names, then validate the complete shard set at its final names.
        for temp, destination in temporary:
            publish_new_file(temp, destination)
            published.append(destination)
        dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        imported = model_profile(destinations[0])
        if not imported.get("valid") or not imported.get("shards_complete", True):
            raise ValueError("опубликованный набор не прошёл проверку: "
                             + str(imported.get("reason") or ""))
    except Exception:
        for temp, _destination in temporary:
            temp.unlink(missing_ok=True)
        for destination in published:
            destination.unlink(missing_ok=True)
        raise
    finally:
        for temp, _destination in temporary:
            temp.unlink(missing_ok=True)

    result = {"ok": True, "id": destinations[0].name, "profile": imported,
              "ready": bool(imported.get("ready")), "sha256": hashes,
              "note": "Структура и копия проверены; фактическая native загрузка проверится engine."}
    if len(sources) > 1:
        result["shards"] = [one.name for one in destinations]
        result["note"] += f" Файлов модели: {len(sources)}."
    return result


def register_local_file(path: str) -> dict:
    """Admin-gated manual import entry point (kept for compatibility)."""
    return _register_local_file(path, _import_roots())


def _removable_roots() -> list[Path]:
    """Return only mountpoints belonging to explicitly removable/USB devices.

    This is deliberately separate from ``_import_roots()``: the ordinary
    manual import may also read Documents, while the flash-button install may
    read only a currently mounted removable partition.  No mount, format or
    other device operation is performed here.
    """
    from . import hardware

    try:
        devices = hardware.storage_inventory()
    except Exception:
        return []
    roots: list[Path] = []
    for device in devices:
        if not (device.get("removable")
                or str(device.get("transport") or "").lower() == "usb"):
            continue
        for value in device.get("mountpoints") or []:
            text = str(value)
            if not text.startswith(("/media/", "/run/media/", "/mnt/")):
                continue
            try:
                mount = Path(text).expanduser().resolve(strict=True)
                if mount.is_dir() and mount not in roots:
                    roots.append(mount)
            except OSError:
                continue
    return roots


def register_removable_file(path: str) -> dict:
    """Copy a GGUF from a mounted flash disk into ``~/.sparkos/models``.

    The HTTP route additionally requires an explicit human confirmation.  The
    copy, shard validation and no-clobber behaviour are shared with the older
    import implementation; the source is restricted to removable mounts.
    """
    return _register_local_file(path, _removable_roots())
