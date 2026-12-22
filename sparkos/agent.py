"""
SparkOS — агентный цикл: модель → инструмент → результат → модель.

Почему не встроенный ``tools=`` из llama-cpp-python:

    он работает только с chat_format "chatml-function-calling" или
    "functionary-v2" — то есть требует особой модели или подмены шаблона.
    У Qwen2.5 родной шаблон свой, и встроенный механизм его не использует.
    Ставить пользователю «правильную» модель ради вызова функций — плохой
    размен: у него может быть любая из шести в реестре.

Поэтому здесь текстовый протокол: модель пишет блок

    <tool>{"name": "read_file", "args": {"path": "~/заметки.txt"}}</tool>

а мы его перехватываем, выполняем и возвращаем результат обратно в диалог.
Это работает с любой моделью, любым chat_format и любой версией llama.cpp.
Минус — модель должна уметь писать JSON, для 3B это посильно.
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Iterator

from . import config, continuity, tools
from .agent_runtime import AgentHarness, PlanError, PlanGraph

TOOL_OPEN = "<tool>"
TOOL_CLOSE = "</tool>"
MAX_STEPS = 4          # больше — модель начинает «крутиться» на месте
MAX_TOOL_OUTPUT = 8000  # сколько текста результата отдаём обратно модели

# Внимание: это НЕ .format()-строка. Фигурные скобки в примере вызова
# должны остаться как есть, поэтому подстановка идёт обычной заменой @@TOOLS@@.
TOOL_PROTOCOL = """
ИНСТРУМЕНТЫ. Ты можешь действовать. Чтобы что-то сделать, напиши ровно так:
<tool>{"name": "имя", "args": {"аргумент": "значение"}}</tool>
Система выполнит и пришлёт результат; не выдумывай результат сам.

Доступно (только это):
@@TOOLS@@

ПРАВИЛА: один вызов за раз; пути с ~; при отказе в правах — не повторяй,
а скажи человеку, что разрешить; перед необратимым — спроси; по-русски, коротко.

