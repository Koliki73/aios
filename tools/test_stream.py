#!/usr/bin/env python3
"""
Тест стрима: человек не должен видеть служебные блоки.

Модель печатает вызов инструмента как обычный текст:
    Посмотрю.\n<tool>{"name": ...}</tool>
Стрим отдаёт этот текст кусками по несколько символов. Значит, есть момент,
когда в буфере уже `<too`, а в чат это уже улетело — и человек видит обрывок
команды вместо ответа.

Баг был именно такой: проверка «есть ли в накопленном тексте <tool>»
опаздывала ровно на длину блока. Этот тест держит исправление.

    python3 tools/test_stream.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sparkos import agent, engine as eng_mod, tools  # noqa: E402

passed = failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {name}")
    else:
        failed += 1
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


class Fake:
    """Отвечает заданным текстом, затем — финальным ответом."""

    def __init__(self, first: str, final: str = "Готово.", start_at: int = 0):
        self.first = first
        self.final = final
        self.n = start_at

    def create_chat_completion(self, messages, stream=False, **kw):
        self.n += 1
        txt = self.first if self.n == 1 else self.final
        # по 3 символа: блок гарантированно рвётся на куски
        for i in range(0, len(txt), 3):
            yield {"choices": [{"delta": {"content": txt[i:i + 3]}}]}


def visible_text(reply: str, chunk: int = 3) -> tuple[str, list[str]]:
    fake = Fake(reply)
    eng_mod.ModelEngine._ensure = lambda self: fake
    tools.set_level("read")

    out, used = [], []
    for ev in agent.run(eng_mod.engine, [{"role": "user", "content": "тест"}],
                        [], chat_id="stream-test"):
        if ev["type"] == "token":
            out.append(ev.get("t") or "")
        elif ev["type"] == "tool_call":
            used.append(ev["name"])
    return "".join(out), used


LEAK_MARKERS = ("<too", "<tool", '"name"', '"args"', "```json", "```tool")


def no_leak(text: str) -> bool:
    return not any(m in text for m in LEAK_MARKERS)


CALL = '{"name": "hardware", "args": {"action": "battery"}}'


def main() -> int:
    print("\n── <tool> и стрим ──")
    out, used = visible_text(f"Посмотрю.\n<tool>{CALL}</tool>")
    check("инструмент вызван", used == ["hardware"], str(used))
    check("нет обрывка <too", no_leak(out), out)
    check("человек видит пре-текст ровно один раз",
          out.count("Посмотрю") == 1, out)
    check("человек видит финальный ответ", "Готово." in out, out)

    print("\n── вызов в ```json ──")
    out, used = visible_text(f"Проверяю.\n```json\n{CALL}\n```\n")
    check("инструмент вызван", used == ["hardware"], str(used))
    check("блок ```json не утёк", no_leak(out), out)
    check("финальный ответ есть", "Готово." in out, out)

    print("\n── вызов после текста ──")
    out, used = visible_text(f"Сначала проверю.\n<tool>{CALL}</tool>\nСекунду…")
    check("инструмент вызван", used == ["hardware"], str(used))
    check("нет утечки", no_leak(out), out)
    check("виден текст после вызова", "Секунду" in out, out)

    print("\n── обычный ответ без вызова ──")
    fake = Fake("Привет! Я умею смотреть батарею.", start_at=0)
    eng_mod.ModelEngine._ensure = lambda self: fake
    out = "".join(ev.get("t") or "" for ev in
                  agent.run(eng_mod.engine, [{"role": "user", "content": "привет"}],
                            [], chat_id="plain")
                  if ev["type"] == "token")
    check("обычный текст доходит целиком", "смотреть батарею" in out, out)

    print("\n── markdown с кодом ──")
    code_reply = "Вот пример:\n```python\nprint('привет')\n```\nЭто всё."
    fake = Fake(code_reply, start_at=0)
    eng_mod.ModelEngine._ensure = lambda self: fake
    out = "".join(ev.get("t") or "" for ev in
                  agent.run(eng_mod.engine, [{"role": "user", "content": "код"}],
                            [], chat_id="code")
                  if ev["type"] == "token")
    check("код в ответе не съеден", "print('привет')" in out, out)

    print(f"\n{'=' * 50}")
    print(f"  пройдено: {passed}   провалено: {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
