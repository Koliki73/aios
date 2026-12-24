"""
SparkOS · Мастер установки (работает прямо во время live-сессии).

Отвечает на вопрос «как в Windows: окно, кнопки Далее/Назад/Установить».
Мастер — обычное веб-приложение, которое поднимает тот же сервер; значит
ему не нужен ни Python на целевой машине, ни терминал: всё уже работает
из образа на флешке.

Модуль намеренно маленький и без внешних зависимостей. Вся «тяжёлая»
работа — вызов /usr/local/bin/sparkos-install, который уже проверен.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import admin_gate

WIZARD_DIR = Path(__file__).resolve().parent.parent / "web" / "wizard"


# ── диски ────────────────────────────────────────────────────────────────────
def _canonical_dev(raw: object) -> str:
    """Return a canonical /dev path, or an empty string on invalid input."""
    if not isinstance(raw, str) or not raw:
        return ""
    # findmnt may append a filesystem subvolume in square brackets.
    candidate = raw.split("[", 1)[0]
    try:
        resolved = os.path.realpath(candidate)
    except (OSError, ValueError):
        return ""
    return resolved if resolved.startswith("/dev/") and resolved != "/dev/" else ""


def _parent_disk(raw: object) -> str:
    """Resolve a partition/alias to its canonical whole-disk path."""
    dev = _canonical_dev(raw)
    if not dev:
        return ""
    try:
        result = subprocess.run(["lsblk", "-no", "PKNAME", dev],
                                capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    if getattr(result, "returncode", 0) != 0:
        return ""
    parent = result.stdout.strip().splitlines()[0].strip() if result.stdout.strip() else ""
    if parent:
        return _canonical_dev(f"/dev/{parent}")
    # PKNAME is empty for a whole disk, but an empty result for a partition
    # is not proof that the partition itself is the whole disk.
    try:
        kind = subprocess.run(["lsblk", "-no", "TYPE", dev],
                              capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    if getattr(kind, "returncode", 0) != 0 or kind.stdout.strip() != "disk":
        return ""
    return dev


def list_disks() -> list[dict]:
    """List disks with canonical, fail-closed live-device identification."""
    out: list[dict] = []
    live_src = ""
    live_unknown = False
    for mnt in ("/lib/live/mount/medium", "/run/live/medium"):
        if Path(mnt).exists():
            # A live mount whose source cannot be proved must not make every
            # disk look installable.  The server rejects is_live != False.
            live_unknown = True
            try:
                result = subprocess.run(["findmnt", "-n", "-o", "SOURCE", mnt],
                                        capture_output=True, text=True)
                if getattr(result, "returncode", 0) == 0:
                    live_src = result.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
            break
    live_disk = _parent_disk(live_src) if live_src else ""
    if live_src:
        live_unknown = not bool(live_disk)

    # 23.12.2026 (грабля 93): раньше lsblk парсился split(None,4) — модель
    # рвалась до первого слова (а при пустой модели на роль model попадал rm),
    # helper сравнивал с ПОЛНОЙ и отклонял установку «диск изменился», а wizard
    # терял текст ошибки → на экране «код 1, не сказав причины». Парсим JSON —
    # тем же способом, что и helper.
    result = subprocess.run(["lsblk", "-J", "-d", "-o",
                             "PATH,NAME,SIZE,MODEL,RM,TYPE"],
                            capture_output=True, text=True)
    try:
        rows = json.loads(result.stdout or "{}").get("blockdevices") or []
    except json.JSONDecodeError:
        rows = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "")
        typ = str(row.get("type") or "")
        if name.startswith(("loop", "zram", "sr")) or typ == "rom":
            continue
        dev = str(row.get("path") or f"/dev/{name}")
        canonical = _canonical_dev(dev)
        if not canonical:
            continue
        size_b = _disk_size(dev)
        if size_b < 4 * 1024**3:            # мелочь вроде картридера пропускаем
            continue
        model = str(row.get("model") or "").strip()
        out.append({
            "dev": dev,
            "name": name,
            "size": str(row.get("size") or ""),
            "size_bytes": size_b,
            "model": "" if model == "-" else model,
            "removable": bool(row.get("rm")),
            "is_live": True if live_unknown else bool(live_disk) and canonical == live_disk,
            "parts": _parts(dev),
        })
    return out


def _disk_size(dev: str) -> int:
    try:
        with open(f"/sys/class/block/{os.path.basename(dev)}/size") as f:
            return int(f.read().strip()) * 512
    except Exception:
        return 0


def _parts(dev: str) -> list[dict]:
    # 23.12.2026 (грабля 94): тот же класс, что у list_disks — LABEL с
    # пробелами рвался split'ом. Парсим JSON-дерево (сам диск не показываем).
    r = subprocess.run(["lsblk", "-J", "-o", "NAME,SIZE,FSTYPE,LABEL", dev],
                       capture_output=True, text=True)
    res: list[dict] = []
    try:
        rows = json.loads(r.stdout or "{}").get("blockdevices") or []
    except json.JSONDecodeError:
        return res

    def walk(nodes: list) -> None:
        for row in nodes:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "")
            if name and f"/dev/{name}" != dev:
                res.append({"dev": f"/dev/{name}",
                            "size": str(row.get("size") or ""),
                            "fs": str(row.get("fstype") or ""),
                            "label": str(row.get("label") or "")})
            walk(row.get("children") or [])

    walk(rows)
    return res


# ── железо / проверки ────────────────────────────────────────────────────────
def requirements() -> dict:
    ram_gb, disk_gb, uefi, sb = 0.0, 0.0, False, False
    try:
        for ln in Path("/proc/meminfo").read_text().splitlines():
            if ln.startswith("MemTotal"):
                ram_gb = round(int(ln.split()[1]) / 1024**2, 1)
    except Exception:
        pass
    uefi = Path("/sys/firmware/efi").is_dir()
    for v in Path("/sys/firmware/efi/efivars").glob("SecureBoot-*"):
        try:
            if v.read_bytes()[4] == 1:
                sb = True
        except Exception:
            pass
    return {"ram_gb": ram_gb, "uefi": uefi, "secure_boot": sb}


def _command_paths() -> dict:
    need = ["sgdisk", "mkfs.ext4", "mkfs.vfat", "rsync", "grub-install", "blkid"]
    return {c: shutil.which(c) or "" for c in need}


# ── установка в фоне ─────────────────────────────────────────────────────────
class InstallJob:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        self.running = False
        self.step = 0
        self.percent = 0
        self.line = ""
        self.log: list[str] = []
        self.done = False
        self.error: str | None = None
        self.disk = ""

    def start(self, disk: str, expected: dict) -> bool:
        """Atomically claim the single installer slot before starting a thread."""
        with self.lock:
            if self.running:
                return False
            self.reset()
            self.running = True
            self.disk = disk
        try:
            threading.Thread(target=self._run, args=(disk, dict(expected)), daemon=True).start()
        except Exception as exc:  # noqa: BLE001 - thread creation must fail closed
            with self.lock:
                self.running = False
                self.error = f"не удалось запустить установщик: {exc}"
            raise RuntimeError(self.error) from exc
        return True

    def _run(self, disk: str, expected: dict) -> None:
        # The fixed helper re-authenticates and revalidates the exact disk.
        # No direct sudo, shell command or caller-selected executable is used.
        try:
            with self.lock:
                self.percent = 5
                # Честные ожидания (грабля 97): вызов helper'а блокирует
                # весь процесс установки — разметку, rsync, загрузчики.
                # Раньше экран висел на «Проверка диска root-helper…» и
                # выглядел зависшим на минуты.
                self.line = ("Установка идёт: проверка диска, разметка, "
                             "копирование системы, загрузчики — обычно "
                             "5–20 минут. Экран обновится по завершении…")
            # без admin-сессии: решение владельца 22.12.2026 (WP0 R111 amendment)
            result = admin_gate.run_root("installer.run", {
                "device": disk, "ack": "ERASE AND INSTALL SPARKOS",
                "expected": expected,
            }, timeout=3600, require_session=False)
            if not result.get("ok"):
                # Две формы конверта (грабля 97):
                #  (a) helper отклонил ДО запуска скрипта — причина в error
                #      («диск изменился», «нельзя стирать live-диск»…);
                #  (b) скрипт завершился с кодом≠0 — finish_run несёт
                #      stdout/stderr без error. Раньше (b) выбрасывался
                #      целиком, _explain не видел ни строки журнала, и на
                #      экране оставалось лишь «код 1» — хотя скрипт писал
                #      туда точную причину («копирование не удалось»,
                #      «Secure Boot…», «диск слишком мал»).
                reason = str(result.get("error") or "").strip()
                output = "\n".join(str(result.get(key) or "")
                                   for key in ("stdout", "stderr") if result.get(key))
                lines = [line for line in output.splitlines() if line.strip()]
                with self.lock:
                    if lines:
                        self.log.extend(lines[-400:])
                    self.error = reason or self._explain(int(result.get("returncode") or 1))
                    self.log.append(self.error)
                    self.running = False
                return
            output = "\n".join(str(result.get(key) or "") for key in ("stdout", "stderr") if result.get(key))
            lines = [line for line in output.splitlines() if line.strip()]
            with self.lock:
                self.log.extend(lines[-400:])
                self.line = lines[-1] if lines else "Установщик завершился без вывода"
            rc = int(result.get("returncode") or 0)
            # A zero exit alone is insufficient: the installer emits its done
            # marker only after initramfs, bootloader, sync and unmount checks.
            # Match the helper's root-log contract: final stdout line only;
            # an earlier marker, stderr copy, or later output is not success.
            stdout_lines = str(result.get("stdout") or "").splitlines()
            success = (bool(result.get("ok")) and rc == 0 and bool(stdout_lines)
                       and stdout_lines[-1] == "__SPARKOS_INSTALL_DONE__")
            with self.lock:
                self.done = success
                if not success:
                    self.error = self._explain(rc or 1)
                    self.log.append(self.error)
                self.running = False
                if success:
                    self.percent = 100
                    self.step = 100
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.error = str(e)
                self.running = False
                self.log.append(str(e))

    def _log_tail(self, n: int = 18) -> str:
        """Последние строки журнала установщика с диска.

        Установщик пишет /var/log/sparkos-install.log И копию на флешке
        (/sparkos-install.log). Читаем первую доступную — она содержит полный
        вывод grub-install, включая ту строку, из-за которой всё встало.
        """
        for path in ("/var/log/sparkos-install.log",
                     "/run/live/medium/sparkos-install.log",
                     "/lib/live/mount/medium/sparkos-install.log",
                     "/home/spark/sparkos-install.log"):
            try:
                lines = [ln for ln in Path(path).read_text("utf-8", "replace").splitlines()
                         if ln.strip()]
            except (OSError, ValueError):
                continue
            if lines:
                return "── журнал установщика (последние строки) ──\n" + "\n".join(lines[-n:])
        return ""

    def _explain(self, rc: int) -> str:
        """Человеческое объяснение кода ошибки.

        Раньше на экране было только «установщик завершился с кодом 1» — и
        человек не мог понять, что делать. Теперь берём последнюю содержательную
        строку из журнала установщика: он сам пишет причину («нужен root»,
        «FAT32 не создался», «нет раздела /dev/sda3»).
        """
        last = ""
        for line in reversed(self.log[-12:]):
            if line.startswith("[спарк-установка] ОШИБКА:"):
                last = line.split("ОШИБКА:", 1)[1].strip()
                break
        if not last:
            for line in reversed(self.log[-12:]):
                if line.strip() and "__SPARKOS_INSTALL_DONE__" not in line:
                    last = line.strip()
                    break
        # Самая полезная диагностика — фактический вывод grub/apt. Раньше он
        # глушился в /dev/null, и человек видел только «ни один загрузчик».
        # Теперь установщик пишет всё в журнал, а мы подмешиваем хвост.
        if "загрузчик" in last.lower():
            tail = self._log_tail()
            if tail:
                return f"{last}\n\n{tail}"
        if "нужен root" in last or "sudo" in last.lower() or "admin helper" in last.lower():
            return ("Административный helper отклонил установку. Проверьте admin credential, "
                    "целостность /usr/local/libexec/sparkos-admin-helper и narrow sudoers; "
                    "прямой sudo установщиком не используется.")
        if last:
            return f"Установка остановилась: {last}"
        return f"Установщик завершился с кодом {rc}, не сказав причины."

    def snapshot(self) -> dict:
        with self.lock:
            return {"running": self.running, "percent": self.percent,
                    "step": self.step, "line": self.line, "done": self.done,
                    "error": self.error, "disk": self.disk,
                    "tail": "\n".join(self.log[-40:])}


job = InstallJob()


def page() -> str:
    """HTML мастера — читается с диска при каждом запросе."""
    try:
        return (WIZARD_DIR / "index.html").read_text("utf-8")
    except FileNotFoundError:
        return "<h1>SparkOS: не найден web/wizard/index.html</h1>"