После результата инструмента: если задача решена — ответь человеку словами,
без нового вызова. Если нужен ещё шаг — вызови следующий инструмент.
ИНТЕРНЕТ: для обычного поиска используй только реально показанный инструмент
web_search и назови provider из результата. Для поиска фильма онлайн можно
использовать media_online_search: он внутри применяет web_search, оставляет
только известные HTTPS-сервисы и показывает provider. Открытие выполняй только
через media_online_open после approval; случайные и пиратские сайты не открывай.
Для online-музыки используй music_online_search и music_online_open: только
официальные HTTPS-источники, без скачивания треков, обхода DRM и пиратских сайтов.
Открытие online-источника всегда ждёт отдельного подтверждения человека.
ЛОКАЛЬНЫЕ МЕДИА: для видео используй media_search → media_open, для музыки
music_search → music_open. Не проси произвольный путь: корни и removable
storage проверяются кодом, встроенные video/audio players покажет UI.
ИЗОБРАЖЕНИЯ: image_backend_status сначала показывает, какой backend реально
доступен. generate_image только создаёт durable job; не обещай готовую картинку
до статуса succeeded и проверки файла. Внешний image-backend разрешён только
если человек отдельно включил его; prompt тогда уйдёт на выбранный сервер.
image_model_install только создаёт заявку: установка тяжёлой модели требует
отдельного approval, а произвольный код из model config не выполняется.
OCR: analyze_image сохраняет Tesseract OCR и честно показывает отсутствие
backend/языка; для скана PDF используй ocr или document. Vision-анализ доступен
только при отдельном явном разрешении отправки изображения на внешний backend.
Если ok=false — сообщи ошибку и не превращай её в найденные данные.
РЕГИСТРАЦИЯ: registration_start создаёт только черновик и всегда требует
approval. Никогда не проси и не сохраняй пароль, CAPTCHA, код почты, 2FA,
паспортные данные или платёжные реквизиты; финальную отправку выполняет человек.
registration_open только подготавливает видимое открытие сайта после approval.
"""

CONTINUITY_PROTOCOL = """
ПРЕЕМСТВЕННОСТЬ ПРОЕКТА. На границе важной вехи или перед handoff сохрани
состояние отдельным блоком:
<checkpoint>{"status":"done|continue|blocked|handoff","summary":"...",
"items":[{"kind":"constraint|decision|rejected|finding|question","text":"...",
"key":"...","why":"...","source":"...","confidence":0.0}],
"next_task":"...","criteria":"..."}</checkpoint>
Ограничения и решения копируй точно, finding снабжай источником и confidence,
отвергнутое не предлагай снова. Не создавай checkpoint на каждый ответ.
"""


def _tool_lines(level: str) -> str:
    """
    Компактно: одна строка на инструмент. Раньше каждый занимал две строки с
    полным описанием аргументов — на 17 инструментах это 2000+ символов,
    то есть половина контекста уходила на инструкцию, а не на работу.
    """
    out = []
    for spec in tools.spec_for(level):
        args = spec.get("arguments") or {}
        a = ",".join(args) if args else ""
        out.append(f"  {spec['name']}({a}): {spec['description']}")
    return "\n".join(out) or "  (на этом уровне инструментов нет)"


def system_prompt(level: str | None = None, chat_id: str = "") -> str:
    """Системная часть: правила, память и канон текущего проекта."""
    lvl = level or tools.current_level()
    base = ""
    try:
        base = config.system_prompt() or ""
    except Exception:  # noqa: BLE001
        base = ""
    level_name = tools.LEVEL_NAMES.get(lvl, lvl)
    # память между сессиями: факты о человеке, открытые задачи, последние
    # действия. Она идёт ПЕРЕД протоколом инструментов, потому что это
    # контекст, а не правило.
    try:
        from . import memory
        mem = memory.context_block()
    except Exception:  # noqa: BLE001 — память не должна ронять разговор
        mem = ""

    project = ""
    if chat_id:
        try:
            ledger = continuity.ledger_for(chat_id)
            passport, state, rows = ledger.passport(), ledger.state(), ledger.all()
            if (passport.get("goal") or state.get("summary") or
                    state.get("next_task") or rows):
                project = ledger.brief(max_chars=2200)
        except continuity.ContinuityError as exc:
            project = ("\n\nКАНОН ПРОЕКТА НЕ СОБРАН: " + str(exc) +
                       ". Не пересказывай инварианты своими словами; сообщи человеку.\n")
        except Exception:  # noqa: BLE001 — continuity не должна ронять разговор
            project = ""

    # ── ТОЛЬКО СУЩЕСТВУЮЩИЕ ИНСТРУМЕНТЫ ──────────────────────────────────
    # Здесь стояло «вызови remember», «вызови task» — инструментов с такими
    # именами в списке НЕТ (есть recall и schedule_list). Модель 1.5B честно
    # пыталась их вызвать, не находила и терялась. Правило: промпт может
    # упоминать только те имена, что реально переданы модели.
    tail = ("\n\nПАМЯТЬ: в начале разговора полезно вызвать recall — что система "
            "уже помнит и какие задачи открыты.")

    # ── В ОБЛАКЕ — ОСОБАЯ ЧЕСТНОСТЬ ──────────────────────────────────────
    # Если отвечает внешняя модель, человек должен понимать, что его текст
    # уходит на чужой сервер, а модель — что диска у неё нет. Иначе она
    # будет обещать «сейчас посмотрю ваши файлы» и не сможет.
    cloud_note = ""
    try:
        from . import backends
        if backends.active():
            cloud_note = (
                "\n\nВНИМАНИЕ: сейчас ты работаешь как ВНЕШНЯЯ облачная модель. "
                "Вопросы человека отправляются на удалённый сервер — не проси "
                "присылать пароли, номера карт и прочие секреты. Доступа к "
                "файлам и системе у тебя НЕТ: не обещай открыть файл, посмотреть "
                "диск или выполнить команду. Если для задачи нужен диск — "
                "скажи, что для этого надо переключиться на локальную модель в "
                "настройках («Внешняя модель» → выключить)."
            )
    except Exception:  # noqa: BLE001
        cloud_note = ""

    if not tools.agent_enabled():
        # В обычном чате не оставляем даже пустой протокол: иначе маленькая
        # модель видит слово «инструмент», но получить его не может.
        plain = [base.strip(), mem.strip(), project.strip(), cloud_note.strip(),
                 "Режим «Обычный чат»: отвечай словами, не вызывай инструменты "
                 "и не обещай действий на компьютере."]
        return "\n\n".join(x for x in plain if x).strip()

    def build(tool_block: str) -> str:
        return (
            base.strip()
            + "\n\n"
            + f"Уровень доступа: «{level_name}» — {tools.LEVEL_DESC.get(lvl, '')}.\n"
            + cloud_note
            + mem
            + project
            + CONTINUITY_PROTOCOL
            + TOOL_PROTOCOL.replace("@@TOOLS@@", tool_block)
            + tail
        ).strip()

    # Промпт не должен съедать весь контекст: при ctx=4096 токенов инструкция
    # на 1300 токенов — это треть, и модели остаётся мало места на сам ответ.
    #
    # Меряем ГОТОВЫЙ промпт, а не части по отдельности: раньше условие
    # сравнивало «base + память + инструменты» с порогом, но не учитывало
    # уровень, протокол и хвост — и урезание не срабатывало никогда.
    #
    # Сколько символов позволить инструкции. Русский текст в Qwen — это
    # примерно 2.2 символа на токен, значит бюджет в символах = ctx * 2.2.
    # Отдаём инструкции не больше 30% контекста: на 4096 токенах это ~2700
    # символов. Остальное — история и ответ.
    full = build(_tool_lines(lvl))
    ctx = config.load_config().get("context_size") or 4096
    if len(full) > ctx * 2.2 * 0.30:
        # урезаем описания, оставляя имена и аргументы: лучше модель увидит
        # «read_file(path)», чем не увидит его вовсе
        full = build("\n".join(
            f"  {s['name']}({','.join(s.get('arguments') or {})})"
            for s in tools.spec_for(lvl)
        ))
    # ── МАЛЕНЬКАЯ МОДЕЛЬ — КОРОТКИЙ ПРОМПТ ───────────────────────────────
    # Замерено 10.12.2026 на Qwen2.5-1.5B (той самой, что SparkOS советует
    # Для маленьких моделей инструменты тоже доступны, но в компактной форме.
    # Раньше здесь возвращался промпт вообще без инструментов: модель честно
    # отвечала как обычный чат и физически не могла вызвать ни файл, ни поиск,
    # ни hardware. Полный список для 1.5B слишком тяжёлый, поэтому ниже остаётся
    # короткий протокол и имена доступных инструментов.
    if _is_small_model():
        return _small_prompt(level_name, lvl, mem + "\n" + project + "\n" + cloud_note)
    return full


def _is_small_model() -> bool:
    """Модель до ~2B? Даём ей сокращённую, но НЕ пустую схему инструментов."""
    try:
        mid = (config.load_config().get("active_model") or "").lower()
    except Exception:  # noqa: BLE001
        return False
    if not mid:
        return False
    return any(t in mid for t in ("0.5b", "1b", "1.5b", "2b", "-1.", "mini", "tiny"))


def _small_prompt(level_name: str, lvl: str, mem: str) -> str:
    """Компактный протокол инструментов, рассчитанный на модель до 2B."""
    try:
        base = config.system_prompt() or ""
    except Exception:  # noqa: BLE001
        base = ""
    specs = tools.spec_for(lvl)
    names = []
    for spec in specs:
        args = ",".join(spec.get("arguments") or {})
        names.append(f"- {spec['name']}({args})")
    tool_block = "\n".join(names) or "- (инструменты недоступны на этом уровне)"
    parts = [base.strip(), mem.strip(),
        f"Уровень доступа: «{level_name}». Ты можешь пользоваться инструментами.",
        'На важной вехе можно сохранить <checkpoint>{"status":"done","summary":"...","items":[],"next_task":"...","criteria":"..."}</checkpoint>. Не создавай его без необходимости.',
        "Для действия напиши ровно один JSON-блок и больше ничего в этой попытке:",
        '<tool>{"name":"имя","args":{}}</tool>',
        "Доступные инструменты:\n" + tool_block,
        "Примеры: "
        '<tool>{"name":"system_info","args":{}}</tool> ; '
        '<tool>{"name":"list_dir","args":{"path":"~"}}</tool>',
        "После результата инструмента ответь человеку словами. Не выдумывай результат. "
        "Если действие запрещено, скажи причину и не повторяй его. Для интернета "
        "используй web_search, назови provider; при ok=false сообщи ошибку, "
        "а не найденные данные. Для локального фильма сначала media_search, затем "
        "media_open по media_id; для online-фильма используй media_online_search, "
        "а media_online_open вызывай только после approval. Для музыки используй "
        "music_search → music_open; online-музыка только через официальные "
        "allowlisted HTTPS-источники и без скачивания/обхода DRM. Для картинки "
        "сначала image_backend_status, затем generate_image: это durable job, "
        "готовый результат показывается только после succeeded. OCR для скана PDF "
        "— ocr или document; vision требует отдельного разрешения. "
        "registration_start создаёт только черновик; пароль, CAPTCHA, почта, 2FA "
        "и финальная отправка всегда остаются человеку. Не передавай локальные пути во внешнюю модель.", 
        "Отвечай коротко и по-русски."
    ]
    out = "\n\n".join(p for p in parts if p)
    if len(out) > 2600:
        # Имена важнее длинных описаний: сохраняем сам протокол и список.
        out = "\n\n".join(p for p in parts[:4] if p) + "\n\n" + \
              "Доступные инструменты:\n" + tool_block + \
              "\n\nПосле результата ответь словами, коротко и по-русски."
    return out[:5200]


# ── прямые, однозначные действия для маленьких моделей ─────────────────────
def direct_tool_call(text: str, level: str | None = None) -> dict | None:
    """Преобразовать несколько недвусмысленных просьб в вызов инструмента.

    Это не «угадывание ответа»: выполняется только действие с явным глаголом
    пользователя. Нужен страховочный слой для 1.5B, которая иногда не пишет
    даже короткий JSON-протокол, хотя инструмент ей уже показан.
    """
    t = (text or "").strip()
    low = t.lower()
    if not t or len(t) > 600:
        return None
    if re.search(r"\b(какая|какой|покажи|определи|узнай)\b.*(видеокарт|gpu|графическ)", low):
        return {"name": "system_info", "args": {}}
    if re.search(r"\b(сколько|покажи|узнай|проверь)\b.*(оперативн|озу|памят|процессор|систем|желез)", low):
        return {"name": "system_info", "args": {}}
    if re.search(r"\b(покажи|посмотр|список).*(файл|папк|каталог|директор)", low):
        return {"name": "list_dir", "args": {"path": "~"}}
    if re.search(r"(найди|покажи|проверь|ищи).*(флешк|usb|съёмн|съемн|внешн.*диск)", low):
        return {"name": "hardware", "args": {"action": "storage"}}
    m = re.search(r"(?:прочитай|покажи содержимое|открой файл)\s+([~/][^\n,;]+)", t, re.I)
    if m:
        return {"name": "read_file", "args": {"path": m.group(1).strip()}}
    # Регистрация: даже при явном URL создаём только черновик и останавливаемся
    # на approval. Секретные поля намеренно не извлекаем из текста.
    m = re.search(r"(?:зарегистрируй|создай\s+аккаунт|регистрация).*?(https://[^\s,;]+)", t, re.I)
    if m:
        return {"name": "registration_start", "args": {"url": m.group(1).rstrip(').,;')}}
    # Онлайн-фильм: поиск только по известным сервисам; открытие будет
    # отдельным approval-действием. Запросы к сайтам не выполняем «втихую».
    m = re.search(
        r"(?:где\s+(?:смотреть|посмотреть)|посмотреть\s+онлайн|найди\s+где\s+смотреть)\s+"
        r"(?:фильм\s+)?[«\"]?(.+?)[»\"]?$",
        t, re.I)
    if m and m.group(1).strip():
        return {"name": "media_online_search", "args": {"query": m.group(1).strip(), "limit": 6}}
    # Музыка: локальный запрос остаётся в media-root, online-поиск — отдельный
    # allowlist-контур без скачивания и DRM-обхода.
    if re.search(r"\b(музык|трек|песн|аудио|песню)\b", low):
        online = bool(re.search(r"\b(онлайн|интернет|сети|стриминг)\b", low))
        query = re.sub(r"^(?:найди|поищи|включи|открой|поставь)\s+", "", t, flags=re.I)
        query = re.sub(r"\b(музык|трек|песн|аудио|песню|онлайн|в\s+интернете)\b", " ", query, flags=re.I)
        query = re.sub(r"\s+", " ", query).strip(" \"«»")
        if query:
            return {"name": "music_online_search" if online else "music_search",
                    "args": {"query": query, "limit": 8}}
    # Недвусмысленный запрос на генерацию ставим в durable queue; тяжёлый
    # backend не запускается из прямого parser без проверки capabilities.
    m = re.search(r"(?:создай|сгенерируй|нарисуй).*?(?:изображение|картинку|иллюстрацию)[:\s]*(.+)$", t, re.I)
    if m and m.group(1).strip():
        return {"name": "generate_image", "args": {"prompt": m.group(1).strip()}}
    # Локальное видео: явный путь можно открыть сразу, а название сначала
    # ищем — затем модель выбирает media_id. Внешние сайты сюда не попадают.
    m = re.search(
        r"(?:открой|включи|запусти)\s+(?:файл\s+|видео\s+|фильм\s+)?"
        r"([~/][^\n,;]+\.(?:3gp|avi|flv|m2ts|m4v|mkv|mov|mp4|mpeg|mpg|mts|ogv|rmvb|ts|vob|webm|wmv))$",
        t, re.I)
    if m:
        return {"name": "media_open", "args": {"path": m.group(1).strip()}}
    m = re.search(
        r"(?:найди|поищи|включи|открой|посмотри|поставь)\s+"
        r"(?:мне\s+)?(?:фильм|видео|мультфильм)?\s*[«\"]?(.+?)[»\"]?$",
        t, re.I)
    if (m and m.group(1).strip()
            and not re.match(r"https?://", m.group(1).strip(), re.I)
            and not re.search(r"\b(в\s+интернете|в\s+сети|онлайн|гугл|google)\b", low)):
        return {"name": "media_search", "args": {"query": m.group(1).strip(), "limit": 8}}
    m = re.search(r"(?:найди|поищи|поиск).*?(?:в интернете|в сети|онлайн|в гугле|google)[:\s]*(.*)$", t, re.I)
    if m and m.group(1).strip():
        return {"name": "web_search", "args": {"query": m.group(1).strip(), "limit": 5}}
    if re.search(r"(?:создай|сделай|подготовь|сформируй).*?(?:excel|эксел|xlsx|таблиц)", low):
        body = t.split(":", 1)[1].strip() if ":" in t else ""
        return {"name": "make_document", "args": {
            "path": "~/Документы/SparkOS/таблица.xlsx",
            "title": "Таблица SparkOS", "content": body, "fmt": "xlsx"}}
    return None


# ── разбор ответа модели ────────────────────────────────────────────────────
_BLOCK = re.compile(
    r"<tool>\s*(\{.*?\})\s*</tool>",
    re.S | re.I,
)
# Открытый блок без закрывающего </tool> — до конца текста.
# Служебный JSON в открытом виде: {"name": "инструмент", ...}
_INLINE_CALL = re.compile(
    r"(?:(?<=[:\s])|^)(\{\s*\"(?:name|tool|function)\"\s*:\s*\""
    r"(?:" + "|".join([]) + r")?[a-zA-Z_][\w]*\"\s*,?\s*\"(?:args|arguments|parameters)\"\s*:)",
    re.I,
)
_BLOCK_OPEN = re.compile(r"<tool>\s*(\{.*)$", re.S | re.I)
_FENCE = re.compile(
    r"```(?:json|tool)?\s*(\{\s*\"name\"\s*:.*?\})\s*```",
    re.S | re.I,
)
# Начало блока с вызовом, когда закрывающих ``` ещё нет. Нужен отдельно от
# _FENCE: пока модель печатает, блок открыт, но не закрыт — и без этого
# образца весь JSON успевает улететь человеку в чат.
_FENCE_OPEN = re.compile(
    r"```(?:json|tool)?\s*\{\s*\"name\"\s*:",
    re.S | re.I,
)
_FENCE_OPEN_STRIP = re.compile(
    r"```(?:json|tool)?\s*\{\s*\"name\"\s*:.*$",
    re.S | re.I,
)
# Голова блока на любом этапе: ``` , ```j , ```js , ```json , ```json {
# Нужна, чтобы понять «после этого места может быть вызов».
_FENCE_HEAD = re.compile(r"```(?:j(?:s(?:o(?:n)?)?)?|t(?:o(?:o(?:l)?)?)?)?\s*$|```", re.I)
_PLAN_BLOCK = re.compile(r"<plan>\s*(\{.*?\}|\[.*?\])\s*</plan>", re.S | re.I)
_PLAN_OPEN = re.compile(r"<plan>\s*(\{.*)$", re.S | re.I)
_CHECKPOINT_BLOCK = re.compile(r"<checkpoint>\s*(\{.*?\})\s*</checkpoint>", re.S | re.I)
_CHECKPOINT_OPEN = re.compile(r"<checkpoint>\s*(\{.*)$", re.S | re.I)


def parse_checkpoint(text: str) -> dict | None:
    for match in _CHECKPOINT_BLOCK.finditer(text or ""):
        try:
            value = json.loads(match.group(1))
            return value if isinstance(value, dict) else None
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
    return None


def has_checkpoint_block(text: str) -> bool:
    return "<checkpoint" in (text or "").lower()


def strip_checkpoint_blocks(text: str) -> str:
    text = _CHECKPOINT_BLOCK.sub("", text or "")
    return _CHECKPOINT_OPEN.sub("", text).strip()


def parse_plan(text: str) -> PlanGraph | None:
    """Разобрать план модели и проверить его до выполнения."""
    for match in _PLAN_BLOCK.finditer(text or ""):
        try:
            payload = json.loads(match.group(1))
            return PlanGraph.from_payload(payload)
        except (json.JSONDecodeError, PlanError, TypeError, ValueError):
            return None
    return None


def strip_plan_blocks(text: str) -> str:
    text = _PLAN_BLOCK.sub("", text or "")
    return _PLAN_OPEN.sub("", text).strip()


def parse_tool_calls(text: str) -> list[dict]:
    """Найти вызовы инструментов в ответе модели. Понимает и <tool>, и ```json."""
    found: list[dict] = []
    for m in _BLOCK.finditer(text):
        call = _load(m.group(1))
        if call:
            found.append(call)
    if not found:
        # Открытый JSON прямо в тексте: «system_info: {"name": "system_info",
        # "args": {}}». Модель не написала теги, но вызов настоящий — его
        # надо выполнить, иначе человек видит внутренности вместо ответа.
        m = _INLINE_CALL.search(text)
        if m:
            start = m.start(1)
            depth, end = 0, None
            for i, ch in enumerate(text[start:], start):
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
            if end:
                call = _load(text[start:end])
                if call:
                    found.append(call)
    if not found:
        # Незакрытый блок: модель начала вызов и замолчала («<tool>{…»).
        # Раньше такой ответ считался обычным текстом, текст скрывался как
        # служебный — и человек получал ПУСТОЙ пузырь. Теперь вызов
        # спасается и выполняется, если внутри есть имя инструмента.
        m = _BLOCK_OPEN.search(text)
        if m:
            call = _load(m.group(1))
            if call:
                found.append(call)
    if not found:
        for m in _FENCE.finditer(text):
            call = _load(m.group(1))
            if call:
                found.append(call)
                break
    return found


def _load(raw: str) -> dict | None:
    raw = raw.strip()
    attempts = [raw]
    # модели любят висячие запятые и одинарные кавычки
    attempts.append(re.sub(r",\s*([}\]]])", r"\1", raw).replace("'", '"'))
    # и не закрывают скобки: {"name": "list_dir", "args": {"path": "~"}
    fixed = attempts[-1]
    for closing in ("}", "}}", "}}}", "]", "]}", "]}}"):
        attempts.append(fixed + closing)

    obj = None
    for cand in attempts:
        try:
            obj = json.loads(cand)
            break
        except json.JSONDecodeError:
            continue
    if obj is None:
        return None
    if not isinstance(obj, dict):
        return None
    name = obj.get("name") or obj.get("tool") or obj.get("function")
    args = obj.get("args") or obj.get("arguments") or obj.get("parameters") or {}
    if isinstance(args, str):
        args = _load(args) or {}
    if not isinstance(name, str) or not name.strip():
        return None
    return {"name": name.strip(), "args": args if isinstance(args, dict) else {}}


# ── вызов, написанный БЕЗ тегов ─────────────────────────────────────────────
# Маленькие модели регулярно отвечают не по протоколу: пишут
#     read_file("~/заметки.txt")
#     system_info()
#     list_dir("/tmp")
# без <tool> и без JSON. Раньше такой ответ считался обычным текстом — и
# человек получал в пузырь строчку «system_info()», то есть система
# показывала ему внутренности вместо результата. Хуже: если модель в этот
# момент ещё и печатала <tool>, весь текст скрывался как служебный, и
# наступала тишина.
#
# Теперь такой вызов распознаётся и выполняется как настоящий.
_BARE_CALL = re.compile(
    r"^\s*([a-z_][a-z0-9_]{2,32})\s*\(\s*(.*?)\s*\)\s*[.!]?\s*$",
    re.I | re.S,
)


def parse_bare_call(text: str) -> dict | None:
    """
    Разобрать вызов, написанный без тегов и без JSON.

    Понимает два вида аргументов: именованные (path="~/x.txt") и
    позиционные в порядке из описания инструмента (read_file("~/x.txt", 0, 20)).
    Возвращает None, если это не вызов: имя должно быть настоящим
    инструментом, иначе «в скобках» окажется обычный текст.
    """
    m = _BARE_CALL.match(text or "")
    if not m:
        return None
    name, raw = m.group(1), m.group(2)
    known = {t["name"]: t for t in tools.spec_for()}
    if name.lower() not in known:
        return None
    spec = known[name.lower()]
    name = name.lower()
    order = list((spec.get("arguments") or {}).keys())

    args: dict = {}
    if raw:
        # именованные: path="~/x", lines=10
        for km in re.finditer(r"(\w+)\s*=\s*([^,]+)", raw):
            k, v = km.group(1), km.group(2).strip()
            v = v.strip("'\"")
            try:
                v = int(v)
            except ValueError:
                pass
            args[k] = v
        if not args:
            # позиционные: режем по запятым вне кавычек
            parts, cur, quote = [], "", ""
            for ch in raw:
                if quote:
                    cur += ch
                    if ch == quote:
                        quote = ""
                elif ch in "'\"":
                    quote = ch
                    cur += ch
                elif ch == ",":
                    parts.append(cur.strip()); cur = ""
                else:
                    cur += ch
            if cur.strip():
                parts.append(cur.strip())
            for i, val in enumerate(parts):
                if i >= len(order):
                    break
                v = val.strip("'\"")
                try:
                    v = int(v)
                except ValueError:
                    pass
                args[order[i]] = v
    return {"name": name, "args": args}



def _name_tool(text: str) -> bool:
    """
    Похоже ли это на попытку вызвать инструмент (даже сломанную).

    Проверка по ключевому слову «tool» опасна: она срабатывает на любом
    тексте со словом tool вроде «system_info: …». Из-за этого обычные ответы
    считались служебными и до человека не доходили. Смотрим только на
    реальные признаки: тег, имя известного инструмента с открывающей скобкой
    или служебный JSON.
    """
    t = (text or "").strip()
    if not t:
        return False
    if TOOL_OPEN in t or "</tool>" in t.lower():
        return True
    if _INLINE_CALL.search(t):
        return True
    known = {x["name"] for x in tools.spec_for()}
    return bool(re.match(r"^[a-zA-Z_]\w*\s*\(", t)) and \
        t.split("(")[0].strip().lower() in known



def _service_json_start(text: str) -> int | None:
    """
    Где начинается JSON, похожий на вызов инструмента (даже недопечатанный).

    Нужно, потому что распознать «{"name": "list_dir", …}» можно только
    целиком, а модель печатает по букве. Пока JSON не закрыт, он выглядит
    обычным текстом и улетал бы человеку.
    """
    for m in re.finditer(r"\{", text):
        tail = text[m.start():]
        # ещё не набрали ключ — держим только если начало совпадает с «{"n»
        probe = tail[:24].lower().replace(" ", "").replace("\n", "")
        if not probe.startswith("{"):
            continue
        k = probe[1:]
        if "\"" not in k:
            continue
        key = k[1:k.index("\"", 1)] if k.count("\"") >= 2 else k[1:]
        if any(x.startswith(key) for x in ("name", "tool", "function")):
            return m.start()
    return None


def strip_tool_blocks(text: str) -> str:
    # Remove complete tagged/fenced calls before looking for bare JSON.  If
    # the inline pass runs first it removes only the JSON inside ```json and
    # leaves the fence behind, which then becomes visible to the user.
    text = _BLOCK.sub("", text or "")
    text = _FENCE.sub("", text)
    # Вызов в открытом виде: «system_info: {"name": …}» — убираем вместе с
    # именем инструмента перед ним, иначе человек увидит «system_info: {…}».
    while True:
        m = _INLINE_CALL.search(text)
        if not m:
            break
        start = m.start(1)
        depth, end = 0, None
        for i, ch in enumerate(text[start:], start):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if not end:                     # не закрылся — режем до конца
            text = text[:start]
            break
        pre = text[:start]
        mm = re.search(r"([a-zA-Z_][\w]*)\s*:\s*$", pre)
        if mm:
            pre = pre[:mm.start(1)]
        text = pre + text[end:]
    # Незакрытый блок тоже служебный: «<tool>{"name": …» — это команда,
    # а не ответ человеку. Раньше он оставался в тексте, и человек видел
    # в чате сырой JSON вместо ответа.
    text = _BLOCK_OPEN.sub("", text)
    # Also remove an unclosed fenced call; ordinary code fences do not match
    # _FENCE_OPEN because they do not contain a tool-name JSON object.
    text = _FENCE_OPEN_STRIP.sub("", text)
    return strip_checkpoint_blocks(strip_plan_blocks(text))


