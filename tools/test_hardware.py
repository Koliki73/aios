#!/usr/bin/env python3
"""
Тест железа на ПОДДЕЛЬНОЙ /sys.

Настоящего ноутбука в песочнице нет: ни батареи, ни подсветки, ни Wi-Fi.
Поэтому создаём дерево, которое на ноутбук похоже, и проверяем разбор.

Что проверяется:
  1. батарея: процент, статус по-русски, время работы;
  2. яркость: чтение процентов и запись обратно в правильных единицах;
  3. сеть: поиск Wi-Fi по sysfs, а не по угадыванию имени;
  4. отказы: когда датчика нет — честный текст, а не выдуманное значение;
  5. безопасность аргументов: SSID с кавычками и точкой с запятой не
     превращается в команду.

    python3 tools/test_hardware.py
"""
from __future__ import annotations

import importlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

passed = failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {name}")
    else:
        failed += 1
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


def build_fake_sys(root: Path) -> None:
    """Дерево, как на обычном ноутбуке с Wi-Fi и батареей."""
    ps = root / "class" / "power_supply" / "BAT0"
    ps.mkdir(parents=True)
    (ps / "type").write_text("Battery\n")
    (ps / "capacity").write_text("73\n")
    (ps / "status").write_text("Discharging\n")
    (ps / "time_to_empty_now").write_text("7500\n")     # 2 ч 5 мин
    (ps / "power_now").write_text("8200000\n")          # 8.2 Вт

    bl = root / "class" / "backlight" / "intel_backlight"
    bl.mkdir(parents=True)
    (bl / "brightness").write_text("400\n")
    (bl / "max_brightness").write_text("1000\n")

    # на настоящих ноутбуках почти всегда ВТОРОЙ, «общий» датчик.
    # По алфавиту acpi_video0 идёт первым — и раньше выбирался он,
    # хотя яркость от него не меняется.
    acpi = root / "class" / "backlight" / "acpi_video0"
    acpi.mkdir(parents=True)
    (acpi / "brightness").write_text("100\n")
    (acpi / "max_brightness").write_text("100\n")

    net = root / "class" / "net"
    (net / "lo").mkdir(parents=True)
    (net / "wlan0" / "wireless").mkdir(parents=True)
    (net / "wlan0" / "operstate").write_text("up\n")
    (net / "eth0").mkdir(parents=True)
    (net / "eth0" / "operstate").write_text("down\n")


def empty_sys(root: Path) -> None:
    """Дерево стационарного ПК: ни батареи, ни подсветки, ни Wi-Fi."""
    (root / "class" / "power_supply").mkdir(parents=True)
    net = root / "class" / "net" / "eth0"
    net.mkdir(parents=True)
    (net / "operstate").write_text("up\n")



def uses_shell() -> bool:
    """
    Настоящая проверка: есть ли в hardware.py вызов subprocess с shell=True.

    Искать строку «shell=True» в тексте нельзя — она встречается в
    комментарии, который как раз объясняет, что так делать нельзя.
    """
    import ast
    src = (ROOT / "sparkos" / "hardware.py").read_text()
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            if kw.arg == "shell" and isinstance(kw.value, ast.Constant) \
                    and kw.value.value is True:
                return True
    return False


def load_module(sysfs: Path):
    """Перезагрузить hardware так, чтобы он смотрел в поддельную /sys."""
    os.environ["SPARKOS_SYSFS"] = str(sysfs)
    if "sparkos.hardware" in sys.modules:
        del sys.modules["sparkos.hardware"]
    return importlib.import_module("sparkos.hardware")


def make_fake_tools(tmp: Path, scripts: dict[str, str]) -> Path:
    """Положить поддельные программы в PATH — чтобы проверить разбор их вывода."""
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in scripts.items():
        f = bindir / name
        f.write_text("#!/bin/sh\n" + body + "\n")
        f.chmod(0o755)
    return bindir


NMCLI_SCRIPT = """
case "$*" in
  *"DEVICE,TYPE,STATE device") printf 'wlan0:wifi:connected\\neth0:ethernet:unavailable\\nlo:loopback:unmanaged\\n' ;;
  "radio wifi") echo "enabled" ;;
  *"ACTIVE,SSID device wifi") printf 'yes:Домашний_5G:87:WPA2\\n:Гость:40:WPA2\\n:--:15:\\n' ;;
  *"list"*) printf 'yes:Домашний\\:5G:87:WPA2\\n:Сосед:31:WPA2\\n' ;;
  *"connect"*) echo "Error: Connection activation failed." ; exit 1 ;;
  *) exit 0 ;;
esac
"""

