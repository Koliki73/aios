#!/usr/bin/env python3
"""
Собирает минимальный архив «всё для сборки ISO SparkOS».
Исключает: .venv, кэши, скриншоты, демо (они не нужны для сборки).

    python3 tools/make_release.py                # → release/sparkos-build-kit.tar.gz
    python3 tools/make_release.py --demo         # + демо-страницы (для просмотра)
    python3 tools/make_release.py --with-seed --no-wheel   # варианты
"""
from __future__ import annotations

import argparse
import gzip
import os
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _display_path(path: Path) -> Path:
    """Render repository-relative paths without rejecting external --out."""
    try:
        return path.relative_to(ROOT)
    except ValueError:
        return path


# что нужно для сборки образа и установки
INCLUDE_DIRS = ["sparkos", "web", "image", "usb", "installer", "tools", "docs"]
INCLUDE_FILES = ["README.md", "LICENSE", "requirements.txt", "sparkos_launch.py", ".gitignore", "setup.sh",
                 # версия: после распаковки поверх старой папки Windows спрашивает
                 # «файлы с такими именами уже есть» — и без этого файла нельзя
                 # понять, v12 там или v13 (случилось 13.12.2026)
                 "ВЕРСИЯ.txt", "VERSION"]
# CI-сборка ISO в облаке (GitHub Actions) — кладём workflow, чтобы работало из коробки
EXTRA_GLOBS = [".github/workflows/*.yml", "docs/*.md"]
# что не нужно никогда
EXCLUDE = {
    ".venv", "__pycache__", ".git", "dist", ".arena", ".sparkos-cache",
    "web/demo", "docs/shot-", "docs/wiz-", "docs/usb-writer.png",
    # Артефакты сборки образа (имена каталогов). chroot — распакованная
    # система на 5 ГБ, binary — готовое дерево ISO. В архив не нужны;
    # однажды chroot попал внутрь zip, и архив раздулся на порядок.
    # ВАЖНО: только точные имена — "binary" как подстрока задел бы
    # includes.binary и bootloaders/, где лежат наши меню загрузки.
    ".build", "out",                         # крупные локальные build artifacts
}
# серверные колёса (4,7 МБ) — нужны только для сборки образа с python-сервером
SEED_SERVER = "image/stage/server"


# Пути-артефакты (проверяются подстрокой: это не имена каталогов, а пути)
EXCLUDE_PREFIXES = (
    "image/chroot",                                # распакованная система
    "image/cache",                                 # кэш пакетов debootstrap (~8.8k файлов)
    "image/binary",                                # готовое дерево ISO
    "image/binary.deb", "image/binary.udeb",
    "image/SparkOS",                               # готовый ISO (1.7 ГБ) — не для архива
    "image/config/includes.chroot/sparkos-src",    # копия кода для образа
    # build.sh делает эту копию сам (cp -r sparkos web → image/sparkos-src).
    # Однажды она попала в архив устаревшей и перекрыла свежий код — при
    # распаковке оказывалось два backends.py, и в сборку уходил старый.
    "image/sparkos-src",
    "image/local",                                 # staging-каталог live-build
    "image/SparkOS-1.0-amd64-amd64.files",         # списки файлов (6 МБ)
    "image/chroot.files",
    "image/binary.modified_timestamps",
    "image/SparkOS-1.0-amd64-amd64.zsync",
    "image/SparkOS-1.0-amd64-amd64.hybrid.iso.zsync",
    "image/config/includes.chroot/sparkos-wheels", # копия колёс
    # шрифты и модули меню: build.sh их генерирует/копирует заново при
    # каждой сборке. В архиве это 2.4 МБ × 2 (с fonts/) мёртвого веса,
    # и именно из-за них архив упирался в лимит воркспейса.
    "image/config/includes.binary/boot/grub/unicode.pf2",
    "image/config/includes.binary/boot/grub/fonts",
    "image/config/includes.binary/isolinux/sparkos.psf",
    "image/config/includes.binary/isolinux/menu.c32",
)


