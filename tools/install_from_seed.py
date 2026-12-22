#!/usr/bin/env python3
"""
SparkOS · установка системы прямо из seed-рецепта.

Это «вариант B»: не нужен собранный ISO. Берём рецепт (packages.json),
скачиваем ровно те пакеты, что в нём указаны, сверяем SHA256 и раскладываем
Debian-систему в целевой каталог. Дальше — загрузчик.

    python3 tools/install_from_seed.py --seed image/stage/seed --target /mnt --dry-run
    python3 tools/install_from_seed.py --seed image/stage/seed --target /mnt --download-only

    DESTRUCTIVE --target/--disk installation is disabled fail-closed in this
    remediation draft: it does not share sparkos-install's canonical
    live/root/mounted-disk guards or fixed-helper authentication. Only
    --dry-run and --download-only are accepted. Use the authenticated web
    installer for actual installation.

Режимы:
  --target DIR    зарезервировано; фактическая распаковка сейчас отключена
  --disk DEV      зарезервировано; разметка и GRUB сейчас отключены
  --dry-run       показать план и проверить пакеты, ничего не меняя
  --download-only скачать и проверить .deb; не изменять target/disk

Честные границы (важно):
  · на пустой корень ставится базовая система; конфигурация пакетов (maintainer
    scripts) выполняется при первой загрузке через `dpkg --configure -a`;
    поэтому первый запуск системы — «Этап 2», он идёт сам и виден на экране;
  · фактическая установка и загрузчик в этом draft отключены; legacy functions
    ниже не являются supported entrypoint;
  · --dry-run и --download-only не требуют root и не записывают в target/disk.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

BASES = [
    "http://deb.debian.org/debian/",
    "http://security.debian.org/debian-security/",
]

C = {
    "b": "\033[1m", "d": "\033[2m", "g": "\033[32m", "y": "\033[33m",
    "r": "\033[31m", "c": "\033[36m", "0": "\033[0m",
}


def say(msg: str) -> None:
    print(f"{C['c']}▸{C['0']} {msg}", flush=True)


def ok(msg: str) -> None:
    print(f"  {C['g']}✓{C['0']} {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"  {C['y']}!{C['0']} {msg}", flush=True)


def die(msg: str, code: int = 1) -> None:
    print(f"  {C['r']}✗{C['0']} {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


# ── рецепт ───────────────────────────────────────────────────────────────────
@dataclass
class Pkg:
    name: str
    version: str
    file: str
    sha256: str
    size: int
    installed: int


def load_seed(seed: Path) -> dict:
    p = seed / "packages.json"
    if not p.exists():
        die(f"нет рецепта: {p}")
    r = json.loads(p.read_text())
    r["_pkgs"] = [Pkg(**{k: e[k] for k in ("name", "version", "file", "sha256", "size", "installed")})
                  for e in r["packages"]]
    return r


# ── скачивание ───────────────────────────────────────────────────────────────
def url_candidates(file: str) -> list[str]:
    return [b + file for b in BASES]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def fetch(pkg: Pkg, cache: Path, retries: int = 3) -> tuple[Pkg, Path, str | None]:
    """Скачать пакет и проверить хэш. Возвращает (pkg, путь, ошибка)."""
    dst = cache / Path(pkg.file).name
    if dst.exists() and dst.stat().st_size == pkg.size:
        if _sha256(dst) == pkg.sha256:
            return pkg, dst, None
        dst.unlink(missing_ok=True)          # битый кэш — перекачиваем

    last_err = "нет ответа"
    for attempt in range(retries):
        for url in url_candidates(pkg.file):
            try:
                tmp = dst.with_suffix(".part")
                with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
                    shutil.copyfileobj(r, f, 1 << 20)
                if tmp.stat().st_size != pkg.size:
                    last_err = f"размер {tmp.stat().st_size} != {pkg.size}"
                    tmp.unlink(missing_ok=True)
                    continue
                if _sha256(tmp) != pkg.sha256:
                    last_err = "SHA256 не совпал"
                    tmp.unlink(missing_ok=True)
                    continue
                os.replace(tmp, dst)
                return pkg, dst, None
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
        if attempt < retries - 1:
            import time
            time.sleep(1.5 * (attempt + 1))
    return pkg, dst, last_err


def download_all(pkgs: list[Pkg], cache: Path, jobs: int = 8) -> tuple[list[tuple[Pkg, Path]], list[str]]:
    cache.mkdir(parents=True, exist_ok=True)
    good: list[tuple[Pkg, Path]] = []
    bad: list[str] = []
    total = len(pkgs)
    done = 0
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        futs = {ex.submit(fetch, p, cache): p for p in pkgs}
        for f in as_completed(futs):
            pkg, path, err = f.result()
            done += 1
            if err:
                bad.append(f"{pkg.name}: {err}")
                print(f"  {C['r']}✗{C['0']} {pkg.name}: {err}", flush=True)
            else:
                good.append((pkg, path))
            if done % 40 == 0 or done == total:
                print(f"  {C['d']}… {done}/{total}{C['0']}", flush=True)
    return good, bad


# ── распаковка .deb (собственный минимальный ar+tar, если нет dpkg) ──────────
def _deb_members(path: Path) -> dict[str, bytes]:
    """Разобрать .deb (ar-архив) → {'data.tar.xz': bytes, ...}."""
    import io
    members: dict[str, bytes] = {}
    with open(path, "rb") as f:
        magic = f.read(8)
        if magic != b"!<arch>\n":
            raise ValueError("не ar-архив")
        while True:
            hdr = f.read(60)
            if len(hdr) < 60:
                break
            name = hdr[0:16].decode("ascii", "replace").strip().rstrip("/")
            size = int(hdr[48:58].decode("ascii", "replace").strip() or 0)
            data = f.read(size)
            if size % 2:
                f.read(1)
            members[name] = data
    return members


def unpack_deb(deb: Path, root: Path) -> None:
    """Распаковать .deb в root: данные + управляющие файлы."""
    members = _deb_members(deb)
    for name, data in members.items():
        if name.startswith("data.tar"):
            mode = "r:*" if name.endswith((".xz", ".gz", ".bz2", ".zst", ".lzma")) else None
            with tempfile.NamedTemporaryFile() as tf:
                tf.write(data)
                tf.flush()
                with tarfile.open(tf.name, "r:*") as tar:
                    tar.extractall(root, filter="fully_trusted")
        elif name.startswith("control.tar"):
            ctl = root / "var" / "lib" / "dpkg" / "info"
            ctl.mkdir(parents=True, exist_ok=True)
            stem = f"{deb.name.split('_')[0]}.{deb.name.split('_')[1]}" if "_" in deb.name else deb.name
            with tempfile.NamedTemporaryFile() as tf:
                tf.write(data)
                tf.flush()
                with tarfile.open(tf.name, "r:*") as tar:
                    for m in tar.getmembers():
                        if m.name.startswith("./"):
                            m.name = m.name[2:]
                        if not m.name:
                            continue
                        base = m.name.split("/")[-1]
                        if base in ("control", "md5sums", "conffiles", "preinst", "postinst",
                                    "prerm", "postrm", "triggers", "shlibs", "symbols"):
                            m.name = f"{stem}.{base}"
                            tar.extract(m, ctl, filter="fully_trusted")


def _dpkg(root: Path, args: list[str]) -> subprocess.CompletedProcess:
    """dpkg в chroot-режиме. Без root используем --force-not-root (для тестов)."""
    cmd = ["dpkg", "--root", str(root)]
    if os.geteuid() != 0:
        # тестовый режим без root: скрипты запускаем «вне chroot» (в реальной
        # установке от root всё идёт через chroot и работает штатно)
        cmd += ["--force-not-root", "--force-bad-path", "--force-depends",
                "--force-script-chrootless"]
    return subprocess.run(cmd + args, capture_output=True, text=True)


def unpack_all(debs: list[Path], root: Path) -> list[str]:
    """Правильная распаковка: через dpkg, чтобы велась база (status, .list, md5sums).

    Собственный tar-распаковщик оставлял систему без базы пакетов — тогда
    dpkg --configure -a на первой загрузке не знает, что конфигурировать.
    """
    errors: list[str] = []
    dummy = root / "var" / "lib" / "dpkg" / "status"
    if not dummy.exists():
        dummy.parent.mkdir(parents=True, exist_ok=True)
        dummy.write_text("")
    okc = 0
    for i, d in enumerate(debs, 1):
        r = _dpkg(root, ["--unpack", str(d)])
        if r.returncode != 0:
            errors.append(f"{d.name}: {(r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout) else 'ошибка'}")
        else:
            okc += 1
        if i % 60 == 0:
            print(f"  {C['d']}… распаковано {i}/{len(debs)}{C['0']}", flush=True)
    if okc == 0:
        errors.append("dpkg не смог распаковать ни один пакет — проверьте права")
    return errors


# ── базовая настройка ────────────────────────────────────────────────────────
def make_fs(root: Path) -> None:
    for d in ("proc", "sys", "dev", "run", "tmp", "var/tmp", "var/log", "home", "root",
              "etc/apt", "etc/systemd/system", "boot", "usr/local/bin", "opt"):
        (root / d).mkdir(parents=True, exist_ok=True)
    os.chmod(root / "tmp", 0o1777)


def configure_chroot(root: Path) -> list[str]:
    """Конфигурация пакетов в chroot ДО первой загрузки.

    Зачем: без этого не создаётся initramfs (без него система не грузится),
    не настраиваются юниты и не собирается кэш динамического линкера.
    Работает только с root (chroot требует привилегий).
    """
    if os.geteuid() != 0:
        return ["пропущено: нужен root (иначе initramfs и юниты сделает этап 2 при загрузке)"]

    problems: list[str] = []
    for sub in ("proc", "sys", "dev"):
        tgt = root / sub
        if not subprocess.run(["mountpoint", "-q", str(tgt)]).returncode == 0:
            subprocess.run(["mount", "--bind", f"/{sub}", str(tgt)], capture_output=True)
    try:
        (root / "etc/resolv.conf").write_text("nameserver 1.1.1.1\nnameserver 8.8.8.8\n")
    except Exception:
        pass

    steps = [
        ("конфигурирую пакеты", ["dpkg", "--configure", "-a"]),
        ("собираю initramfs", ["update-initramfs", "-u", "-k", "all"]),
        ("обновляю линкер", ["ldconfig"]),
    ]
    for label, cmd in steps:
        r = subprocess.run(["chroot", str(root)] + cmd, capture_output=True, text=True)
        if r.returncode != 0:
            problems.append(f"{label}: {(r.stderr or r.stdout)[-200:]}")
        else:
            ok(label)

    # Включаем именно fixed units. getty@tty1 конфликтует с sparkos-session
    # и не должен быть повторно включён seed-установщиком.
    for unit in ("sparkos-setup.service", "sparkos-session.service",
                 "sparkos-model.service", "sparkos-maintenance.timer"):
        upd = root / "usr/bin/systemctl"
        if upd.exists():
            enabled = subprocess.run(
                ["chroot", str(root), "systemctl", "enable", unit],
                capture_output=True, text=True)
            if enabled.returncode != 0:
                problems.append(f"включение {unit}: {(enabled.stderr or enabled.stdout)[-200:]}")

    for sub in ("dev", "sys", "proc"):
        subprocess.run(["umount", "-l", str(root / sub)], capture_output=True)
    return problems


OVERLAY_REQUIRED = {
    "etc/sudoers.d/010-sparkos",
    "etc/systemd/system/sparkos-session.service",
    "etc/systemd/system/sparkos-setup.service",
    "usr/local/bin/sparkos-session",
    "usr/local/bin/sparkos-kiosk-chromium",
    "usr/local/libexec/sparkos-admin-helper",
    "usr/local/libexec/sparkos-file-transaction",
    "usr/local/sbin/sparkos-admin-bootstrap",
}


def copy_image_overlay(root: Path, seed: Path) -> set[str]:
    """Copy the complete fixed runtime overlay, not a lossy bin-only subset.

    Seed installation does not execute live-build hooks.  Consequently the
    helpers, sudoers, units and kiosk wrapper must be installed explicitly.
    Source and destination symlinks are rejected; critical modes are restored
    even when the input ZIP lost its executable bits.
    """
    includes = seed.parent.parent / "config" / "includes.chroot"
    if not includes.is_dir() or includes.is_symlink():
        die(f"нет каталога runtime overlay: {includes}")
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        die(f"небезопасный target root: {root}")

    copied: set[str] = set()
    for src in sorted(includes.rglob("*")):
        rel = src.relative_to(includes)
        name = rel.as_posix()
        # Reject every symlink in the relative source path, including parents.
        current = includes
        for part in rel.parts:
            current = current / part
            if current.is_symlink():
                die(f"symlink в runtime overlay запрещён: {current}")
        if src.is_dir():
            continue
        if not stat.S_ISREG(src.lstat().st_mode):
            die(f"не regular file в runtime overlay: {src}")

        dst = root / rel
        current = root
        for part in rel.parts[:-1]:
            current = current / part
            if current.is_symlink() or (current.exists() and not current.is_dir()):
                die(f"небезопасный родитель в target: {current}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink() or (dst.exists() and not stat.S_ISREG(dst.lstat().st_mode)):
            die(f"небезопасная цель в target: {dst}")
        shutil.copyfile(src, dst)
        if name == "etc/sudoers.d/010-sparkos":
            mode = 0o440
        elif (len(rel.parts) >= 3 and rel.parts[:2] == ("usr", "local")
              and rel.parts[2] in {"bin", "libexec", "sbin"}) \
                or name == "usr/local/lib/sparkos-blankcheck.py":
            mode = 0o755
        else:
            mode = 0o644
        os.chmod(dst, mode)
        if os.geteuid() == 0:
            os.chown(dst, 0, 0)
        copied.add(name)

    missing = sorted(OVERLAY_REQUIRED - copied)
    if missing:
        die("в runtime overlay отсутствуют обязательные файлы: " + ", ".join(missing))
    return copied


def write_stage2(root: Path, seed: Path) -> None:
    """Первый запуск системы: конфигурация всех пакетов + завершение установки."""
    stage2 = root / "usr/local/bin/sparkos-stage2"
    stage2.write_text(r'''#!/bin/bash
# ══════════════════════════════════════════════════════════════════════════
#  SparkOS · Этап 2 (первая загрузка)
#  Распаковка пакетов уже сделана установщиком — здесь их конфигурация:
#  создаются пользователи, ключи, каталоги, кэш шрифтов, systemd и т.д.
# ══════════════════════════════════════════════════════════════════════════
set -uo pipefail
exec > >(tee -a /var/log/sparkos-stage2.log) 2>&1
echo "SparkOS: этап 2 — конфигурирую систему (один раз)"

export DEBIAN_FRONTEND=noninteractive
mountpoint -q /proc || mount -t proc proc /proc
mountpoint -q /sys  || mount -t sysfs sys /sys
mountpoint -q /dev  || mount -t devtmpfs dev /dev 2>/dev/null || true

# до-распаковка того, что не встало при установке (ядро и т.п.)
[ -x /usr/local/bin/sparkos-retry-unpack ] && /usr/local/bin/sparkos-retry-unpack

/usr/bin/dpkg --configure -a || echo "! часть пакетов не сконфигурировалась — продолжаю"

# обязательные системные вещи, которые в образе делают хуки live-build
echo "sparkos" > /etc/hostname
grep -q "127.0.1.1" /etc/hosts || echo "127.0.1.1 sparkos" >> /etc/hosts
id spark >/dev/null 2>&1 || useradd -m -G video,audio,input,render -s /bin/bash spark
chown spark:spark /home/spark
mkdir -p /home/spark/.sparkos/{models,chats,files}
chown -R spark:spark /home/spark/.sparkos
[ -f /etc/machine-id ] || systemd-machine-id-setup 2>/dev/null || dbus-uuidgen > /etc/machine-id 2>/dev/null || true

# пользователю spark — canonical profile из fixed runtime overlay
[ -f /home/spark/.profile ] || cp /etc/skel/.profile /home/spark/.profile
chown spark:spark /home/spark/.profile

systemctl disable sparkos-stage2.service 2>/dev/null || true
touch /var/lib/sparkos/.stage2-done
echo "SparkOS: этап 2 завершён"
poweroff -f 2>/dev/null || true
''', encoding="utf-8")
    os.chmod(stage2, 0o755)

    unit = root / "etc/systemd/system/sparkos-stage2.service"
    unit.write_text("""[Unit]