PACTL_SCRIPT = """
case "$1 $2" in
  *get-sink-volume*) echo "Volume: front-left: 32768 /  50% / -18.06 dB" ;;
  *get-sink-mute*)   echo "Mute: no" ;;
  *) exit 0 ;;
esac
"""

AMIXER_SCRIPT = """
case "$1 $2" in
  *"get Master"*) echo "  Front Left: Playback 40 [62%] [-18.00dB] [on]" ;;
  *) exit 0 ;;
esac
"""


def test_with_programs(tmp: Path) -> None:
    """Разбор вывода nmcli/pactl — того, чего нет в контейнере, но есть в образе."""
    print("\n── поддельные программы (как в образе) ──")
    bindir = make_fake_tools(tmp, {
        "nmcli": NMCLI_SCRIPT,
        "pactl": PACTL_SCRIPT,
        "amixer": AMIXER_SCRIPT,
    })
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{bindir}:{old_path}"
    try:
        hw = load_module(Path(os.environ["SPARKOS_SYSFS"]))

        r = hw.network_status()
        check("nmcli: Wi-Fi подключено (по-русски)", "подключено" in r.text, r.text)
        check("nmcli: Ethernet недоступен", "недоступно" in r.text, r.text)
        check("nmcli: радио включено", "Радио Wi-Fi: включено" in r.text, r.text)

        r = hw.wifi_list()
        check("wifi_list читает список", r.ok, r.text)
        check("wifi_list помечает текущую сеть", "сейчас" in r.text, r.text)
        check("SSID с двоеточием не разорван на части",
              "Домашний:5G" in r.text, r.text)

        r = hw.volume_get()
        check("pactl: громкость 50%", "50%" in r.text, r.text)

        r = hw.wifi_connect("Сосед", "12345")
        check("wifi_connect: отказ системы передан честно",
              not r.ok and "activation failed" in r.text.lower(), r.text)

        r = hw.volume_set(65)
        check("volume_set через pactl", r.ok and "65" in r.text, r.text)
    finally:
        os.environ["PATH"] = old_path


def test_power(tmp: Path) -> None:
    """Power actions must cross the admin-helper boundary, never fake systemctl.

    The production path is admin-gated.  These tests mock only that boundary:
    helper success/error responses exercise translation, while AdminRequired
    proves that a locked session is a denial and not a successful power action.
    No real helper, systemctl, reboot, or poweroff is invoked.
    """
    print("\n── питание: admin/helper отказ не выдаётся за успех ──")
    hw = load_module(Path(os.environ["SPARKOS_SYSFS"]))
    original_run_root = hw.admin_gate.run_root
    calls = []

    def fake_run_root(action, payload=None, timeout=120):
        calls.append((action, payload, timeout))
        if action == "system.suspend":
            return {"ok": False,
                    "stdout": "Call to Suspend failed: Sleep verb 'suspend' is not configured",
                    "stderr": ""}
        if action == "system.reboot":
            return {"ok": False, "stdout": "Call to Reboot failed: Access denied", "stderr": ""}
        if action == "system.poweroff":
            return {"ok": True, "stdout": "", "stderr": ""}
        raise AssertionError("unexpected helper action: " + action)

    try:
        hw.admin_gate.run_root = fake_run_root
        r = hw.power_action("suspend")
        check("отказ helper сна не считается успехом", not r.ok, r.text)
        check("причина helper переведена по-русски", "не умеет уснуть" in r.text, r.text)
        check("сказано, что делать", "swap" in r.text or "виртуалке" in r.text, r.text)

        r = hw.power_action("reboot")
        check("отказ helper — не успех", not r.ok, r.text)
        check("нет прав — объяснено по-человечески", "нет такого права" in r.text, r.text)
        check("подсказано, откуда работает", "С экрана" in r.text, r.text)

        r = hw.power_action("poweroff")
        check("успешный helper — успех", r.ok, r.text)
        check("power action идёт через фиксированный helper",
              calls[-1][0] == "system.poweroff" and calls[-1][1] == {}, repr(calls[-1]))

        before = len(calls)
        r = hw.power_action("hibernate!")
        check("неизвестное действие отклонено", not r.ok, r.text)
        check("неизвестное действие не доходит до helper", len(calls) == before, repr(calls))

        def locked(_action, _payload=None, timeout=120):
            raise hw.admin_gate.AdminRequired("нужна разблокировка admin-режима")

        hw.admin_gate.run_root = locked
        r = hw.power_action("poweroff")
        check("locked admin — явный отказ", not r.ok and "разблокировка" in r.text, r.text)
        check("locked admin помечен как denied", r.meta.get("denied") is True, repr(r.meta))
    finally:
        hw.admin_gate.run_root = original_run_root

