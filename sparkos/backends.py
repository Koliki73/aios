"""
SparkOS — внешние модели по API (OpenAI-совместимый протокол).

Зачем это нужно
───────────────
Локальная модель на 1.5B работает на процессоре со скоростью 2–5 символов в
секунду и на сложных вопросах путается. «Дом для ИИ» должен уметь больше:
если у человека есть ключ от внешнего сервиса (OpenRouter, Groq, DeepSeek,
Together, свои vLLM/Ollama/LM Studio в сети) — он должен подключаться двумя
полями в интерфейсе, без терминала и без правки файлов.

Почему именно OpenAI-совместимый протокол
─────────────────────────────────────────
Один и тот же код (POST /chat/completions, поток SSE, Bearer-ключ) понимают
почти все: OpenAI, OpenRouter, Groq, DeepSeek, Mistral, Together, Fireworks,
а также локальные vLLM, Ollama (/v1), LM Studio, llama.cpp server. То есть
«подключить модель» = вписать адрес и ключ, а не писать интеграцию под
каждый сервис.

Правила, которые зашиты в код, а не в промпт
────────────────────────────────────────────
1. Облако ВЫКЛЮЧЕНО по умолчанию. Включить можно только осознанно.
2. Ключ хранится ТОЛЬКО локально в ~/.sparkos/config.json, в интерфейсе
   показывается замаскированным и никогда не уходит никуда, кроме самого
   внешнего сервера (в заголовке Authorization).
3. Если выбрана облачная модель — файловые инструменты (чтение/запись
   файлов, команды, установка) НЕ ПРЕДОСТАВЛЯЮТСЯ. Разговор с облаком
   идёт без доступа к диску. Это ограничение на уровне tools.py, а не
   просьба к модели.
4. Приватность не «в мелком шрифте»: перед включением человек видит, что
   его вопросы будут уходить на конкретный сервер.
"""
from __future__ import annotations

import base64
import json
import mimetypes
import re
import urllib.error
import urllib.request
from pathlib import Path

from . import config, netsec


MAX_STREAM_BYTES = 16 * 1024 * 1024


def _clean(body: str) -> str:
    """
    Убрать из ответа сервера HTML-обёртку и лишние пробелы.

    Серверы (в том числе Cloudflare) на ошибку отвечают целой веб-страницей.
    Показывать человеку <!DOCTYPE html><html>… бессмысленно и страшно; нам
    нужно только «401 — неверный ключ».
    """
    body = re.sub(r"<[^>]+>", " ", body or "")
    body = re.sub(r"\s+", " ", body).strip()
    return body[:200]


class RemoteError(RuntimeError):
    """Ошибка внешнего сервера — показывается человеку словами."""


def _cfg() -> dict:
    return config.load_config()


def enabled() -> bool:
    """Включено ли облако человеком (по умолчанию — нет)."""
    return bool(_cfg().get("remote_enabled"))


def active() -> bool:
    """
    Пойдёт ли следующий ответ на внешний сервер.

    Нужны одновременно: разрешение человека, адрес, ключ и имя модели.
    Проверяем всё — иначе получим непонятную ошибку на середине ответа.
    """
    c = _cfg()
    return bool(
        c.get("remote_enabled")
        and (c.get("remote_base_url") or "").strip()
        and (c.get("remote_model") or "").strip()
    )


def label() -> str:
    """Короткое имя для шапки интерфейса: что сейчас отвечает."""
    c = _cfg()
    if active():
        return c.get("remote_name") or c.get("remote_model") or "внешняя модель"
    return ""


def mask(key: str) -> str:
    """Показать ключ человеку, не раскрывая его целиком."""
    key = (key or "").strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "•" * len(key)
    return key[:4] + "•" * 8 + key[-4:]


# ── проверка подключения ────────────────────────────────────────────────────
def _headers(key: str, extra: dict | None = None) -> dict:
    """
    Заголовки запроса. Ключ обязан быть латиницей: в HTTP-заголовках другие
    символы недопустимы. Без этой проверки urllib падал с загадочным
    «'latin-1' codec can't encode characters», и человек не понимал, что
    виноват ключ, скопированный с кириллицей или с невидимым символом.
    """
    k = (key or "").strip()
    if k and not k.isascii():
        raise RemoteError(
            "Ключ содержит символы не из латиницы (возможно, скопировался "
            "с лишним или с русской буквой). Скопируйте ключ заново — "
            "он состоит только из латинских букв, цифр и дефисов."
        )
    h = {"Accept": "application/json"}
    if k:
        h["Authorization"] = f"Bearer {k}"
    if extra:
        h.update(extra)
    return h


