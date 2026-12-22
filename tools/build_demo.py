#!/usr/bin/env python3
"""
Сборка демо-версии интерфейса в один автономный HTML-файл:
web/demo/sparkos-demo.html — можно открыть без сервера и посмотреть,
как выглядит и ведёт себя SparkOS (с имитацией модели).

Запуск: python3 tools/build_demo.py
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
idx = (ROOT / "web/index.html").read_text("utf-8")
app = (ROOT / "web/assets/app.js").read_text("utf-8")
mock = (ROOT / "web/demo/mock.js").read_text("utf-8")

# всё внешнее выкидываем, всё нужное встраиваем
idx = idx.replace('<link rel="icon" href="/favicon.svg">\n', "")
bundle = ("<script>\n/* ── DEMO: имитация ядра ── */\n" + mock +
          "\n</script>\n<script>\n/* ── интерфейс SparkOS ── */\n" + app + "\n</script>")
idx = idx.replace('<script src="/assets/app.js"></script>', bundle)

out = ROOT / "web/demo/sparkos-demo.html"
out.write_text(idx, "utf-8")
print(f"демо собрано: {out}  ({out.stat().st_size // 1024} КБ)")