# ── журнал ──────────────────────────────────────────────────────────────────
def journal(event: dict) -> None:
    """Каждое действие записано — иначе систему нельзя проверить."""
    try:
        d = config.DATA_DIR / "journal"
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{time.strftime('%Y-%m-%d')}.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.strftime("%H:%M:%S"), **event},
                                ensure_ascii=False) + "\n")
    except OSError:
        pass


# ── сам цикл ────────────────────────────────────────────────────────────────
def _service_start(text: str) -> int | None:
    """
    Где начинается служебный блок (вызов инструмента), если он есть.

    Возвращает None, если блока нет вовсе.
    """
    found = []
    i = text.find(TOOL_OPEN)
    if i >= 0:
        found.append(i)
    i = text.lower().find("<plan")
    if i >= 0:
        found.append(i)
    i = text.lower().find("<checkpoint")
    if i >= 0:
        found.append(i)
    for rx in (_FENCE, _FENCE_OPEN):
        m = rx.search(text)
        if m:
            found.append(m.start())
    # Модель показывает служебный JSON прямо в тексте:
    #     system_info: {"name": "system_info", "args": {}}
    # Человеку это не нужно — он принимает это за ответ, а настоящий вызов
    # при этом не выполняется. Считаем такое место началом служебного блока.
    m = _INLINE_CALL.search(text)
    if m:
        found.append(m.start(1))
        # «system_info: {…» — имя инструмента перед JSON тоже служебное
        pre = text[:m.start(1)].rstrip()
        mm = re.search(r"([a-zA-Z_][\w]*)\s*:\s*$", pre)
        if mm:
            found.append(mm.start(1))
    return min(found) if found else None


