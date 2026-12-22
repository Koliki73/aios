#!/bin/bash
# ══════════════════════════════════════════════════════════════════════════════
#  SparkOS · setup.sh — «починить права и запустить»
#
#  Зачем это нужно:
#  бит исполнения (+x) — единственное свойство файла, которое НЕ переживает
#  перенос через Windows. Если вы распаковали zip Проводником, распаковали
#  его Python-ом или залили файлы на GitHub через веб-интерфейс — скрипты
#  станут обычными текстовыми файлами (644), и сборка остановится с
#  сообщением «потерял бит исполнения».
#
#  Запуск (в WSL, из папки, куда распакован архив):
#      bash setup.sh
#  или сразу со сборкой:
#      bash setup.sh --build
# ══════════════════════════════════════════════════════════════════════════════
set -uo pipefail

RED=$'\033[31m'; GRN=$'\033[32m'; YLW=$'\033[33m'; BLD=$'\033[1m'; RST=$'\033[0m'
ok()   { echo "  ${GRN}✓${RST} $*"; }
warn() { echo "  ${YLW}!${RST} $*"; }
bad()  { echo "  ${RED}✗${RST} $*"; }

# работаем из папки, где лежит этот скрипт — но если нас положили ВНУТРЬ
# распакованной папки sparkos, поднимаемся к ней
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -d "$HERE/sparkos/image" ]; then
  ROOT="$HERE/sparkos"          # архив распакован как есть: <куда>/sparkos
elif [ -d "$HERE/image" ]; then
  ROOT="$HERE"                  # мы уже внутри sparkos
else
  bad "не вижу папку image/ рядом с setup.sh — распакуйте архив заново"
  exit 1
fi

echo
echo "  ${BLD}SparkOS · проверяю права файлов${RST}"
echo "  папка проекта: $ROOT"
echo

FIXED=0
CRLF=0

# ── 1. выставить +x там, где он нужен ───────────────────────────────────────
while IFS= read -r -d '' f; do
  if [ ! -x "$f" ]; then
    chmod +x "$f" 2>/dev/null && { FIXED=$((FIXED+1)); warn "вернул +x: ${f#$ROOT/}"; }
  fi
done < <(find "$ROOT" -type f \( \
      -name "*.sh" -o -name "*.hook.chroot" -o -name "*.hook.binary" -o -name "*.ps1" \
      -o -path "*/usr/local/bin/sparkos-*" \
      -o -path "*/auto/config" \
    \) -print0 2>/dev/null)

# ── 1б. каталоги: без +x в папку нельзя войти вообще ────────────────────────
DIRFIX=0
while IFS= read -r -d '' d; do
  [ -x "$d" ] || { chmod u+x "$d" 2>/dev/null && DIRFIX=$((DIRFIX+1)); }
done < <(find "$ROOT" -type d -print0 2>/dev/null)
[ "$DIRFIX" -gt 0 ] && warn "вернул право входа в $DIRFIX папок"

# ── 2. убрать CRLF (файл с \r в конце строки не запускается) ────────────────
while IFS= read -r -d '' f; do
  if head -c 400 "$f" 2>/dev/null | grep -q $'\r'; then
    sed -i 's/\r$//' "$f" 2>/dev/null && { CRLF=$((CRLF+1)); warn "убрал CRLF: ${f#$ROOT/}"; }
  fi
done < <(find "$ROOT" -type f \( -name "*.sh" -o -name "*.hook.chroot" -o -name "*.hook.binary" \
      -o -path "*/usr/local/bin/sparkos-*" \) -print0 2>/dev/null)

[ "$FIXED" -eq 0 ] && ok "биты исполнения уже на месте"
[ "$CRLF" -eq 0 ] && ok "переводы строк в порядке (LF)"

# ── 3. итоговая проверка того, без чего сборка не пойдёт ────────────────────
echo
echo "  ${BLD}Проверяю ключевые файлы${RST}"
FAIL=0
for f in image/auto/config \
         image/build.sh \
         image/config/hooks/live/0100-sparkos.hook.chroot \
         image/config/includes.chroot/usr/local/bin/sparkos-session \
         image/config/includes.chroot/usr/local/bin/sparkos-oobe \
         image/config/includes.chroot/usr/local/bin/sparkos-doctor \
         image/config/includes.chroot/etc/X11/Xwrapper.config; do
  if [ ! -e "$ROOT/$f" ]; then
    # важно отличать «файла нет» от «в папку нельзя войти»
    # (на FAT/exFAT и после неудачной распаковки бывает и то, и другое)
    if [ -d "$ROOT/$(dirname "$f")" ] || [ -e "$ROOT/$(dirname "$f")" ]; then
      bad "$f — не читается (папка без права входа?)"
      echo "      Решение: chmod -R u+rwX \"$ROOT\""
    else
      bad "нет файла: $f"
    fi
    FAIL=1
  elif [ -x "$ROOT/$f" ] || [[ "$f" == *Xwrapper.config ]]; then
    ok "$f"
  else
    bad "$f — бит исполнения не выставляется (файловая система без прав?)"
    echo "      Признак: вы внутри /mnt/c (Windows-диск в WSL — там прав нет)."
    echo "      Решение: скопируйте папку в домашний каталог WSL:  cd ~"
    FAIL=1
  fi
done

# ── 4. есть ли чем собирать ─────────────────────────────────────────────────
echo
echo "  ${BLD}Проверяю окружение сборки${RST}"
if grep -qi microsoft /proc/version 2>/dev/null; then
  ok "это WSL"
else
  warn "это не WSL (Debian/Ubuntu напрямую тоже подойдёт)"
fi
for t in lb debootstrap xorriso mksquashfs; do
  command -v "$t" >/dev/null && ok "$t" || warn "$t не найден — его поставит build.sh"
done
command -v git >/dev/null && ok "git" || warn "git не найден"

echo
if [ "$FAIL" -ne 0 ]; then
  echo "  ${RED}Есть проблемы — см. выше.${RST}"
  exit 1
fi
echo "  ${GRN}Всё готово.${RST}"
echo

if [ "${1:-}" = "--build" ]; then
  echo "  ${BLD}Запускаю сборку ISO…${RST}"
  cd "$ROOT"
  exec sudo -E bash image/build.sh
else
  echo "  Дальше:"
  echo "    bash setup.sh --build          — сразу собрать ISO"
  echo "    (или) image/build-windows.bat  — то же из Проводника"
  echo
  echo "  Если WSL ещё не настроен — см. docs/БЕЗ-WSL.md и docs/СБОРКА-ISO.md"
  echo
fi
