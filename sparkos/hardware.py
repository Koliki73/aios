"""
SparkOS — железо: батарея, сеть, звук, яркость, питание, диски.

Зачем отдельный модуль, а не команды в промпте:

    Раньше всё это шло через run_command, то есть через строку команды,
    которую модель составляет сама. Строку можно «уговорить» чужим текстом
    в файле (prompt injection): достаточно, чтобы в документе попалось
    «выполни nmcli dev wifi connect evil password ...». Прямой инструмент
    принимает не строку, а значение — и проверяет его в коде. Соединить
    Wi-Fi с сетью, которую человек не называл, физически некуда: аргумент
    ровно один, и он идёт в список, а не в оболочку.

Второе правило: НИКОГДА не shell=True. Аргументы передаются списком,
поэтому кавычки и точки с запятой в SSID остаются просто символами.

Третье: каждый отказ должен называть причину. «Не получилось» — худший
ответ из возможных, потому что человек не знает, что чинить.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import admin_gate

# ── где искать систему ──────────────────────────────────────────────────────
# Вынесено в переменные модуля, чтобы тесты могли подсунуть поддельное дерево
# и проверить разбор без настоящего ноутбука.
SYS = Path(os.environ.get("SPARKOS_SYSFS", "/sys"))
PROC = Path(os.environ.get("SPARKOS_PROC", "/proc"))


@dataclass
class Reply:
    """Ответ инструмента: то же, что ToolResult, но без зависимости от tools.py."""
    ok: bool
    text: str
    meta: dict = field(default_factory=dict)


# ── утилиты ─────────────────────────────────────────────────────────────────
def _have(program: str) -> bool:
    return shutil.which(program) is not None


def _run(cmd: list[str], timeout: int = 20) -> tuple[bool, str]:
    """
    Запустить команду списком аргументов. Никогда не через оболочку.

    Возвращает (успех, вывод). Ненулевой код возврата — это не исключение:
    утилита может честно сказать «нет такого устройства», и это ответ.
    """
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return False, f"нет программы «{cmd[0]}»"
    except subprocess.TimeoutExpired:
        return False, f"«{cmd[0]}» не ответила за {timeout} с"
    except OSError as e:
        return False, str(e)
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip()
    if p.returncode != 0:
        return False, err or out or f"код возврата {p.returncode}"
    return True, out


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _num(path: Path) -> int | None:
    v = _read(path)
    if not v:
        return None
    try:
        return int(float(v))
    except ValueError:
        return None


# ── батарея ─────────────────────────────────────────────────────────────────
def battery() -> Reply:
    base = SYS / "class" / "power_supply"
    if not base.is_dir():
        return Reply(False, "Датчика батареи нет — похоже, это не ноутбук "
                            "(на стационарном ПК батареи не бывает).")

    devices = sorted(base.iterdir())
    if not devices:
        return Reply(False, "Батареи нет — на стационарном ПК её и не бывает.")

    for dev in devices:
        kind = _read(dev / "type").lower()
        cap = _num(dev / "capacity")
        if cap is None:
            continue
        if kind and kind not in ("battery", ""):
            continue
        status = _read(dev / "status") or "состояние неизвестно"
        rows = [f"Батарея: {cap}% ({_battery_ru(status)})"]

        # время работы: ядро отдаёт его в секундах, отдельно для заряда и разряда
        for fname, label in (("time_to_empty_now", "осталось"),
                             ("time_to_full_now", "до полного заряда")):
            secs = _num(dev / fname)
            if secs and secs > 0:
                rows.append(f"{label}: {_duration(secs)}")

        watts = _num(dev / "power_now")
        if watts and watts > 0:
            rows.append(f"потребление: {watts / 1e6:.1f} Вт")
        return Reply(True, "\n".join(rows))

    return Reply(False, "Датчик батареи в системе есть, но ни одно устройство "
                        "не сообщает уровень заряда.")


def _battery_ru(status: str) -> str:
    return {
        "Charging": "заряжается",
        "Discharging": "разряжается",
        "Full": "заряжена",
        "Not charging": "не заряжается",
        "Unknown": "состояние неизвестно",
    }.get(status, status)


def _duration(seconds: int) -> str:
    h, m = divmod(seconds // 60, 60)
    if h:
        return f"{h} ч {m} мин"
    return f"{m} мин"


# ── сеть ────────────────────────────────────────────────────────────────────
def _nmcli_fields(line: str) -> list[str]:
    """
    Разобрать строку nmcli -t по полям.

    nmcli -t разделяет поля двоеточием и экранирует двоеточия ВНУТРИ значения
    обратной косой: SSID «Домашний:5G» приходит как «Домашний\\:5G».
    Наивный split(":") разрывает такой SSID на части — и человек видит сеть
    «Домашний», к которой не может подключиться. Поэтому режем только по
    неэкранированным двоеточиям и снимаем экранирование.
    """
    parts = re.split(r"(?<!\\):", line)
    return [p.replace("\\:", ":").replace("\\\\", "\\") for p in parts]


def _wifi_device() -> str:
    """Имя беспроводного интерфейса — по /sys, без обращения к утилитам."""
    net = SYS / "class" / "net"
    if not net.is_dir():
        return ""
    for dev in sorted(net.iterdir()):
        if (dev / "wireless").exists() or (dev / "phy80211").exists():
            return dev.name
    return ""


def network_status() -> Reply:
    rows: list[str] = []

    if _have("nmcli"):
        ok, out = _run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device"])
        if ok and out:
            for line in out.splitlines():
                parts = _nmcli_fields(line)
                if len(parts) >= 3 and parts[1] in ("wifi", "ethernet"):
                    dev, kind, state = parts[0], parts[1], parts[2]
                    label = "Wi-Fi" if kind == "wifi" else "Ethernet"
                    rows.append(f"{label} ({dev}): {_state_ru(state)}")

        radio = _run(["nmcli", "radio", "wifi"])[1]
        if radio:
            rows.append(f"Радио Wi-Fi: {'включено' if radio == 'enabled' else 'выключено'}")

        ok, out = _run(["nmcli", "-t", "-f", "ACTIVE,SSID", "device", "wifi"])
        if ok:
            for line in out.splitlines():
                parts = _nmcli_fields(line)
                if len(parts) >= 2 and parts[0] == "yes":
                    rows.append(f"Подключено к: {parts[1]}")
    else:
        # без NetworkManager показываем хотя бы то, что знает ядро
        dev = _wifi_device()
        state = _read(SYS / "class" / "net" / dev / "operstate") if dev else ""
        if dev:
            rows.append(f"Wi-Fi ({dev}): {'подключён' if state == 'up' else 'не подключён'}")
        # молчим: про отсутствие Wi-Fi скажет отдельная строка ниже, если
        # действительно ни одного интерфейса нет

    for dev in [d.name for d in (SYS / "class" / "net").glob("*") if d.name != "lo"]:
        state = _read(SYS / "class" / "net" / dev / "operstate")
        if state in ("up", "unknown"):
            ip = _run(["ip", "-4", "-br", "addr", "show", dev])[1]
            if ip:
                rows.append(f"Адрес {dev}: {ip.split()[2] if len(ip.split()) > 2 else ip}")

    if not _wifi_device():
        rows.append("Wi-Fi-адаптера не видно (без него — только кабель).")

    return Reply(bool(rows), "\n".join(rows) or "Сетевых устройств не найдено.")


def _state_ru(state: str) -> str:
    return {
        "connected": "подключено",
        "disconnected": "не подключено",
        "unavailable": "недоступно",
        "unmanaged": "не управляется",
    }.get(state, state)


def wifi_list() -> Reply:
    if not _have("nmcli"):
        return Reply(False, "Список сетей показывает NetworkManager, а программы "
                            "nmcli нет — похоже, SparkOS запущен не из образа, "
                            "а поверх другой системы.")
    ok, out = _run(["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY",
                    "device", "wifi", "list", "--rescan", "yes"], timeout=30)
    if not ok:
        return Reply(False, f"Не смог получить список сетей: {out}")

    seen: dict[str, tuple[int, str, bool]] = {}
    for line in out.splitlines():
        parts = _nmcli_fields(line)
        if len(parts) < 4:
            continue
        in_use, ssid, signal_, security = parts[0], parts[1], parts[-2], parts[-1]
        if not ssid:
            continue
        sig = int(signal_) if signal_.isdigit() else 0
        if ssid not in seen or sig > seen[ssid][0]:
            # nmcli отдаёт «yes» в новых версиях и «*» в старых
            seen[ssid] = (sig, security, in_use.strip() in ("yes", "*"))

    if not seen:
        return Reply(True, "Сетей не видно. Wi-Fi может быть выключен — "
                           "включить: action=wifi_on.")

    rows = []
    for ssid, (sig, sec, active) in sorted(seen.items(), key=lambda kv: -kv[1][0])[:15]:
        mark = " ← сейчас" if active else ""
        lock = " 🔒" if sec and sec != "--" else ""
        rows.append(f"  {sig:3}%  {ssid}{lock}{mark}")
    return Reply(True, "Доступные сети (сигнал):\n" + "\n".join(rows))


def wifi_on() -> Reply:
    return _wifi_switch("on")


def wifi_off() -> Reply:
    return _wifi_switch("off")


def _wifi_switch(state: str) -> Reply:
    if not _have("nmcli"):
        return Reply(False, "Без NetworkManager (nmcli) Wi-Fi не переключить.")
    ok, out = _run(["nmcli", "radio", "wifi", state])
    if not ok:
        return Reply(False, f"Не получилось: {out}")
    return Reply(True, "Wi-Fi включён." if state == "on" else "Wi-Fi выключен.")


def wifi_connect(ssid: str, password: str = "") -> Reply:
    """
    Подключиться к сети. Пароль передаётся отдельным аргументом списка,
    а не склеивается в строку — сломать кавычками нечего.
    """
    ssid = (ssid or "").strip()
    if not ssid:
        return Reply(False, "Не сказано, к какой сети подключаться (target = имя сети).")
    if not _have("nmcli"):
        return Reply(False, "Без NetworkManager (nmcli) подключиться нельзя.")

    cmd = ["nmcli", "device", "wifi", "connect", ssid]
    if password:
        cmd += ["password", password]
    ok, out = _run(cmd, timeout=60)
    if not ok:
        low = out.lower()
        if "secrets were required" in low or "no network with ssid" in low:
            return Reply(False, f"Не подключился к «{ssid}»: нужен пароль "
                                f"или сеть не найдена. Ответ системы: {out}")
        return Reply(False, f"Не подключился к «{ssid}»: {out}")
    return Reply(True, f"Подключено к «{ssid}».")


# ── звук ────────────────────────────────────────────────────────────────────
_SINK = "@DEFAULT_SINK@"


def volume_get() -> Reply:
    if _have("pactl"):
        ok, out = _run(["pactl", "get-sink-volume", _SINK])
        if ok:
            m = re.search(r"(\d+)%", out)
            mute = _run(["pactl", "get-sink-mute", _SINK])[1]
            if m:
                tail = " (выключен)" if "yes" in mute.lower() else ""
                return Reply(True, f"Громкость: {m.group(1)}%{tail}")
        return Reply(False, f"Не прочитал громкость: {out}")

    if _have("amixer"):
        ok, out = _run(["amixer", "get", "Master"])
        if ok:
            m = re.search(r"\[(\d+)%\]", out)
            if m:
                return Reply(True, f"Громкость: {m.group(1)}%")
        return Reply(False, f"Не прочитал громкость: {out}")

    return Reply(False, "Нет ни pactl, ни amixer — звуком управлять нечем.")


def volume_set(percent: int) -> Reply:
    percent = max(0, min(100, int(percent)))
    if _have("pactl"):
        ok, out = _run(["pactl", "set-sink-volume", _SINK, f"{percent}%"])
        return Reply(ok, f"Громкость: {percent}%." if ok else f"Не получилось: {out}")
    if _have("amixer"):
        ok, out = _run(["amixer", "set", "Master", f"{percent}%"])
        return Reply(ok, f"Громкость: {percent}%." if ok else f"Не получилось: {out}")
    return Reply(False, "Нет ни pactl, ни amixer — звуком управлять нечем.")


def volume_mute(mute: bool) -> Reply:
    if _have("pactl"):
        ok, out = _run(["pactl", "set-sink-mute", _SINK, "1" if mute else "0"])
    elif _have("amixer"):
        ok, out = _run(["amixer", "set", "Master", "mute" if mute else "unmute"])
    else:
        return Reply(False, "Нет ни pactl, ни amixer — звуком управлять нечем.")
    if not ok:
        return Reply(False, f"Не получилось: {out}")
    return Reply(True, "Звук выключен." if mute else "Звук включён.")


# ── яркость ─────────────────────────────────────────────────────────────────
# Порядок предпочтения датчиков подсветки. На многих ноутбуках их ДВА:
# intel_backlight (или amdgpu_bl0) — настоящий, и acpi_video0 — «общий»,
# который часто ничего не меняет. sorted() по имени выбрал бы acpi_video0
# первым (a < i), и человек крутил бы рычаг без эффекта.
_BACKLIGHT_PREFER = ("intel_backlight", "amdgpu_bl0", "amdgpu_bl1",
                     "nvidia_0", "radeon_bl0", "acpi_video1")


def _backlight_dir() -> Path | None:
    base = SYS / "class" / "backlight"
    if not base.is_dir():
        return None
    dirs = sorted(base.iterdir())
    if not dirs:
        return None
    for name in _BACKLIGHT_PREFER:
        for d in dirs:
            if d.name == name:
                return d
    return dirs[0]


def brightness_get() -> Reply:
    dev = _backlight_dir()
    if dev is None:
        return Reply(False, "Датчика яркости нет. Так бывает у стационарных "
                            "мониторов — яркость у них крутится кнопками на корпусе.")
    cur, mx = _num(dev / "brightness"), _num(dev / "max_brightness")
    if cur is None or not mx:
        return Reply(False, "Датчик яркости есть, но значение не читается.")
    return Reply(True, f"Яркость: {round(cur * 100 / mx)}% ({cur} из {mx})")


def brightness_set(percent: int) -> Reply:
    percent = max(1, min(100, int(percent)))   # 0 оставил бы экран чёрным
    dev = _backlight_dir()
    if dev is None:
        return Reply(False, "Датчика яркости нет — менять нечего.")
    mx = _num(dev / "max_brightness")
    if not mx:
        return Reply(False, "Датчик яркости не сообщает максимум.")
    raw = max(1, round(percent * mx / 100))
    try:
        (dev / "brightness").write_text(str(raw), encoding="utf-8")
    except PermissionError:
        return Reply(False, "Нет прав на изменение яркости. Обычно помогает "
                            "добавить пользователя в группу video: "
                            "sudo usermod -aG video spark, затем перезайти.")
    except OSError as e:
        return Reply(False, f"Не получилось записать яркость: {e}")
    return Reply(True, f"Яркость: {percent}%.")


def _power_error_ru(raw: str, action: str) -> str:
    """
    Перевести отказ systemd на человеческий.

    Английский «Access denied» ничего не говорит человеку, который пришёл
    в SparkOS именно за тем, чтобы не знать этих слов. Поэтому переводим
    причину и — главное — говорим, что делать.
    """
    low = (raw or "").lower()
    names = {"suspend": "уснуть", "reboot": "перезагрузиться", "poweroff": "выключиться"}

    if "access denied" in low or "not authorized" in low:
        return (f"Система не разрешила {names.get(action, action)}: у программы нет "
                f"такого права. Так бывает, когда SparkOS запущен не в обычной "
                f"сессии на экране ноутбука (например, из консоли или по SSH). "
                f"С экрана ноутбука это работает. Ответ системы: {raw}")
    if "sleep verb" in low or "not configured" in low:
        return (f"Эта машина не умеет {names.get(action, action)}: в ядре нет "
                f"поддержки сна (часто так в виртуалке или на старом железе без "
                f"настроенного swap). Выключение и перезагрузка при этом работают. "
                f"Ответ системы: {raw}")
    if "not found" in low or "no such" in low:
        return f"Система не нашла, чем {names.get(action, action)}: {raw}"
    return f"Система не смогла ({names.get(action, action)}): {raw or 'без объяснения'}"


# ── питание ─────────────────────────────────────────────────────────────────
def power_action(action: str) -> Reply:
    """
    suspend / reboot / poweroff.

    Это единственные действия, которые прерывают работу человека, поэтому
    все они требуют уровня «Хозяйничать» — проверка снаружи, в tools.py.
    """
    if action not in {"suspend", "reboot", "poweroff"}:
        return Reply(False, f"Неизвестное действие питания: {action}")
    try:
        result = admin_gate.run_root("system." + action, {}, timeout=30)
    except (admin_gate.AdminRequired, admin_gate.AdminError) as exc:
        return Reply(False, str(exc), {"denied": True})
    out = "\n".join(str(result.get(key) or "") for key in ("stdout", "stderr") if result.get(key))
    if not result.get("ok"):
        return Reply(False, _power_error_ru(out or str(result.get("error") or ""), action))
    names = {"suspend": "Ухожу в сон.", "reboot": "Перезагружаюсь.",
             "poweroff": "Выключаюсь."}
    return Reply(True, names[action])

# ── устройства и диски ──────────────────────────────────────────────────────
def storage_inventory() -> list[dict]:
    """Вернуть съёмные накопители и их точки монтирования.

    ``lsusb`` показывает сам USB-контроллер, но не говорит, где открывать
    флешку как файлы. Для этого нужен ``lsblk``: именно его mountpoint(s)
    видит проводник и именно туда должен смотреть импортёр моделей.
    Никаких попыток монтировать устройство здесь нет — только чтение.
    """
    rows: list[dict] = []
    if _have("lsblk"):
        ok, out = _run(["lsblk", "-J", "-o",
                        "NAME,PATH,TYPE,RM,TRAN,SIZE,FSTYPE,LABEL,MOUNTPOINTS,MOUNTPOINT"])
        if ok and out:
            try:
                raw = json.loads(out)
            except (TypeError, ValueError):
                raw = {}

            def mounts(item: dict) -> list[str]:
                value = item.get("mountpoints")
                if value is None:
                    value = item.get("mountpoint")
                if isinstance(value, list):
                    vals = value
                elif value:
                    vals = [value]
                else:
                    vals = []
                return [str(x).strip() for x in vals if x and str(x).strip()]

            def visit(item: dict, parent_transport: str = "") -> None:
                transport = str(item.get("tran") or parent_transport or "").lower()
                rm = str(item.get("rm") or "0") in {"1", "true", "yes"}
                points = mounts(item)
                # USB-раздел может не наследовать TRAN от диска в старых
                # util-linux — RM/TRAN всё равно оставляем в ответе.
                if rm or transport == "usb" or points and any(
                        x.startswith(("/media/", "/run/media/", "/mnt/"))
                        for x in points):
                    rows.append({
                        "name": str(item.get("name") or ""),
                        "path": str(item.get("path") or ""),
                        "type": str(item.get("type") or ""),
                        "transport": transport,
                        "removable": rm or transport == "usb",
                        "mountable": str(item.get("type") or "") == "part",
                        "size": str(item.get("size") or ""),
                        "fstype": str(item.get("fstype") or ""),
                        "label": str(item.get("label") or ""),
                        "mountpoints": points,
                    })
                for child in item.get("children") or []:
                    if isinstance(child, dict):
                        visit(child, transport)

            for item in raw.get("blockdevices") or []:
                if isinstance(item, dict):
                    visit(item)

    # fallback для минимальных образов без lsblk -J: не объявляем флешку
    # «отсутствующей», если она уже смонтирована стандартным desktop-путём.
    if not rows:
        seen: set[str] = set()
        for base in (Path("/media"), Path("/run/media"), Path("/mnt")):
            if not base.is_dir():
                continue
            try:
                candidates = [x for x in base.iterdir() if x.is_dir()]
            except OSError:
                continue
            for mount in candidates:
                try:
                    key = str(mount.resolve())
                except OSError:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                rows.append({"name": mount.name, "path": "", "type": "part", "transport": "",
                             "removable": True, "mountable": False, "size": "", "fstype": "",
                             "label": mount.name, "mountpoints": [key]})
    # lsblk может отдать один диск и несколько одинаковых mountpoint-строк.
    unique: list[dict] = []
    seen_keys: set[tuple[str, tuple[str, ...]]] = set()
    for row in rows:
        key = (row.get("path", ""), tuple(row.get("mountpoints") or []))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        unique.append(row)
    return unique


def mount_storage(device: str) -> Reply:
    """Подключить уже обнаруженный раздел без форматирования/разметки.

    Сначала предпочитаем udisksctl: он использует обычную политику рабочего
    стола и сам выбирает безопасную точку монтирования. Запасной путь —
    ``mount`` через sudo -n; парольный sudo никогда не запускаем.
    """
    dev = (device or "").strip()
    if not re.fullmatch(r"/dev/(sd[a-z][0-9]+|mmcblk[0-9]+p[0-9]+|nvme[0-9]+n[0-9]+p[0-9]+)", dev):
        return Reply(False, "Разрешено подключать только обычный раздел накопителя, например /dev/sdb1.")
    known = next((row for row in storage_inventory() if row.get("path") == dev), None)
    if known is None:
        return Reply(False, f"Раздел {dev} сейчас не обнаружен lsblk; ничего не подключаю.")
    if known.get("mountpoints"):
        return Reply(True, f"Уже подключён: {', '.join(known['mountpoints'])}", {"mountpoints": known["mountpoints"]})
    # Не пытаемся монтировать целый диск, swap и неизвестные контейнеры.
    if known.get("type") and known.get("type") != "part":
        return Reply(False, f"{dev} не является разделом данных (тип: {known.get('type')}). Выберите раздел, например /dev/sdb1.")
    try:
        result = admin_gate.run_root("storage.mount", {"device": dev}, timeout=60)
    except (admin_gate.AdminRequired, admin_gate.AdminError) as exc:
        return Reply(False, str(exc), {"denied": True})
    out = "\n".join(str(result.get(key) or "") for key in ("stdout", "stderr") if result.get(key))
    if result.get("ok"):
        return Reply(True, out or f"Раздел подключён: {dev}")
    return Reply(False, f"Не удалось подключить {dev}: " +
                 str(result.get("error") or out or "root helper отказал"))


def mount_storage_desktop(device: str) -> Reply:
    """Подключить съёмный раздел как обычный пользователь, без admin-токена.

    Это отдельный путь для кнопки в окне моделей. ``udisksctl`` сам проверяет
    права через polkit и выбирает безопасную точку монтирования. Root helper,
    sudo, форматирование и разметка здесь не участвуют. Агентский путь
    ``mount_storage`` и его admin-аутентификация остаются без изменений.
    """
    dev = (device or "").strip()
    if not re.fullmatch(r"/dev/(sd[a-z][0-9]+|mmcblk[0-9]+p[0-9]+|nvme[0-9]+n[0-9]+p[0-9]+)", dev):
        return Reply(False, "Разрешено подключать только обычный раздел накопителя, например /dev/sdb1.")
    known = next((row for row in storage_inventory() if row.get("path") == dev), None)
    if known is None:
        return Reply(False, f"Раздел {dev} сейчас не обнаружен lsblk; ничего не подключаю.")
    if known.get("mountpoints"):
        return Reply(True, f"Уже подключён: {', '.join(known['mountpoints'])}",
                     {"mountpoints": known["mountpoints"]})
    if known.get("type") and known.get("type") != "part":
        return Reply(False, f"{dev} не является разделом данных (тип: {known.get('type')}). Выберите раздел, например /dev/sdb1.")
    if not known.get("removable") and str(known.get("transport") or "").lower() != "usb":
        return Reply(False, "Разрешено подключать только съёмный или USB-раздел; форматирование и разметка запрещены.")
    if not _have("udisksctl"):
        return Reply(False, "Для подключения флешки не найден udisks2; безопасное пользовательское монтирование недоступно.")
    ok, out = _run(["udisksctl", "mount", "-b", dev, "--no-user-interaction"], timeout=60)
    if ok:
        return Reply(True, out or f"Раздел подключён: {dev}")
    return Reply(False, f"Не удалось подключить {dev}: {out or 'udisksctl отказал'}")


def storage_devices() -> Reply:
    """Человеческий ответ о флешках с точками монтирования."""
    rows = storage_inventory()
    if not rows:
        return Reply(False,
                     "Съёмные накопители не найдены или не смонтированы. "
                     "Подключите флешку и повторите проверку; если устройство "
                     "видно в BIOS, но здесь нет точки монтирования, откройте его "
                     "в проводнике или смонтируйте с подтверждением человека.")
    lines = [f"Съёмных накопителей/разделов: {len(rows)}"]
    for row in rows:
        label = row.get("label") or row.get("name") or "без имени"
        points = ", ".join(row.get("mountpoints") or []) or "не смонтирован"
        extra = ""
        if row.get("size"):
            extra += f"; {row['size']}"
        if row.get("fstype"):
            extra += f"; {row['fstype']}"
        lines.append(f"  {label}{extra} → {points}")
    return Reply(True, "\n".join(lines), {"devices": rows})


def usb_devices() -> Reply:
    lines: list[str] = []
    if _have("lsusb"):
        ok, out = _run(["lsusb"])
        if ok and out:
            usb_lines = out.splitlines()
            lines.append(f"USB-устройств (контроллеры): {len(usb_lines)}")
            lines.extend("  " + re.sub(r"^Bus \d+ Device \d+: ", "", ln)
                         for ln in usb_lines)
    else:
        # запасной путь: sysfs, без утилиты
        base = SYS / "bus" / "usb" / "devices"
        if base.is_dir():
            for dev in sorted(base.iterdir()):
                vendor = _read(dev / "manufacturer")
                product = _read(dev / "product")
                if product:
                    lines.append(f"  {vendor} {product}".strip())

    storage = storage_devices()
    if storage.ok:
        lines.extend(["", storage.text])
    if not lines:
        return Reply(False, "USB-шины и съёмные накопители не видны системе.")
    if not storage.ok:
        lines.extend(["", storage.text])
    return Reply(True, "\n".join(lines), {"storage": storage.meta.get("devices", [])})


def disks() -> Reply:
    if _have("lsblk"):
        ok, out = _run(["lsblk", "-o", "NAME,SIZE,FSTYPE,MOUNTPOINT", "-e", "7"])
        if ok and out:
            return Reply(True, "Разделы:\n" + "\n".join("  " + ln for ln in out.splitlines()))
    # запасной путь: свободное место по точкам монтирования
    rows = []
    for mount in ("/", str(Path.home())):
        try:
            st = os.statvfs(mount)
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        if total:
            rows.append(f"  {mount}: свободно {free / 1e9:.1f} ГБ из {total / 1e9:.1f} ГБ")
    return Reply(bool(rows), "\n".join(rows) or "Не смог прочитать диски.")


# ── видеокарты ───────────────────────────────────────────────────────────────
_GPU_VENDOR = {
    "0x1002": "AMD", "0x10de": "NVIDIA", "0x8086": "Intel",
    "0x102b": "Matrox", "0x1af4": "VirtIO", "0x1234": "QEMU",
}


def _pci_gpu_rows() -> list[dict]:
    """Найти ВСЕ GPU через sysfs, а не только первый lspci-результат."""
    base = SYS / "bus" / "pci" / "devices"
    if not base.is_dir():
        return []

    names: dict[str, str] = {}
    ok, out = _run(["lspci", "-D"])
    if ok:
        for line in out.splitlines():
            if not re.search(r"(?i)(vga compatible|3d controller|display controller)", line):
                continue
            fields = line.split(None, 1)
            if len(fields) != 2:
                continue
            tail = re.sub(r"(?i)^(vga compatible controller|3d controller|display controller):\s*", "", fields[1])
            names[fields[0]] = tail.strip()

    rows: list[dict] = []
    for dev in sorted(base.iterdir(), key=lambda x: x.name):
        cls = _read(dev / "class").lower()
        if not cls.startswith("0x03"):
            continue
        vid = _read(dev / "vendor").lower()
        vendor = _GPU_VENDOR.get(vid, vid or "неизвестный производитель")
        name = names.get(dev.name) or f"{vendor} graphics"
        try:
            driver = (dev / "driver").resolve().name
        except OSError:
            driver = ""
        drm = sorted(x.name for x in (dev / "drm").glob("card*")
                      if x.name.startswith("card"))
        discrete = vendor in ("AMD", "NVIDIA") or \
            (vendor == "Intel" and "arc" in name.lower())
        rows.append({
            "address": dev.name,
            "vendor": vendor,
            "name": name,
            "driver": driver or "не загружен",
            "discrete": bool(discrete),
            "boot_vga": _read(dev / "boot_vga") == "1",
            "drm": drm,
            "vram_total": _num(dev / "mem_info_vram_total"),
            "vram_used": _num(dev / "mem_info_vram_used"),
            "busy": _num(dev / "gpu_busy_percent"),
        })
    return rows


def gpu_inventory() -> list[dict]:
    """Инвентарь GPU для API, чата и движка моделей."""
    rows = _pci_gpu_rows()
    if rows:
        return rows
    # Последний шанс для систем, где /sys/bus/pci недоступен, но DRM есть.
    out = []
    for card in sorted((SYS / "class" / "drm").glob("card[0-9]")):
        dev = card / "device"
        vid = _read(dev / "vendor").lower()
        vendor = _GPU_VENDOR.get(vid, vid or "неизвестный производитель")
        out.append({
            "address": "", "vendor": vendor, "name": f"{vendor} graphics",
            "driver": "", "discrete": vendor in ("AMD", "NVIDIA"),
            "boot_vga": False, "drm": [card.name],
            "vram_total": _num(dev / "mem_info_vram_total"),
            "vram_used": _num(dev / "mem_info_vram_used"),
            "busy": _num(dev / "gpu_busy_percent"),
        })
    return out


def gpu_info() -> Reply:
    rows = gpu_inventory()
    if not rows:
        return Reply(False,
            "Видеоконтроллеры не найдены через PCI/DRM. Если карта включена "
            "в BIOS, но её здесь нет, прошивка или ядро её не передали системе.")
    dri = sorted(x.name for x in (Path("/dev/dri")).glob("*")) \
        if Path("/dev/dri").is_dir() else []
    lines = [f"Видеокарт найдено: {len(rows)}"]
    for i, row in enumerate(rows, 1):
        kind = "дискретная" if row["discrete"] else "встроенная/общая"
        primary = "; primary" if row["boot_vga"] else ""
        drm = ", ".join(row["drm"]) or "без DRM card"
        vram = ""
        if row.get("vram_total"):
            vram = f"; VRAM {_human(row['vram_total'])}"
        lines.append(f"  GPU {i}: {row['name']} [{row['vendor']}, {kind}{primary}] "
                     f"driver={row['driver']}; PCI={row['address']}; DRM={drm}{vram}")
    if dri:
        lines.append("  узлы /dev/dri: " + ", ".join(dri))
    lines.append("  Примечание: primary в BIOS выбирает вывод изображения, "
                 "но не должен скрывать дискретный PCI-адаптер.")
    return Reply(True, "\n".join(lines), {"gpus": rows})


def gpu_usage() -> Reply:
    """Текущая загрузка и VRAM; не врёт, если драйвер не отдаёт датчики."""
    rows = gpu_inventory()
    if not rows:
        return gpu_info()

    nvidia: list[list[str]] = []
    if _have("nvidia-smi"):
        ok, out = _run(["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                        "--format=csv,noheader,nounits"])
        if ok:
            nvidia = [[x.strip() for x in line.split(",")] for line in out.splitlines()]

    lines = []
    for i, row in enumerate(rows):
        busy = row.get("busy")
        used = row.get("vram_used")
        total = row.get("vram_total")
        if row["vendor"] == "NVIDIA" and i < len(nvidia) and len(nvidia[i]) >= 5:
            n = nvidia[i]
            lines.append(f"  {row['name']}: GPU {n[1]}%, VRAM {n[2]}/{n[3]} МБ, температура {n[4]} °C")
            continue
        parts = [f"  {row['name']}: driver={row['driver']}"]
        if busy is not None:
            parts.append(f"GPU {busy}%")
        if used is not None and total is not None:
            parts.append(f"VRAM {_human(used)} / {_human(total)}")
        if len(parts) == 1:
            parts.append("датчик загрузки не предоставлен драйвером")
        lines.append(", ".join(parts))
    return Reply(True, "\n".join(lines), {"gpus": rows})


# ── сводка ──────────────────────────────────────────────────────────────────
def status() -> Reply:
    """Всё сразу — то, о чём человек спрашивает словами «как дела у ноутбука»."""
    rows: list[str] = []
    for fn in (battery, network_status, gpu_usage, volume_get, brightness_get):
        try:
            r = fn()
        except Exception as e:  # noqa: BLE001 — сводка не должна падать
            rows.append(f"  ({getattr(fn, '__name__', '?')}: {e})")
            continue
        if r.ok:
            rows.extend("  " + ln for ln in r.text.splitlines())

    d = disks()
    if d.ok:
        rows.extend("  " + ln for ln in d.text.splitlines()[:4])

    return Reply(bool(rows), "\n".join(rows) or "Не смог прочитать состояние железа.")


# ── какой уровень нужен для каждого действия ────────────────────────────────
ACTION_LEVEL = {
    # только смотреть
    "status": "read", "battery": "read", "wifi_list": "read",
    "volume_get": "read", "brightness_get": "read",
    "usb": "read", "storage": "read", "disks": "read", "network": "read",
    "gpu_info": "read", "gpu_usage": "read",
    # менять настройки машины
    "wifi_on": "work", "wifi_off": "work", "wifi_connect": "work",
    "volume_set": "work", "mute": "work", "unmute": "work",
    "brightness_set": "work",
    # прервать работу человека
    "suspend": "admin", "reboot": "admin", "poweroff": "admin",
}

ACTIONS_HELP = (
    "status | battery | network | gpu_info | gpu_usage | wifi_list | wifi_on | wifi_off | "
    "wifi_connect (target=сеть, value=пароль) | volume_get | volume_set (value=0..100) | "
    "mute | unmute | brightness_get | brightness_set (value=1..100) | "
    "usb | storage | disks | suspend | reboot | poweroff"
)
