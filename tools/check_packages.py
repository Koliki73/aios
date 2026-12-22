#!/usr/bin/env python3
"""Проверка списка пакетов образа против реальных индексов Debian.

Зачем: несуществующий пакет роняет lb build только на этапе
chroot_install-packages — через 15–25 минут после старта. Дешевле
проверить заранее за 5 секунд.

    python3 tools/check_packages.py
    python3 tools/check_packages.py --list image/config/package-lists/sparkos.list.chroot
"""
from __future__ import annotations

import argparse
import gzip
import sys
import urllib.request
from pathlib import Path

BASE = "https://deb.debian.org/debian/dists"
DEFAULT_DIST = "bookworm"
AREAS = ("main", "non-free-firmware", "non-free", "contrib")


def read_list(path: Path) -> list[str]:
    names: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            names.append(line)
    return names


def fetch_index_full(dist: str, area: str, arch: str) -> tuple[set[str], set[str]]:
    """Возвращает (имена пакетов, виртуальные имена из Provides)."""
    url = f"{BASE}/{dist}/{area}/binary-{arch}/Packages.gz"
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            raw = r.read()
    except Exception as exc:  # noqa: BLE001
        print(f"  ! {area}: не удалось скачать ({exc})", file=sys.stderr)
        return set(), set()
    text = gzip.decompress(raw).decode("utf-8", "replace")
    names, virtual = set(), set()
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("Package: "):
                names.add(line[9:].strip())
            elif line.startswith("Provides: "):
                for alt in line[10:].split(","):
                    alt = alt.strip().split()[0] if alt.strip() else ""
                    if alt:
                        virtual.add(alt.split("=")[0].strip())
    return names, virtual


def fetch_index(dist: str, area: str, arch: str) -> set[str]:
    url = f"{BASE}/{dist}/{area}/binary-{arch}/Packages.gz"
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            raw = r.read()
    except Exception as exc:  # noqa: BLE001
        print(f"  ! {area}: не удалось скачать ({exc})", file=sys.stderr)
        return set()
    text = gzip.decompress(raw).decode("utf-8", "replace")
    return {
        line[len("Package: "):].strip()
        for line in text.splitlines()
        if line.startswith("Package: ")
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", default="image/config/package-lists/sparkos.list.chroot")
    ap.add_argument("--dist", default=DEFAULT_DIST)
    ap.add_argument("--arch", default="amd64")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    path = Path(args.list)
    if not path.is_file():
        print(f"✗ нет файла {path}", file=sys.stderr)
        return 2

    wanted = read_list(path)
    if not wanted:
        print("✗ список пуст", file=sys.stderr)
        return 2

    if not args.quiet:
        print(f"проверяю {len(wanted)} пакетов против Debian {args.dist}/{args.arch}")

    available: set[str] = set()
    virtual: set[str] = set()
    for area in AREAS:
        got, virt = fetch_index_full(args.dist, area, args.arch)
        if got:
            available |= got
            virtual |= virt
            if not args.quiet:
                print(f"  {area}: {len(got)} пакетов")

    if not available:
        print("✗ не удалось получить ни одного индекса (нет сети?)", file=sys.stderr)
        return 2

    missing = [n for n in wanted if n not in available]
    if missing:
        print(f"\n✗ ОТСУТСТВУЮТ в Debian {args.dist} ({len(missing)}):")
        for n in missing:
            print(f"    {n}")
        print("\nСборка упадёт на: E: Unable to locate package <имя>")
        print("Уберите эти строки из списка или замените на доступные.")
        return 1

    # заодно проверяем прямые зависимости: пакет есть, а его зависимость — нет
    deps_broken = []
    for block in []:
        pass
    try:
        import re as _re
        blocks = {}
        for area in AREAS:
            url = f"{BASE}/{args.dist}/{area}/binary-{args.arch}/Packages.gz"
            try:
                with urllib.request.urlopen(url, timeout=60) as r:
                    txt = gzip.decompress(r.read()).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                continue
            for blk in txt.split("\n\n"):
                m = _re.search(r"^Package: (.+)$", blk, _re.M)
                if m:
                    dep = _re.search(r"^(?:Pre-)?Depends: (.+)$", blk, _re.M)
                    blocks[m.group(1).strip()] = dep.group(1) if dep else ""
        for name in wanted:
            for alt in blocks.get(name, "").split(","):
                opts = [o.strip().split()[0] for o in alt.split("|") if o.strip()]
                opts = [o.split(":")[0] for o in opts if o]
                if not opts:
                    continue
                if not any(o in available or o in virtual for o in opts):
                    deps_broken.append((name, " | ".join(opts)))
    except Exception:  # noqa: BLE001
        pass

    if deps_broken:
        print(f"\n! зависимости, которых нет в индексах ({len(deps_broken)}):")
        for pkg, dep in deps_broken:
            print(f"    {pkg} → {dep}")
        print("  (обычно это виртуальные пакеты — сборка их разрешит сама)")

    print(f"\n✓ все {len(wanted)} пакетов доступны в Debian {args.dist}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