def _url(base: str, path: str) -> str:
    base = (base or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "https://" + base
    return base + path


# ── проверка подключения ────────────────────────────────────────────
def origin_for_base(base: str) -> str:
    return netsec.canonical_origin(_url(base, ""))


def _check_key_origin(base: str, key: str, credential_origin: str | None) -> None:
    origin = origin_for_base(base)
    if credential_origin is not None and credential_origin != origin:
        raise RemoteError("saved key привязан к другому origin; введите ключ заново для этого сервера")
    if key and origin.startswith("http://"):
        from urllib.parse import urlsplit
        host = (urlsplit(origin).hostname or "").lower()
        if host not in {"localhost", "127.0.0.1", "::1"}:
            raise RemoteError("Bearer key по обычному HTTP разрешён только для loopback; используйте HTTPS")


def saved_key_for_base(base: str) -> str:
    """Return a saved key only for its exact original scheme/host/port."""
    c = _cfg()
    key = str(c.get("remote_key") or "")
    if not key:
        return ""
    saved_origin = str(c.get("remote_key_origin") or "")
    if not saved_origin or saved_origin != origin_for_base(base):
        raise RemoteError("сохранённый ключ не будет отправлен на другой origin; введите его заново")
    return key


def list_models(base: str, key: str, timeout: int = 20, credential_origin: str | None = None) -> list[str]:
    """
    Список моделей у внешнего сервера (GET /models).

    Нужен, чтобы человек выбирал модель из списка, а не угадывал её
    название по буквам: одна опечатка — и «модель не найдена».
    """
    _check_key_origin(base, key, credential_origin)
    try:
        with netsec.open_url(_url(base, "/models"), allow_private=True,
                             headers=_headers(key), timeout=timeout) as response:
            if not 200 <= response.status < 300:
                detail = netsec.error_detail(response.status, response.read(65_536))
                raise RemoteError(f"Сервер ответил {response.status}: {detail}")
            data = json.loads(response.read(1024 * 1024).decode("utf-8", "replace") or "{}")
    except RemoteError:
        raise
    except (OSError, ValueError, json.JSONDecodeError, netsec.NetworkError) as exc:
        raise RemoteError(f"Ошибка связи: {exc}") from exc

    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    out: list[str] = []
    for it in items:
        if isinstance(it, dict) and isinstance(it.get("id"), str):
            out.append(it["id"])
    return sorted(out)


# ── генерация ───────────────────────────────────────────────────────────────
def stream(messages: list[dict], timeout: int = 120):
    """
    Поток ответа внешнего сервера. Отдаёт события как локальный движок:

        {"type": "token", "t": "..."}
        {"type": "done"}
        {"type": "error", "message": "..."}

    Разбор SSE-сream'а сделан здесь, чтобы агент и сервер не знали,
    локальная модель отвечает или внешняя: для них протокол один.
    """
    c = _cfg()
    base = (c.get("remote_base_url") or "").strip()
    key = (c.get("remote_key") or "").strip()
    model = (c.get("remote_model") or "").strip()
    if not (base and model):
        yield {"type": "error", "message":
               "Внешняя модель не настроена: укажите адрес сервера и название модели."}
        return

    try:
        origin = origin_for_base(base)
        saved_origin = str(c.get("remote_key_origin") or "")
        if key and (not saved_origin or saved_origin != origin):
            yield {"type": "error", "message":
                   "Сохранённый ключ привязан к другому origin или не имеет привязки. "
                   "Введите ключ заново и сохраните именно этот HTTPS endpoint."}
            return
        _check_key_origin(base, key, saved_origin if key else None)
    except (RemoteError, netsec.NetworkError) as exc:
        yield {"type": "error", "message": str(exc)}
        return

    body = json.dumps({
        "model": model,
        "messages": messages,
        "stream": True,
        "temperature": float(c.get("temperature", 0.7)),
    }).encode("utf-8")

    try:
        hdrs = _headers(key, {"Content-Type": "application/json",
                              "Accept": "text/event-stream"})
    except RemoteError as e:
        yield {"type": "error", "message": str(e)}
        return
    try:
        resp = netsec.open_url(
            _url(base, "/chat/completions"), allow_private=True, method="POST",
            data=body, timeout=timeout, max_response_bytes=MAX_STREAM_BYTES,
            headers=_headers(key, {"Content-Type": "application/json",
                                   "Accept": "text/event-stream"}))
        if not 200 <= resp.status < 300:
            detail = netsec.error_detail(resp.status, resp.read(65_536))
            resp.close()
            yield {"type": "error", "message": f"Внешний сервер ответил {resp.status}. {detail}"}
            return
    except (OSError, netsec.NetworkError, RemoteError) as exc:
        yield {"type": "error", "message": f"Нет связи с внешним сервером: {exc}"}
        return

    try:
        streamed = 0
        while True:
            raw = resp.readline(65_536)
            streamed += len(raw)
            if streamed > MAX_STREAM_BYTES:
                yield {"type": "error",
                       "message": f"Поток превысил кумулятивный лимит {MAX_STREAM_BYTES} байт."}
                return
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("error"):
                err = obj["error"]
                msg = err.get("message") if isinstance(err, dict) else str(err)
                yield {"type": "error", "message": f"Сервер сообщил: {msg}"}
                return
            try:
                piece = obj["choices"][0].get("delta", {}).get("content")
            except (KeyError, IndexError, AttributeError):
                piece = None
            if piece:
                yield {"type": "token", "t": piece}
        yield {"type": "done"}
    except Exception as e:  # noqa: BLE001
        yield {"type": "error", "message": f"Поток прервался: {e}"}
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass


# ── optional vision через тот же OpenAI-compatible сервер ───────────────────
def vision_active() -> bool:
    """Отправка изображений разрешена только отдельным переключателем."""
    return bool(_cfg().get("vision_remote_enabled")) and active()


def _message_text(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict) and item.get("type") in {"text", "output_text"}:
                parts.append(str(item.get("text") or ""))
        return "\n".join(x for x in parts if x).strip()
    return str(value or "").strip()


def describe_image(path: Path | str, question: str, timeout: int = 120) -> dict:
    """Отправить изображение на явно разрешённый vision-capable endpoint."""
    if not vision_active():
        return {"ok": False, "reason": "vision_remote_enabled выключен или remote не настроен"}
    p = Path(path).expanduser()
    try:
        if not p.is_file():
            return {"ok": False, "reason": "изображение не найдено"}
        if p.stat().st_size > 20 * 1024 * 1024:
            return {"ok": False, "reason": "изображение больше 20 МБ"}
        mime = mimetypes.guess_type(p.name)[0] or "image/png"
        if not mime.startswith("image/"):
            return {"ok": False, "reason": "файл не имеет image/* MIME-типа"}
        encoded = base64.b64encode(p.read_bytes()).decode("ascii")
    except OSError as exc:
        return {"ok": False, "reason": str(exc)}

    c = _cfg()
    base = (c.get("remote_base_url") or "").strip()
    key = (c.get("remote_key") or "").strip()
    model = (c.get("remote_model") or "").strip()
    try:
        origin = origin_for_base(base)
        saved_origin = str(c.get("remote_key_origin") or "")
        if key and (not saved_origin or saved_origin != origin):
            return {"ok": False, "reason": "saved key не совпадает с origin; введите его заново"}
        _check_key_origin(base, key, saved_origin if key else None)
    except (RemoteError, netsec.NetworkError) as exc:
        return {"ok": False, "reason": str(exc)}
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": str(question or "Что на этом изображении?")[:4000]},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
        ]}],
        "stream": False,
        "temperature": float(c.get("temperature", 0.2)),
    }).encode("utf-8")
    try:
        with netsec.open_url(
                _url(base, "/chat/completions"), allow_private=True, method="POST",
                data=body, timeout=timeout,
                headers=_headers(key, {"Content-Type": "application/json"})) as resp:
            raw = resp.read(4 * 1024 * 1024)
            if not 200 <= resp.status < 300:
                return {"ok": False, "reason": f"vision endpoint ответил {resp.status}: " +
                        netsec.error_detail(resp.status, raw)}
            data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except (OSError, ValueError, json.JSONDecodeError, netsec.NetworkError, RemoteError) as exc:
        return {"ok": False, "reason": f"vision endpoint недоступен: {exc}"}

    try:
        choice = (data.get("choices") or [])[0]
        text = _message_text((choice.get("message") or {}).get("content"))
    except (AttributeError, IndexError, KeyError, TypeError):
        text = ""
    if not text:
        return {"ok": False, "reason": "vision-модель не вернула текст"}
    return {"ok": True, "text": text[:12000], "backend": "remote-vision", "model": model}