# Самые длинные хвосты, которые могут оказаться началом служебного блока:
# «<», «<t», «<to», «<too», «<tool» и открывающие ``` / ```j / ```js …
_TAG_PREFIXES = (
    tuple("<tool"[:i] for i in range(1, 6))
    + tuple("<plan"[:i] for i in range(1, 6))
    + tuple("<checkpoint"[:i] for i in range(1, 11))
    + ("<",)
)


def _tail_maybe_tag(text: str) -> int:
    """
    Сколько символов в конце — возможно, начало служебного блока.

    Пока модель печатает «<too», мы не знаем, будет это «<tool>» или просто
    «<tolstoy». Поэтому такой хвост придерживаем до следующего куска: лучше
    показать текст на полсекунды позже, чем показать обрывок команды.
    """
    for n in range(min(len(text), 5), 0, -1):
        tail = text[-n:].lower()
        if any(p.startswith(tail) and tail for p in _TAG_PREFIXES):
            return n
    # Открывающая ``` тоже может оказаться началом блока с вызовом внутри.
    # Но ``` в тексте — это и обычный код в ответе, поэтому:
    #   * хвост из одних ` (1–2 штуки) держим всегда — иначе «```json» уже
    #     улетит в чат до того, как станет понятно, что это;
    #   * закрывающую ``` (когда блок уже открыт и закрыт) — не держим,
    #     иначе оборвём честный ответ с кодом.
    # ` , `` , ``` — начало блока (и конец тоже, но лишние пару символов
    # задержки безвредны: следующий кусок придёт через доли секунды)
    backticks = 0
    for ch in reversed(text):
        if ch == "`":
            backticks += 1
        else:
            break
    if 1 <= backticks <= 3:
        return backticks

    # Оголённый вызов: модель печатает «read_file("~/зам» — пока в тексте
    # одна строка и она начинается с имени инструмента и скобки, человеку
    # это показывать нельзя. Иначе он видит команду и принимает её за ответ.
    if "\n" not in text.strip() and len(text) <= 200:
        if re.match(r"^[a-zA-Z_]\w*\s*\([^)]*$", text.strip()):
            return len(text)

    # Имя инструмента, набранное без скобки: «read_file», «system_inf».
    # Без этого первые буквы успевали уйти человеку, и он видел «read_file»
    # вместо ответа — а после выполнения ещё и повтор.
    # Держим С ПЕРВОЙ буквы: «r», «re», «rea» — всё это может оказаться
    # «read_file». Отпустим, как только появится пробел (значит это слово,
    # а не имя функции) или кончится печать.
    t = text.strip()
    if t and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", t) and len(t) <= 64:
        try:
            known = [x["name"] for x in tools.spec_for()]
        except Exception:  # noqa: BLE001
            known = []
        if any(k.lower().startswith(t.lower()) for k in known):
            return len(text)

    # ```j , ```js , ```jso — тоже начало ```json, которое ещё не сложилось.
    #
    # Осторожно с ```python и ```bash: _FENCE_HEAD знает только префиксы
    # json/tool и всё равно находит «```p» как «```» + текст. Из-за этого
    # закрывающие ``` в обычном ответе с кодом считались началом вызова, и
    # человек терял конец ответа (а иногда и весь ответ). Поэтому хвостом
    # считается только то, что действительно может стать «```json» или
    # «```tool»: после бэктиков идёт максимум 4 буквы из json/tool.
    m = _FENCE_HEAD.search(text)
    if m and not _FENCE.search(text[m.start():]):
        rest = text[m.start():]
        after = rest[3:].lstrip().lower()   # что идёт после ```
        head = re.match(r"[a-z]{0,4}", after).group(0)
        if head in ("json", "tool") or (head and ("json".startswith(head) or "tool".startswith(head))):
            return len(text) - m.start()
        # ```python, ```bash, ``` — обычный код, держать нечего
        return 0

    # Блок уже открыт (` ```json `), но вызов внутри ещё не дописан целиком:
    # `{`, `{"`, `{"name`, `{"name"` — все эти хвосты станут вызовом через
    # один-два символа, и до тех пор их нельзя показывать человеку.
    last_fence = text.rfind("```")
    if last_fence >= 0:
        inside = text[last_fence:]
        stripped = inside[3:].lstrip().lower()
        # голова блока: ``` , ```json , ```tool
        for prefix in ("json", "tool"):
            if stripped.startswith(prefix):
                stripped = stripped[len(prefix):].lstrip()
                break
        if stripped and stripped[0] in "{":
            # внутри блока уже пошёл объект — придерживаем его хвост
            if _FENCE.search(text):
                return 0        # блок закрыт и разобран — держать нечего
            return len(text) - last_fence
    return 0