Description=SparkOS stage 2 (first boot configuration)
ConditionPathExists=!/var/lib/sparkos/.stage2-done
After=local-fs.target
DefaultDependencies=no

[Service]
Type=oneshot
ExecStart=/usr/local/bin/sparkos-stage2
StandardOutput=tty1
StandardError=tty1
TTYPath=/dev/tty1
TTYReset=yes
TTYVHangup=yes

[Install]
WantedBy=multi-user.target
""", encoding="utf-8")

    want = root / "etc/systemd/system/multi-user.target.wants"
    want.mkdir(parents=True, exist_ok=True)
    (want / "sparkos-stage2.service").symlink_to("/etc/systemd/system/sparkos-stage2.service")

    # если в кэше остались .deb, которые не встали (например, ядро с упавшим
    # preinst), этап 2 до-распакует их уже с полными правами
    cache = Path("/var/cache/sparkos-seed")
    retry = root / "usr/local/bin/sparkos-retry-unpack"
    retry.write_text(f"""#!/bin/bash
# До-распаковка пакетов, которые не встали на этапе установки
for d in {cache}/*.deb; do
  [ -e "$d" ] || continue
  dpkg --unpack "$d" 2>/dev/null || true
done
apt-get -f install -y 2>/dev/null || true
""", encoding="utf-8")
    os.chmod(retry, 0o755)



def write_apt_sources(root: Path, repos: list[dict]) -> None:
    lines = []
    for r in repos:
        lines.append(f"deb {r['url']} {r['suite']} {r['components']}")
    (root / "etc/apt/sources.list").write_text("\n".join(lines) + "\n")
    (root / "etc/apt/sources.list.d").mkdir(parents=True, exist_ok=True)


def write_fstab(root: Path, uuid_root: str | None, uuid_esp: str | None) -> None:
    rows = []
    if uuid_root:
        rows.append(f"UUID={uuid_root}\t/\text4\terrors=remount-ro\t0 1")
    if uuid_esp:
        rows.append(f"UUID={uuid_esp}\t/boot/efi\tvfat\tumask=0077\t0 1")
    (root / "etc/fstab").write_text("\n".join(rows) + "\n")


# ── диск ─────────────────────────────────────────────────────────────────────
def disk_setup(disk: str, root: Path) -> tuple[str | None, str | None]:
    if os.geteuid() != 0:
        die("режим --disk требует root")
    say(f"размечаю {disk} (GPT: ESP 512 МБ + корень ext4)")
    subprocess.run(["umount", "-R", str(root)], check=False, capture_output=True)
    subprocess.run(["swapoff", "-a"], check=False, capture_output=True)
    for cmd in (["sgdisk", "--zap-all", disk],
                ["sgdisk", "-n", "1:0:+512M", "-t", "1:ef00", "-c", "1:SPARKEFI", disk],
                ["sgdisk", "-n", "2:0:0", "-t", "2:8300", "-c", "2:SparkOS", disk]):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            die(f"{cmd[0]} не сработал: {r.stderr[-300:]}")
    subprocess.run(["partprobe", disk], check=False)
    import time
    time.sleep(1)
    p1 = Path(f"{disk}1") if Path(f"{disk}1").exists() else Path(f"{disk}p1")
    p2 = Path(f"{disk}2") if Path(f"{disk}2").exists() else Path(f"{disk}p2")
    if not p1.exists() or not p2.exists():
        die("разделы не появились — проверьте устройство")
    say("форматирую")
    for cmd in (["mkfs.vfat", "-F32", "-n", "SPARKEFI", str(p1)],
                ["mkfs.ext4", "-q", "-L", "SparkOS", "-m", "1", str(p2)]):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            die(f"{cmd[0]} не сработал: {r.stderr[-300:]}")
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["mount", str(p2), str(root)], check=True)
    esp = root / "boot" / "efi"
    esp.mkdir(parents=True, exist_ok=True)
    subprocess.run(["mount", str(p1), str(esp)], check=True)

    def uuid(dev: Path) -> str | None:
        r = subprocess.run(["blkid", "-s", "UUID", "-o", "value", str(dev)],
                           capture_output=True, text=True)
        return r.stdout.strip() or None

    return uuid(p2), uuid(p1)


def install_grub(disk: str, root: Path) -> None:
    say("ставлю загрузчик")
    uefi = Path("/sys/firmware/efi").is_dir()
    cmds: list[list[str]] = []
    if uefi:
        cmds.append(["chroot", str(root), "grub-install", "--target=x86_64-efi",
                     "--efi-directory=/boot/efi", "--bootloader-id=SPARKOS",
                     "--removable", "--recheck"])
    cmds.append(["chroot", str(root), "grub-install", "--target=i386-pc", "--recheck", disk])
    cmds.append(["chroot", str(root), "grub-mkconfig", "-o", "/boot/grub/grub.cfg"])
    for cmd in cmds:
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            warn(f"{' '.join(cmd[:3])}… не удался: {r.stderr[-200:]}")
        else:
            ok(" ".join(cmd[2:4]))


def check_space(root: Path, cache: Path, need_install: int, need_cache: int) -> None:
    """Проверка места ДО начала. Без неё установка умирает на середине."""
    def free(p: Path) -> int:
        probe = p
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        st = os.statvfs(probe)
        return st.f_bavail * st.f_frsize

    margin = 1.15  # запас на служебные файлы
    problems = []
    f_inst = free(root)
    if f_inst < need_install * margin:
        problems.append(f"на {root} свободно {f_inst/1e9:.1f} ГБ, нужно ~{need_install*margin/1e9:.1f} ГБ")
    if not cache.is_dir() or Path(os.path.realpath(cache)) != Path(os.path.realpath(root)):
        f_cache = free(cache)
        if f_cache < need_cache * margin:
            problems.append(f"под кэш {cache} свободно {f_cache/1e9:.1f} ГБ, нужно ~{need_cache*margin/1e9:.1f} ГБ")
    if problems:
        print()
        for pr in problems:
            print(f"  {C['r']}✗{C['0']} {pr}")
        print(f"  {C['d']}Подсказка: --cache на другом разделе, или --offline с внешнего диска{C['0']}")
        die("недостаточно места — установка не начата (лучше так, чем на середине)", 3)
    ok(f"места хватает: система ~{need_install/1e9:.1f} ГБ, кэш ~{need_cache/1e9:.1f} ГБ")


# ── основной сценарий ────────────────────────────────────────────────────────
def main() -> None:
    ap = argparse.ArgumentParser(description="SparkOS: установка из seed-рецепта")
    ap.add_argument("--seed", default="image/stage/seed")
    ap.add_argument("--target", help="каталог, куда разложить систему (должен быть смонтирован)")
    ap.add_argument("--disk", help="диск для автоматической разметки и установки")
    ap.add_argument("--cache", default=".sparkos-cache", help="кэш .deb")
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--download-only", action="store_true")
    ap.add_argument("--offline", help="каталог с уже скачанными .deb (без сети)")
    a = ap.parse_args()

    # Fail closed before seed I/O, network, cache creation, mount or disk
    # commands.  The legacy destructive implementation remains below only as
    # review history and is not a callable supported CLI mode in this draft.
    if not (a.dry_run or a.download_only):
        die("фактическая seed-установка --target/--disk отключена: используйте "
            "authenticated web installer; доступны только --dry-run и --download-only")

    seed_dir = Path(a.seed)
    seed = load_seed(seed_dir)
    pkgs: list[Pkg] = seed["_pkgs"]
    total_mb = sum(p.size for p in pkgs) / 1e6
    say(f"рецепт: {seed['distro']} {seed['release']} ({seed['arch']}), "
        f"{len(pkgs)} пакетов, {total_mb:.0f} МБ")

    if not a.target and not a.disk:
        die("укажите --target (каталог) или --disk (устройство)")
    if a.target and a.disk:
        die("выберите что-то одно: --target или --disk")

    root = Path(a.target) if a.target else Path("/mnt/sparkos-target")
    cache = Path(a.offline) if a.offline else Path(a.cache)

    if a.dry_run:
        say("план: проверить наличие пакетов (без скачивания)")
        import urllib.request as u
        bad = 0
        for i, p in enumerate(pkgs[:0] + pkgs):  # HEAD по всем
            url = url_candidates(p.file)[0]
            try:
                req = u.Request(url, method="HEAD")
                with u.urlopen(req, timeout=15) as r:
                    if r.status != 200:
                        bad += 1
            except Exception:
                # возможно, файл на security-зеркале
                try:
                    req = u.Request(url_candidates(p.file)[1], method="HEAD")
                    with u.urlopen(req, timeout=15) as r:
                        if r.status != 200:
                            bad += 1
                except Exception:
                    bad += 1
                    print(f"  ✗ {p.name}", flush=True)
            if (i + 1) % 80 == 0:
                print(f"  … {i+1}/{len(pkgs)}", flush=True)
        ok(f"пакетов проверено: {len(pkgs)}, проблем: {bad}")
        say(f"дальше было бы: скачать {total_mb:.0f} МБ → распаковать в {root} → "
            f"настроить → {'GRUB на ' + a.disk if a.disk else 'готово'}")
        return

    need_install = sum(p.installed for p in pkgs) or int(total_mb * 1e6 * 2.2)
    check_space(root, cache, need_install, 0 if a.offline else sum(p.size for p in pkgs))

    # 1. скачивание
    if a.offline:
        say(f"offline-режим: беру .deb из {cache}")
        good = []
        bad = []
        for p in pkgs:
            f = cache / Path(p.file).name
            if f.exists() and _sha256(f) == p.sha256:
                good.append((p, f))
            else:
                bad.append(f"{p.name}: нет файла или плохой хэш")
    else:
        say(f"скачиваю {total_mb:.0f} МБ в {cache}")
        good, bad = download_all(pkgs, cache, a.jobs)
    ok(f"готово: {len(good)}/{len(pkgs)}")
    if bad:
        print("\nне скачались:")
        for b in bad[:20]:
            print("  ", b)
        die(f"не хватает {len(bad)} пакетов — установка прервана", 2)
    if a.download_only:
        say(f"только скачивание: файлы в {cache}")
        return

    # 2. диск/каталог
    uuid_root = uuid_esp = None
    if a.disk:
        uuid_root, uuid_esp = disk_setup(a.disk, root)
    else:
        root.mkdir(parents=True, exist_ok=True)
        if not any(root.iterdir()):
            warn(f"{root} пуст — проверьте, что туда смонтирован нужный раздел")

    # 3. распаковка
    say(f"распаковываю {len(good)} пакетов в {root} (это 3–8 минут)")
    make_fs(root)
    debs = [p for _, p in good]
    errs = unpack_all(debs, root)
    if errs:
        warn(f"не распаковалось: {len(errs)}")
        for e in errs[:10]:
            print("  ", e)
    ok("файлы на месте")

    # live-build hooks в seed-режиме не выполняются: явно переносим весь
    # fixed overlay до configure_chroot, чтобы systemctl увидел его units.
    copy_image_overlay(root, seed_dir)
    ok("fixed runtime overlay, helpers и sudoers установлены")

    # 4. конфигурация
    say("конфигурирую пакеты (initramfs, линкер, юниты)")
    cfg_errs = configure_chroot(root)
    if cfg_errs:
        warn("часть конфигурации отложена до первой загрузки:")
        for e in cfg_errs[:4]:
            print("  ", e)

    say("готовлю первый запуск")
    write_apt_sources(root, seed["repos"])
    write_fstab(root, uuid_root, uuid_esp)
    write_stage2(root, seed_dir)
    (root / "var/lib/sparkos").mkdir(parents=True, exist_ok=True)
    ok("этап 2 запланирован на первую загрузку")

    # 4.5 кэш .deb внутрь системы: этап 2 сможет до-распаковать проблемные пакеты
    if a.disk and not a.offline:
        srv = root / "var/cache/sparkos-seed"
        srv.mkdir(parents=True, exist_ok=True)
        missing = [p for p, path in good if not (root / "var" / "lib" / "dpkg" / "info" / f"{p.name}.list").exists()]
        for p, path in good:
            lst = root / "var" / "lib" / "dpkg" / "info" / f"{p.name}.list"
            if not lst.exists():
                shutil.copy2(path, srv / Path(p.file).name)
        if list(srv.glob("*.deb")):
            ok(f"для до-распаковки сохранено: {len(list(srv.glob('*.deb')))} пакетов")

    # 5. загрузчик
    if a.disk:
        install_grub(a.disk, root)
        subprocess.run(["umount", "-R", str(root)], check=False, capture_output=True)
        ok("диск готов: вынимайте установочный носитель и загружайтесь")
    else:
        ok("система разложена — настройте загрузчик вашей текущей ОС "
           "(grub-install --root-directory …) или используйте --disk")

    print()
    print(f"{C['g']}{C['b']}Готово.{C['0']} Первая загрузка = «этап 2»: "
          f"dpkg --configure -a и создание пользователя (2–4 минуты), потом — чат.")


if __name__ == "__main__":
    main()
