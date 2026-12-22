"""Safe image-generation backends and durable image jobs.

Поддерживаются два реальных пути:

* local-diffusers — только локальный каталог Diffusers с safetensors, только
  whitelist встроенного StableDiffusionPipeline, ``local_files_only=True`` и
  без ``trust_remote_code``;
* remote-openai — OpenAI-compatible ``/images/generations`` endpoint, строго
  выключен по умолчанию и активируется человеком отдельным переключателем.

Ни один backend не запускается из конфигурации модели. Модельный каталог
проверяется до импорта runtime, а результат пишется в ~/.sparkos/generated.
Запуск выполняется durable queue (resume/cancel/dedup/verifier сохраняются
общим jobs.py).
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any

from . import config, jobs, netsec

MODEL_REGISTRY: dict[str, dict[str, Any]] = {
    "sd-turbo": {
        "name": "Stable Diffusion Turbo (Diffusers + safetensors)",
        "directory": "sd-turbo",
        "format": "diffusers-safetensors",
        "pipeline": "StableDiffusionPipeline",
        "min_ram_gb": 8,
        "recommended_vram_gb": 4,
        "install_size": "несколько ГБ",
        "source_note": (
            "Установите проверенный каталог Diffusers вручную после отдельного "
            "approval; автоматическая загрузка без checksum отключена."
        ),
    },
}

MODEL_REQUEST_PATH = "image_model_requests.json"
MAX_PROMPT = 4000
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
_ALLOWED_PIPELINES = frozenset({"StableDiffusionPipeline"})
_SAFE_WEIGHT_EXTS = frozenset({".safetensors", ".json", ".txt", ".model", ".merges", ".vocab"})
_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _now_text() -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _model_path(model_id: str) -> Path:
    item = MODEL_REGISTRY.get(str(model_id or ""))
    if not item:
        raise ValueError("неизвестная image-модель")
    return (config.IMAGE_MODELS_DIR / str(item["directory"])).resolve()


def _runtime_status() -> dict[str, Any]:
    missing = [name for name in ("torch", "diffusers", "safetensors", "PIL")
               if importlib.util.find_spec(name) is None]
    return {
        "available": not missing,
        "missing": missing,
        "reason": "" if not missing else "Не установлены: " + ", ".join(missing),
        "runtime": "diffusers+safetensors",
    }


def _hardware_status() -> dict[str, Any]:
    try:
        hw = config.hardware_info()
        return {
            "ram_total_gb": float(hw.get("ram_total_gb") or 0),
            "gpu": str(hw.get("gpu") or ""),
            "gpu_count": int(hw.get("gpu_count") or 0),
        }
    except Exception:  # noqa: BLE001
        return {"ram_total_gb": 0.0, "gpu": "", "gpu_count": 0}


def validate_model_dir(path: Path, expected_pipeline: str = "StableDiffusionPipeline") -> dict[str, Any]:
    """Проверить локальную модель без запуска произвольного model code."""
    result: dict[str, Any] = {
        "path": str(path), "exists": path.is_dir(), "valid": False,
        "format": "diffusers-safetensors", "pipeline": "", "reason": "",
    }
    try:
        path = path.resolve()
    except (OSError, RuntimeError) as exc:
        result["reason"] = str(exc)
        return result
    if not path.is_dir():
        result["reason"] = "каталог модели не найден"
        return result
    index = path / "model_index.json"
    if not index.is_file():
        result["reason"] = "нет model_index.json (это не каталог Diffusers)"
        return result
    try:
        data = json.loads(index.read_text("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        result["reason"] = f"model_index.json не разобран: {exc}"
        return result
    if not isinstance(data, dict):
        result["reason"] = "model_index.json должен быть объектом"
        return result
    pipeline = str(data.get("_class_name") or "")
    result["pipeline"] = pipeline
    if pipeline not in _ALLOWED_PIPELINES or pipeline != expected_pipeline:
        result["reason"] = "pipeline не входит в закрытый список StableDiffusionPipeline"
        return result
    # These fields are common escape hatches for loading executable code.
    forbidden = [key for key in ("custom_pipeline", "trust_remote_code", "code_revision")
                 if data.get(key)]
    if forbidden:
        result["reason"] = "в конфигурации есть запрещённые code/custom-pipeline поля"
        return result
    unsafe = []
    weights = []
    try:
        for item in path.rglob("*"):
            if item.is_symlink():
                unsafe.append(str(item.relative_to(path)))
                continue
            if item.is_file():
                suffix = item.suffix.casefold()
                if suffix in {".bin", ".ckpt", ".pt", ".pth", ".pickle", ".pkl"}:
                    unsafe.append(str(item.relative_to(path)))
                if suffix == ".safetensors":
                    weights.append(item)
    except OSError as exc:
        result["reason"] = f"не удалось проверить файлы модели: {exc}"
        return result
    if unsafe:
        result["reason"] = "найдены symlink или небезопасные pickle/torch-веса"
        result["unsafe_files"] = unsafe[:20]
        return result
    if not weights:
        result["reason"] = "не найдены safetensors-веса"
        return result
    result.update({"valid": True, "weights": len(weights), "reason": ""})
    return result


def _local_status(model_id: str = "sd-turbo") -> dict[str, Any]:
    item = MODEL_REGISTRY.get(model_id)
    if not item:
        return {"available": False, "reason": "неизвестная модель", "model_id": model_id}
    runtime = _runtime_status()
    path = _model_path(model_id)
    validation = validate_model_dir(path, str(item.get("pipeline") or "StableDiffusionPipeline"))
    hw = _hardware_status()
    min_ram = float(item.get("min_ram_gb") or 0)
    resource_ok = not hw["ram_total_gb"] or hw["ram_total_gb"] >= min_ram
    reason = ""
    if not runtime["available"]:
        reason = runtime["reason"]
    elif not validation["valid"]:
        reason = validation["reason"]
    elif not resource_ok:
        reason = f"нужно минимум {min_ram:g} ГБ RAM, доступно {hw['ram_total_gb']:g} ГБ"
    return {
        "available": bool(runtime["available"] and validation["valid"] and resource_ok),
        "backend": "local-diffusers", "model_id": model_id,
        "model": item, "runtime": runtime, "validation": validation,
        "hardware": hw, "resource_ok": resource_ok, "reason": reason,
    }


def _remote_status() -> dict[str, Any]:
    c = config.load_config()
    enabled = bool(c.get("image_remote_enabled"))
    base = str(c.get("image_remote_base_url") or "").strip()
    model = str(c.get("image_remote_model") or "").strip()
    key = str(c.get("image_remote_key") or "").strip()
    key_origin = str(c.get("image_remote_key_origin") or "")
    reason = ""
    if not enabled:
        reason = "внешний image-backend выключен человеком"
    elif not base or not model:
        reason = "нужны адрес endpoint и имя модели"
    else:
        try:
            normalized = _https_url(base, "remote image endpoint", allow_query=False)
            origin = netsec.canonical_origin(normalized)
            if key and key_origin != origin:
                reason = ("сохранённый image key не привязан к этому origin; "
                          "введите ключ заново — он не будет отправлен")
        except (ValueError, netsec.NetworkError):
            reason = ("remote image endpoint должен быть HTTPS на порту 443 "
                      "без логина, query и fragment")
    return {
        "available": bool(enabled and base and model and not reason),
        "backend": "remote-openai-images", "enabled": enabled,
        "base_url": base, "model": model, "name": str(c.get("image_remote_name") or ""),
        "has_key": bool(key), "reason": reason,
    }


def status() -> dict[str, Any]:
    local_rows = {mid: _local_status(mid) for mid in MODEL_REGISTRY}
    remote = _remote_status()
    return {
        "backends": {
            "local": {
                "available": any(x.get("available") for x in local_rows.values()),
                "models": local_rows,
                "reason": "; ".join(sorted({x.get("reason", "") for x in local_rows.values() if x.get("reason")})),
            },
            "remote": remote,
        },
        "models": local_rows,
        "remote_enabled": remote["enabled"],
        "output_dir": str(config.IMAGE_OUTPUT_DIR),
    }


def select_backend(preference: str = "") -> dict[str, Any]:
    pref = str(preference or "auto").strip().casefold()
    if pref not in {"", "auto", "local", "remote"}:
        raise ValueError("backend должен быть auto, local или remote")
    local = next((row for row in (status().get("models") or {}).values() if row.get("available")), None)
    remote = _remote_status()
    if pref in {"", "auto", "local"} and local:
        return {"ok": True, "backend": "local", "model_id": local.get("model_id", "sd-turbo"),
                "reason": "локальный backend выбран первым; данные не покидают компьютер"}
    if pref == "local":
        return {"ok": False, "backend": "local", "reason":
                "локальный backend недоступен: " +
                str((next(iter((status().get("models") or {}).values()), {}) or {}).get("reason") or
                    "нет проверенной Diffusers-модели")}
    if pref in {"", "auto", "remote"} and remote.get("available"):
        return {"ok": True, "backend": "remote", "reason": "внешний backend включён человеком"}
    return {"ok": False, "reason": (
        "Нет доступного image-backend. Локальному нужны diffusers, torch, "
        "safetensors, Pillow и проверенный safetensors-каталог; внешний backend "
        "выключен или не настроен."
    ), "local": local or {}, "remote": remote}


def _validate_params(prompt: str, negative_prompt: str, width: int, height: int, steps: int) -> dict[str, Any]:
    prompt = str(prompt or "").strip()
    if not prompt:
        raise ValueError("нужен непустой prompt")
    if len(prompt) > MAX_PROMPT or len(str(negative_prompt or "")) > MAX_PROMPT:
        raise ValueError(f"prompt ограничен {MAX_PROMPT} символами")
    try:
        width, height, steps = int(width), int(height), int(steps)
    except (TypeError, ValueError) as exc:
        raise ValueError("width, height и steps должны быть числами") from exc
    if not (64 <= width <= 1536 and 64 <= height <= 1536 and width % 8 == 0 and height % 8 == 0):
        raise ValueError("размер изображения: от 64 до 1536, кратно 8")
    if not (1 <= steps <= 80):
        raise ValueError("steps должен быть от 1 до 80")
    return {"prompt": prompt, "negative_prompt": str(negative_prompt or "")[:MAX_PROMPT],
            "width": width, "height": height, "steps": steps}


def enqueue_generation(prompt: str, negative_prompt: str = "", width: int = 512,
                       height: int = 512, steps: int = 20, backend: str = "local") -> dict:
    params = _validate_params(prompt, negative_prompt, width, height, steps)
    if backend not in {"local", "remote"}:
        raise ValueError("неизвестный backend")
    selected = select_backend(backend)
    if not selected.get("ok"):
        raise ValueError(selected.get("reason") or "backend недоступен")
    if backend == "local":
        params["model_id"] = selected.get("model_id", "sd-turbo")
    payload = {**params, "backend": backend}
    # dedup hash lives in queue; raw prompt is not used as a stored dedup key.
    dedup = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return jobs.enqueue(
        "image_generation", payload,
        title="Изображение: " + params["prompt"][:120],
        dedup_key="image-generation:" + hashlib.sha256(dedup.encode("utf-8")).hexdigest(),
        verifier={"kind": "result_field", "field": "saved", "equals": True},
        metadata={"backend": backend, "model_id": params.get("model_id", "")},
        max_attempts=2,
    )


def _output_path(job_id: str) -> Path:
    if not re.fullmatch(r"job-[A-Za-z0-9_.:-]{1,96}", str(job_id)):
        raise ValueError("неверный id image-job")
    config.ensure_dirs()
    return config.IMAGE_OUTPUT_DIR / (str(job_id) + ".png")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _save_pil_image(image, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    part = output.with_suffix(".png.part")
    image.save(str(part), format="PNG", optimize=False)
    os.replace(part, output)


def _run_local(job: dict, ctx: jobs.JobContext, output: Path) -> dict[str, Any]:
    payload = job.get("payload") or {}
    model_id = str(payload.get("model_id") or "sd-turbo")
    local = _local_status(model_id)
    if not local.get("available"):
        raise RuntimeError("локальный image-backend больше недоступен: " + str(local.get("reason")))
    # Imports happen only after the static model validation above.
    import torch
    from diffusers import StableDiffusionPipeline

    model_dir = _model_path(model_id)
    device = "cuda" if bool(getattr(torch, "cuda", None)) and torch.cuda.is_available() else "cpu"
    dtype = torch.float16 if device == "cuda" else torch.float32
    pipe = StableDiffusionPipeline.from_pretrained(
        str(model_dir), local_files_only=True, torch_dtype=dtype,
        trust_remote_code=False,
    )
    pipe = pipe.to(device)
    ctx.heartbeat({"phase": "pipeline_loaded", "device": device, "model_id": model_id})
    ctx.check_cancelled()
    result = pipe(
        prompt=str(payload.get("prompt") or ""),
        negative_prompt=str(payload.get("negative_prompt") or "") or None,
        width=int(payload.get("width") or 512), height=int(payload.get("height") or 512),
        num_inference_steps=int(payload.get("steps") or 20),
    )
    ctx.check_cancelled()
    image = result.images[0]
    _save_pil_image(image, output)
    return {"device": device, "model_id": model_id}


def _https_url(raw: str, label: str, *, allow_query: bool = True) -> str:
    try:
        parsed = urllib.parse.urlsplit(str(raw or "").strip())
        if (parsed.scheme != "https" or parsed.username or parsed.password
                or parsed.port not in (None, 443) or not parsed.hostname
                or parsed.fragment or (parsed.query and not allow_query)):
            raise ValueError
        hostname = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        if not hostname:
            raise ValueError
        host = f"[{hostname}]" if ":" in hostname else hostname
        return urllib.parse.urlunsplit(
            ("https", host, parsed.path or "/", parsed.query if allow_query else "", ""))
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ValueError(
            f"{label} должен быть HTTPS без логина, fragment и нестандартного порта") from exc


def _read_response_bytes(url: str, headers: dict[str, str], timeout: int = 180, *,
                         method: str = "GET", data: bytes | None = None,
                         max_bytes: int = MAX_OUTPUT_BYTES) -> bytes:
    # allow_private preserves explicitly configured HTTPS loopback/LAN backends.
    # Every resolved address is still checked and the connection is DNS-pinned.
    # netsec rejects every 3xx response; no credential-bearing redirect is followed.
    with netsec.open_url(url, allow_private=True, method=method, headers=headers,
                         data=data, timeout=timeout,
                         max_response_bytes=max_bytes) as response:
        if not 200 <= response.status < 300:
            detail = netsec.error_detail(
                response.status, response.read(min(65_536, max_bytes)))
            raise RuntimeError(f"image endpoint ответил {response.status}: {detail[:200]}")
        return b"".join(response.iter_bytes(chunk_size=1024 * 1024))


def _run_remote(job: dict, ctx: jobs.JobContext, output: Path) -> dict[str, Any]:
    remote = _remote_status()
    if not remote.get("available"):
        raise RuntimeError("внешний image-backend не включён или не настроен")
    c = config.load_config()
    base = _https_url(str(c.get("image_remote_base_url") or ""),
                      "image endpoint", allow_query=False)
    origin = netsec.canonical_origin(base)
    key = str(c.get("image_remote_key") or "").strip()
    if key and (not key.isascii()
                or any(ord(char) < 32 or ord(char) == 127 for char in key)):
        raise RuntimeError("ключ image-backend содержит не-ASCII или control-символы")
    if key and str(c.get("image_remote_key_origin") or "") != origin:
        raise RuntimeError("image key не будет отправлен на другой или непривязанный origin")
    payload = job.get("payload") or {}
    body = json.dumps({
        "model": str(c.get("image_remote_model") or ""), "prompt": str(payload.get("prompt") or ""),
        "negative_prompt": str(payload.get("negative_prompt") or "") or None,
        "size": f"{int(payload.get('width') or 512)}x{int(payload.get('height') or 512)}",
        "n": 1, "response_format": "b64_json",
    }).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    try:
        response_bytes = _read_response_bytes(
            base.rstrip("/") + "/images/generations", headers,
            method="POST", data=body)
        data = json.loads(response_bytes.decode("utf-8", "replace"))
    except (OSError, netsec.NetworkError) as exc:
        raise RuntimeError(f"не удалось получить изображение: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"image endpoint вернул неверный JSON: {exc}") from exc
    ctx.heartbeat({"phase": "remote_result_received"})
    item = (data.get("data") or [None])[0] if isinstance(data, dict) else None
    if not isinstance(item, dict):
        raise RuntimeError("image endpoint не вернул data[0]")
    raw = b""
    if item.get("b64_json"):
        try:
            raw = base64.b64decode(str(item["b64_json"]), validate=True)
        except (ValueError, TypeError) as exc:
            raise RuntimeError("image endpoint вернул неверный b64_json") from exc
    elif item.get("url"):
        returned_url = _https_url(str(item["url"]), "URL результата")
        if netsec.canonical_origin(returned_url) != origin:
            raise RuntimeError("URL результата имеет другой origin; загрузка запрещена")
        try:
            raw = _read_response_bytes(returned_url, {"Accept": "image/*"})
        except (OSError, netsec.NetworkError) as exc:
            raise RuntimeError(f"не удалось загрузить изображение: {exc}") from exc
    else:
        raise RuntimeError("image endpoint не вернул b64_json или HTTPS URL")
    if len(raw) > MAX_OUTPUT_BYTES:
        raise RuntimeError("изображение больше 32 МБ")
    try:
        from PIL import Image
        from io import BytesIO
        image = Image.open(BytesIO(raw))
        image.load()
        _save_pil_image(image.convert("RGB"), output)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"результат не распознан как изображение: {exc}") from exc
    return {"model": str(c.get("image_remote_model") or ""), "remote": True}


def run_job(job: dict, ctx: jobs.JobContext) -> jobs.JobOutcome:
    """Worker handler для durable queue."""
    job_id = str(job.get("id") or "")
    payload = job.get("payload") or {}
    backend = str(payload.get("backend") or "")
    output = _output_path(job_id)
    try:
        ctx.check_cancelled()
        extra = _run_local(job, ctx, output) if backend == "local" else _run_remote(job, ctx, output) if backend == "remote" else None
        if extra is None:
            return jobs.JobOutcome.failure("неизвестный image backend")
        digest = _sha256(output)
        result = {
            "saved": True, "path": str(output), "image_url": f"/api/imagegen/jobs/{job_id}/image",
            "mime": "image/png", "size": output.stat().st_size, "sha256": digest,
            "backend": backend, **extra,
        }
        return jobs.JobOutcome.success(result, checkpoint={"phase": "saved", "sha256": digest})
    except jobs.JobCancelled:
        output.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001
        output.unlink(missing_ok=True)
        return jobs.JobOutcome.failure(f"image generation: {type(exc).__name__}: {exc}", retryable=True)


def image_for_job(job: dict | None) -> Path | None:
    if not job or job.get("status") != "succeeded":
        return None
    result = job.get("result") or {}
    raw = str(result.get("path") or "") if isinstance(result, dict) else ""
    try:
        path = Path(raw).expanduser().resolve()
        root = config.IMAGE_OUTPUT_DIR.resolve()
        if path.is_file() and (path == root or root in path.parents) and path.suffix == ".png":
            return path
    except (OSError, RuntimeError):
        pass
    return None


def _request_data() -> list[dict]:
    path = config.DATA_DIR / MODEL_REQUEST_PATH
    try:
        data = json.loads(path.read_text("utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _write_request_data(data: list[dict]) -> None:
    config.ensure_dirs()
    path = config.DATA_DIR / MODEL_REQUEST_PATH
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data[-50:], ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, path)


def request_model_install(model_id: str) -> dict[str, Any]:
    if model_id not in MODEL_REGISTRY:
        raise ValueError("неизвестная image-модель")
    rows = _request_data()
    pending = next((x for x in reversed(rows) if x.get("model_id") == model_id and x.get("status") == "pending"), None)
    if pending:
        req = pending
    else:
        import uuid
        req = {"id": "img-model-" + uuid.uuid4().hex[:12], "model_id": model_id,
               "status": "pending", "created": _now_text(),
               "reason": MODEL_REGISTRY[model_id]["source_note"]}
        rows.append(req)
        _write_request_data(rows)
    item = MODEL_REGISTRY[model_id]
    return {"ok": True, "request_id": req["id"], "model_id": model_id,
            "status": req["status"], "requires_approval": True,
            "message": (
                f"Заявка {req['id']} создана для тяжёлой модели «{item['name']}». "
                "Скачивание не началось. Отдельно подтвердите установку и используйте "
                "проверенный safetensors-каталог; произвольный model code SparkOS не выполняет."
            )}


def approve_model_install(request_id: str, confirm: bool = False) -> dict[str, Any]:
    if not confirm:
        return {"ok": False, "error": "Установка image-модели требует отдельного подтверждения."}
    rows = _request_data()
    row = next((x for x in rows if x.get("id") == request_id), None)
    if not row:
        return {"ok": False, "error": "Заявка на image-модель не найдена"}
    if row.get("status") != "pending":
        return {"ok": False, "error": f"Заявка уже {row.get('status')}"}
    row["status"] = "approved_manual"
    row["approved_at"] = _now_text()
    _write_request_data(rows)
    return {"ok": True, "request_id": request_id, "model_id": row.get("model_id"),
            "status": row["status"],
            "message": "Approval записан. Теперь положите проверенный каталог Diffusers в ~/.sparkos/image-models и обновите статус; автоматическая загрузка без checksum не выполняется."}


__all__ = [
    "MODEL_REGISTRY", "MODEL_REQUEST_PATH", "approve_model_install", "enqueue_generation",
    "image_for_job", "request_model_install", "run_job", "select_backend", "status",
    "validate_model_dir",
]