# ── умолчания для известных сервисов ────────────────────────────────────────
# Человеку не нужно знать адрес: выбирает сервис из списка — адрес
# подставляется сам. Свой сервер — последний пункт, там поля пустые.
PRESETS = [
    {"id": "openrouter", "name": "OpenRouter", "url": "https://openrouter.ai/api/v1",
     "hint": "Много моделей, есть бесплатные. Ключ: openrouter.ai/keys"},
    {"id": "groq", "name": "Groq", "url": "https://api.groq.com/openai/v1",
     "hint": "Очень быстро. Ключ: console.groq.com/keys"},
    {"id": "deepseek", "name": "DeepSeek", "url": "https://api.deepseek.com/v1",
     "hint": "Дешево и по-русски хорошо. Ключ: platform.deepseek.com"},
    {"id": "openai", "name": "OpenAI", "url": "https://api.openai.com/v1",
     "hint": "Ключ: platform.openai.com/api-keys"},
    {"id": "mistral", "name": "Mistral", "url": "https://api.mistral.ai/v1",
     "hint": "Ключ: console.mistral.ai/api-keys"},
    {"id": "ollama", "name": "Ollama на своём компьютере",
     "url": "http://127.0.0.1:11434/v1",
     "hint": "Ключ не нужен. Запустите: ollama serve"},
    {"id": "lmstudio", "name": "LM Studio на своём компьютере",
     "url": "http://127.0.0.1:1234/v1",
     "hint": "Ключ не нужен. Включите Local Server в LM Studio"},
    {"id": "custom", "name": "Свой сервер", "url": "",
     "hint": "Любой OpenAI-совместимый: vLLM, llama.cpp server, TGI"},
]
