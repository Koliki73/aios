"""
SparkOS — модель-движок поверх llama.cpp (llama-cpp-python).

Ядро запускает GGUF-модель прямо на железе пользователя.
Если llama-cpp-python или файл модели ещё не готовы — ядро честно
сообщает об этом в чат и подсказывает, что сделать (система не «врёт»).
"""
from __future__ import annotations

import inspect
import queue
import threading
import time
from pathlib import Path

from . import backends, config


class EngineNotReady(RuntimeError):
    pass


class ModelEngine:
    """Ленивая загрузка модели + потоковая генерация с отменой."""

    def __init__(self) -> None:
        self._llm = None
        self._loaded_id: str | None = None
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._busy = False
        self._unload_requested = False
        self._state = "idle"
        self._last_error = ""
        self._state_at = time.time()
        self._generation = 0
        self._gpu_layers_used = 0

    def _transition(self, state: str, error: str = "") -> None:
        with self._lock:
            self._state = state
            self._last_error = (error or "")[-1000:]
            self._state_at = time.time()

    def _mark_error(self, error: str) -> None:
        self._transition("error", error)

    # ── состояние ──────────────────────────────────────────────────────────
    @property
    def ready(self) -> bool:
        """Return a boolean even for malformed or hostile local config.

        ``config.model_path`` deliberately raises on traversal, links and bad
        basenames.  A status endpoint must turn that into ``not ready``, not a
        500 response; generation separately fails closed in ``_ensure``.
        """
        try:
            # Если человек подключил внешнюю модель — локальный файл не нужен.
            if backends.active():
                return True
            cfg = config.load_config()
            mid = cfg.get("active_model")
            if not mid:
                return False
            p = config.model_path(mid)
            if not p or not p.exists():
                return False
            from . import models
            return bool(models.model_profile(p).get("ready"))
        except Exception:
            return False

    def status(self) -> dict:
        remote = False
        profile = {}
        path_error = ""
        try:
            cfg = config.load_config()
            mid = cfg.get("active_model")
            remote = bool(backends.active())
            try:
                p = config.model_path(mid) if mid else None
            except Exception as exc:
                p = None
                path_error = str(exc)[:500]
                profile = {"valid": False, "ready": False,
                           "reason": path_error or "некорректный active_model"}
            if not remote and p and p.exists() and not path_error:
                try:
                    from . import models
                    profile = models.model_profile(p)
                except Exception as exc:
                    profile = {"valid": False, "ready": False, "reason": str(exc)[:500]}
        except Exception as exc:
            # Keep the response contract total: config I/O and malformed values
            # are reported as an unavailable local model, never as a crash.
            cfg = {}
            mid = None
            p = None
            path_error = str(exc)[:500]
            profile = {"valid": False, "ready": False,
                       "reason": path_error or "конфигурация недоступна"}
        with self._lock:
            loaded = self._loaded_id == mid and self._llm is not None
            busy = self._busy
            state = self._state
            last_error = self._last_error
            state_at = self._state_at
            generation = self._generation
            unload_requested = self._unload_requested
        if remote:
            lifecycle = "remote"
        elif not mid:
            lifecycle = "not_selected"
        elif path_error:
            lifecycle = "invalid_model"
        elif not p or not p.exists():
            lifecycle = "not_downloaded"
        elif profile and not profile.get("valid", False):
            lifecycle = "invalid_model"
        elif profile and not profile.get("ready", False):
            lifecycle = "unavailable"
        elif busy:
            lifecycle = "reloading" if unload_requested else ("loading" if not loaded else "generating")
        elif state == "error":
            lifecycle = "error"
        elif loaded:
            lifecycle = "ready"
        elif generation:
            lifecycle = "unloaded"
        else:
            lifecycle = "available"
        return {
            "model": mid,
            "model_name": (backends.label() if remote else
                           config.MODEL_REGISTRY.get(mid, {}).get("name", mid or "")
                           if isinstance(mid, str) else ""),
            "downloaded": bool(p and p.exists()),
            "model_validation": profile,
            "loaded": loaded,
            "busy": busy,
            "state": lifecycle,
            "state_at": state_at,
            "generation": generation,
            "last_error": last_error,
            "recoverable": lifecycle in {"unloaded", "error", "available", "loading", "reloading"},
            # откуда придёт ответ: иначе человек не поймёт, почему «модель»
            # вдруг отвечает мгновенно и не грузит процессор
            "backend": "remote" if remote else "local",
            # ── ГДЕ СЧИТАЕТСЯ ────────────────────────────────────────────
            # Человек должен видеть, работает ли видеокарта: от этого
            # скорость отличается в 5–20 раз, и без подписи непонятно,
            # «так и должно быть» или «что-то не включилось».
            "gpu_support": self._gpu_available(),
            "gpu_layers": getattr(self, "_gpu_layers_used", 0),
        }

    def cancel(self) -> None:
        self._cancel.set()

    def acquire_isolated_run(self) -> bool:
        """Reserve parent inference and drop its idle model reference.

        A scheduled child has its own model process.  Without this reservation
        chat and scheduler could load two large models concurrently.  The
        parent deliberately stays unloaded; its next chat reloads on demand.
        """
        remote = bool(backends.active())
        with self._lock:
            if self._busy:
                return False
            self._busy = True
            self._generation += 1
            self._llm = None
            self._loaded_id = None
            self._unload_requested = False
            self._state = "remote" if remote else "loading"
            self._last_error = ""
            self._state_at = time.time()
            return True

    def release_isolated_run(self) -> None:
        """Release the parent reservation; never restore a second model copy."""
        try:
            remote = bool(backends.active())
        except Exception:  # config failure must not strand the busy flag
            remote = False
        with self._lock:
            self._llm = None
            self._loaded_id = None
            self._busy = False
            self._unload_requested = False
            self._state = "remote" if remote else "unloaded"
            self._last_error = ""
            self._state_at = time.time()

    def prepare_isolated_child(self) -> None:
        """Reset only child-local state inherited through a synthetic fork."""
        try:
            remote = bool(backends.active())
        except Exception:
            remote = False
        with self._lock:
            self._llm = None
            self._loaded_id = None
            self._busy = False
            self._cancel.clear()
            self._unload_requested = False
            self._state = "remote" if remote else "unloaded"
            self._last_error = ""
            self._state_at = time.time()

    # ── загрузка ───────────────────────────────────────────────────────────
    def _ensure(self):
        cfg = config.load_config()
        mid = cfg.get("active_model")
        if not mid:
            raise EngineNotReady(
                "Модель ещё не выбрана. Открой раздел «Модели» слева и скачай подходящую — "
                "SparkOS рекомендует ту, что помечена зелёной плашкой «Рекомендуем»."
            )
        try:
            path = config.model_path(mid)
        except Exception as exc:
            raise EngineNotReady(
                "Активная модель имеет некорректный или небезопасный путь. "
                "Откройте «Модели» и выберите модель заново; файл не был загружен."
            ) from exc
        if not path or not path.exists():
            raise EngineNotReady(
                f"Файл модели «{mid}» не найден. Зайди в «Модели» и скачай её — "
                "после этого чат сразу заработает."
            )

        # ── МОДЕЛЬ ИЗ НЕСКОЛЬКИХ ФАЙЛОВ ───────────────────────────────────
        # Большие модели (например Qwen4-35B) публикуют шардами:
        # «...-00001-of-00002.gguf» + «...-00002-of-00002.gguf». Движку
        # нужен ПЕРВЫЙ файл — остальные он находит сам по имени. Если дать
        # второй, он не загрузится; если дать неполный набор — тоже.
        from . import models as _models
        try:
            parts = _models.shard_group(path)
            if len(parts) > 1 or _models._shard_info(path):
                info = _models._shard_info(path) or {}
                total = info.get("total", len(parts))
                if len(parts) < total:
                    raise EngineNotReady(
                        f"Модель «{mid}» скачана не полностью: файлов {len(parts)} из {total}.\n\n"
                        "Что сделать: откройте раздел «Модели» — там написано, каких "
                        "файлов не хватает. Скачайте остальные в ту же папку "
                        f"({config.MODELS_DIR})."
                    )
                # всегда даём движку первый файл группы
                path = next((p for p in parts
                             if (_models._shard_info(p) or {}).get("idx") == 1), path)
            profile = _models.model_profile(path)
        except EngineNotReady:
            raise
        except Exception as exc:
            raise EngineNotReady(
                "Локальная модель не прошла безопасную проверку и не будет загружена. "
                "Выберите или загрузите модель заново в разделе «Модели»."
            ) from exc
        if not profile.get("valid"):
            raise EngineNotReady(
                f"Файл «{mid}» не прошёл проверку GGUF: "
                f"{profile.get('reason') or 'неизвестная структура'}. "
                "Расширение .gguf само по себе не означает совместимость."
            )
        if not profile.get("shards_complete", True):
            raise EngineNotReady(profile.get("reason") or "Неполный набор шардов GGUF.")
        if not profile.get("resource_ok", True):
            raise EngineNotReady(profile.get("reason") or "Модели не хватает ресурсов.")
        if not profile.get("backend_available"):
            raise EngineNotReady(
                profile.get("reason") or "В системе нет рабочего llama.cpp backend."
            )
        if not profile.get("runtime_compatible"):
            raise EngineNotReady(profile.get("reason") or "Архитектура модели не поддержана.")
        if self._llm is not None and self._loaded_id == mid:
            self._transition("ready")
            return self._llm

        with self._lock:
            if self._llm is not None and self._loaded_id == mid:
                self._transition("ready")
                return self._llm
            self._state = "loading"
            self._last_error = ""
            self._state_at = time.time()
            try:
                from llama_cpp import Llama  # тяжёлый импорт — только при первом запросе
            except ImportError as e:
                # Сообщение для ЧЕЛОВЕКА, а не для разработчика. Раньше здесь
                # стояло «Установи: pip install llama-cpp-python» — команда,
                # которую в SparkOS некуда вводить: терминала в интерфейсе нет.
                # Такое сообщение человек прочитать может, а сделать по нему —
                # нет. Поэтому говорим, что случилось и что делать на самом деле.
                raise EngineNotReady(
                    "Модель не может запуститься: в системе нет движка для "
                    "локальных моделей (llama.cpp) — его не удалось поставить "
                    "при первой настройке, обычно из-за отсутствия интернета.\n\n"
                    "Что сделать: подключите ноутбук к сети (кабель или Wi-Fi) "
                    "и перезагрузите его — установка повторится сама. Модели "
                    "тоже нужен интернет: она скачивается один раз, потом "
                    "работает без сети."
                    f"\n\n(для диагностики: {e})"
                ) from e

            self._llm = None
            self._loaded_id = None
            layers = self._gpu_layers(cfg)
            kwargs = dict(
                model_path=str(path),
                n_ctx=int(cfg.get("context_size") or 4096),
                n_threads=int(cfg.get("threads") or max(1, (__import__("os").cpu_count() or 4) - 1)),
                n_gpu_layers=layers,
                verbose=False,
            )
            try:  # разные версии llama-cpp-python принимают chat_format не всегда
                sig = inspect.signature(Llama.__init__)
                if "chat_format" in sig.parameters:
                    kwargs["chat_format"] = "chatml"
            except (TypeError, ValueError):
                pass
            # ── ЕСЛИ НА ВИДЕОКАРТЕ НЕ ПОМЕСТИЛОСЬ — НЕ ПАДАЕМ ──────────
            # Практика на AMD: игра выела видеопамять, драйвер отдал меньше,
            # чем ожидалось. llama.cpp в этом случае бросает ошибку выделения.
            # Человеку нужен ответ, а не «ошибка в движке», поэтому пробуем
            # ступенями: все слои → половина → процессор. В лог пишем, что
            # получилось, — это видно в «Настройках».
            attempts = [kwargs["n_gpu_layers"]]
            if kwargs["n_gpu_layers"] > 0:
                attempts += [max(1, kwargs["n_gpu_layers"] // 2), 0]
            last_err: Exception | None = None
            for i, layers in enumerate(attempts):
                kwargs["n_gpu_layers"] = layers
                try:
                    llm = Llama(**kwargs)
                    self._gpu_layers_used = layers
                    self._llm = llm
                    self._loaded_id = mid
                    self._state = "ready"
                    self._last_error = ""
                    self._state_at = time.time()
                    return llm
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    msg = str(e).lower()
                    if i + 1 < len(attempts) and any(
                            t in msg for t in ("alloca", "memory", "buffer",
                                               "vulkan", "gpu", "vram")):
                        continue      # это нехватка видеопамяти — пробуем меньше
                    self._state = "error"
                    self._last_error = msg[-1000:]
                    self._state_at = time.time()
                    raise
            message = str(last_err) if last_err else "модель не загрузилась"
            self._state = "error"
            self._last_error = message[-1000:]
            self._state_at = time.time()
            raise last_err if last_err else RuntimeError(message)

    # ── СКОЛЬКО СЛОЁВ ОТДАТЬ ВИДЕОКАРТЕ ───────────────────────────────────
    # Раньше значение брали из настроек, а по умолчанию там 0 — то есть
    # видеокарта не использовалась НИКОГДА, даже если она есть. Владелец
    # 12.12.2026: «8gb rtx570» — карта есть, а система считала на CPU.
    #
    # Теперь: если в сборке движка есть поддержка видеокарты (Vulkan или
    # CUDA) и карта найдена — по умолчанию отдаём ей ВСЕ слои. Если не
    # хватит видеопамяти, llama.cpp честно упадёт с ошибкой выделения, и
    # тогда сервер повторит попытку с половиной слоёв, потом с CPU.
    # Значение из настроек (если человек его задал) уважается всегда.
    def _gpu_available(self) -> str:
        """'' — нет поддержки; 'vulkan'/'cuda' — есть библиотека."""
        try:
            import llama_cpp as _lc
            lib = Path(_lc.__file__).parent / "lib"
            if any(lib.glob("libggml-vulkan.so*")):
                return "vulkan"
            if any(lib.glob("libggml-cuda.so*")):
                return "cuda"
        except Exception as e:  # noqa: BLE001
            # Раньше здесь стояло `pass` — и опечатка в этом методе (забытый
            # импорт Path) молча превращала «видеокарта есть» в «карты нет»
            # на ЛЮБОЙ машине. Теперь причина видна в журнале.
            print(f"SparkOS: проверка видеокарты не удалась: {e}", flush=True)
        return ""

    def _gpu_layers(self, cfg: dict) -> int:
        explicit = cfg.get("gpu_layers")
        if explicit is not None and int(explicit) > 0:
            return int(explicit)          # человек задал сам — не спорим
        if not self._gpu_available():
            return 0
        try:
            from . import config as _cfg
            if not _cfg._gpu_name():
                return 0                  # библиотека есть, карты нет
        except Exception:  # noqa: BLE001
            return 0
        return 99                          # «все слои, сколько влезет»

    def unload(self) -> None:
        """Запросить выгрузку без обрыва активного worker-потока."""
        self._cancel.set()
        with self._lock:
            self._unload_requested = True
            self._generation += 1
            if self._busy:
                self._state = "reloading"
                self._state_at = time.time()
                return
            self._llm = None
            self._loaded_id = None
            self._unload_requested = False
            self._state = "unloaded"
            self._last_error = ""
            self._state_at = time.time()

    # ── генерация ──────────────────────────────────────────────────────────
    def _messages(self, history: list[dict], files: list[dict]) -> list[dict]:
        """
        Собрать контекст под размер модели.

        Раньше сюда уходила ВСЯ история без ограничений. На ctx=4096 это
        означает: длинный чат переполняет контекст, модель начинает
        «съезжать» или llama.cpp обрезает начало вместе с системным промптом
        (где живёт память). Теперь бюджет символов считается от n_ctx:
        примерно 2 символа на токен для русского, минус место на ответ.

        Старые сообщения не выбрасываются совсем: они сжимаются до короткой
        выжимки, чтобы «о чём мы говорили» не терялось.
        """
        cfg = config.load_config()
        ctx_tokens = int(cfg.get("context_size") or 4096)
        # ~2 символа на токен (русский хуже английского), оставляем половину
        # контекста на ответ и на системный промпт
        budget = max(2000, int(ctx_tokens * 2 * 0.45))

        # ── СИСТЕМНЫЙ ПРОМПТ: БРАТЬ ТОТ, ЧТО ПРИСЛАЛ АГЕНТ ───────────────
        # Здесь стояло config.system_prompt() — КОРОТКИЙ характер ИИ без
        # блока инструментов. А агент присылает свой список сообщений, где
        # первым идёт system с протоколом инструментов. Прежний код выбрасывал
        # его и подставлял короткий — и модель НИКОГДА не видела, что у неё
        # есть инструменты, хотя промпт их описывал.
        #
        # Следствие было незаметным снаружи: система утверждала «модель умеет
        # читать файлы», а модель об этом не знала и просто не могла.
        sent_system = ""
        rest = list(history)
        if rest and rest[0].get("role") == "system":
            sent_system = rest[0].get("content") or ""
            rest = rest[1:]
        sys_prompt = sent_system or config.system_prompt()
        msgs = [{"role": "system", "content": sys_prompt}]
        used = len(sys_prompt)

        turns = [m for m in rest[:-1]
                 if m.get("role") in ("user", "assistant") and m.get("content")]

        # идём с конца: свежее важнее. Всё, что не влезло, — в выжимку.
        kept: list[dict] = []
        dropped = 0
        for m in reversed(turns):
            body = m["content"][:12000]
            if used + len(body) <= budget:
                kept.append({"role": m["role"], "content": body})
                used += len(body)
            else:
                dropped += 1
        kept.reverse()

        if dropped:
            first_user = next((m["content"] for m in turns
                               if m["role"] == "user"), "")
            head = (first_user or "").strip().replace("\n", " ")[:300]
            msgs.append({
                "role": "system",
                "content": (f"[Ранее в этом чате было ещё {dropped} сообщений — "
                            f"они не помещаются в контекст. Начало разговора: "
                            f"«{head}…». Если нужно — попроси человека напомнить "
                            f"детали.]"),
            })

        msgs.extend(kept)
        if not rest:
            return msgs
        last = rest[-1]
        content = last.get("content", "")
        if files:
            blocks = []
            for f in files:
                head = (f.get("text") or "")[:24000]
                if len(f.get("text") or "") > 24000:
                    head += "\n… (файл обрезан)"
                blocks.append(f"### Файл: {f['name']}\n```\n{head}\n```")
            content = "\n\n".join(blocks) + ("\n\n" + content if content else "")
        msgs.append({"role": "user", "content": content})
        return msgs

    def stream(self, history: list[dict], files: list[dict] | None = None):
        """Генератор словарей-событий: {'type': 'token'|'done'|'error', ...}."""
        files = files or []
        with self._lock:
            already_busy = self._busy
            if not already_busy:
                self._cancel.clear()
                self._busy = True
                self._state = "generating"
                self._state_at = time.time()
        if already_busy:
            yield {"type": "error",
                   "message": "Движок уже занят другим ответом. "
                              "Дождитесь его завершения и попробуйте снова.",
                   "engine_state": "busy", "recoverable": True}
            return
        try:
            cfg = config.load_config()
            # Защита в самом последнем общем слое: даже если HTTP/continuity
            # передал локальное вложение выше, облачный backend никогда не
            # получает его содержимое.
            if backends.active():
                # Remote mode is a fresh, explicit prompt only.  Never forward
                # old local history, memory/continuity, tool results or files.
                files = []
                current = next((m.get("content", "") for m in reversed(history)
                                if m.get("role") == "user" and m.get("content")), "")
                messages = [
                    {"role": "system", "content":
                     "You are Spark. Local files, memory and system tools are unavailable. "
                     "Never claim you accessed them. Answer only the current user prompt."},
                    {"role": "user", "content": str(current)[:32_000]},
                ]
            else:
                messages = self._messages(history, files)

            # ── ВНЕШНЯЯ МОДЕЛЬ ──────────────────────────────────────────
            # Тот же протокол событий, что у локальной, — агент и сервер
            # разницы не видят. Локальная модель при этом не грузится
            # вовсе: не тратим 1–4 ГБ ОЗУ зря.
            if backends.active():
                for ev in backends.stream(messages):
                    if self._cancel.is_set():
                        break
                    yield ev
                return

            llm = self._ensure()
            q: queue.Queue = queue.Queue()

            def _ctx_error(msg: str) -> bool:
                """Ошибка «не влезло в контекст» — лечится урезанием, а не отказом."""
                m = (msg or "").lower()
                return ("exceed" in m and "context" in m) or \
                       ("context window" in m) or ("n_ctx" in m)

            # Сколько токенов занимает текст. Русский — примерно 2 символа
            # на токен (хуже английского), поэтому целимся в 3 символа/токен
            # как оптимистичную оценку и 1.5 — как осторожную.
            def _tok(text: str) -> int:
                return max(1, int(len(text) / 2.2))

            n_ctx_now = int(cfg.get("context_size") or 4096)

            def _fit(messages: list[dict], reserve_answer: int = 256) -> list[dict]:
                """
                Впихнуть историю в контекст ПО ТОКЕНАМ.

                Прежняя версия резала по числу сообщений — и системный промпт
                (1500+ символов) всё равно не влезал в тесный контекст.
                llama.cpp отвечал «Requested tokens (518) exceed context window
                of 512», человек видел пустое окно.

                Порядок приоритетов: системный промпт (без него модель не
                знает правил) → последний вопрос → недавняя история.
                """
                budget = max(64, n_ctx_now - reserve_answer)
                sys_msg = messages[0] if messages and messages[0]["role"] == "system" else None
                body = messages[1:] if sys_msg else list(messages)

                spent = 0
                sys_out = None
                if sys_msg is not None:
                    sp = sys_msg["content"]
                    if _tok(sp) > budget - 40:
                        # Сам промпт больше контекста: обрезаем его, но
                        # сохраняем начало — там роль и правила.
                        sp = sp[: max(200, int((budget - 40) * 1.8))]
                    sys_out = {"role": "system", "content": sp}
                    spent += _tok(sp)

                # последний вопрос — обязательно
                if body:
                    last = body[-1]
                    room = max(32, budget - spent)
                    content = last.get("content", "")
                    if _tok(content) > room:
                        content = content[: max(200, room * 2)]
                    last_out = {"role": last["role"], "content": content}
                    spent += _tok(content)
                    prev = body[:-1]
                else:
                    last_out = None
                    prev = []

                # недавние сообщения — пока влезают
                kept: list[dict] = []
                for m in reversed(prev):
                    t = _tok(m.get("content", ""))
                    if spent + t > budget:
                        break
                    kept.append(m)
                    spent += t
                kept.reverse()
                return (([sys_out] if sys_out else []) + kept
                        + ([last_out] if last_out else []))

            def _trim(messages: list[dict], keep_last: int) -> list[dict]:
                """
                Урезать историю под контекст: оставить системный промпт,
                последний вопрос и сколько влезет из недавнего.

                Без этого на слабой машине (или при большой модели и малом
                n_ctx) llama.cpp выбрасывает исключение, ответ не приходит,
                и человек видит пустое окно. Урезать — плохо, но лучше, чем
                молчание: система честно скажет, что контекст был тесен.
                """
                sys_msg = messages[0] if messages and messages[0]["role"] == "system" else None
                body = messages[1:] if sys_msg else messages
                tail = body[-keep_last:] if keep_last > 0 else body[-1:]
                return ([sys_msg] if sys_msg else []) + tail

            def _run(msgs: list[dict], temp: float) -> int:
                """Один проход генерации. Возвращает число отданных кусков."""
                sent = 0
                for chunk in llm.create_chat_completion(
                    messages=msgs,
                    stream=True,
                    temperature=temp,
                    max_tokens=-1,
                ):
                    if self._cancel.is_set():
                        break
                    delta = chunk["choices"][0].get("delta", {})
                    piece = delta.get("content")
                    if piece:
                        sent += 1
                        q.put(("token", piece))
                return sent

            def worker():
                temp = float(cfg.get("temperature", 0.7))
                try:
                    sent = _run(messages, temp)
                    if self._unload_requested:
                        q.put(("error", "Модель выгружается для перезапуска. "
                                        "История чата сохранена; повторите запрос "
                                        "после восстановления."))
                        return

                    # ── ПУСТОЙ ОТВЕТ МОДЕЛИ ──────────────────────────────
                    # Ни одного куска текста. Причины: переполнение контекста
                    # (llama.cpp при этом обычно бросает исключение, но на
                    # некоторых сборках молча возвращает пустоту), либо
                    # модель выдала только служебный токен.
                    # Пробуем ещё раз с урезанной историей и меньшей
                    # температурой — и если снова пусто, честно сообщаем.
                    if sent == 0 and not self._cancel.is_set():
                        trimmed = _fit(messages)
                        if (len(trimmed) < len(messages) or temp > 0.3):
                            q.put(("notice", "Ответ не получился — повторяю с "
                                             "короткой историей."))
                            sent = _run(trimmed, min(temp, 0.3))
                            if sent == 0:
                                sent = _run(_fit(messages, reserve_answer=128), 0.2)
                    if not self._unload_requested and self._llm is not None:
                        self._transition("ready")
                    q.put(("done", None))
                except Exception as e:  # noqa: BLE001
                    msg = str(e)
                    if _ctx_error(msg):
                        # Переполнение контекста: урезаем и пробуем снова.
                        try:
                            q.put(("notice", "История не поместилась в контекст — "
                                             "продолжаю с последними сообщениями."))
                            sent = _run(_fit(messages), min(temp, 0.4))
                            if sent == 0:
                                sent = _run(_fit(messages, reserve_answer=128), 0.2)
                            if sent == 0:
                                self._mark_error("контекст слишком мал")
                                q.put(("error",
                                       "Модель не смогла ответить даже на короткую "
                                       "историю: контекст слишком мал. Увеличьте "
                                       "«Контекст» в настройках (например, до 4096) "
                                       "или выберите модель поменьше."))
                            else:
                                if not self._unload_requested and self._llm is not None:
                                    self._transition("ready")
                                q.put(("done", None))
                            return
                        except Exception as e2:  # noqa: BLE001
                            self._mark_error(str(e2))
                            q.put(("error", f"Не удалось ответить: {e2}"))
                            return
                    self._mark_error(msg)
                    q.put(("error", msg))

            threading.Thread(target=worker, daemon=True).start()
            while True:
                kind, payload = q.get()
                if kind == "token":
                    yield {"type": "token", "t": payload}
                elif kind == "notice":
                    # Служебное сообщение человеку: почему пришлось повторить.
                    # Оно видимо — значит «тишины без объяснений» больше нет.
                    yield {"type": "token", "t": f"\n\n[{payload}]\n\n"}
                elif kind == "done":
                    yield {"type": "done"}
                    break
                else:
                    yield {"type": "error", "message": payload,
                           "engine_state": self.status().get("state"),
                           "recoverable": True}
                    break
        except EngineNotReady as e:
            self._mark_error(str(e))
            yield {"type": "error", "message": str(e), "not_ready": True,
                   "engine_state": "error", "recoverable": True}
        except Exception as e:
            # Config/path/parser failures are data errors, not a reason to
            # terminate the HTTP/WS handler without an error frame.
            message = str(e)[:1000] or e.__class__.__name__
            self._mark_error(message)
            yield {"type": "error", "message": message, "not_ready": True,
                   "engine_state": "error", "recoverable": True}
        finally:
            with self._lock:
                self._busy = False
                if self._unload_requested:
                    self._llm = None
                    self._loaded_id = None
                    self._unload_requested = False
                    self._state = "unloaded"
                    self._last_error = ""
                    self._state_at = time.time()
                elif self._state not in {"error", "unloaded"}:
                    self._state = "remote" if backends.active() else ("ready" if self._llm is not None else "unloaded")
                    self._state_at = time.time()

    def complete(self, prompt: str, max_tokens: int = 128) -> str:
        """Небольшая вспомогательная генерация (например, заголовок чата)."""
        try:
            llm = self._ensure()
        except Exception as exc:  # noqa: BLE001
            self._mark_error(str(exc))
            raise
        out = llm.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=max_tokens,
        )
        return (out["choices"][0]["message"]["content"] or "").strip()


engine = ModelEngine()


def title_for(text: str) -> str:
    """Заголовок чата: короткая эвристика (без трат на модель)."""
    t = " ".join((text or "").split())
    if not t:
        return "Новый чат"
    t = t[:48].rstrip(" ,.;:!?—–-")
    return t[0].upper() + t[1:] if t else "Новый чат"


def now() -> float:
    return time.time()
