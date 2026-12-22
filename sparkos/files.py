"""
SparkOS — файлы, которые пользователь прикладывает к чату.

Человеческий интерфейс — просто «перетащи файл». Здесь мы аккуратно
превращаем файл в текст, который поймёт локальная модель:
  * текст/код/таблицы  — читаем как есть;
  * PDF                 — извлекаем текст (pypdf, если установлен);
  * DOCX / XLSX / PPTX  — стандартная библиотека zip+XML, без зависимостей;
  * изображения         — сохраняем и показываем карточкой; локальные модели
                          GGUF текстовые, поэтому честно сообщаем об ограничении;
  * аудио               — сохраняем и даём прослушать, без обещания транскрибации.
"""
from __future__ import annotations

import io
import os
import re
import stat
import uuid
import zipfile
from pathlib import Path

from . import config, ocr, security

MAX_UPLOAD_BYTES = 200 * 1024 * 1024
MAX_PARSE_BYTES = 16 * 1024 * 1024
MAX_TEXT_CHARS = 1_000_000
MAX_PDF_PAGES = 50
MAX_ZIP_MEMBERS = 500
MAX_ZIP_UNCOMPRESSED = 16 * 1024 * 1024

TEXT_EXT = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".yaml", ".yml", ".xml",
    ".html", ".htm", ".css", ".js", ".jsx", ".ts", ".tsx", ".py", ".rb", ".go",
    ".rs", ".java", ".c", ".h", ".cpp", ".cs", ".sh", ".bash", ".bat", ".ps1",
    ".sql", ".ini", ".cfg", ".toml", ".log", ".srt", ".tex", ".php", ".swift", ".kt",
}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
AUDIO_EXT = {".wav", ".mp3", ".ogg", ".opus", ".flac", ".aac", ".m4a", ".aif", ".aiff"}
AUDIO_MIME = {
    ".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg",
    ".opus": "audio/ogg", ".flac": "audio/flac", ".aac": "audio/aac",
    ".m4a": "audio/mp4", ".aif": "audio/aiff", ".aiff": "audio/aiff",
}
IMAGE_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
}


def _safe_name(filename: str) -> str:
    return re.sub(r"[^\w.\-а-яА-ЯёЁ ]+", "_", Path(str(filename or "file")).name)[:120] or "file"


