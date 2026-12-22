"""OCR capability and safe local OCR pipelines for SparkOS.

Поддерживается Tesseract для изображений и сканированных PDF. Все внешние
утилиты вызываются списком аргументов без shell, с ограничением времени и
числа страниц. Если бинарник или язык отсутствует, результат содержит
честный статус вместо выдуманного текста.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import config

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"})
PDF_EXTS = frozenset({".pdf"})
DEFAULT_LANGUAGES = "rus+eng"
MAX_IMAGE_BYTES = 80 * 1024 * 1024
MAX_PDF_BYTES = 200 * 1024 * 1024
MAX_PDF_PAGES = 80
MAX_TEXT_CHARS = 60_000


def _language_codes(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if isinstance(value, (list, tuple)):
        raw = "+".join(str(x) for x in value)
    else:
        raw = str(value or DEFAULT_LANGUAGES)
    # Tesseract language names are selected from a closed, conservative token
    # shape. The subprocess still receives one argument, but rejecting odd
    # values makes the policy explicit and keeps output understandable.
    codes = [x.casefold() for x in re.split(r"[+,;\s]+", raw) if x]
    return [x for x in codes if re.fullmatch(r"[a-z0-9_-]{1,32}", x)]


def _run(cmd: list[str], timeout: int = 30) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return 127, "", f"не найдена программа: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"программа не ответила за {timeout} с"
    except (OSError, subprocess.SubprocessError) as exc:
        return 126, "", str(exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def installed_languages() -> dict[str, Any]:
    """Проверить Tesseract и список реально установленных языков."""
    binary = shutil.which("tesseract")
    if not binary:
        return {
            "backend": "tesseract", "available": False, "binary": None,
            "languages": [], "reason": "Tesseract не установлен",
            "install": ["tesseract-ocr", "tesseract-ocr-rus"],
        }
    code, out, err = _run([binary, "--list-langs"], timeout=10)
    langs = []
    for line in out.splitlines():
        value = line.strip().casefold()
        if value and value != "list of available languages in ":
            if re.fullmatch(r"[a-z0-9_-]{1,32}", value):
                langs.append(value)
    # Некоторые сборки печатают заголовок в stderr.
    if not langs:
        for line in err.splitlines():
            value = line.strip().casefold()
            if re.fullmatch(r"[a-z0-9_-]{1,32}", value):
                langs.append(value)
    return {
        "backend": "tesseract", "available": code == 0,
        "binary": binary, "languages": sorted(set(langs)),
        "reason": "" if code == 0 else (err.strip() or "Tesseract не вернул список языков"),
        "install": [] if code == 0 else ["tesseract-ocr"],
    }


def capability(languages: str | list[str] | None = DEFAULT_LANGUAGES) -> dict[str, Any]:
    status = installed_languages()
    requested = _language_codes(languages)
    available = set(status.get("languages") or [])
    missing = [code for code in requested if code not in available]
    # If a fake/minimal Tesseract omits --list-langs but executes successfully,
    # we still refuse to claim Russian/English support; missing language is a
    # user-visible state, not a silent fallback.
    status.update({"requested": requested, "missing_languages": missing,
                   "ready": bool(status.get("available") and not missing)})
    if not status.get("available"):
        status["status"] = "missing_backend"
    elif missing:
        status["status"] = "missing_language"
        status["reason"] = "Не установлены языки: " + ", ".join(missing)
        status["install"] = [f"tesseract-ocr-{code}" for code in missing]
    else:
        status["status"] = "ready"
    return status


def _check_path(path: Path, allowed: frozenset[str], max_bytes: int) -> tuple[bool, str]:
    try:
        if not path.exists() or not path.is_file():
            return False, "файл не найден"
        if path.suffix.casefold() not in allowed:
            return False, "расширение не поддерживается"
        if path.stat().st_size > max_bytes:
            return False, f"файл больше разрешённого лимита ({max_bytes // (1024 * 1024)} МБ)"
    except OSError as exc:
        return False, str(exc)
    return True, ""


def ocr_image(path: Path | str, languages: str | list[str] | None = DEFAULT_LANGUAGES,
              timeout: int = 120) -> dict[str, Any]:
    path = Path(path).expanduser()
    ok, reason = _check_path(path, IMAGE_EXTS, MAX_IMAGE_BYTES)
    if not ok:
        return {"ok": False, "status": "invalid_file", "path": str(path), "text": "",
                "chars": 0, "reason": reason}
    cap = capability(languages)
    base = {"ok": False, "status": cap["status"], "path": str(path), "text": "",
            "chars": 0, "languages": cap.get("requested", []),
            "missing_languages": cap.get("missing_languages", []),
            "backend": cap.get("backend"), "reason": cap.get("reason", "")}
    if not cap["ready"]:
        return base
    binary = cap["binary"] or "tesseract"
    lang_arg = "+".join(cap["requested"]) or DEFAULT_LANGUAGES
    code, out, err = _run([binary, str(path), "stdout", "-l", lang_arg, "--psm", "3"], timeout=timeout)
    text = (out or "").strip()[:MAX_TEXT_CHARS]
    if code != 0:
        base.update({"status": "error", "reason": err.strip() or f"Tesseract завершился с кодом {code}"})
        return base
    base.update({"ok": bool(text), "status": "ok" if text else "empty", "text": text,
                 "chars": len(text), "reason": "" if text else "Текст не найден"})
    return base


def _pdf_page_count(path: Path) -> int | None:
    pdfinfo = shutil.which("pdfinfo")
    if pdfinfo:
        code, out, _ = _run([pdfinfo, str(path)], timeout=15)
        if code == 0:
            match = re.search(r"^Pages:\s*(\d+)\s*$", out, re.M | re.I)
            if match:
                return int(match.group(1))
    try:
        from pypdf import PdfReader  # optional but already part of SparkOS requirements
        return len(PdfReader(str(path)).pages)
    except Exception:  # noqa: BLE001
        return None


def _render_pdf(path: Path, out_dir: Path, pages: int) -> tuple[list[Path], str]:
    renderer = shutil.which("pdftoppm")
    if renderer:
        prefix = out_dir / "page"
        code, _, err = _run([
            renderer, "-png", "-r", "150", "-f", "1", "-l", str(pages),
            str(path), str(prefix),
        ], timeout=max(60, min(600, pages * 12)))
        if code == 0:
            return sorted(out_dir.glob("page-*.png")), ""
        return [], err.strip() or f"pdftoppm завершился с кодом {code}"
    cairo = shutil.which("pdftocairo")
    if cairo:
        prefix = out_dir / "page"
        code, _, err = _run([
            cairo, "-png", "-r", "150", "-f", "1", "-l", str(pages),
            str(path), str(prefix),
        ], timeout=max(60, min(600, pages * 12)))
        if code == 0:
            return sorted(out_dir.glob("page-*.png")), ""
        return [], err.strip() or f"pdftocairo завершился с кодом {code}"
    return [], "не найден рендерер PDF: установите пакет poppler-utils"


def ocr_pdf(path: Path | str, languages: str | list[str] | None = DEFAULT_LANGUAGES,
            max_pages: int = MAX_PDF_PAGES) -> dict[str, Any]:
    """Рендерить страницы скана и прогнать каждую через Tesseract."""
    path = Path(path).expanduser()
    ok, reason = _check_path(path, PDF_EXTS, MAX_PDF_BYTES)
    if not ok:
        return {"ok": False, "status": "invalid_file", "path": str(path), "text": "",
                "pages": [], "reason": reason}
    cap = capability(languages)
    base: dict[str, Any] = {
        "ok": False, "status": cap["status"], "path": str(path), "text": "", "pages": [],
        "languages": cap.get("requested", []), "missing_languages": cap.get("missing_languages", []),
        "backend": cap.get("backend"), "reason": cap.get("reason", ""),
    }
    if not cap["ready"]:
        return base
    total = _pdf_page_count(path)
    if total is None:
        base.update({"status": "missing_backend", "reason": "не удалось определить число страниц PDF"})
        return base
    pages = max(1, min(int(max_pages or MAX_PDF_PAGES), MAX_PDF_PAGES, total))
    try:
        config.ensure_dirs()
        with tempfile.TemporaryDirectory(prefix="ocr-", dir=str(config.DATA_DIR)) as tmp:
            rendered, render_error = _render_pdf(path, Path(tmp), pages)
            if render_error:
                base.update({"status": "missing_backend" if "рендерер" in render_error else "error",
                             "reason": render_error, "page_count": total})
                return base
            chunks: list[str] = []
            page_rows: list[dict[str, Any]] = []
            for index, image in enumerate(rendered[:pages], 1):
                result = ocr_image(image, languages)
                page_text = str(result.get("text") or "")
                page_rows.append({"page": index, "ok": bool(result.get("ok")),
                                  "status": result.get("status"), "chars": len(page_text)})
                if page_text:
                    chunks.append(f"── Страница {index} ──\n{page_text}")
            text = "\n\n".join(chunks)[:MAX_TEXT_CHARS]
            base.update({
                "ok": bool(text), "status": "ok" if text else "empty", "text": text,
                "pages": page_rows, "page_count": total, "rendered_pages": len(rendered),
                "chars": len(text), "reason": "" if text else "Текст на страницах не найден",
                "truncated": total > pages,
            })
            return base
    except (OSError, RuntimeError) as exc:
        base.update({"status": "error", "reason": str(exc)})
        return base


def ocr_file(path: Path | str, languages: str | list[str] | None = DEFAULT_LANGUAGES) -> dict[str, Any]:
    path = Path(path).expanduser()
    if path.suffix.casefold() in IMAGE_EXTS:
        return ocr_image(path, languages)
    if path.suffix.casefold() in PDF_EXTS:
        return ocr_pdf(path, languages)
    return {"ok": False, "status": "unsupported", "path": str(path), "text": "",
            "chars": 0, "reason": "OCR поддерживает изображения и PDF"}


def user_note(result: dict[str, Any]) -> str:
    """Короткая честная подсказка для UI/агента."""
    status = result.get("status")
    if status == "missing_backend":
        return "OCR недоступен: установите Tesseract и poppler-utils для сканированных PDF."
    if status == "missing_language":
        missing = ", ".join(result.get("missing_languages") or [])
        return f"OCR недоступен для языков: {missing}. Установите соответствующие языковые пакеты."
    if status == "empty":
        return "OCR запустился, но текст не найден."
    if status == "unsupported":
        return "Для этого формата OCR не поддерживается."
    if status == "ok":
        return f"OCR готов: {int(result.get('chars') or 0)} символов."
    if status == "invalid_file":
        return "Файл не подходит для OCR."
    if status == "error":
        return "OCR завершился с ошибкой: " + str(result.get("reason") or "неизвестная ошибка")[:240]
    return str(result.get("reason") or "OCR не выполнен")[:240]


__all__ = [
    "DEFAULT_LANGUAGES", "IMAGE_EXTS", "MAX_PDF_PAGES", "capability",
    "installed_languages", "ocr_file", "ocr_image", "ocr_pdf", "user_note",
]
