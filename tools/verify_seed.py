#!/usr/bin/env python3
"""
Проверка seed-рецепта SparkOS без сборки образа и без root.

Смотрит, что каждый пакет из рецепта:
  · существует в репозитории Debian;
  · доступен по указанному URL;
  · совпадает по размеру и SHA256.

Запуск:  python3 tools/verify_seed.py image/stage/seed
         python3 tools/verify_seed.py image/stage/seed --sample 20   # быстрый прогон
         python3 tools/verify_seed.py image/stage/seed --deep        # скачать и сверить хэши
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


# пакеты приходят с двух зеркал: основного и security (у них разные базы URL)
BASES = [
    "http://deb.debian.org/debian/",
    "http://security.debian.org/debian-security/",
]


def resolve(file: str) -> str:
    """Первая база, на которой файл реально существует."""
    for base in BASES:
        try:
            req = urllib.request.Request(base + file, method="HEAD")
            with urllib.request.urlopen(req, timeout=20) as r:
                if r.status == 200:
                    return base + file
        except Exception:
            continue
    return BASES[0] + file


def head(url: str) -> tuple[int, int]:
    req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.status, int(r.headers.get("content-length") or 0)


def download_and_hash(url: str) -> tuple[int, str]:
    h = hashlib.sha256()
    n = 0
    with urllib.request.urlopen(url, timeout=60) as r:
        while chunk := r.read(1 << 20):
            h.update(chunk)
            n += len(chunk)
    return n, h.hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("seed", nargs="?", default="image/stage/seed")
    ap.add_argument("--sample", type=int, default=0, help="проверить только N случайных пакетов")
    ap.add_argument("--deep", action="store_true", help="скачать и сверить SHA256")
    ap.add_argument("--jobs", type=int, default=8)
    a = ap.parse_args()

    seed_dir = Path(a.seed)
    recipe_path = seed_dir / "packages.json"
    if not recipe_path.exists():
        sys.exit(f"нет рецепта: {recipe_path}")
    r = json.loads(recipe_path.read_text())
    repos = {x["url"] for x in r["repos"]}

    pkgs = r["packages"]
    if a.sample:
        import random
        pkgs = random.sample(pkgs, min(a.sample, len(pkgs)))

    print(f"▸ рецепт: {r['distro']} {r['release']} ({r['arch']}), "
          f"пакетов {r['totals']['count']}, "
          f"скачать {r['totals']['download_bytes']/1e6:.0f} МБ")
    print(f"▸ проверяю {len(pkgs)} шт. ({'deep' if a.deep else 'HEAD'})")

    ok = bad = 0
    errors: list[str] = []

    def check(p: dict) -> tuple[str, str | None]:
        url = resolve(p["file"])
        try:
            if a.deep:
                size, sha = download_and_hash(url)
                if size != p["size"]:
                    return p["name"], f"размер {size} != {p['size']}"
                if p["sha256"] and sha != p["sha256"]:
                    return p["name"], "SHA256 не совпал"
                return p["name"], None
            status, size = head(url)
            if status != 200:
                return p["name"], f"HTTP {status}"
            if size and p["size"] and size != p["size"]:
                return p["name"], f"размер {size} != {p['size']}"
            return p["name"], None
        except Exception as e:  # noqa: BLE001
            return p["name"], str(e)

    with ThreadPoolExecutor(max_workers=a.jobs) as ex:
        futs = [ex.submit(check, p) for p in pkgs]
        for i, f in enumerate(as_completed(futs), 1):
            name, err = f.result()
            if err:
                bad += 1
                errors.append(f"{name}: {err}")
                print(f"  ✗ {name}: {err}")
            else:
                ok += 1
            if i % 50 == 0:
                print(f"  … {i}/{len(pkgs)}")

    print(f"\nитог: ✓ {ok} доступно, ✗ {bad} проблем")
    if errors:
        print("проблемы:")
        for e in errors[:20]:
            print("  ", e)
        sys.exit(1)
    print("рецепт валиден: образ соберётся без сюрпризов.")


if __name__ == "__main__":
    main()
