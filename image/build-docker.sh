#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════════════════
#  Сборка SparkOS в Docker — работает на Windows (Docker Desktop),
#  macOS и Linux. Не нужен WSL и не нужен root на вашей машине.
#
#  Запуск (из корня проекта):
#      bash image/build-docker.sh
#  Windows (PowerShell / cmd):
#      docker run ...  — см. одну команду ниже в README, либо Git Bash
#
#  Требуется: Docker Desktop (Win/mac) или docker (Linux), ~15 ГБ диска.
#
#  Почему --privileged: live-build монтирует loop-устройства, tmpfs и делает
#  chroot. Без привилегий падает на «failed to setup loop device».
# ══════════════════════════════════════════════════════════════════════════════
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
cd "$ROOT"

BOLD=$'\e[1m'; DIM=$'\e[2m'; GRN=$'\e[32m'; YLW=$'\e[33m'; RED=$'\e[31m'; RST=$'\e[0m'
say()  { echo "${BOLD}▸ $*${RST}"; }
ok()   { echo "  ${GRN}✓${RST} $*"; }
warn() { echo "  ${YLW}!${RST} $*"; }
die()  { echo "  ${RED}✗${RST} $*" >&2; exit 1; }

command -v docker >/dev/null || die "Docker не найден. Установите Docker Desktop: https://docker.com"

# Docker Desktop должен быть запущен
docker info >/dev/null 2>&1 || die "Docker не запущен (откройте Docker Desktop и повторите)."
ok "docker: $(docker --version | cut -d, -f1)"

IMG="sparkos-builder:bookworm"

if ! docker image inspect "$IMG" >/dev/null 2>&1; then
    say "собираю сборочное окружение (первый раз ~2 минуты, ~400 МБ)"
    docker build -f image/Dockerfile.builder -t "$IMG" . || die "не удалось собрать образ окружения"
fi
ok "окружение готово"

# Каталог сборки вне дерева проекта, но на быстром диске
BUILD_ROOT="$ROOT/.build-docker"
mkdir -p "$BUILD_ROOT"
chmod 777 "$BUILD_ROOT" 2>/dev/null || true

say "копирую проект в контейнерный каталог сборки"
rm -rf "$BUILD_ROOT/sparkos"
mkdir -p "$BUILD_ROOT/sparkos"
( cd "$ROOT" && tar -cf - \
    --exclude=.git --exclude=.venv --exclude=node_modules \
    --exclude=.build-docker --exclude=release --exclude='*.iso' . ) \
  | ( cd "$BUILD_ROOT/sparkos" && tar -xf - )
ok "скопировано: $(du -sh "$BUILD_ROOT/sparkos" | cut -f1)"

say "собираю ISO внутри контейнера (20–60 минут)"
docker run --rm --privileged \
    -v "$BUILD_ROOT/sparkos:/build" \
    -w /build \
    "$IMG" \
    bash -lc 'set -o pipefail; cd /build && bash image/build.sh 2>&1 | tee /build/.build.log | stdbuf -oL grep -E "^(P:|E:|▸|  ✓|  ✗|  !)" || true; exit ${PIPESTATUS[0]}' \
    || die "сборка упала. Лог: $BUILD_ROOT/sparkos/.build.log"

ISO=$(ls -1 "$BUILD_ROOT"/sparkos/image/*.iso 2>/dev/null | head -1 || true)
[ -n "$ISO" ] || die "ISO не появился (смотрите .build.log)"

# забираем наверх, к людям
mv -f "$ISO" "$ROOT/"
FINAL="$ROOT/$(basename "$ISO")"
SIZE=$(du -h "$FINAL" | cut -f1)
chmod 644 "$FINAL" 2>/dev/null || true

echo
ok "готово: $FINAL  ($SIZE)"
echo
echo "  ${BOLD}Дальше:${RST}"
echo "    · Windows: Rufus → выбрать этот .iso → СТАРТ   (https://rufus.ie)"
echo "    · WebUSB writer отключён и не включён в поставку; используйте проверенный native tool"
echo "    · Linux:    sudo dd if=$(basename "$FINAL") of=/dev/sdX bs=4M status=progress oflag=sync"
echo "  ${DIM}Можно удалить: rm -rf $BUILD_ROOT${RST}"
echo