def keep(path: Path, with_wheels: bool, with_demo: bool, with_vk: bool = False) -> bool:
    """Что кладём в архив.

    ВАЖНО: раньше в этой функции после `return False` шли ещё проверки —
    мёртвый код. Фильтры не работали, и в архив попал готовый ISO на 1.7 ГБ.
    Теперь порядок проверок простой и без недостижимых веток.
    """
    rel = path.relative_to(ROOT).as_posix()

    # 1. артефакты сборки образа (chroot, cache, binary, ISO) — никогда
    for pre in EXCLUDE_PREFIXES:
        if rel == pre or rel.startswith(pre + "/"):
            return False

    # 2. каталоги-исключения по имени любой части пути
    if any(part in EXCLUDE for part in path.parts):
        return False

    # 2б. файл версии — ВСЕГДА в архив, что бы ни было настроено выше.
    # Он нужен человеку: после распаковки поверх старой папки невозможно
    # понять, v12 это или v13, не заглядывая в код (случилось 13.12.2026).
    if path.name in {"ВЕРСИЯ.txt", "VERSION"}:
        return True

    # 3. крупные артефакты по расширению — на всякий случай
    if path.suffix.lower() in {".iso", ".img", ".squashfs", ".deb"}:
        return False
    # zsync-индекс от ISO (6.5 МБ) — тоже артефакт сборки
    if rel.endswith(".zsync.xz") or rel.endswith(".zsync"):
        return False

    # 4б. Vulkan-колесо движка (132 МБ) — ТОЛЬКО ПО ФЛАГУ --vk-wheel.
    # По умолчанию не кладём: лимит рабочей папки 128 МБ, а архив с колесом
    # весит 185 МБ. build.sh качает колесо сам по прямой ссылке с проверкой
    # SHA256 — и делает так ВСЕГДА, независимо от комплекта (и на GitHub
    # Actions тоже, там интернет есть).
    if rel.startswith("image/stage/gpu"):
        return with_vk

    # 4в. Крупные колёса: в архиве не нужны — build.sh их скачает (эта же
    # логика, что в .gitignore: в репозитории держим файлы меньше 3 МБ).
    # ВАЖНО: проверка стоит ДО общей ветки колёс, иначе она недостижима —
    # первая же проверка «rel.startswith(SEED_SERVER)» вернёт True и крупные
    # файлы попадут в архив (так и было: 55 МБ вместо 3).
    if rel.startswith(SEED_SERVER + "/"):
        _name = rel.rsplit("/", 1)[-1]
        # pydantic_core НЕ исключаем: без него не ставится fastapi, а без
        # fastapi не поднимается интерфейс (падение 13.12.2026).
        if _name.startswith(("numpy-", "llama_cpp_python-")):
            return with_vk          # только явным --vk-wheel
        return with_wheels

    # 4. колёса: нужны только в полной сборке
    if rel == SEED_SERVER:
        return with_wheels

    # 5. демо-страницы: только по флагу
    if rel.startswith("web/demo"):
        return with_demo

    return True


# Кому нужен бит исполнения. Список намеренно широкий: лучше дать лишний
# бит обычному файлу, чем потерять его у скрипта без расширения.
_EXEC_NAMES = {
    "sparkos-session", "sparkos-kiosk-chromium", "sparkos-doctor", "sparkos-oobe",
    "sparkos-install", "sparkos-install-ui", "sparkos-launch",
    "sparkos-file-transaction", # узкий root-helper для системных file transactions
    "sparkos-admin-helper",     # единственный привилегированный dispatcher
    "sparkos-admin-bootstrap",  # root-owned credential initialization
    "sparkos-blankcheck.py",    # session calls it through python3; image/hook mode is 0755
    "sparkos-backup",           # offline-команда полного пользовательского backup/restore
    "config",           # image/auto/config — live-build читает его только с +x
    "setup.sh",
}


def _needs_exec(arc: str) -> bool:
    name = arc.rsplit("/", 1)[-1]
    if name in _EXEC_NAMES:
        return True
    if arc.endswith((".sh", ".ps1", ".hook.chroot")):
        return True
    if "/usr/local/bin/" in arc or "/bootloaders/" in arc:
        return True
    return False


def _walk(base: Path):
    """Обход без спуска в каталоги-артефакты.

    os.walk позволяет вырезать каталог ДО захода внутрь. С rglob это
    невозможно: он обходит всё дерево, а chroot — это распакованная
    система с /proc, /sys и миллионами файлов; обход падал на правах.
    """
    import os as _os
    for dirpath, dirnames, filenames in _os.walk(base):
        d = Path(dirpath)
        # вырезаем каталоги-артефакты на месте
        dirnames[:] = [
            n for n in dirnames
            if n not in EXCLUDE
            and not any(
                (d / n).relative_to(ROOT).as_posix() == pre
                or (d / n).relative_to(ROOT).as_posix().startswith(pre + "/")
                for pre in EXCLUDE_PREFIXES
            )
        ]
        for name in filenames:
            yield d / name


