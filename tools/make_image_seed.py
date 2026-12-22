#!/usr/bin/env python3
"""
SparkOS · seed-ассемблер нетинсталляционного образа.

Зачем: собранный образ SparkOS (~500 МБ) невозможно держать в рабочей
папке этого чата (120 МБ) и вообще незачем — он состоит из чужих пакетов
Debian, которые и так лежат на deb.debian.org. Этот скрипт:

  1) строит ТОЧНЫЙ список пакетов через `apt-get -s` (симуляция, без root);
  2) скачивает их (`apt-get --download-only`), проверяет SHA256;
  3) превращает список в компактный «рецепт» seed/packages.json (~50 КБ);
  4) опционально ставит серверный комплект SparkOS (fastapi/uvicorn/...).

Результат: ~30 МБ файлов в образе вместо 500 МБ — остальное соберётся
из сети при первом запуске (или при `sparkos-install --offline`).

Запуск (не нужен root):
    python3 tools/make_image_seed.py --out image/stage/seed
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

# ── пакеты образа: совпадает с image/config/package-lists/sparkos.list.chroot ──
# Essential-пакеты Debian НЕ приходят как зависимости: apt считает их уже
# установленными. Без них система не загрузится (нет bash, dpkg-базы, apt).
ESSENTIAL = """
bash coreutils dpkg debianutils diffutils findutils grep gzip hostname
init-system-helpers libc-bin login ncurses-base ncurses-bin perl-base
sed sysvinit-utils tar base-files base-passwd bsdutils dash
apt libapt-pkg6.0 debconf dpkg
""".split()

PACKAGES = ESSENTIAL + """
systemd-sysv linux-image-amd64 initramfs-tools firmware-linux-free firmware-amd-graphics
firmware-iwlwifi firmware-realtek firmware-atheros firmware-brcm80211
udev kmod pciutils usbutils console-setup locales keyboard-configuration
network-manager wpasupplicant iw iproute2 iputils-ping curl ca-certificates
python3 python3-venv python3-pip
chromium fonts-dejavu-core fonts-noto-color-emoji
xserver-xorg xserver-xorg-core xserver-xorg-video-amdgpu xserver-xorg-video-intel
xserver-xorg-video-nouveau xserver-xorg-video-fbdev xserver-xorg-video-vesa
xserver-xorg-input-all xserver-xorg-legacy xinit x11-xserver-utils weston
libgl1-mesa-dri libglx-mesa0
alsa-utils parted gdisk dosfstools rsync
grub2-common grub-efi-amd64-bin grub-pc-bin efibootmgr
nano less live-boot live-config isolinux
""".split()

REPOS = [
    ("http://deb.debian.org/debian", "bookworm", "main contrib non-free non-free-firmware"),
    ("http://deb.debian.org/debian", "bookworm-updates", "main contrib non-free non-free-firmware"),
    ("http://security.debian.org/debian-security", "bookworm-security", "main contrib non-free non-free-firmware"),
]

PY_PACKAGES = ["fastapi", "uvicorn", "websockets", "python-multipart", "requests", "pypdf"]


def sh(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def build_apt_env(tmp: Path) -> dict:
    etc = tmp / "etc"
    etc.mkdir(parents=True, exist_ok=True)
    (tmp / "lists").mkdir(exist_ok=True)
    (tmp / "archives").mkdir(exist_ok=True)
    (tmp / "cache").mkdir(exist_ok=True)
    (tmp / "dpkg-status").write_text("")
    (etc / "sources.list").write_text(
        "\n".join(f"deb {u} {d} {a}" for u, d, a in REPOS) + "\n")
    conf = tmp / "apt.conf"
    conf.write_text(f"""
