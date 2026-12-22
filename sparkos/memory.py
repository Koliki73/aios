"""
SparkOS — память между сессиями.

Задача: система не должна спрашивать одно и то же дважды и не должна
забывать, что уже сделала. Но «память» здесь — это НЕ векторная база и не
магия. Это три текстовых файла, которые человек может открыть, прочитать
и удалить:

    ~/.sparkos/memory/facts.md    — что система знает о человеке и машине
    ~/.sparkos/memory/tasks.md    — что делается / что осталось
    ~/.sparkos/journal/*.jsonl    — что сделано (пишет agent.py)

Почему так, а не иначе:

  * контекст модели всего 4096 токенов — простыня «памяти» вытеснит диалог;
  * если память нельзя прочитать глазами, её нельзя проверить — а значит
    нельзя и доверить ей решения;
  * файл можно удалить. Базу — нет.

Факты пишутся двумя способами:
  1. явная просьба человека: «запомни, что …» — через инструмент remember;
  2. сам, но осторожно: из разговора берутся только вещи с явными маркерами
     («меня зовут», «я работаю», «мой город») и только с согласия человека
     (настройка memory_auto, по умолчанию включена).

Лимиты жёсткие: файл фактов не больше ~60 строк. Иначе память превращается
в свалку, которую модель всё равно не прочитает.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import config

MEM_DIR = config.DATA_DIR / "memory"
FACTS = MEM_DIR / "facts.md"
TASKS = MEM_DIR / "tasks.md"

MAX_FACTS_LINES = 60        # больше модель всё равно не удержит в голове
MAX_FACT_CHARS = 300
MAX_INJECT_CHARS = 2200     # сколько памяти вообще попадает в системный промпт

# Шапка файла — это комментарий (#), а не факт. Иначе пояснение для человека
# попадает в память модели и тратит контекст впустую.
_HEADER_FACTS = ("# Что SparkOS знает\n"
                 "# Читается системой. Можно править и удалять руками.\n")

_HEADER_TASKS = ("# Текущие задачи\n"
                 "# Открытые — с [?], выполненные с [x].\n")


def ensure() -> None:
    MEM_DIR.mkdir(parents=True, exist_ok=True)
    if not FACTS.exists():
        FACTS.write_text(_HEADER_FACTS, "utf-8")
    if not TASKS.exists():
        TASKS.write_text(_HEADER_TASKS, "utf-8")


# ── факты ───────────────────────────────────────────────────────────────────
def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text("utf-8").splitlines()
    except OSError:
        return []


def facts() -> list[str]:
    """Только содержательные строки: без заголовков, комментариев и пустых."""
    ensure()
    out = []
    for line in _read_lines(FACTS):
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(">"):
            continue
        # факт — только строка списка; всё остальное считаем заметкой для человека
        if s.startswith("- "):
            out.append(s)
        elif out:
            # староформатные файлы без маркера: оставляем, но только после
            # первого настоящего факта (шапка идёт до них)
            out.append(s)
    return out


def remember(text: str, source: str = "человек") -> tuple[bool, str]:
    """
    Добавить факт. Возвращает (успех, сообщение).

    Дубликаты и почти-дубликаты не добавляются: иначе через неделю в файле
    будет десять раз «пользователя зовут Алексей».
    """
    text = (text or "").strip().lstrip("-").strip()
    if not text:
        return False, "Пустой факт — нечего запоминать"
    if len(text) > MAX_FACT_CHARS:
        text = text[:MAX_FACT_CHARS].rstrip() + "…"
    ensure()

    existing = facts()
    norm = _norm(text)
    for line in existing:
        old = _norm(line.lstrip("-").strip())
        if old == norm or (len(old) > 12 and (old in norm or norm in old)):
            return False, f"Уже знаю: {line.lstrip('- ').strip()}"

    # однотипные факты заменяют друг друга: имя, город, работа у человека
    # одно. Иначе после трёх разговоров в памяти будет «Меня зовут Дмитрий»
    # и «Меня зовут Анна» одновременно — и модель начнёт путаться.
    kind = _fact_kind(text)
    if kind:
        keep = []
        for line in _read_lines(FACTS):
            if line.strip().startswith("- ") and _fact_kind(line.strip()[2:]) == kind:
                continue          # старый факт того же вида убираем
            keep.append(line)
        FACTS.write_text("\n".join(keep).rstrip() + "\n", "utf-8")
        existing = facts()

    if len(existing) >= MAX_FACTS_LINES:
        return False, (f"Файл фактов полон ({MAX_FACTS_LINES} строк). "
                       "Скажи человеку, что пора почистить ~/.sparkos/memory/facts.md")

    stamp = time.strftime("%d.%m")
    with open(FACTS, "a", encoding="utf-8") as fh:
        fh.write(f"- {text}  _( {source}, {stamp} )_\n")
    return True, f"Запомнил: {text}"


def forget(text: str) -> tuple[bool, str]:
    """Удалить факт по куску текста. Возвращает (нашли_ли, сообщение)."""
    ensure()
    lines = _read_lines(FACTS)
    needle = _norm(text)
    kept, removed = [], []
    for line in lines:
        s = line.strip()
        if s.startswith("- ") and needle and needle in _norm(s):
            removed.append(s)
            continue
        kept.append(line)
    if not removed:
        return False, f"Не нашёл факт про «{text}»"
    FACTS.write_text("\n".join(kept) + "\n", "utf-8")
    return True, "Забыл: " + "; ".join(l.lstrip("- ")[:80] for l in removed)


def _fact_kind(text: str) -> str:
    """К какому «виду» относится факт (однотипные заменяют друг друга)."""
    t = text.lower()
    if "зовут" in t or "имя" in t:
        return "name"
    if t.startswith("живёт") or t.startswith("город"):
        return "place"
    if t.startswith("работает") or "профессия" in t:
        return "job"
    if t.startswith("учится"):
        return "study"
    return ""


def _norm(s: str) -> str:
    s = s.lower()
    s = re.sub(r"[_*`]", "", s)
    s = re.sub(r"\([^)]*\)", "", s)          # даты и источники не мешают сравнению
    s = re.sub(r"\s+", " ", s)
    return s.strip(" .-")


# ── задачи ──────────────────────────────────────────────────────────────────
def tasks_open() -> list[str]:
    ensure()
    out, archive = [], False
    for line in _read_lines(TASKS):
        if line.strip() == "---":
            archive = True
            continue
        if archive:
            continue
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(">"):
            continue
        if s.startswith("- [x]") or s.startswith("- [X]"):
            continue
        out.append(s)
    return out


def task_add(text: str) -> tuple[bool, str]:
    text = (text or "").strip().lstrip("-").strip()
    if not text:
        return False, "Пустая задача"
    ensure()
    for t in tasks_open():
        if _norm(t.lstrip("- [ ]")) == _norm(text):
            return False, f"Такая задача уже есть: {t}"
    with open(TASKS, "a", encoding="utf-8") as fh:
        fh.write(f"- [ ] {text}\n")
    return True, f"Записал задачу: {text}"


def task_done(text: str) -> tuple[bool, str]:
    ensure()
    lines = _read_lines(TASKS)
    needle = _norm(text)
    hit = False
    out = []
    for line in lines:
        s = line.strip()
        if (not hit and s.startswith("- [ ]") and needle
                and needle in _norm(s)):
            out.append(s.replace("- [ ]", "- [x]", 1))
            hit = True
        else:
            out.append(line)
    if not hit:
        return False, f"Не нашёл открытую задачу про «{text}»"
    TASKS.write_text("\n".join(out) + "\n", "utf-8")
    return True, f"Отметил выполненной: {text}"


# ── что попадает в системный промпт ─────────────────────────────────────────
def context_block() -> str:
    """
    Компактный блок памяти для системного промпта.

    Важно: сюда попадает только содержание, без служебных заголовков, и
    жёстко ограниченный объём. Модель с ctx=4096 не должна тратить его
    на чтение нашей же документации.
    """
    ensure()
    parts = []

    f = facts()
    if f:
        body = "\n".join(f[-MAX_FACTS_LINES:])
        if len(body) > MAX_INJECT_CHARS // 2:
            body = body[:MAX_INJECT_CHARS // 2].rsplit("\n", 1)[0]
        parts.append("ЧТО ТЫ УЖЕ ЗНАЕШЬ (файл памяти, можно ссылаться):\n" + body)

    t = tasks_open()
    if t:
        body = "\n".join(t[:15])
        parts.append("ТЕКУЩИЕ ЗАДАЧИ (продолжай с ними, не начинай заново):\n" + body)

    # последние действия — коротко, чтобы «продолжить с того места»
    last = journal_tail(6)
    if last:
        parts.append("ЧТО ДЕЛАЛ ПОСЛЕДНИМ:\n" + last)

    if not parts:
        return ""
    block = "\n\n".join(parts)
    if len(block) > MAX_INJECT_CHARS:
        block = block[:MAX_INJECT_CHARS].rsplit("\n", 1)[0] + "\n… (память обрезана)"
    return "\n\nПАМЯТЬ (между сессиями):\n" + block + "\n"


def journal_tail(n: int = 6) -> str:
    d = config.DATA_DIR / "journal"
    if not d.is_dir():
        return ""
    files = sorted(d.glob("*.jsonl"))
    if not files:
        return ""
    events: list[dict] = []
    for f in files[-2:]:
        try:
            for line in f.read_text("utf-8").splitlines():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        except OSError:
            continue
    rows = []
    for e in events:
        if e.get("event") != "tool_result":
            continue
        # Только УСПЕШНЫЕ действия. Раньше сюда попадали и отказы, и модель
        # на следующем запуске читала «hardware — отказ: нет датчика
        # яркости» — то есть чужую неудачу как факт о машине. Действие,
        # которое не получилось, ничему не помогает: его всё равно надо
        # делать заново, а ложное «так не работает» только путает.
        if not e.get("ok"):
            continue
        name = e.get("name", "?")
        first = (e.get("text") or "").splitlines()
        tail = first[0][:90] if first else ""
        rows.append(f"  {e.get('at','')} {name}: {tail}")
    rows = rows[-n:]
    return "\n".join(rows)


# ── автоматическое запоминание с явных маркеров ─────────────────────────────
# Список намеренно узкий. «Запомни всё» — это свалка; «запомни то, где человек
# прямо сказал о себе» — это то, что реально используется.
# Порядок важен: сначала имя (самый частый случай), потом остальное.
# Каждый шаблон ОБЯЗАТЕЛЬНО заканчивается границей фразы — иначе из
# «живу в Москве и работаю инженером» вытаскивалось «Москве и работаю
# инженером», и такой мусор оседал в памяти навсегда.
STOP = r"(?=[,.!?;:\n]|\s+и\s|\s+а\s|\s+но\s|$)"

_AUTO = [
    (r"\bменя зовут\s+([А-ЯЁA-Z][\w\-]{1,25})" + STOP, "человека зовут {0}"),
    (r"\bмоё имя\s*[-—:]?\s*([А-ЯЁA-Z][\w\-]{1,25})" + STOP, "человека зовут {0}"),
    (r"\b(?:я\s+)?живу\s+в\s+([А-ЯЁA-Z][\w\-]*(?:\s+[А-ЯЁA-Z][\w\-]*)?)" + STOP,
     "живёт в {0}"),
    (r"\b(?:я\s+)?живу\s+в\s+([а-яё][\w\-]*(?:\s+[а-яё][\w\-]*)?)" + STOP,
     "живёт в {0}"),
    (r"\bмой город\s*[-—:]\s*([А-ЯЁA-Z][\w\-]*)" + STOP, "город: {0}"),
    (r"\bя работаю\s+([а-яёa-z][\w\- ]{2,40})" + STOP, "работает: {0}"),
    (r"\bя учусь\s+([а-яёa-z][\w\- ]{2,40})" + STOP, "учится: {0}"),
    (r"\bмоя профессия\s*[-—:]\s*([а-яёa-z][\w\- ]{2,40})" + STOP, "профессия: {0}"),
    (r"\bя предпочитаю\s+([а-яёa-z][\w\- ,]{3,60})" + STOP, "предпочитает: {0}"),
]
_MAKE_DOCS = re.compile(r"\b(важн|никогда|всегда)\b", re.I)


def auto_capture(user_text: str, cfg: dict | None = None) -> list[str]:
    """
    Вытащить факты из слов человека. Возвращает список того, что запомнили.

    Работает только если включено (memory_auto, по умолчанию да) и только
    по явным маркерам — без догадок. Догадки в памяти хуже, чем пустая память.
    """
    cfg = cfg if cfg is not None else config.load_config()
    if cfg.get("memory_auto") is False:
        return []
    if not user_text or len(user_text) > 4000:
        return []
    added = []
    for pattern, template in _AUTO:
        m = re.search(pattern, user_text, re.I)
        if not m:
            continue
        value = re.sub(r"\s+", " ", m.group(1)).strip(" .,;:!?")
        if len(value) < 2:
            continue
        ok, _ = remember(template.format(value), source="из разговора")
        if ok:
            added.append(template.format(value))
    return added


# ── служебное ───────────────────────────────────────────────────────────────
def stats() -> dict:
    ensure()
    return {
        "facts": len(facts()),
        "tasks_open": len(tasks_open()),
        "dir": str(MEM_DIR),
        "inject_chars": len(context_block()),
    }


def clear(kind: str = "all") -> str:
    ensure()
    if kind in ("facts", "all"):
        FACTS.write_text(_HEADER_FACTS, "utf-8")
    if kind in ("tasks", "all"):
        TASKS.write_text(_HEADER_TASKS, "utf-8")
    return "Память очищена"
