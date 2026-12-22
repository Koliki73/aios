#!/usr/bin/env bash
# ════════════════════════════════════════════════════════════════════
#  SparkOS — установка на Linux / macOS
#  Ставит SparkOS как обычное приложение (ярлык в меню) и, по желанию,
#  как «настоящую ОС»: сессию без рабочего стола, которая сразу
#  открывает единственное окно — чат с локальным ИИ.
# ════════════════════════════════════════════════════════════════════
set -euo pipefail
cd "$(dirname "$0")/.."
SRC="$(pwd)"

BOLD=$'\e[1m'; DIM=$'\e[2m'; GRN=$'\e[32m'; YLW=$'\e[33m'; RED=$'\e[31m'; RST=$'\e[0m'
say()  { echo "${BOLD}▸ $*${RST}"; }
ok()   { echo "  ${GRN}✓${RST} $*"; }
warn() { echo "  ${YLW}!${RST} $*"; }
die()  { echo "  ${RED}✗${RST} $*" >&2; exit 1; }

echo
echo "  ${BOLD}✦ SparkOS${RST} — ИИ-операционная система ${DIM}(установка)${RST}"
echo "  ${DIM}чат · файлы · локальные модели — и ничего лишнего${RST}"
echo

# ── 1. Python ───────────────────────────────────────────────────────
PY="$(command -v python3 || true)"
[ -n "$PY" ] || die "Нужен Python 3.10+. Ubuntu/Debian: sudo apt install python3 python3-venv"
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' \
  || die "Нужен Python 3.10+ (у вас $("$PY" -V))"
ok "Python: $("$PY" -V)"

# ── 2. Способ установки ─────────────────────────────────────────────
MODE="${SPARKOS_MODE:-}"
if [ -z "$MODE" ]; then
  echo "  Как установить?"
  echo "    ${BOLD}1)${RST} Как приложение — ярлык «SparkOS» в меню, запуск в обычном окне ${DIM}(рекомендуется)${RST}"
  echo "    ${BOLD}2)${RST} Как приложение + ${BOLD}режим ОС${RST} — сессия на весь экран с одним окном чата"
  echo "       ${DIM}(выбор «SparkOS» на экране входа; рабочий стол остаётся на месте)${RST}"
  echo "    ${BOLD}3)${RST} Только ядро, без ярлыков (сервер: python -m sparkos.server)"
  read -rp "  Введите 1/2/3 [1]: " ans; MODE="${ans:-1}"
fi

BIN="$HOME/.local/bin"
APPS="$HOME/.local/share/applications"
APP_DIR="$HOME/.local/share/sparkos/app"
mkdir -p "$BIN" "$APPS" "$APP_DIR" "$HOME/.local/share/icons/hicolor/scalable/apps"

# ── 3. Код + виртуальное окружение ─────────────────────────────────
if [ "$MODE" != "3" ]; then
  say "Копирую SparkOS в $APP_DIR"
  rm -rf "$APP_DIR"; mkdir -p "$APP_DIR"
  cp -r "$SRC/sparkos" "$SRC/web" "$SRC/sparkos_launch.py" "$APP_DIR/"
  ok "Код на месте"
fi

VENV="$HOME/.local/share/sparkos/venv"
say "Готовлю окружение Python (один раз, ~1 мин)"
"$PY" -m venv "$VENV" 2>/dev/null || die "Не удалось создать venv. Debian/Ubuntu: sudo apt install python3-venv"
"$VENV/bin/pip" -q install --upgrade pip >/dev/null 2>&1 || true
"$VENV/bin/pip" -q install fastapi uvicorn websockets python-multipart requests pywebview pypdf \
  || die "Не удалось установить зависимости (нужен интернет)"
ok "Серверная часть установлена"

say "Ставлю runtime локальной генерации изображений (модель и веса отдельно)"
"$VENV/bin/pip" -q install -r "$SRC/image/image-runtime.txt" \
  || die "Не удалось установить image runtime: torch/diffusers/safetensors/Pillow"
ok "Image runtime установлен"

say "Собираю ядро локальных моделей llama.cpp (2–10 минут, один раз)"
if "$VENV/bin/pip" -q install llama-cpp-python; then
  ok "Ядро llama.cpp собрано"
else
  warn "Сборка с колёс не удалась — пробую готовое колесо (AVX2)…"
  "$VENV/bin/pip" -q install llama-cpp-python \
    --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu \
    && ok "Установлено готовое колесо" \
    || warn "llama.cpp не установлен. Позже: pip install llama-cpp-python (чат покажет подсказку)"
fi

# ── 4. Лаунчер и ярлык ─────────────────────────────────────────────
cat > "$BIN/sparkos" <<EOF
#!/usr/bin/env bash
exec "$VENV/bin/python" "$APP_DIR/sparkos_launch.py" "\$@"
EOF
chmod +x "$BIN/sparkos"
cp "$SRC/web/favicon.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/sparkos.svg"

cat > "$APPS/sparkos.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=SparkOS
GenericName=ИИ-операционная система
Comment=Чат с локальным искусственным интеллектом. Файлы, модели, никакой телеметрии.
Exec=$BIN/sparkos
Icon=sparkos
Terminal=false
Categories=Utility;Development;
Keywords=AI;LLM;chat;local;sparkos;
StartupWMClass=SparkOS
EOF
update-desktop-database "$APPS" >/dev/null 2>&1 || true
command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -q "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
ok "Ярлык «SparkOS» добавлен в меню приложений"

# ── 5. Режим ОС (опционально) ───────────────────────────────────────
if [ "$MODE" = "2" ]; then
  SESS="$HOME/.local/share/xsessions"; mkdir -p "$SESS"
  cat > "$SESS/sparkos.desktop" <<EOF
[Desktop Entry]
Name=SparkOS
Comment=Единственный интерфейс — чат с локальным ИИ
Exec=$BIN/sparkos --kiosk
Type=Application
DesktopNames=SparkOS
EOF
  ok "Сессия «SparkOS» добавлена на экран входа (logout → шестерёнка → SparkOS)"
  warn "Чтобы сессия работала, нужен минимальный X-сервер. На Ubuntu/Debian:"
  echo "      ${DIM}sudo apt install openbox xserver-xorg xinit${RST}"
fi

# ── 6. PATH ─────────────────────────────────────────────────────────
case ":$PATH:" in
  *":$BIN:"*) ;;
  *) warn "Добавьте в ~/.profile:  export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
esac

echo
echo "  ${GRN}${BOLD}Готово.${RST} Запуск:  ${BOLD}sparkos${RST}   (или ярлык из меню)"
echo "  ${DIM}Первый шаг: в окне откройте «Модели» и скачайте рекомендованную — дальше всё работает офлайн.${RST}"
echo
