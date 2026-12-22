"""
SparkOS — конфигурация, системные директории и реестр моделей.

Все данные пользователя (настройки, история чатов, скачанные модели)
хранятся в ~/.sparkos/ и не трогаются при обновлении кода системы.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import stat
import threading
from pathlib import Path

HOME = Path.home()
DATA_DIR = Path(os.environ.get("SPARKOS_HOME", HOME / ".sparkos"))
MODELS_DIR = Path(os.environ.get("SPARKOS_MODELS", DATA_DIR / "models"))
CHATS_DIR = DATA_DIR / "chats"
UPLOADS_DIR = DATA_DIR / "files"
IMAGE_MODELS_DIR = DATA_DIR / "image-models"
IMAGE_OUTPUT_DIR = DATA_DIR / "generated" / "images"
CONFIG_PATH = DATA_DIR / "config.json"
SYSTEM_PROMPT_PATH = DATA_DIR / "system_prompt.txt"

DEFAULT_SYSTEM_PROMPT = (
    "Ты — Spark, искусственный интеллект, встроенный в операционную систему SparkOS. "
    "Ты работаешь локально на компьютере пользователя: никакие данные никуда не отправляются. "
    "Отвечай кратко, точно и по делу, на языке пользователя. "
    "Если пользователь приложил файл — используй его содержимое: код пиши в ```блоках с указанием языка, "
    "для табличных данных предлагай таблицы, а для длинных документов — выжимку по структуре. "
    "Помогай с кодом, текстами, анализом, учёбой и планами — это твоя основная работа."
)

# ── Реестр моделей ──────────────────────────────────────────────────────────
# Все ссылки проверены; это популярные GGUF-квантования (bartowski).
_B = "https://huggingface.co/bartowski/"
MODEL_REGISTRY: dict[str, dict] = {
    "qwen2.5-1.5b": {
        "name": "Qwen2.5 1.5B Instruct",
        "desc": "Самая лёгкая. Быстрый ассистент для слабых ноутбуков (4–6 ГБ ОЗУ).",
        "url": _B + "Qwen2.5-1.5B-Instruct-GGUF/resolve/main/Qwen2.5-1.5B-Instruct-Q4_K_M.gguf",
        "size": 986048768,
        "sha256": "1adf0b11065d8ad2e8123ea110d1ec956dab4ab038eab665614adba04b6c3370",
        "ram": 3,
        "tags": ["чат", "быстрая"],
    },
    "qwen2.5-3b": {
        "name": "Qwen2.5 3B Instruct",
        "desc": "Лучший баланс скорости и ума для 8 ГБ ОЗУ.",
        "url": _B + "Qwen2.5-3B-Instruct-GGUF/resolve/main/Qwen2.5-3B-Instruct-Q4_K_M.gguf",
        "size": 1929903264,
        "sha256": "9c9f56a391a3abbd5b89d0245bf6106081bcc3173119d4229235dd9d23253f94",
        "ram": 4,
        "tags": ["чат", "рекомендуемая"],
    },
    "qwen2.5-7b": {
        "name": "Qwen2.5 7B Instruct",
        "desc": "Сильный универсальный ассистент. Нужно 16 ГБ ОЗУ или GPU.",
        "url": _B + "Qwen2.5-7B-Instruct-GGUF/resolve/main/Qwen2.5-7B-Instruct-Q4_K_M.gguf",
        "size": 4683074240,
        "sha256": "65b8fcd92af6b4fefa935c625d1ac27ea29dcb6ee14589c55a8f115ceaaa1423",
        "ram": 8,
        "tags": ["чат", "умная"],
    },
    "qwen2.5-coder-3b": {
        "name": "Qwen2.5 Coder 3B",
        "desc": "Специализация на коде, помещается на любой ноутбук.",
        "url": _B + "Qwen2.5-Coder-3B-Instruct-GGUF/resolve/main/Qwen2.5-Coder-3B-Instruct-Q4_K_M.gguf",
        "size": 1929903360,
        "sha256": "3da3afe6cf5c674ac195803ea0dd6fee7e1c228c2105c1ce8c66890d1d4ab460",
        "ram": 4,
        "tags": ["код"],
    },
    "qwen2.5-coder-7b": {
        "name": "Qwen2.5 Coder 7B",
        "desc": "Лучший локальный помощник программиста (16 ГБ ОЗУ).",
        "url": _B + "Qwen2.5-Coder-7B-Instruct-GGUF/resolve/main/Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf",
        "size": 4683074336,
        "sha256": "1664fccab734674a50763490a8c6931b70e3f2f8ec10031b54806d30e5f956b6",
        "ram": 8,
        "tags": ["код", "умная"],
    },
    "llama3.2-3b": {
        "name": "Llama 3.2 3B Instruct",
        "desc": "Разговорчивая модель Meta, хорошо держит диалог.",
        "url": _B + "Llama-3.2-3B-Instruct-GGUF/resolve/main/Llama-3.2-3B-Instruct-Q4_K_M.gguf",
        "size": 2019377696,
        "sha256": "6c1a2b41161032677be168d354123594c0e6e67d2b9227c84f296ad037c728ff",
        "ram": 4,
        "tags": ["чат"],
    },
    "mistral-7b": {
        "name": "Mistral 7B Instruct v0.3",
        "desc": "Классика для 16 ГБ ОЗУ, хороша в текстах и рассуждениях.",
        "url": _B + "Mistral-7B-Instruct-v0.3-GGUF/resolve/main/Mistral-7B-Instruct-v0.3-Q4_K_M.gguf",
        "size": 4372812000,
        "sha256": "1270d22c0fbb3d092fb725d4d96c457b7b687a5f5a715abe1e818da303e562b6",
        "ram": 8,
        "tags": ["чат"],
    },
    "gemma2-9b": {
        "name": "Gemma 2 9B Instruct",
        "desc": "Очень умная модель Google для 16–24 ГБ ОЗУ.",
        "url": _B + "gemma-2-9b-it-GGUF/resolve/main/gemma-2-9b-it-Q4_K_M.gguf",
        "size": 5761057728,
        "sha256": "13b2a7b4115bbd0900162edcebe476da1ba1fc24e718e8b40d32f6e300f56dfe",
        "ram": 12,
        "tags": ["чат", "умная"],
    },
}

DEFAULT_CONFIG = {
    "active_model": None,        # id модели из реестра или имя локального файла
    "context_size": 4096,
    "temperature": 0.7,
    "gpu_layers": 0,             # 0 = CPU
    "threads": 0,                # 0 = авто
    "agent_mode": "agent",      # agent | chat
    "access_level": "read",     # read | work | admin | system
    # UI preference for image generation. It never makes an unavailable
    # backend available; imagegen still performs the runtime/model check.
    "image_backend": "auto",    # auto | local | remote
    # Last selected safe roots. They are only preferences; media/music still
    # validate every path against the current inventory before reading it.
    "media_root": "",
    "music_root": "",
    "memory_auto": True,
    "agent_max_steps": 8,
    "agent_max_tool_calls": 12,
    "agent_max_seconds": 180,
    "agent_repeat_limit": 2,
    # Image generation is separate from the text remote backend and disabled
    # by default. A key is never included in public config/UI responses.
    "image_remote_enabled": False,
    "image_remote_base_url": "",
    "image_remote_key": "",
    # Origin сохранённого image key; без него старый ключ не отправляется.
    "image_remote_key_origin": "",
    "image_remote_model": "",
    "image_remote_name": "",
    # Sending a local image to a remote vision model is a second explicit switch.
    "vision_remote_enabled": False,
}

_lock = threading.Lock()


def ensure_dirs() -> None:
    for d in (DATA_DIR, MODELS_DIR, CHATS_DIR, UPLOADS_DIR,
              IMAGE_MODELS_DIR, IMAGE_OUTPUT_DIR):
        d.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), "utf-8")
    if not SYSTEM_PROMPT_PATH.exists():
        SYSTEM_PROMPT_PATH.write_text(DEFAULT_SYSTEM_PROMPT, "utf-8")


def load_config() -> dict:
    ensure_dirs()
    try:
        cfg = json.loads(CONFIG_PATH.read_text("utf-8"))
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}
    merged = {**DEFAULT_CONFIG, **cfg}
    # Старый конфиг не должен тихо превращать select в пустое значение после
    # обновления. Нормализация здесь же делает round-trip API/reload честным.
    if merged.get("agent_mode") not in {"agent", "chat"}:
        merged["agent_mode"] = DEFAULT_CONFIG["agent_mode"]
    if merged.get("access_level") not in {"read", "work", "admin", "system"}:
        merged["access_level"] = DEFAULT_CONFIG["access_level"]
    if merged.get("image_backend") not in {"auto", "local", "remote"}:
        merged["image_backend"] = DEFAULT_CONFIG["image_backend"]
    for key, low, high in (("context_size", 512, 131072),
                           ("gpu_layers", 0, 999), ("threads", 0, 256),
                           ("agent_max_steps", 1, 32),
                           ("agent_max_tool_calls", 1, 100),
                           ("agent_max_seconds", 5, 3600),
                           ("agent_repeat_limit", 1, 5)):
        try:
            merged[key] = max(low, min(high, int(merged.get(key, DEFAULT_CONFIG[key]))))
        except (TypeError, ValueError):
            merged[key] = DEFAULT_CONFIG[key]
    try:
        merged["temperature"] = max(0.0, min(2.0, float(merged.get("temperature", 0.7))))
    except (TypeError, ValueError):
        merged["temperature"] = DEFAULT_CONFIG["temperature"]
    merged["memory_auto"] = bool(merged.get("memory_auto", True))
    for key in ("remote_enabled", "image_remote_enabled", "vision_remote_enabled"):
        merged[key] = bool(merged.get(key, DEFAULT_CONFIG.get(key, False)))
    for key in ("remote_base_url", "remote_key", "remote_key_origin", "remote_model", "remote_name", "remote_preset",
        "image_remote_base_url", "image_remote_key", "image_remote_key_origin",
        "image_remote_model", "image_remote_name", "media_root", "music_root"):
        if merged.get(key) is None:
            merged[key] = ""
        elif not isinstance(merged.get(key), str):
            merged[key] = str(merged.get(key))
    return merged


def save_config(cfg: dict) -> dict:
    ensure_dirs()
    # Сохраняем только объект-конфиг и заменяем файл атомарно: перезагрузка
    # браузера не может увидеть половину JSON после сбоя записи.
    normalized = {**DEFAULT_CONFIG, **(cfg if isinstance(cfg, dict) else {})}
    with _lock:
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), "utf-8")
        os.replace(tmp, CONFIG_PATH)
    return load_config()


def system_prompt() -> str:
    ensure_dirs()
    try:
        return SYSTEM_PROMPT_PATH.read_text("utf-8").strip() or DEFAULT_SYSTEM_PROMPT
    except Exception:
        return DEFAULT_SYSTEM_PROMPT


def model_path(model_id: str) -> Path | None:
    """Resolve only a registry ID or a direct, regular .gguf basename.

    Absolute paths, separators, ``..``, symlinks and hardlinks are never
    accepted from config/API input.  The caller still revalidates on open.
    """
    if not model_id:
        return None
    ensure_dirs()
    if not isinstance(model_id, str) or len(model_id) > 255:
        raise ValueError("некорректный ID модели")
    if model_id in MODEL_REGISTRY:
        name = MODEL_REGISTRY[model_id]["url"].rsplit("/", 1)[-1]
    else:
        name = model_id
    if (name in {".", ".."} or Path(name).name != name or "/" in name
            or "\\" in name or "\x00" in name or ".." in name
            or not name.lower().endswith(".gguf")
            or not re.fullmatch(r"[\w][\w.-]*", name, re.UNICODE)):
        raise ValueError("модель должна быть direct .gguf basename в MODELS_DIR")
    root = MODELS_DIR.resolve(strict=True)
    candidate = root / name
    if candidate.is_symlink():
        raise ValueError("symlink модели запрещён")
    resolved = candidate.resolve(strict=False)
    if resolved.parent != root or resolved.name != name:
        raise ValueError("путь модели выходит за MODELS_DIR")
    if resolved.exists():
        st = resolved.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("модель должна быть обычным файлом без hardlink")
    return resolved


# ── Информация о железе ─────────────────────────────────────────────────────
def _meminfo() -> dict:
    info = {"total": 0, "available": 0}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            if k == "MemTotal":
                info["total"] = int(v.split()[0]) * 1024
            elif k == "MemAvailable":
                info["available"] = int(v.split()[0]) * 1024
    except Exception:
        pass
    return info


def hardware_info() -> dict:
    mem = _meminfo()
    total = mem["total"] or (os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
                             if hasattr(os, "sysconf") and platform.system() != "Windows" else 0)
    ram_gb = round(total / 1024**3, 1) if total else 0
    disk = shutil.disk_usage(str(DATA_DIR if DATA_DIR.exists() else HOME))
    gpu = _nvidia_name()
    gpu_count = 0
    gpu_discrete = 0
    try:
        from .hardware import gpu_inventory
        inv = gpu_inventory()
        gpu_count = len(inv)
        gpu_discrete = sum(1 for item in inv if item.get("discrete"))
    except Exception:  # noqa: BLE001 — информация о железе не должна ронять чат
        pass
    return {
        "os": f"{platform.system()} {platform.release()}",
        "arch": platform.machine(),
        "cpu": _cpu_name(),
        "cores": os.cpu_count() or 1,
        "ram_total_gb": ram_gb,
        "ram_free_gb": round(mem["available"] / 1024**3, 1) if mem["available"] else 0.0,
        "disk_free_gb": round(disk.free / 1024**3, 1),
        "disk_total_gb": round(disk.total / 1024**3, 1),
        "gpu": gpu,
        "gpu_count": gpu_count,
        "gpu_discrete": gpu_discrete,
        # рекомендуемая модель по объёму ОЗУ
        "recommended": _recommend(ram_gb, bool(gpu)),
    }


def _cpu_name() -> str:
    try:
        if platform.system() == "Linux":
            for line in Path("/proc/cpuinfo").read_text().splitlines():
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
        if platform.system() == "Darwin":
            import subprocess
            return subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"],
                                  capture_output=True, text=True).stdout.strip()
        if platform.system() == "Windows":
            return platform.processor() or "CPU"
    except Exception:
        pass
    return platform.machine()


def _gpu_name() -> str:
    """Вернуть все найденные GPU, а не только первый адаптер.

    В гибридной системе первым в lspci часто идёт встроенная Intel-графика.
    Старый код сразу делал return и поэтому скрывал AMD/NVIDIA ниже по списку.
    Приоритет вывода в BIOS не означает, что второй PCI-адаптер отсутствует.
    """
    import subprocess

    def _run(cmd: list[str]) -> str:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:  # noqa: BLE001
            return ""

    found: list[str] = []
    out = _run(["lspci"])
    for line in out.splitlines():
        low = line.lower()
        if not any(t in low for t in ("vga compatible", "3d controller", "display controller")):
            continue
        tail = line.split(": ", 1)[-1]
        for junk in ("Advanced Micro Devices, Inc. [AMD/ATI] ", "NVIDIA Corporation ",
                     "Intel Corporation ", "VGA compatible controller: ",
                     "3D controller: ", "Display controller: "):
            tail = tail.replace(junk, "")
        if tail.strip():
            found.append(tail.strip())

    if not found:
        out = _run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"])
        if out:
            for line in out.splitlines():
                name, _, mem = line.partition(",")
                found.append(f"{name.strip()} · {mem.strip()}" if mem else name.strip())

    if not found:
        vendors = {"0x10de": "NVIDIA", "0x1002": "AMD", "0x8086": "Intel"}
        try:
            for dev in sorted(Path("/sys/bus/pci/devices").iterdir()):
                if not Path(dev / "class").read_text(errors="replace").lower().startswith("0x03"):
                    continue
                vid = Path(dev / "vendor").read_text(errors="replace").strip().lower()
                if vid in vendors:
                    found.append(vendors[vid])
        except (OSError, ValueError):
            pass
    return " · ".join(dict.fromkeys(found))


# Старое имя оставлено, чтобы не ломать вызовы в других местах.
_nvidia_name = _gpu_name


def _recommend(ram_gb: float, has_gpu: bool) -> str:
    if has_gpu or ram_gb >= 12:
        return "qwen2.5-7b"
    if ram_gb >= 6:
        return "qwen2.5-3b"
    return "qwen2.5-1.5b"