# ── изображения, на которые ссылается документация ────────────────────────
_REF_CACHE: set[str] | None = None

def _referenced_images() -> set[str]:
    """Пути вида docs/xxx.png, на которые ссылается README или docs/*.md.

    Зачем: в docs/ лежит 85 скриншотов отладки (4+ МБ). Тащить их все в
    архив бессмысленно, но и терять те, что показаны в README, нельзя —
    иначе человек распакует kit и увидит битые картинки вместо экранов
    продукта. Поэтому берём ровно пересечение.

    Понимает три формы ссылок:
      ![](docs/shot.png)          — от корня репозитория (README)
      ![](../../docs/shot.png)    — относительная из docs/DOCS/
      `docs/shot.png`             — упоминание в тексте
    """
    global _REF_CACHE
    if _REF_CACHE is not None:
        return _REF_CACHE

    import re
    found: set[str] = set()
    # все markdown-файлы, где могут быть ссылки
    md_files = [ROOT / "README.md"]
    md_files += sorted((ROOT / "docs").rglob("*.md"))
    md_files += sorted(ROOT.glob("*.md"))

    link_re = re.compile(r'!?\[[^\]]*\]\(([^)\s]+)\)')
    bare_re = re.compile(r'(?<![\w/])(docs/[\w./\-\u0400-\u04FF]+\.(?:png|jpg|jpeg|svg|gif|webp))', re.I)

    for md in md_files:
        if not md.is_file():
            continue
        try:
            text = md.read_text(encoding="utf-8")
        except OSError:
            continue
        for m in link_re.finditer(text):
            target = m.group(1).split("#")[0].strip()
            if not target or target.startswith(("http://", "https://", "data:", "mailto:")):
                continue
            if not re.search(r'\.(png|jpg|jpeg|svg|gif|webp)$', target, re.I):
                continue
            resolved = (md.parent / target).resolve()
            try:
                rel = resolved.relative_to(ROOT).as_posix()
            except ValueError:
                continue          # ссылка ведёт за пределы проекта
            if resolved.is_file() and rel.startswith("docs/"):
                found.add(rel)
        for m in bare_re.finditer(text):
            rel = m.group(1)
            if (ROOT / rel).is_file():
                found.add(rel)

    _REF_CACHE = found
    return found