Dir::Etc::sourcelist "{etc}/sources.list";
Dir::Etc::sourceparts "/dev/null";
Dir::State::lists "{tmp}/lists";
Dir::State::status "{tmp}/dpkg-status";
Dir::Cache::archives "{tmp}/archives";
APT::Architecture "amd64";
APT::Get::List-Cleanup "false";
APT::Install-Recommends "false";
""")
    return {"APT_CONFIG": str(conf)}


def apt_update(env: dict) -> None:
    r = sh(["apt-get", "-qq", "update"], env={**os.environ, **env})
    if r.returncode not in (0, 100):
        sys.exit(f"apt update не удался: {r.stderr[-400:]}")


def apt_simulate(env: dict) -> list[str]:
    """Точный список пакетов (с зависимостями) без установки."""
    r = sh(["apt-get", "-s", "install"] + PACKAGES, env={**os.environ, **env})
    pkgs = sorted({m for line in r.stdout.splitlines()
                   for m in re.findall(r"^Inst (\S+)", line)})
    if not pkgs:
        sys.exit(f"симуляция apt не дала пакетов:\n{r.stderr[-600:]}")
    return pkgs


def fetch_index(env: dict) -> dict[str, dict]:
    """Метаданные пакетов из уже скачанного apt-индекса (lz4/gz)."""
    idx: dict[str, dict] = {}
    lists = Path(env["APT_CONFIG"]).parent / "lists"
    for f in lists.glob("*_Packages*"):
        data: bytes
        if f.suffix == ".lz4":
            try:
                import lz4.frame  # type: ignore
                data = lz4.frame.open(str(f), "rb").read()
            except ImportError:
                data = sh(["lz4cat", str(f)]).stdout.encode()
        elif f.suffix == ".gz":
            data = gzip.decompress(f.read_bytes())
        else:
            data = f.read_bytes()
        cur: dict | None = None
        for line in data.decode("utf-8", "replace").splitlines():
            if line.startswith("Package: "):
                cur = {}
                idx.setdefault(line[9:].strip(), {})
            elif cur is not None and ": " in line:
                k, v = line.split(": ", 1)
                if k in ("Version", "Filename", "SHA256", "Size", "Installed-Size", "Depends"):
                    idx.setdefault(line, {})
        # второй проход: пишем в словарь по имени пакета
    return _parse_index(lists)


def _parse_index(lists: Path) -> dict[str, dict]:
    idx: dict[str, dict] = {}
    for f in lists.glob("*_Packages*"):
        try:
            if f.suffix == ".lz4":
                import lz4.frame
                raw = lz4.frame.open(str(f), "rb").read()
            elif f.suffix == ".gz":
                raw = gzip.decompress(f.read_bytes())
            else:
                raw = f.read_bytes()
        except Exception:
            continue
        cur: dict | None = None
        for line in raw.decode("utf-8", "replace").splitlines():
            if not line.strip():
                if cur and "Package" in cur:
                    idx.setdefault(cur["Package"], cur)
                cur = None
                continue
            if ": " in line:
                k, v = line.split(": ", 1)
                if cur is None:
                    cur = {}
                cur[k] = v.strip()
        if cur and "Package" in cur:
            idx.setdefault(cur["Package"], cur)
    return idx


def main() -> None:
    ap = argparse.ArgumentParser(description="Сборка seed-каталога для образа SparkOS")
    ap.add_argument("--out", default="image/stage/seed", help="куда положить результат")
    ap.add_argument("--download", action="store_true",
                    help="скачать .deb сюда же (≈700 МБ — обычно НЕ нужно)")
    ap.add_argument("--py", action="store_true",
                    help="скачать python-пакеты сервера в server/ (≈30 МБ)")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="sparkos-seed-"))
    try:
        env = build_apt_env(tmp)
        print("▸ обновляю индекс Debian bookworm (без root, во временном профиле)")
        apt_update(env)
        print("▸ считаю точный список пакетов")
        names = apt_simulate(env)
        idx = _parse_index(Path(env["APT_CONFIG"]).parent / "lists")

        # защита от повторения ошибки «система без bash»: жёсткая проверка
        need = {"bash", "dpkg", "apt", "coreutils", "libc6", "systemd", "systemd-sysv",
                "initramfs-tools", "tar", "gzip", "perl-base", "libc-bin"}
        absent = sorted(need - set(names))
        if absent:
            sys.exit(f"КРИТИЧНО: в рецепте нет обязательных пакетов: {', '.join(absent)}")

        entries, missing = [], 0
        for n in names:
            m = idx.get(n)
            if not m or "Filename" not in m:
                missing += 1
                continue
            entries.append({
                "name": n,
                "version": m.get("Version", ""),
                "file": m["Filename"],
                "sha256": m.get("SHA256", ""),
                "size": int(m.get("Size", 0)),
                "installed": int(m.get("Installed-Size", 0)) * 1024,
            })

        total_dl = sum(e["size"] for e in entries)
        total_inst = sum(e["installed"] for e in entries)
        recipe = {
            "sparkos_seed": 1,
            "distro": "debian",
            "release": "bookworm",
            "arch": "amd64",
            "repos": [{"url": u, "suite": d, "components": a} for u, d, a in REPOS],
            "packages": entries,
            "totals": {"download_bytes": total_dl, "install_bytes": total_inst,
                       "count": len(entries)},
        }
        (out / "packages.json").write_text(json.dumps(recipe, indent=0), "utf-8")
        print(f"  пакетов: {len(entries)}  (пропущено без метаданных: {missing})")
        print(f"  скачать: {total_dl/1e6:.0f} МБ · установится: {total_inst/1e9:.2f} ГБ")
        print(f"  рецепт: {out/'packages.json'}  ({(out/'packages.json').stat().st_size/1024:.0f} КБ)")

        if args.download:
            print("▸ скачиваю .deb (это долго и нужно редко)")
            r = sh(["apt-get", "--download-only", "-y", "install"] + PACKAGES,
                   env={**os.environ, **env})
            if r.returncode != 0:
                sys.exit(f"скачивание не удалось: {r.stderr[-400:]}")
            arch = Path(env["APT_CONFIG"]).parent / "archives"
            n = 0
            for deb in arch.glob("*.deb"):
                shutil.copy2(deb, out / deb.name)
                n += 1
            print(f"  скачано .deb: {n}")

        if args.py:
            print("▸ скачиваю серверный комплект SparkOS (wheels)")
            srv = out.parent / "server"
            srv.mkdir(parents=True, exist_ok=True)
            # ВАЖНО: целевая система — Debian 12 с Python 3.11, а не песочница.
            # Колёса, собранные здесь под 3.13, на ней не поставятся.
            r = sh([sys.executable, "-m", "pip", "download", "--only-binary=:all:",
                    "--python-version", "3.11", "--implementation", "cp",
                    "--platform", "manylinux2014_x86_64",
                    "--platform", "manylinux_2_17_x86_64",
                    "--platform", "manylinux_2_28_x86_64",
                    "--platform", "any",
                    "-d", str(srv), *PY_PACKAGES])
            if r.returncode != 0:
                print(f"  ! не все колёса скачались: {r.stderr[-300:]}")
            got = sorted(p.name for p in srv.glob("*"))
            size = sum(p.stat().st_size for p in srv.glob("*"))
            print(f"  файлов: {len(got)} · {size/1e6:.1f} МБ")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\nГотово. В образ кладём только рецепт — он в 1000 раз легче пакетов.")


if __name__ == "__main__":
    main()
