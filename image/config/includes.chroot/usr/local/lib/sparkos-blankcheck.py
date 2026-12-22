#!/usr/bin/env python3
"""SparkOS · «экран пустой?» — разбор снимка X11 (xwd) без сторонних библиотек.

Зачем это нужно
───────────────
На живом железе 02.12.2026 человек после установки увидел БЕЛОЕ окно с
курсором и ждал 5 минут. Со второй перезагрузки всё заработало. Такие
симптомы невозможно поймать «рассуждениями»: причина зависит от машины,
драйвера и момента старта. Поэтому сессия сама смотрит на ЭКРАН: если он
одноцветный (белое полотно, чёрный экран — без разницы), значит отрисовка
не состоялась, и окно надо перезапустить, а не оставлять человеку пустоту.

Как проверяем
─────────────
`xwd -root` отдаёт простой бинарный формат: 100-байтный заголовок, палитра
(если bpp ≤ 8) и пиксели. Никакого PIL в образе нет, поэтому разбираем
руками: берём каждый N-й пиксель и считаем, какая доля экрана одного цвета.
У нас тёмный интерфейс с градиентами и текстом — он НИКОГДА не одноцветный.

Коды выхода:
  0 — экран ПУСТОЙ (одноцветный ≥ 99.5% точек) → перезапустить браузер
  1 — на экране есть содержимое → всё хорошо
  2 — проверить не удалось (нет файла/непонятный формат) → не трогаем
"""
from __future__ import annotations

import struct
import sys
from collections import Counter

HEADER = 100          # 25 × u32 — фиксированный заголовок XWD
BLANK_SHARE = 0.995   # доля одного цвета, выше которой экран считаем пустым


def _rgb_from_mask(value: int, mask: int) -> int:
    """Вытащить компоненту цвета по маске и привести к 0..255."""
    if not mask:
        return 0
    shift = (mask & -mask).bit_length() - 1
    maxv = mask >> shift
    return int(((value & mask) >> shift) * 255 / maxv) if maxv else 0


def analyse(path: str) -> int:
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return 2
    if len(data) < HEADER:
        return 2

    (hdr, version, fmt, depth, w, h, xoff, border, unit, bitorder, pad,
     bpp, bpl, vclass, rmask, gmask, bmask, bits, cmap, ncol,
     ww, wh, wx, wy, wb) = struct.unpack(">25I", data[:HEADER])

    if w <= 0 or h <= 0 or bpl <= 0 or bpp <= 0:
        return 2
    if fmt != 2:            # ZPixmap; XYPixmap (1) в xwd -root не встречается
        return 2

    byte_order = ">" if border == 1 else "<"   # 1 = MSBFirst, 0 = LSBFirst
    data_off = hdr
    palette: list[tuple[int, int, int]] = []

    if bpp <= 8:
        if not ncol:
            return 2
        for i in range(ncol):
            base = data_off + i * 12
            if base + 12 > len(data):
                break
            _pix, r, g, b, _fl, _pd = struct.unpack(">IHHBB", data[base:base + 12])
            palette.append((r >> 8, g >> 8, b >> 8))
        data_off += ncol * 12
        if not palette:
            return 2

    step_x = max(1, w // 320)      # ~320 точек по ширине
    step_y = max(1, h // 200)      # и ~200 по высоте
    colours: Counter[tuple[int, int, int]] = Counter()
    total = 0

    for y in range(0, h, step_y):
        row = data_off + y * bpl
        if row + bpl > len(data):
            break
        for x in range(0, w, step_x):
            if bpp == 32:
                pos = row + x * 4
                if pos + 4 > len(data):
                    continue
                v = struct.unpack(byte_order + "I", data[pos:pos + 4])[0]
                colours[(_rgb_from_mask(v, rmask), _rgb_from_mask(v, gmask),
                         _rgb_from_mask(v, bmask))] += 1
                total += 1
            elif bpp == 24:
                pos = row + x * 3
                if pos + 3 > len(data):
                    continue
                raw = data[pos:pos + 3]
                v = int.from_bytes(raw, "little" if byte_order == "<" else "big")
                colours[(_rgb_from_mask(v, rmask), _rgb_from_mask(v, gmask),
                         _rgb_from_mask(v, bmask))] += 1
                total += 1
            elif bpp == 16:
                pos = row + x * 2
                if pos + 2 > len(data):
                    continue
                v = struct.unpack(byte_order + "H", data[pos:pos + 2])[0]
                colours[(_rgb_from_mask(v, rmask), _rgb_from_mask(v, gmask),
                         _rgb_from_mask(v, bmask))] += 1
                total += 1
            elif bpp == 8:
                pos = row + x
                if pos >= len(data):
                    continue
                idx = data[pos]
                colours[palette[idx] if idx < len(palette) else (0, 0, 0)] += 1
                total += 1
            else:
                return 2

    if total < 100:
        return 2

    top_colour, top_n = colours.most_common(1)[0]
    share = top_n / total
    # Диагностика в журнал сессии: видно, что именно увидел сторож.
    print(f"blankcheck: {w}x{h} bpp={bpp} цветов={len(colours)} "
          f"доля главного={share:.4f} цвет={top_colour}")
    return 0 if share >= BLANK_SHARE else 1


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: sparkos-blankcheck.py <screen.xwd>", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(analyse(sys.argv[1]))