def _read_limited(path: Path, limit: int = MAX_PARSE_BYTES) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("небезопасный обычный файл")
        chunks = []
        total = 0
        while total <= limit:
            chunk = os.read(fd, min(65_536, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        if len(data) > limit:
            raise ValueError(f"файл превышает лимит разбора {limit} байт")
        return data
    finally:
        os.close(fd)


def _result(fid: str, safe: str, stored: Path, size: int, kind: str,
            text: str = "", note: str = "", ocr_result: dict | None = None) -> dict:
    ext = Path(safe).suffix.lower()
    text = _clean(text)[:MAX_TEXT_CHARS]
    return {"id": fid, "name": safe, "kind": kind, "ext": ext, "size": size,
            "chars": len(text), "note": note,
            "ocr": {k: v for k, v in (ocr_result or {}).items() if k != "text"} or None}


def _inspect(stored: Path, fid: str, safe: str, size: int) -> dict:
    ext = Path(safe).suffix.lower()
    kind, text, note, ocr_result = "other", "", "", None
    try:
        sample = _read_prefix(stored, 65_536)
        if ext in IMAGE_EXT:
            kind = "image"
            note = "Изображение сохранено. Нажмите OCR явно, если нужен текст; автоматическое распознавание при upload отключено."
        elif ext in AUDIO_EXT:
            kind = "audio"
            note = "Аудиофайл прикреплён. Локальная текстовая модель не транскрибирует звук."
        elif ext == ".pdf":
            kind = "pdf"
            if size > MAX_PARSE_BYTES:
                note = "PDF больше 16 МБ: оригинал доступен, автоматический разбор отключён."
            else:
                text = _pdf_text(_read_limited(stored))
                if text.lstrip().startswith(("[PDF получен", "[Не удалось")):
                    text = ""
                    note = "Текстовый слой не извлечён. Для скана явно нажмите OCR (лимит страниц действует)."
        elif ext in (".docx", ".xlsx", ".pptx"):
            kind = "office"
            if size > MAX_PARSE_BYTES:
                note = "OOXML больше 16 МБ: автоматический разбор отключён."
            else:
                text = _office_text(_read_limited(stored), ext)
        elif ext in TEXT_EXT or _looks_like_text(sample):
            kind = "text"
            # Large text is truncated for model context, never read wholesale.
            raw = _read_prefix(stored, MAX_PARSE_BYTES + 1)
            text = _decode(raw[:MAX_PARSE_BYTES])
            if len(raw) > MAX_PARSE_BYTES or size > MAX_PARSE_BYTES:
                note = "Текст обрезан до первых 16 МБ для безопасного контекста."
        else:
            note = "Формат не распознан — файл сохранён, но модель его не прочитает."
    except Exception as exc:  # parsing must not lose the original upload
        note = f"Файл сохранён, но извлечение текста не выполнено: {exc}"
    return _result(fid, safe, stored, size, kind, text, note, ocr_result)


def save_upload(filename: str, data: bytes) -> dict:
    """Byte-oriented compatibility API with the same hard limits."""
    if not isinstance(data, bytes) or not data or len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("пустой файл или размер больше 200 МБ")
    config.ensure_dirs()
    fid = uuid.uuid4().hex[:10]
    safe = _safe_name(filename)
    stored = config.UPLOADS_DIR / f"{fid}_{safe}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(stored, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        stored.unlink(missing_ok=True)
        raise
    return _inspect(stored, fid, safe, len(data))


def save_upload_path(filename: str, source: Path, size: int) -> dict:
    """Move an already streamed temporary upload into private storage."""
    if type(size) is not int or not (0 < size <= MAX_UPLOAD_BYTES):
        raise ValueError("пустой файл или размер больше 200 МБ")
    config.ensure_dirs()
    fid = uuid.uuid4().hex[:10]
    safe = _safe_name(filename)
    stored = config.UPLOADS_DIR / f"{fid}_{safe}"
    source = Path(source)
    if source.parent.resolve() != config.UPLOADS_DIR.resolve():
        raise ValueError("temporary upload must be inside the upload directory")
    source_stat = source.lstat()
    if (not stat.S_ISREG(source_stat.st_mode) or source_stat.st_nlink != 1
            or source.is_symlink()):
        raise ValueError("небезопасный temporary upload")
    published = False
    try:
        # Publish the already complete inode without replacing a name that
        # another upload may have created concurrently.
        os.link(source, stored, follow_symlinks=False)
        published = True
        source.unlink()
        os.chmod(stored, 0o600)
    except Exception:
        if published:
            try:
                current = stored.lstat()
                if (current.st_dev, current.st_ino) == (source_stat.st_dev, source_stat.st_ino):
                    stored.unlink()
            except OSError:
                pass
        raise
    return _inspect(stored, fid, safe, size)


def cache_ocr(file_id: str, text: str) -> None:
    fid = security.file_id(file_id)
    if by_id(fid) is None:
        raise ValueError("файл не найден")
    root = config.UPLOADS_DIR / ".ocr"
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / f"{fid}.txt"
    raw = str(text or "")[:MAX_TEXT_CHARS].encode("utf-8")
    tmp = root / f".{fid}.{uuid.uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _cached_ocr(path: Path) -> str:
    fid = path.name.split("_", 1)[0]
    if not re.fullmatch(r"[0-9a-f]{10}", fid):
        return ""
    cache = config.UPLOADS_DIR / ".ocr" / f"{fid}.txt"
    try:
        return _clean(_read_limited(cache, MAX_TEXT_CHARS).decode("utf-8", "replace"))
    except (OSError, ValueError):
        return ""


def by_id(file_id: str) -> Path | None:
    """Resolve one server-issued ID; reject traversal, links and ambiguity."""
    try:
        fid = security.file_id(str(file_id or "").strip().lower())
        root = config.UPLOADS_DIR.resolve(strict=True)
        matches = []
        for candidate in root.iterdir():
            if not candidate.name.startswith(fid + "_"):
                continue
            if candidate.is_symlink():
                continue
            resolved = candidate.resolve(strict=True)
            st = resolved.stat()
            if (resolved.parent == root and stat.S_ISREG(st.st_mode)
                    and st.st_nlink == 1 and resolved.name.startswith(fid + "_")):
                matches.append(resolved)
        return matches[0] if len(matches) == 1 else None
    except (OSError, ValueError, security.SecurityError):
        return None


def public_meta(file_id: str) -> dict | None:
    """Публичные метаданные вложения; не раскрывает абсолютный путь или текст."""
    path = by_id(file_id)
    if path is None:
        return None
    fid = str(file_id).strip().lower()
    name = path.name[len(fid) + 1:]
    ext = Path(name).suffix.lower()
    if ext in IMAGE_EXT:
        kind = "image"
    elif ext in AUDIO_EXT:
        kind = "audio"
    elif ext == ".pdf":
        kind = "pdf"
    elif ext in {".docx", ".xlsx", ".pptx"}:
        kind = "office"
    elif ext in TEXT_EXT:
        kind = "text"
    else:
        try:
            with path.open("rb") as fh:
                sample = fh.read(4096)
        except OSError:
            return None
        kind = "text" if _looks_like_text(sample) else "other"
    try:
        size = path.stat().st_size
    except OSError:
        return None
    return {"id": fid, "name": name, "kind": kind, "ext": ext, "size": size}


def ocr_for(path: Path | str, languages: str = ocr.DEFAULT_LANGUAGES,
            max_pages: int = ocr.MAX_PDF_PAGES) -> dict:
    """Явно запустить OCR для UI или инструмента агента."""
    p = Path(path).expanduser()
    if p.suffix.lower() == ".pdf":
        return ocr.ocr_pdf(p, languages, max_pages=max_pages)
    return ocr.ocr_file(p, languages)


def read_text_for(path: Path) -> str:
    path = Path(path)
    ext = path.suffix.lower()
    size = path.stat().st_size
    if ext in AUDIO_EXT:
        return (f"[Аудиофайл {path.name} прикреплён. Распознавание речи не подключено.]")
    if ext in IMAGE_EXT:
        cached = _cached_ocr(path)
        return cached or f"[Изображение {path.name} прикреплено; OCR не запускался. Нажмите OCR явно.]"
    if size > MAX_PARSE_BYTES:
        sample = _read_prefix(path, 4096)
        if ext in TEXT_EXT or _looks_like_text(sample):
            raw = _read_prefix(path, MAX_PARSE_BYTES)
            return _clean(_decode(raw))[:MAX_TEXT_CHARS] + "\n… (текст обрезан до 16 МБ)"
        return f"[Файл {path.name} больше 16 МБ; автоматический разбор отключён.]"
    data = _read_limited(path)
    office_ext = {".docx", ".xlsx", ".pptx"}
    if ext not in TEXT_EXT and ext not in office_ext | {".pdf"} and not _looks_like_text(data):
        return f"[Файл {path.name}: бинарный формат, текст не извлекается.]"
    if ext == ".pdf":
        text = _pdf_text(data)
        if text.strip() and not text.lstrip().startswith(("[PDF получен", "[Не удалось")):
            return _clean(text)[:MAX_TEXT_CHARS]
        return _cached_ocr(path) or "[PDF без текстового слоя; явно запустите OCR.]"
    if ext in office_ext:
        return _clean(_office_text(data, ext))[:MAX_TEXT_CHARS]
    return _clean(_decode(data))[:MAX_TEXT_CHARS]


def _read_prefix(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        return os.read(fd, limit)
    finally:
        os.close(fd)


# ── извлечение текста ────────────────────────────────────────────────────────
def _decode(data: bytes) -> str:
    for enc in ("utf-8", "utf-8-sig", "cp1251", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _looks_like_text(data: bytes) -> bool:
    sample = data[:4096]
    if b"\x00" in sample:
        return False
    printable = sum(1 for b in sample if 32 <= b < 127 or b in (9, 10, 13) or b >= 128)
    return printable / max(len(sample), 1) > 0.85


def _pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader  # необязательная зависимость
        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) > MAX_PDF_PAGES:
            return f"[PDF содержит {len(reader.pages)} страниц; лимит {MAX_PDF_PAGES}]"
        pages = []
        for page in reader.pages:
            pages.append((page.extract_text() or "")[:100_000])
        return "\n\n".join(p.strip() for p in pages if p.strip())[:MAX_TEXT_CHARS]
    except ImportError:
        return ("[PDF получен. Для чтения PDF установите пакет pypdf: pip install pypdf — "
                "после этого содержание PDF будет попадать в чат автоматически.]")
    except Exception as e:  # noqa: BLE001
        return f"[Не удалось прочитать PDF: {e}]"


def _zip_read(z: zipfile.ZipFile, name: str) -> bytes:
    info = z.getinfo(name)
    if info.file_size > 4 * 1024 * 1024:
        raise ValueError(f"XML member слишком велик: {name}")
    with z.open(info) as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError(f"XML member превышает лимит: {name}")
    return raw


def _office_text(data: bytes, ext: str) -> str:
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    infos = z.infolist()
    if len(infos) > MAX_ZIP_MEMBERS:
        raise ValueError("OOXML содержит слишком много членов archiva")
    if any(info.file_size > MAX_ZIP_UNCOMPRESSED for info in infos) or \
            sum(info.file_size for info in infos) > MAX_ZIP_UNCOMPRESSED:
        raise ValueError("OOXML превышает лимит распакованного размера")
    for info in infos:
        if info.file_size > 0 and info.compress_size > 0 and info.file_size / info.compress_size > 500:
            raise ValueError("подозрительный OOXML compression ratio")
    if ext == ".docx":
        xml = _zip_read(z, "word/document.xml").decode("utf-8", "replace")
        xml = re.sub(r"</w:p>", "\n", xml)
        return re.sub(r"<[^>]+>", "", xml)
    if ext == ".xlsx":
        # таблицы: sharedStrings + значения листов (упрощённо, но читабельно)
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            sx = _zip_read(z, "xl/sharedStrings.xml").decode("utf-8", "replace")
            for si in re.findall(r"<si>(.*?)</si>", sx, re.S):
                shared.append("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S)))
        out = []
        for n in sorted(x for x in names if re.match(r"xl/worksheets/sheet\d+\.xml$", x)):
            sx = _zip_read(z, n).decode("utf-8", "replace")
            out.append(f"── Лист {n.split('/')[-1]} ──")
            for row in re.findall(r"<row[^>]*>(.*?)</row>", sx, re.S):
                cells = []
                # Не пытаемся вытащить атрибут t одной жадной регуляркой:
                # Excel меняет порядок r/t, а наш встроенный writer использует
                # inlineStr. Сначала берём целую ячейку, потом разбираем attrs.
                for cell in re.findall(r"<c\b[^>]*>.*?</c>", row, re.S):
                    attrs = re.match(r"<c\b([^>]*)>", cell, re.S)
                    attr_text = attrs.group(1) if attrs else ""
                    tm = re.search(r"\bt=\"([^\"]+)\"", attr_text)
                    t = tm.group(1) if tm else ""
                    body = cell[attrs.end():cell.rfind("</c>")] if attrs else cell
                    v = re.search(r"<v>(.*?)</v>", body, re.S)
                    if t == "s" and v:
                        try:
                            cells.append(shared[int(v.group(1))])
                            continue
                        except (ValueError, IndexError):
                            pass
                    if t == "inlineStr":
                        cells.append("".join(re.findall(r"<t[^>]*>(.*?)</t>", body, re.S)))
                    elif v:
                        cells.append(v.group(1))
                if cells:
                    out.append(" | ".join(cells))
        return "\n".join(out)
    if ext == ".pptx":
        out = []
        slides = sorted(n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n))
        for n in slides:
            sx = _zip_read(z, n).decode("utf-8", "replace")
            texts = re.findall(r"<a:t>(.*?)</a:t>", sx, re.S)
            if texts:
                out.append(f"── Слайд {n.split('slide')[-1].split('.')[0]} ──\n" + " ".join(texts))
        return "\n\n".join(out)
    return ""


def _clean(text: str) -> str:
    text = re.sub(r"\n{3,}", "\n\n", text or "")
    return text.strip()