def _startswith_tool_tag(text: str) -> bool:
    """Ответ начинается с <tool — даже если тег не дописан («<tool»)."""
    return (text or "").strip().lower().startswith("<tool")

def clean_display(text: str) -> str:
    """
    Убрать из готового ответа всё служебное, что просочилось при печати.

    Зачем отдельная функция: во время печати модель может успеть показать
    обрывок команды («system_info: {»), прежде чем система поймёт, что это
    вызов. Человеку это читать незачем. Чистим итог, а не каждый кусок:
    так надёжнее и не ломает «печатание по буквам».
    """
    out = strip_tool_blocks(text or "")
    # склеенные обрывки вида «system_info: {system_info: {»
    out = re.sub(r"(?:[a-zA-Z_]\w*\s*:\s*\{)+\s*", "", out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out


def execute_plan(plan: PlanGraph, harness: AgentHarness,
                 chat_id: str, level: str, resume_result: tuple[str, tools.ToolResult] | None = None) -> Iterator[dict]:
    """Выполнить DAG; независимые безопасные read-узлы — параллельно.

    ``resume_result`` is used only after a process restart.  The identified
    node has already executed through the human approval path; its exact
    result is emitted and finalized without calling the tool a second time.
    """
    completed: set[str] = {node.id for node in plan.nodes if node.status == "ok"}
    failed: set[str] = {node.id for node in plan.nodes if node.status in {"error", "skipped"}}
    if resume_result is not None:
        resumed_node_id, resumed_result = resume_result
        resumed_node = plan.by_id.get(resumed_node_id)
        if resumed_node is None:
            raise PlanError("узел для восстановления не найден")
        # A running/pending node is the only valid injection point.  Never
        # overwrite a node that was already finalized in the saved snapshot.
        if resumed_node.status not in {"pending", "running"}:
            raise PlanError("узел восстановления уже завершён")
        resumed_node.status = "running"
        yield {"type": "tool_result", "name": resumed_node.tool,
               "args": resumed_node.args, "ok": resumed_result.ok,
               "text": resumed_result.text[:1500], "meta": resumed_result.meta,
               "plan_node": resumed_node.id, "parallel": False,
               "_approval_result": None, "_retry_result": None,
               "_retry_spec": None, "_plan_snapshot": plan.snapshot()}
        plan.finish(resumed_node, "ok" if resumed_result.ok else "error",
                    resumed_result.text)
        if resumed_result.ok:
            completed.add(resumed_node.id)
        else:
            failed.add(resumed_node.id)
        journal({"chat": chat_id, "event": "plan_tool_result_resumed",
                 "node": resumed_node.id, "name": resumed_node.tool,
                 "ok": resumed_result.ok, "text": resumed_result.text[:2000]})
        yield harness.graph_event()
        yield {"type": "plan", "nodes": plan.snapshot()}
    else:
        yield {"type": "plan", "nodes": plan.snapshot()}

    while len(completed) + len(failed) < len(plan.nodes):
        ready = plan.ready(completed, failed)
        if not ready:
            for node in plan.nodes:
                if node.status == "pending":
                    plan.finish(node, "skipped", "до шага нельзя добраться")
            break

        parent = harness.last_node
        def parallel_safe(node) -> bool:
            spec = tools.REGISTRY.get(node.tool)
            if spec is None or spec.risk != "low":
                return False
            if node.tool == "hardware" and str(node.args.get("action", "")).lower() in {
                "poweroff", "reboot", "wifi_off", "wifi_connect",
                "volume_set", "mute", "unmute", "brightness_set",
            }:
                return False
            return True
        parallel = len(ready) > 1 and all(parallel_safe(node) for node in ready)
        for node in ready:
            node.status = "running"
            yield {"type": "tool_call", "name": node.tool, "args": node.args,
                   "plan_node": node.id, "parallel": parallel}
            journal({"chat": chat_id, "event": "plan_tool_call", "node": node.id,
                     "name": node.tool, "args": node.args, "level": level,
                     "parallel": parallel})

        def invoke(node):
            try:
                return harness.call_tool(
                    node.tool, node.args,
                    depends_on=[parent] if parent else [],
                    update_tail=False,
                )
            except Exception as exc:  # не роняем остальные ветки DAG
                return tools.ToolResult(False, f"Ошибка инструмента «{node.tool}»: {exc}")

        results = []
        if parallel:
            with ThreadPoolExecutor(max_workers=min(4, len(ready))) as pool:
                futures = {pool.submit(invoke, node): node for node in ready}
                for future in as_completed(futures):
                    results.append((futures[future], future.result()))
        else:
            # Не запускать следующую независимую ветку, пока человек не
            # подтвердил текущую опасную: иначе approval-gate обходился бы
            # тем, что все ready-узлы вычислялись заранее.
            results = []
            for node in ready:
                result = invoke(node)
                results.append((node, result))
                if result.meta.get("approval_required"):
                    break

        node_ids = []
        for node, result in results:
            spec = tools.REGISTRY.get(node.tool)
            retryable = bool(
                not result.ok and not result.meta.get("approval_required")
                and spec is not None and spec.risk == "low"
            )
            yield {"type": "tool_result", "name": node.tool, "args": node.args,
                   "ok": result.ok, "text": result.text[:1500], "meta": result.meta,
                   "plan_node": node.id, "parallel": parallel,
                   "_approval_result": result if result.meta.get("approval_required") else None,
                   "_retry_result": result if retryable else None,
                   "_retry_spec": {
                       "harness": harness, "name": node.tool, "args": node.args,
                       "depends_on": [parent] if parent else [],
                   } if retryable else None,
                   "_plan_snapshot": plan.snapshot()}
            # После возобновления result уже может быть заменён результатом
            # approve/reject/retry; только теперь фиксируем статус узла и
            # зависимости. Для retry новый harness_node попадёт в join.
            node_id = (result.meta or {}).get("harness_node")
            if node_id:
                node_ids.append(node_id)
            plan.finish(node, "ok" if result.ok else "error", result.text)
            if result.ok:
                completed.add(node.id)
            else:
                failed.add(node.id)
            journal({"chat": chat_id, "event": "plan_tool_result", "node": node.id,
                     "name": node.tool, "ok": result.ok,
                     "text": result.text[:2000]})
            yield harness.graph_event()

        if node_ids:
            harness.join_nodes(node_ids)
            yield harness.graph_event()
        yield {"type": "plan", "nodes": plan.snapshot()}

def plan_result_text(plan: PlanGraph) -> str:
    lines = ["Результаты плана:"]
    for node in plan.nodes:
        mark = {"ok": "✓", "error": "✕", "skipped": "–"}.get(node.status, "…")
        detail = node.detail[:1200] if node.detail else "без результата"
        lines.append(f"[{mark}] {node.id} · {node.tool}:\n{detail}")
    return "\n\n".join(lines)

def run(engine, history: list[dict], files: list[dict] | None = None,
        chat_id: str = "") -> Iterator[dict]:
    """
    Генератор событий для сервера:

        {"type": "token",       "t": "..."}          — текст ответа
        {"type": "tool_call",   "name": ..., "args": {...}}
        {"type": "tool_result", "name": ..., "ok": bool, "text": "..."}
        {"type": "done",        "answer": "..."}
        {"type": "error",       "message": "..."}
    """
    files = files or []
    level = tools.current_level()
    msgs = list(history)
    last_user_text = next((m.get("content", "") for m in reversed(history)
                           if m.get("role") == "user"), "")
    from . import backends
    if backends.active():
        # Do not even build local memory/continuity/tool context for a remote
        # answer.  The engine repeats this boundary as defense in depth.
        for event in engine.stream([{"role": "user", "content": last_user_text}], []):
            yield event
        return
    if chat_id:
        try:
            continuity.ledger_for(chat_id).ensure_goal(last_user_text)
        except Exception:  # noqa: BLE001
            pass
    # Всё, что уходит человеку, проходит через эту защёлку: служебные теги
    # (<tool>, </tool>) не должны попадать в чат ни при каких обстоятельствах.
    def _emit(t: str) -> str:
        return (t or "").replace(TOOL_OPEN, "").replace(TOOL_CLOSE, "")

    # что человек сказал о себе — запоминаем сразу, ещё до ответа модели:
    # тогда это попадёт уже в этот же разговор
    try:
        from . import memory
        last_user = next((m.get("content", "") for m in reversed(history)
                          if m.get("role") == "user"), "")
        captured = memory.auto_capture(last_user)
        for c in captured:
            journal({"chat": chat_id, "event": "remember", "text": c})
            yield {"type": "memory", "text": c}
    except Exception:  # noqa: BLE001
        pass

    final_parts: list[str] = []
    seen_calls: dict[str, int] = {}   # защита от залипания
    harness = AgentHarness()

    # Локальная модель иногда понимает просьбу человека, но не оформляет
    # короткий JSON-вызов. Для нескольких однозначных запросов делаем один
    # безопасный pre-route до модели, а результат всё равно отдаём модели на
    # объяснение. Это также запрещает ложное «создал файл» без проверки.
    # Облачный backend сюда не попадает: он не должен получать локальные данные.
    direct = None
    try:
        from . import backends
        # Однозначные просьбы о реальном действии маршрутизируем независимо
        # от размера модели. Иначе сильная модель могла написать «файл создан»
        # обычным текстом без единого tool_call — ложный успех.
        if tools.agent_enabled() and not backends.active():
            last_user = next((m.get("content", "") for m in reversed(history)
                              if m.get("role") == "user"), "")
            direct = direct_tool_call(last_user, level)
    except Exception:  # noqa: BLE001
        direct = None

    if direct:
        name, args = direct["name"], direct["args"]
        sig = name + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False)
        seen_calls[sig] = harness.limits.repeat_limit
        yield {"type": "tool_call", "name": name, "args": args}
        journal({"chat": chat_id, "event": "tool_call", "name": name,
                 "args": args, "level": level, "source": "direct"})
        result = harness.call_tool(name, args)
        journal({"chat": chat_id, "event": "tool_result", "name": name,
                 "ok": result.ok, "text": result.text[:2000]})
        yield harness.graph_event()
        shown_result = result.text if len(result.text) <= 1500 else \
            result.text[:1500] + f"\n… (ещё {len(result.text) - 1500} символов)"
        yield {"type": "tool_result", "name": name, "args": args,
               "ok": result.ok, "text": shown_result, "meta": result.meta,
               "_approval_result": result if result.meta.get("approval_required") else None}
        msgs = msgs + [
            {"role": "assistant", "content": json.dumps(direct, ensure_ascii=False)},
            {"role": "user", "content":
                f"РЕЗУЛЬТАТ ИНСТРУМЕНТА «{name}» "
                f"({'успешно' if result.ok else 'отказ или ошибка'}):\n"
                f"{result.text[:MAX_TOOL_OUTPUT]}"},
        ]

    stopped_by_harness = False
    for step in range(harness.limits.max_steps):
        step_event = harness.begin_step()
        if step_event and step_event.get("type") == "harness_stop":
            stopped_by_harness = True
            final_parts.append(step_event["message"])
            yield {"type": "token", "t": step_event["message"]}
            yield harness.graph_event()
            break
        if step_event:
            yield step_event
        # пересобираем системный промпт: он зависит от уровня и от того,
        # какие инструменты сейчас доступны
        conv: list[dict] = [{"role": "system", "content": system_prompt(level, chat_id)}]
        for m in msgs:
            if m.get("role") in ("user", "assistant"):
                conv.append(m)

        text = ""
        shown = 0          # сколько символов уже отдано человеку
        held = ""          # хвост, который придержали: он может быть началом вызова
        printed: list[str] = []   # что уже реально ушло человеку (для сверки)
        try:
            for ev in engine.stream(conv, files if step == 0 else []):
                if ev["type"] == "token":
                    text += ev["t"]
                    # Отдаём человеку только текст ВНЕ служебных блоков.
                    #
                    # Раньше проверка была «если в накопленном тексте ещё нет
                    # <tool>». Она опаздывала ровно на длину блока: символы
                    # «<tool>{"name": …» уже улетели в чат до того, как тег
                    # появился целиком. Человек видел обрывок «<too».
                    #
                    # Теперь ищем НАЧАЛО служебного блока и отдаём всё, что
                    # было до него. Если блок ещё не закрыт — держим хвост
                    # при себе, пока не станет ясно, вызов это или текст.
                    #
                    # ЧЕГО НЕЛЬЗЯ ДЕЛАТЬ (и что мы делали до 06.12.2026):
                    # держать хвост и НЕ ОТДАТЬ ЕГО ПОТОМ. Пока модель
                    # печатает, хвост из «``» или «<t» справедливо придержать.
                    # Но если ответ кончился, а хвост так и остался хвостом —
                    # это обычный текст («… ```» в конце блока кода), и человек
                    # обязан его увидеть. Иначе из каждого ответа с кодом
                    # пропадал конец, а если терялось всё — оставался пустой
                    # пузырь. Именно это владелец видел 06.12.2026.
                    stop = _service_start(text)
                    # ── ОГОЛЁННЫЙ ВЫЗОВ НЕ ПОКАЗЫВАЕМ ────────────────────
                    # Модель пишет «read_file("~/x.txt")» без тегов. Это
                    # команда (её выполнит _bare ниже), а не ответ. Пока она
                    # не закрыта скобкой — держим; как только закрылась —
                    # решаем по всему тексту: вызов это или текст.
                    if _service_json_start(text) is not None:
                        # Печатается служебный JSON: «{"name": …» распознаётся
                        # только целиком, а по буквам выглядит как текст.
                        # Поэтому следим за открывающей скобкой, после которой
                        # пойдёт «"name"», и всё от неё придерживаем.
                        sstart = _service_json_start(text)
                        service_boundary = _service_start(text)
                        if service_boundary is not None:
                            # The JSON starts after its ```json/<tool> wrapper;
                            # never emit that already-held wrapper while moving
                            # the visible boundary forward to the JSON itself.
                            sstart = min(sstart, service_boundary)
                        wrapper = re.search(r"(?:```(?:json|tool)?|<tool>)\s*$",
                                            text[:sstart], re.I)
                        if wrapper:
                            # _service_json_start intentionally recognizes a
                            # partial {"n before _service_start sees "name":.
                            sstart = min(sstart, wrapper.start())
                        if sstart > shown:
                            piece = text[shown:sstart]
                            yield {"type": "token", "t": _emit(piece)}
                            printed.append(piece)
                            shown = sstart
                        held = ""
                    elif _name_tool(text.strip()) and parse_bare_call(text.strip()):
                        pass          # не отдаём ничего, разберём после печати
                    elif stop is None:
                        safe = len(text) - _tail_maybe_tag(text)
                        if safe > shown:
                            piece = text[shown:safe]
                            yield {"type": "token", "t": _emit(piece)}
                            printed.append(piece)
                            shown = safe
                        held = text[safe:]
                    else:
                        if stop > shown:
                            piece = text[shown:stop]
                            yield {"type": "token", "t": _emit(piece)}
                            printed.append(piece)
                            shown = stop
                        held = ""
                elif ev["type"] == "error":
                    yield ev
                    return
        except Exception as e:  # noqa: BLE001
            yield {"type": "error", "message": str(e)}
            return

        # ── ОТДАТЬ ПРИДЕРЖАННОЕ ─────────────────────────────────────────────
        # Печать кончилась. Если начало служебного блока так и не сложилось —
        # это был обычный текст, и он должен дойти до человека. Если модель
        # действительно начала вызов инструмента, _service_start найдёт его
        # и мы ничего не отдадим (вызов пойдёт в разбор ниже).
        # ── ПРИДЕРЖАННЫЙ ХВОСТ ──────────────────────────────────────────────
        # Печать кончилась. Отдаём хвост, если это обычный текст: «```» в
        # конце блока кода, «<» в обычном предложении. Не отдаём, если это:
        #   * начало вызова инструмента (<tool> или ```json) — команду
        #     человеку показывать нельзя;
        #   * оголённый вызов целиком («read_file("~/x")») — модель написала
        #     команду без тегов, её надо выполнить, а не показывать.
        # Раньше здесь стояло условие только про _service_start, и оголённый
        # вызов уходил человеку как «ответ» (а иногда как пустой пузырь).
        whole = text.strip()
        # хвост из букв латиницы без пробелов («re», «sys») — это обрывок
        # имени инструмента, а не текст для человека
        _frag = bool(held.strip()) and " " not in held.strip() and \
            "\n" not in held.strip() and len(held.strip()) <= 12 and \
            held.strip().isascii() and held.strip().replace("_", "").isalnum()
        if held and _service_start(text) is None and not parse_bare_call(whole) \
                and not _name_tool(whole) and not _frag:
            yield {"type": "token", "t": _emit(held)}
            printed.append(held)
            shown = len(text)
        held = ""

        checkpoint = parse_checkpoint(text)
        if checkpoint is not None or has_checkpoint_block(text):
            clean_checkpoint_text = strip_checkpoint_blocks(strip_tool_blocks(text)).strip()
            commit_result = None
            checkpoint_error = None
            if checkpoint is None:
                checkpoint_error = "checkpoint содержит повреждённый JSON"
            elif not chat_id:
                checkpoint_error = "для checkpoint нужен chat_id"
            else:
                try:
                    commit_result = continuity.ledger_for(chat_id).commit(checkpoint)
                    journal({"chat": chat_id, "event": "continuity_checkpoint",
                             "status": commit_result["status"],
                             "committed": commit_result["committed"]})
                except continuity.ContinuityError as exc:
                    checkpoint_error = str(exc)
            yield {"type": "continuity", "ok": checkpoint_error is None,
                   "error": checkpoint_error, "result": commit_result,
                   "status": (commit_result or {}).get("status")}
            if clean_checkpoint_text:
                yield {"type": "token", "t": _emit(clean_checkpoint_text)}
                final_parts.append(clean_checkpoint_text)
            elif checkpoint_error:
                message = "Состояние проекта не сохранено: " + checkpoint_error
                yield {"type": "token", "t": _emit(message)}
                final_parts.append(message)
            else:
                message = "Состояние проекта сохранено вне контекста чата."
                yield {"type": "token", "t": _emit(message)}
                final_parts.append(message)
            yield {"type": "done", "answer": clean_display("".join(final_parts))}
            return

        plan = parse_plan(text)
        if plan:
            prefix = strip_tool_blocks(strip_plan_blocks(text)).strip()
            if prefix:
                yield {"type": "token", "t": _emit(prefix)}
                final_parts.append(prefix)
            for plan_event in execute_plan(plan, harness, chat_id, level):
                yield plan_event
            msgs = msgs + [
                {"role": "assistant", "content": text.strip()},
                {"role": "user", "content": plan_result_text(plan)[:MAX_TOOL_OUTPUT]},
            ]
            continue

        calls = parse_tool_calls(text)
        if not calls:
            # ── ВЫЗОВ БЕЗ ТЕГОВ ─────────────────────────────────────────────
            # Модель написала «read_file("~/x.txt")» вместо
            # «<tool>{"name": "read_file", …}</tool>». Это не текст для
            # человека — это команда. Выполняем её как обычный вызов, иначе
            # человек видит либо строчку кода вместо результата, либо (если
            # часть текста уже ушла как служебная) пустой пузырь.
            bare = parse_bare_call(strip_tool_blocks(text) or text)
            if bare:
                calls = [bare]
        if not calls:
            # Не вызов — значит текст. Но если это оголённый вызов
            # инструмента, человеку его показывать нельзя: он похож на
            # результат, а результата нет.
            _bare = parse_bare_call(strip_tool_blocks(text) or text)
            if _bare:
                calls = [_bare]
            else:
                # В final_parts — только то, что человеку МОЖНО показать.
                # Служебный блок (в том числе сломанный) сюда попадать не
                # должен: иначе он считался «видимым ответом», объяснение
                # не выдавалось, а человек видел пустой пузырь.
                # Служебные теги убираем и «руками»: strip_tool_blocks
                # понимает <tool> только вместе с JSON, а одиночный тег
                # («<tool>») оставался и считался видимым ответом.
                _txt = strip_tool_blocks(text)
                _txt = _txt.replace(TOOL_OPEN, "").replace(TOOL_CLOSE, "").strip()
                if _txt:
                    final_parts.append(_txt)
            # ── ПУСТОЙ ОТВЕТ: ПОЧЕМУ И ЧТО ДЕЛАТЬ ─────────────────────────
            # Раньше сюда приходили и молча уходили: модель вернула пустой
            # текст, событие done — и человек видел пузырь без единого слова.
            # Это и есть «опять тишина». Причин ровно три, и все три надо
            # назвать человеку, а не прятать.
            visible = "".join(final_parts).strip()
            if not visible:
                # Разбираемся, ЧТО ИМЕННО случилось: от этого зависит, что
                # советовать человеку. «Модель вернула пустой ответ» — правда,
                # но бесполезная: у неё четыре разные причины.
                raw = (text or "").strip()
                why = ""
                if not raw:
                    why = ("Модель не сказала ничего: она не смогла ответить на "
                           "этот вопрос. Попробуйте переформулировать короче — "
                           "или выберите модель побольше в разделе «Модели».")
                    try:
                        from . import backends
                        if backends.active():
                            why = ("Внешний сервер принял вопрос, но вернул пустой "
                                   "ответ. Проверьте, что выбрана рабочая модель, "
                                   "и попробуйте ещё раз.")
                    except Exception:  # noqa: BLE001
                        pass
                elif TOOL_OPEN in raw or _startswith_tool_tag(raw) or \
                        _service_start(raw) is not None or _name_tool(raw):
                    # Модель пыталась позвать инструмент, но написала команду
                    # с ошибкой (незакрытая кавычка, оборванный JSON).
                    why = ("Модель попыталась выполнить действие, но написала "
                           "команду с ошибкой, поэтому выполнять было нечего. "
                           "Попробуйте переформулировать: «покажи файлы в "
                           "домашней папке», «сколько свободной памяти».")
                else:
                    why = ("Модель ответила служебным текстом, который не "
                           "предназначен для человека. Попробуйте задать вопрос "
                           "иначе.")
                # ВАЖНО: why — это наш текст для человека, чистить его
                # нельзя: clean_display срезает «<tool>», а он бывает в самом
                # начале объяснения. Достаточно убрать сам тег.
                why = why.replace(TOOL_OPEN, "").replace(TOOL_CLOSE, "")
                yield {"type": "token", "t": _emit(why)}
                final_parts.append(why)
            yield {"type": "token", "t": ""}   # мягкая граница
            yield {"type": "done", "answer": clean_display("".join(final_parts))}
            return

        # показать человеку текст ВОКРУГ вызова (если модель что-то сказала)
        #
        # Здесь важно не повторить уже показанное. Во время печати человеку
        # уходит всё до начала служебного блока, а `shown` помнит, сколько
        # символов исходного текста это заняло. Значит отдавать нужно ровно
        # `clean[shown:]` — и ТОЛЬКО если это не оголённый вызов инструмента
        # (его человек примет за ответ) и не кусок уже показанного.
        clean = strip_tool_blocks(text)
        if clean and not parse_bare_call(clean):
            # Что уже показано — это ровно склейка `printed`. Ищем расхождение
            # с чистым текстом с того места, где они совпадают. Так нельзя
            # ни повторить кусок, ни потерять хвост — независимо от того,
            # сколько символов «съел» служебный блок.
            done = "".join(printed)
            cut = 0
            while cut < len(done) and cut < len(clean) and done[cut] == clean[cut]:
                cut += 1
            # `stop` is an index into the original text, not into `clean`:
            # slicing clean with it loses everything after a removed call.
            # The common-prefix calculation above is the authoritative
            # de-duplication boundary and preserves both prefix and suffix.
            if cut < len(clean):
                rest = clean[cut:]
                if rest.strip():
                    yield {"type": "token", "t": _emit(rest)}
                    printed.append(rest)
                    final_parts.append(rest)
            if not final_parts and clean.strip():
                final_parts.append(clean)

        call = calls[0]      # по одному за шаг: 3B путается с несколькими
        name, args = call["name"], call["args"]

        # ── защита от залипания ──────────────────────────────────────────
        # 3B-модели регулярно повторяют один и тот же вызов, не глядя на
        # результат. Второй такой же вызов бессмыслен: результат уже есть.
        sig = name + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False)
        seen_calls[sig] = seen_calls.get(sig, 0) + 1
        # Порог — третий раз. Второй повтор бывает осмысленным: модель могла
        # не разобрать результат с первого раза. Но если и после этого она
        # делает то же самое — она залипла, и дальше только тратит время.
        if seen_calls[sig] > harness.limits.repeat_limit:
            if not "".join(final_parts).strip():
                # человек не увидел ни одного слова — одно служебное
                # уведомление ничего ему не объяснит
                yield {"type": "token", "t":
                       f"Модель трижды подряд попросила выполнить одно и то же "
                       f"действие («{name}») и так и не смогла ответить словами. "
                       f"Попробуйте задать вопрос иначе или выбрать модель "
                       f"побольше в разделе «Модели»."}
            else:
                yield {"type": "token", "t":
                       f"\n\n[остановился: «{name}» вызван повторно с теми же "
                       f"аргументами — результат уже получен выше]"}
            yield {"type": "done", "answer": "".join(final_parts)}
            return
        yield {"type": "tool_call", "name": name, "args": args}
        journal({"chat": chat_id, "event": "tool_call", "name": name, "args": args,
                 "level": level})

        # Второй такой же вызов ещё осмыслен (модель могла не разобрать
        # результат), поэтому выполняем молча: пометка человеку — шум, а не
        # объяснение. Если модель так и не скажет слов, объяснение выдастся
        # в конце (блок «шаги кончились»). Третий повтор отсекается выше.
        result = harness.call_tool(name, args)
        journal({"chat": chat_id, "event": "tool_result", "name": name,
                 "ok": result.ok, "text": result.text[:2000]})
        yield harness.graph_event()

        shown = result.text if len(result.text) <= 1500 else \
            result.text[:1500] + f"\n… (ещё {len(result.text) - 1500} символов)"
        yield {"type": "tool_result", "name": name, "args": args,
               "ok": result.ok, "text": shown, "meta": result.meta,
               "_approval_result": result if result.meta.get("approval_required") else None}

        # результат возвращаем модели как обычное сообщение диалога
        msgs = msgs + [
            {"role": "assistant", "content": text.strip()},
            {"role": "user", "content":
                f"РЕЗУЛЬТАТ ИНСТРУМЕНТА «{name}» "
                f"({'успешно' if result.ok else 'отказ или ошибка'}):\n"
                f"{result.text[:MAX_TOOL_OUTPUT]}"},
        ]

    # шаги кончились, а модель так и не ответила словами
    _vis = "".join(final_parts).strip()
    if not _vis:
        # Ни одного слова человеку за все шаги: это «тишина», и её нужно
        # объяснить, а не оставить пустое окно.
        yield {"type": "token", "t":
               "Не получилось ответить: модель несколько раз вызывала "
               "инструменты, но так и не сказала ничего по существу. "
               "Попробуйте переформулировать вопрос или выбрать модель "
               "побольше в разделе «Модели»."}
    yield {"type": "token", "t": "\n\n[остановился: слишком много шагов подряд]"}
    yield {"type": "done", "answer": clean_display("".join(final_parts))}