def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="sparkos-hw-"))
    try:
        full = tmp / "full"
        bare = tmp / "bare"
        build_fake_sys(full)
        empty_sys(bare)

        print("\n── ноутбук: всё на месте ──")
        hw = load_module(full)

        r = hw.battery()
        check("батарея прочитана", r.ok, r.text)
        check("процент верный", "73%" in r.text, r.text)
        check("статус по-русски", "разряжается" in r.text, r.text)
        check("время работы", "2 ч 5 мин" in r.text, r.text)
        check("потребление в ваттах", "8.2 Вт" in r.text, r.text)

        r = hw.brightness_get()
        check("яркость прочитана", r.ok, r.text)
        check("выбран настоящий датчик, а не acpi_video0",
              "400 из 1000" in r.text, r.text)
        check("яркость = 40%", "40%" in r.text, r.text)

        new_bl = load_module(full)
        r = new_bl.brightness_set(25)
        check("яркость записана", r.ok, r.text)
        raw = (full / "class" / "backlight" / "intel_backlight" / "brightness").read_text().strip()
        check("запись ушла в настоящий датчик (250 из 1000)", raw == "250", f"получилось {raw}")
        acpi_raw = (full / "class" / "backlight" / "acpi_video0" / "brightness").read_text().strip()
        check("ложный датчик не тронут", acpi_raw == "100", f"стало {acpi_raw}")

        r = new_bl.brightness_set(0)
        raw = (full / "class" / "backlight" / "intel_backlight" / "brightness").read_text().strip()
        check("0% не гасит экран в ноль", int(raw) >= 1, f"записалось {raw}")

        r = new_bl.wifi_list()
        check("без nmcli — честный отказ, а не пустой список",
              not r.ok and "nmcli" in r.text, r.text)

        r = new_bl.network_status()
        check("Wi-Fi найден по sysfs", "wlan0" in r.text, r.text)
        check("Wi-Fi подключён", "подключён" in r.text, r.text)

        print("\n── стационарный ПК: датчиков нет ──")
        hw2 = load_module(bare)

        r = hw2.battery()
        check("батареи нет — честно", not r.ok and "не бывает" in r.text, r.text)

        r = hw2.brightness_get()
        check("яркости нет — честно", not r.ok and "кнопками" in r.text, r.text)

        r = hw2.brightness_set(50)
        check("яркость некуда писать — отказ", not r.ok, r.text)

        r = hw2.network_status()
        check("Wi-Fi нет — сказано прямо", "Wi-Fi-адаптера не видно" in r.text, r.text)

        print("\n── безопасность аргументов ──")
        hw3 = load_module(full)
        # без nmcli подключение обязано отказать, но ГЛАВНОЕ — не выполнить ничего
        r = hw3.wifi_connect('Мой Wi-Fi"; rm -rf ~; echo "', "пароль")
        check("опасный SSID не выполняет команду",
              not r.ok and "nmcli" in r.text, r.text)
        r = hw3.wifi_connect("", "")
        check("пустой SSID отклонён до запуска команд", not r.ok, r.text)
        check("ни один вызов не идёт через оболочку (shell=True)",
              not uses_shell())

        test_with_programs(tmp)
        test_power(tmp)

        print("\n── сводка не падает ──")
        r = hw3.status()
        check("status() вернул текст", bool(r.text), r.text)

    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        os.environ.pop("SPARKOS_SYSFS", None)

    print(f"\n{'=' * 50}")
    print(f"  пройдено: {passed}   провалено: {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