def keep_cli(path: Path) -> bool:
    """Фильтр для основного обхода. Флаги demo/wheel берём из argv."""
    argv = sys.argv
    return keep(path,
                with_wheels="--no-wheel" not in argv,
                with_demo="--demo" in argv,
                with_vk="--vk-wheel" in argv)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None, help="имя архива (по умолчанию — с версией)")
    ap.add_argument("--demo", action="store_true", help="добавить демо-страницы")
    ap.add_argument("--no-wheel", action="store_true", help="без python-колёс (сборщик их дотянет)")
    ap.add_argument("--vk-wheel", action="store_true",
                    help="положить Vulkan-колесо (132 МБ) в архив — комплект вырастет до ~185 МБ")
    ap.add_argument("--zip", dest="zip", action="store_true", default=True,
                    help="собрать .zip (включено по умолчанию — так удобнее на Windows)")
    ap.add_argument("--no-zip", dest="zip", action="store_false",
                    help="не собирать .zip (только .tar.gz)")
    args = ap.parse_args()

    # WebUSB writer is intentionally not part of this remediation draft.
    # Fail closed if an old copy is reintroduced instead of silently shipping it.
    forbidden_writers = [p for p in _walk(ROOT) if p.name == "write-usb.html" and p.is_file()]
    if forbidden_writers:
        raise SystemExit("✗ WebUSB writer запрещён в remediation draft: "
                         + ", ".join(str(p.relative_to(ROOT)) for p in forbidden_writers[:3]))

    # ── ВЕРСИЯ В ИМЕНИ И ВНУТРИ АРХИВА ────────────────────────────────────
    # fire: владелец скачал архив, распаковал поверх старого и получил
    # предупреждение «в папке уже есть файлы (129) с такими именами». Само
    # предупреждение безобидно, но за ним стояла настоящая беда: имя у всех
    # версий было одно и то же (sparkos-build-kit.zip), и отличить v12 от
    # v13, не заглядывая в код, было НЕЛЬЗЯ. Теперь версия есть и в имени
    # файла, и в файле ВЕРСИЯ.txt внутри.
    ver_path = ROOT / "VERSION"
    ver = ver_path.read_text().strip() if ver_path.exists() else "dev"
    if args.out is None:
        args.out = f"release/sparkos-build-kit-{ver}.tar.gz"

    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)

    files: list[Path] = []
    for d in INCLUDE_DIRS:
        base = ROOT / d
        if not base.exists():
            continue
        for p in _walk(base):
            if not p.is_file():
                continue
            rel = p.relative_to(ROOT).as_posix()
            if any(x in rel for x in ("__pycache__", ".pyc")):
                continue
            # Инструкции (*.md) нужны всегда. Изображения — только те, на
            # которые ССЫЛАЕТСЯ документация (README и docs/DOCS/*.md), а не
            # все 85 скриншотов отладки: они весят 4+ МБ и человеку не нужны.
            #
            # ПОЧЕМУ: раньше здесь было «картинки — только в --demo», и в
            # архив не попадали 5 скриншотов из README — человек распаковывал
            # kit, открывал README и видел битые картинки. Нашлось при сверке
            # «что распаковалось» против «на что ссылается документация».
            if rel.startswith("docs/") and not (args.demo or rel.endswith(".md")):
                if rel not in _referenced_images():
                    continue
            if rel.startswith("web/demo") and not args.demo:
                continue
            if rel.startswith(SEED_SERVER) and args.no_wheel:
                continue
            # Общий фильтр артефактов (chroot, binary, squashfs и т. п.).
            # Без него в архив попадала распакованная система на 5 ГБ,
            # а сборка падала на файлах, которые меняются под руками.
            if not keep_cli(p):
                continue
            # Симлинк наружу (например, хуки live-build из /usr/share):
            # на машине пользователя их не будет, а внутрь архива они
            # указывают мимо. Такие пропускаем, свои файлы оставляем.
            if p.is_symlink():
                try:
                    target = p.resolve()
                    target.relative_to(ROOT)
                except (ValueError, OSError):
                    continue
            files.append(p)
    for f in INCLUDE_FILES:
        p = ROOT / f
        if p.is_file():
            files.append(p)
    # CI-сборка в облаке и корневые инструкции
    for pattern in EXTRA_GLOBS:
        for p in sorted(ROOT.glob(pattern)):
            if p.is_file():
                files.append(p)

    # Пишем во временный файл ВНЕ папки выдачи.
    # Раньше рядом с результатом оставался «...tar.tmp», и Windows показывала
    # его вместо архива; вдобавок gzip записывал это имя внутрь заголовка.
    tmpdir = ROOT / ".arena"
    tmpdir.mkdir(exist_ok=True)
    staging = tmpdir / "make_release.staging"

    # filename="" обязателен: иначе gzip кладёт в заголовок имя временного файла
    # (и Windows показывает пользователю «.tar.tmp» вместо архива).
    # mtime=0 — чтобы одинаковый набор файлов давал одинаковый архив.
    with open(staging, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", compresslevel=9,
                           fileobj=raw, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w|") as tar:
                for p in sorted(set(files)):
                    arc = f"sparkos/{p.relative_to(ROOT).as_posix()}"
                    # Симлинк разыменовываем: кладём СОДЕРЖИМОЕ файла.
                    # Иначе tar пишет запись о ссылке, и при распаковке
                    # файла не появляется — так молча пропадали хуки,
                    # которые live-build символьно линкует из
                    # /usr/share/live/build/hooks.
                    real = p.resolve()
                    ti = tar.gettarinfo(str(real), arcname=arc)
                    ti.name = arc
                    # режим задаём явно: у файла на диске может не быть +x,
                    # а пользователь должен запускать скрипты сразу.
                    # ВАЖНО: скрипты без расширения (sparkos-session,
                    # sparkos-doctor, auto/config) тоже должны быть +x —
                    # раньше проверялось только расширение, и они приезжали 644.
                    if _needs_exec(arc):
                        ti.mode = (ti.mode & 0o666) | 0o755
                    with open(p, "rb") as fh:
                        tar.addfile(ti, fh)

    # ── проверки ДО публикации ───────────────────────────────────────────
    head = staging.read_bytes()[:64]
    if head[3] & 0x08:
        inner = head[10:head.index(b"\x00", 10)].decode()
        raise SystemExit(f"✗ внутри gzip осталось имя {inner!r} — Windows покажет его вместо архива")
    # r:* , а не r:gz: архив только что записан потоком (mode="w|"), и
    # случайное чтение по gzip-потоку отдаёт меньше членов, чем есть.
    # Из-за этого проверка ругалась «139 вместо 164» на верном архиве.
    with tarfile.open(staging, "r:*") as chk:
        got_names = {m.name for m in chk.getmembers() if m.isfile()}
    expect_names = {f"sparkos/{p.relative_to(ROOT).as_posix()}" for p in set(files)}
    if got_names != expect_names:
        missing = expect_names - got_names
        extra = got_names - expect_names
        raise SystemExit(
            f"✗ в архиве {len(got_names)} файлов вместо {len(expect_names)}"
            + (f"; не хватает: {sorted(missing)[:3]}" if missing else "")
            + (f"; лишние: {sorted(extra)[:3]}" if extra else "")
        )

    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    try:
        os.replace(staging, out)
    except OSError:
        # staging лежит в .arena (другая ФС) — os.replace через границу
        # устройств даёт EXDEV. Копируем.
        import shutil as _sh
        _sh.copyfile(staging, out)
        staging.unlink(missing_ok=True)
    # мусорные .tmp рядом с результатом не оставляем ни при каких условиях
    for junk in out.parent.glob("*.tmp"):
        junk.unlink(missing_ok=True)

    # .zip — для Windows: Проводник распаковывает его одним двойным кликом,
    # без путаницы с двойным расширением .tar.gz
    if args.zip:
        import zipfile
        zpath = out.with_suffix("").with_suffix(".zip")   # .tar.gz → .zip
        zstage = tmpdir / "make_release.staging.zip"
        with zipfile.ZipFile(zstage, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            for p in sorted(set(files)):
                arc = f"sparkos/{p.relative_to(ROOT).as_posix()}"
                zi = zipfile.ZipInfo.from_file(p, arc)
                # сохраняем бит +x: иначе после распаковки zip на Linux
                # скрипты не запустятся
                perm = p.stat().st_mode & 0o777
                if _needs_exec(arc):
                    perm |= 0o755
                zi.external_attr = (perm | 0o100000) << 16
                zi.compress_type = zipfile.ZIP_DEFLATED
                with open(p, "rb") as fh:
                    z.writestr(zi, fh.read())
        with zipfile.ZipFile(zstage) as z:
            assert len(z.namelist()) == len(set(files))

            # ── самопроверка: всё, на что ссылается документация, должно быть ──
            # Иначе человек распакует kit, откроет README и увидит битые
            # картинки. Именно так и случилось: 5 скриншотов из README не
            # попадали в архив, потому что «картинки — только в --demo».
            got = {n[len("sparkos/"):] for n in z.namelist() if not n.endswith("/")}
            if not args.demo:
                refs = _referenced_images()
                lacking = sorted(refs - got)
                if lacking:
                    raise SystemExit(
                        "✗ в архиве нет изображений, на которые ссылается документация:\n  "
                        + "\n  ".join(lacking)
                        + "\n  Проверьте фильтр docs/ в keep_cli()."
                    )

            # ── самопроверка: критичные файлы сбора на месте ──
            for must in ("image/build.sh", "image/auto/config",
                         "image/config/package-lists/sparkos.list.chroot",
                         "image/config/hooks/live/0100-sparkos.hook.chroot",
                         "image/config/includes.chroot/usr/local/bin/sparkos-session",
                         "image/config/includes.chroot/usr/local/bin/sparkos-backup",
                         "image/config/includes.chroot/usr/local/bin/sparkos-doctor",
                         "image/config/includes.chroot/usr/local/bin/sparkos-install-ui",
                         "image/config/includes.chroot/usr/local/bin/sparkos-kiosk-chromium",
                         "image/config/includes.chroot/usr/local/bin/sparkos-maintenance",
                         "image/config/includes.chroot/usr/local/bin/sparkos-model-fetch",
                         "image/config/includes.chroot/usr/local/bin/sparkos-oobe",
                         "image/config/includes.chroot/usr/local/bin/sparkos-usb-recover",
                         "image/config/includes.chroot/usr/local/lib/sparkos-blankcheck.py",
                         "image/config/includes.chroot/usr/local/libexec/sparkos-admin-helper",
                         "image/config/includes.chroot/usr/local/libexec/sparkos-file-transaction",
                         "image/config/includes.chroot/usr/local/sbin/sparkos-admin-bootstrap",
                         "image/config/includes.chroot/usr/local/bin/sparkos-install",
                         "image/config/includes.chroot/etc/sudoers.d/010-sparkos",
                         "image/config/includes.chroot/etc/skel/.profile",
                         "sparkos/server.py", "web/index.html",
                         "web/wizard/index.html", "web/assets/security.js",
                         "web/assets/setup.js"):
                if must not in got:
                    raise SystemExit(f"✗ в архиве нет {must} — сборка не пройдёт")

            # ── самопроверка: копия кода в образе совпадает с sparkos/ ──
            # build.sh при сборке копирует код сам, но архив собирается из
            # дерева. Если sparkos-src/ отстал, в архиве лежит старый мастер:
            # так 02.12.2026 в образ ушёл install_wizard.py без _log_tail,
            # и хвост журнала установки просто не показывался.
            # Сам каталог sparkos-src/ в архив НЕ кладётся (см. EXCLUDE_PREFIXES):
            # build.sh пересоздаёт его из sparkos/ при сборке ISO. Поэтому
            # проверяем только когда каталог есть — иначе пересборка архива
            # из распакованного архива падала бы на «файла нет».
            img_dir = Path("image/config/includes.chroot/sparkos-src/sparkos")
            mismatched = []
            if img_dir.is_dir():
                for mod in ("install_wizard.py", "server.py", "hardware.py", "tools.py"):
                    src_p = Path("sparkos") / mod
                    img_p = img_dir / mod
                    if not src_p.exists():
                        continue
                    if not img_p.exists():
                        mismatched.append(f"{img_p} — файла нет")
                    elif src_p.read_bytes() != img_p.read_bytes():
                        mismatched.append(
                            f"{img_p} — отличается от sparkos/{mod}"
                        )
            if mismatched:
                raise SystemExit(
                    "✗ копия кода в образе отстала от sparkos/:\n  "
                    + "\n  ".join(mismatched)
                    + "\n  Синхронизируйте: cp sparkos/*.py "
                      "image/config/includes.chroot/sparkos-src/sparkos/"
                )
        if zpath.exists():
            zpath.unlink()
        try:
            os.replace(zstage, zpath)
        except OSError:
            import shutil as _sh
            _sh.copyfile(zstage, zpath)
            zstage.unlink(missing_ok=True)

        # Контрольные суммы рядом с архивом: человек сверяет по ним, а не по
        # подписи «6,8 МБ» в Проводнике (Windows считает МиБ, ls — МБ, и
        # разница 4.9% выглядит как обрезанная загрузка).
        import hashlib
        data = zpath.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        sums = zpath.with_name("SHA256.txt")
        line = f"{sha}  {zpath.name}  ({len(data)} байт = {len(data)/1024/1024:.2f} МиБ)"
        prev = sums.read_text(encoding="utf-8").splitlines() if sums.exists() else []
        prev = [x for x in prev if zpath.name not in x]
        sums.write_text("\n".join(prev + [line]) + "\n", encoding="utf-8")
        print(f"  sha256: {sha[:32]}…")
        print(f"  байт:   {len(data)}  (Проводник покажет {len(data)/1024/1024:.2f} МиБ)")
        print(f"✓ {_display_path(zpath)}  ({zpath.stat().st_size/1e6:.1f} МБ)")

    # Итоговый отчёт. ВАЖНО: если args.zip, по пути `out` уже лежит ZIP
    # (тот же путь, что и .tar.gz), и tarfile.open(out) на нём падает с
    # ReadError. Читаем tar только при --no-zip.
    if not args.zip:
        size = out.stat().st_size
        print(f"✓ {_display_path(out)}  ({size/1e6:.1f} МБ, файлов {len(set(files))})")
        print("\nсодержимое:")
        with tarfile.open(out) as tar:
            tops = {}
            for m in tar.getmembers():
                parts = m.name.split("/")
                top = "/".join(parts[:2]) if len(parts) > 1 else m.name
                tops[top] = tops.get(top, 0) + 1
        for k in sorted(tops):
            print(f"  {k:42} {tops[k]:3} файл(ов)")


if __name__ == "__main__":
    main()
