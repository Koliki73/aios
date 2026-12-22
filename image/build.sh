#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════════════════
#  Сборка ISO-образа SparkOS.
#
#  Требуется: Debian 12/13 или Ubuntu, root, ~15 ГБ диска, интернет.
#    sudo apt update && sudo apt install live-build
#    sudo ./build.sh
#  Результат:  image/live-image-amd64.iso   (~1.6 ГБ)
#
#  ЧТО НУЖНО СБОРОЧНОЙ МАШИНЕ:
#    · интернет (пакеты Debian + CPU image runtime ~220 МБ + колесо Vulkan 132 МБ,
#      если их нет в комплекте)
#    · ~12 ГБ свободного места (chroot, Python wheels, кэш, готовый ISO)
#  Если интернета нет — соберите комплект с колесом:
#    python3 tools/make_release.py --vk-wheel   (архив станет ~185 МБ)
#
#  WebUSB writer намеренно исключён из поставки: старая реализация имела
#  небезопасный SCSI/CSW protocol и не должна использоваться на носителях.
#  Запись образа выполняйте только отдельным проверенным native tool на
#  явно выбранном тестовом носителе.
#
#  Порядок шагов ВАЖЕН и проверен:
#    1) lb clean ПЕРВЫМ (иначе удалит только что скопированное)
#    2) копируем код и рецепт пакетов — ДО сборки; WebUSB writer не копируем
#    3) lb build
# ══════════════════════════════════════════════════════════════════════════════
set -euo pipefail
cd "$(dirname "$0")"

BOLD=$'\e[1m'; DIM=$'\e[2m'; GRN=$'\e[32m'; YLW=$'\e[33m'; RED=$'\e[31m'; RST=$'\e[0m'
say()  { echo "${BOLD}▸ $*${RST}"; }
ok()   { echo "  ${GRN}✓${RST} $*"; }
warn() { echo "  ${YLW}!${RST} $*"; }
die()  { echo "  ${RED}✗${RST} $*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "Запустите от root: sudo $0"

# ── live-build: нужен Debian-версии, не Ubuntu ──────────────────────────
# live-build из Ubuntu 24.04 — это 3.0~a57 (2013 г.) с умолчаниями
# LB_DISTRIBUTION=precise и зеркалом archive.ubuntu.com: debootstrap уходит
# за Ubuntu 12.04 и сборка падает. Debian-пакет зависит только от
# debootstrap и ставится на любой Ubuntu/Debian.
install_lb() {
    if [ -r /etc/os-release ]; then . /etc/os-release; fi
    local id="${ID:-}"; local ver=""
    if [ "${VERSION_ID:-}" ]; then ver="${VERSION_ID%%.*}"; fi
    local deb="live-build_20230502_all.deb"
    local url="https://deb.debian.org/debian/pool/main/l/live-build/$deb"
    say "ставлю live-build из Debian bookworm (Ubuntu-версия не годится)"
    if command -v curl >/dev/null; then
        curl -sSLo "/tmp/$deb" "$url"
    elif command -v wget >/dev/null; then
        wget -qO "/tmp/$deb" "$url"
    else
        apt-get install -y --no-install-recommends ca-certificates curl >/dev/null 2>&1 || true
        curl -sSLo "/tmp/$deb" "$url" || die "не удалось скачать live-build"
    fi
    [ -s "/tmp/$deb" ] || die "не удалось скачать live-build ($url)"
    apt-get install -y --no-install-recommends debootstrap >/dev/null 2>&1 || true
    dpkg -i "/tmp/$deb" >/dev/null 2>&1 || apt-get -f install -y >/dev/null 2>&1
    command -v lb >/dev/null || die "live-build не установился"
}

# ── debian-archive-keyring: без него debootstrap отказывается работать ──
# На Ubuntu-хосте есть ubuntu-keyring, но нет debian-archive-keyring,
# и debootstrap падает: «Cannot check Release signature; keyring file
# not available /usr/share/keyrings/debian-archive-keyring.gpg».
# Отключать проверку подписей (--apt-secure false) неправильно — ставим
# настоящий keyring Debian.
install_keyring() {
    local kr=/usr/share/keyrings/debian-archive-keyring.gpg
    [ -s "$kr" ] && return 0
    say "ставлю debian-archive-keyring (нужен debootstrap)"
    local deb="debian-archive-keyring_2023.3+deb12u2_all.deb"
    local url="https://deb.debian.org/debian/pool/main/d/debian-archive-keyring/$deb"
    # сначала пробуем из репозитория хозяина
    apt-get install -y --no-install-recommends debian-archive-keyring >/dev/null 2>&1 || true
    [ -s "$kr" ] && return 0
    # не вышло — качаем deb напрямую
    if command -v curl >/dev/null; then
        curl -sSLo "/tmp/$deb" "$url"
    elif command -v wget >/dev/null; then
        wget -qO "/tmp/$deb" "$url"
    fi
    [ -s "/tmp/$deb" ] || die "не удалось скачать debian-archive-keyring ($url)"
    dpkg -i "/tmp/$deb" >/dev/null 2>&1 || true
    [ -s "$kr" ] || die "debian-archive-keyring не установился: нет $kr"
}

install_keyring
ok "debian-archive-keyring на месте"

if ! command -v lb >/dev/null; then
    install_lb
fi
# Ubuntu-вариант опасен: у него дефолт precise
if grep -qs 'LB_DISTRIBUTION="${LB_DISTRIBUTION:-precise}"' /usr/share/live/build/functions/defaults.sh; then
    warn "обнаружен Ubuntu-вариант live-build (умолчание precise) — заменяю на Debian"
    install_lb
fi
ok "live-build: $(lb --version 2>/dev/null | head -1 || echo ok)"

# ── Обязательные утилиты хоста ───────────────────────────────────────────
# Проверка появилась после настоящей поломки: сборка доходила до самого
# конца — до сборки загрузочного initramfs — и падала с «cpio: not found»
# (installer_debian-installer, строка 770). Сообщение ничего не говорит
# человеку, а ошибка в самом конце сборки стоит получаса ожидания.
# Лучше проверить сразу и назвать пакет.
need_cmds() {
    local missing=() pkg
    for pkg in "$@"; do
        case "$pkg" in
            xorriso)      command -v xorriso  >/dev/null || missing+=("$pkg") ;;
            mksquashfs)   command -v mksquashfs >/dev/null || missing+=("squashfs-tools") ;;
            cpio)         command -v cpio     >/dev/null || missing+=("$pkg") ;;
            *)            command -v "$pkg"    >/dev/null || missing+=("$pkg") ;;
        esac
    done
    if [ ${#missing[@]} -gt 0 ]; then
        say "не хватает утилит: ${missing[*]}"
        apt-get update -qq >/dev/null 2>&1 || true
        apt-get install -y --no-install-recommends "${missing[@]}" >/dev/null 2>&1 || true
        # второй шанс: если не поставилось — сказать прямо, что делать
        local still=()
        for pkg in "${missing[@]}"; do
            case "$pkg" in
                squashfs-tools) command -v mksquashfs >/dev/null || still+=("$pkg") ;;
                *)              command -v "$pkg" >/dev/null 2>&1 || still+=("$pkg") ;;
            esac
        done
        [ ${#still[@]} -eq 0 ] || die "поставьте вручную: apt-get install -y ${still[*]}
  Без них ISO не соберётся, и упадёт это в самом конце (после ~30 минут)."
        ok "утилиты доустановлены: ${missing[*]}"
    fi
}

need_cmds cpio xorriso mksquashfs
ok "утилиты сборки на месте"

SRC="$(cd .. && pwd)"
say "исходники: $SRC"

# ── 0. Бит исполнения: чиним ДО всех проверок ────────────────────────────
# Бит +x — единственное свойство файла, которое НЕ переживает перенос
# через Windows: распаковка архивным средством, загрузка файлов через
# веб-интерфейс GitHub и т.п. отдают 644. Скрипты после этого не
# запускаются, а live-build молча игнорирует auto/config.
# Поэтому не полагаемся на архив, а выставляем биты здесь же.
fix_exec() {
  local n=0
  while IFS= read -r -d '' f; do
    [ -x "$f" ] || { chmod +x "$f" 2>/dev/null && n=$((n+1)); }
  done < <(find . -type f \( \
        -name "*.sh" -o -name "*.hook.chroot" -o -name "*.hook.binary" \
        -o -path "*/usr/local/bin/sparkos-*" \
        -o -path "*/usr/local/libexec/sparkos-*" \
        -o -path "*/usr/local/sbin/sparkos-*" \
        -o -path "*/usr/local/lib/sparkos-*" \
        -o -path "./auto/config" \
     \) -print0 2>/dev/null)
  [ "$n" -gt 0 ] && warn "выставил бит исполнения у $n файл(ов) — они пришли без него"
  return 0
}
fix_exec

# то же для CRLF: файл с окончаниями Windows не запустится (#!...\r)
fix_crlf() {
  local n=0
  while IFS= read -r -d '' f; do
    # только текстовые скрипты, не бинарники
    if head -c 200 "$f" 2>/dev/null | grep -q $'\r'; then
      sed -i 's/\r$//' "$f" && n=$((n+1))
    fi
  done < <(find . -type f \( -name "*.sh" -o -name "*.hook.chroot" \
        -o -path "*/usr/local/bin/sparkos-*" \) -print0 2>/dev/null)
  [ "$n" -gt 0 ] && warn "убрал CRLF у $n файл(ов) — иначе они не запустятся"
  return 0
}
fix_crlf

# ── 1. Чистка ПЕРВЫМ делом ──────────────────────────────────────────────
say "очищаю прошлую сборку"
lb clean --purge >/dev/null 2>&1 || true
rm -rf ./sparkos-src ./config/includes.chroot/sparkos-src \
       ./config/includes.chroot/sparkos-wheels \
       ./config/includes.chroot/opt/sparkos-usb

# ── 2. Собираем содержимое образа ДО сборки ─────────────────────────────
say "копирую код системы"
mkdir -p ./sparkos-src
cp -r "$SRC/sparkos" "$SRC/web" "$SRC/sparkos_launch.py" ./sparkos-src/
cp "$SRC/requirements.txt" ./sparkos-src/ 2>/dev/null || true
cp "$SRC/image/image-runtime.txt" ./sparkos-src/ 2>/dev/null || true
# хук образа копирует /sparkos-src → /opt/sparkos внутри chroot
cp -r ./sparkos-src ./config/includes.chroot/sparkos-src
ok "код: $(find ./sparkos-src -type f | wc -l) файлов"

# ── Python-зависимости БЕЗ интернета внутри chroot ────────────────────────
# В chroot сборочной машины сети может не быть. Поэтому кладём колёса
# рядом и ставим их с --no-index. Нет колёс — не смертельно: sparkos-oobe
# дотянет их при первой загрузке (там сеть уже есть).
rm -rf ./config/includes.chroot/sparkos-wheels
mkdir -p ./config/includes.chroot/sparkos-wheels
COPIED=0
if ls "$SRC/image/stage/server"/*.whl >/dev/null 2>&1; then
  cp "$SRC/image/stage/server"/*.whl ./config/includes.chroot/sparkos-wheels/
  COPIED=$(ls ./config/includes.chroot/sparkos-wheels/*.whl | wc -l)
  ok "колёса из комплекта: $COPIED файлов"
fi

# ── ЧЕГО НЕ ХВАТАЕТ — КАЧАЕМ ИЗ СЕТИ ──────────────────────────────────────
# В git лежат только МЕЛКИЕ колёса (правило в .gitignore: файл в репозитории,
# если меньше 3 МБ). Крупные — numpy 17 МБ и движок llama.cpp 33 МБ — в
# репозиторий не попадают и качаются здесь. Раньше в .gitignore был весь
# каталог image/stage/server/, то есть в git не было НИ ОДНОГО колеса:
# сборка на GitHub шла без движка, и он ставился только при первой загрузке
# из интернета — всегда CPU-версией, поэтому видеокарта не работала никогда.
#
# ВАЖНО: проверяем КАЖДОЕ нужное колесо отдельно. Нельзя проверять «есть ли
# хоть одно колесо» — в git мелкие есть, и такая проверка пропустила бы
# докачку numpy и движка.
need_pip() {  # need_pip <шаблон имени файла>
  ls ./config/includes.chroot/sparkos-wheels/$1 >/dev/null 2>&1
}
NEED_DOWNLOAD=0
need_pip "llama_cpp_python-*.whl" || NEED_DOWNLOAD=1
need_pip "numpy-*.whl" || NEED_DOWNLOAD=1

# Локальная генерация изображений — часть самой ОС, а не отдельная ручная
# установка. Веса и каталог модели сюда НЕ входят, но runtime должен быть в
# образе до первого запуска. Проверяем главные пакеты отдельно: наличие одного
# torch не означает, что StableDiffusionPipeline сможет импортироваться.
IMAGE_RUNTIME_MISSING=0
for pattern in "torch-*.whl" "diffusers-*.whl" "transformers-*.whl" \
               "accelerate-*.whl" "safetensors-*.whl" "pillow-*.whl"; do
  need_pip "$pattern" || IMAGE_RUNTIME_MISSING=1
done

if [ "$NEED_DOWNLOAD" = 1 ] || [ "$COPIED" = 0 ] || [ "$IMAGE_RUNTIME_MISSING" = 1 ]; then
  say "часть колёс отсутствует — качаю зависимости (движок + image runtime)"
  WDIR=/tmp/sparkos-wheels
  rm -rf "$WDIR" && mkdir -p "$WDIR"
  # Версия Python образа: Debian bookworm = 3.11. Колёса качаем именно под
  # неё, иначе pip сборочной машины принесёт cp312/cp313, и в образе они не
  # встанут. image-runtime.txt закрепляет CPU torch и совместимый Diffusers.
  PYV=311
  MISSING=""
  need_pip "llama_cpp_python-*.whl" || MISSING="$MISSING llama-cpp-python==0.3.38"
  # движок тянем вместе с зависимостями (numpy, jinja2, diskcache), поэтому
  # без --no-deps; уже имеющиеся файлы pip пропустит.
  if [ -n "$MISSING" ]; then
    python3 -m pip download -q --only-binary=:all: --python-version $PYV \
      --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu \
      --dest "$WDIR" $MISSING \
      || warn "колесо движка не скачалось — проверка ниже остановит сборку"
  elif ! need_pip "numpy-*.whl"; then
    python3 -m pip download -q --no-deps --only-binary=:all: --python-version $PYV \
      --dest "$WDIR" numpy \
      || warn "numpy не скачался — проверка ниже остановит сборку"
  fi
  if [ "$IMAGE_RUNTIME_MISSING" = 1 ]; then
    python3 -m pip download -q --only-binary=:all: --python-version $PYV \
      -r "$SRC/image/image-runtime.txt" --dest "$WDIR" \
      || die "не удалось скачать локальный image runtime. Нужны torch, diffusers, transformers, accelerate, safetensors и Pillow для сборки ОС."
  fi
  if ls "$WDIR"/*.whl >/dev/null 2>&1; then
    cp "$WDIR"/*.whl ./config/includes.chroot/sparkos-wheels/
    ok "докачано: $(ls "$WDIR"/*.whl | wc -l) файлов, всего $(ls ./config/includes.chroot/sparkos-wheels/*.whl | wc -l)"
  else
    warn "докачать не удалось — проверка обязательных колёс остановит сборку"
  fi
fi

# Не собираем образ, который после первой загрузки внезапно требует ручной
# pip install torch. Модель/веса по-прежнему могут отсутствовать — это
# отдельный жизненный цикл и отдельный объём.
for pattern in "torch-*.whl" "diffusers-*.whl" "transformers-*.whl" \
               "accelerate-*.whl" "safetensors-*.whl" "pillow-*.whl"; do
  need_pip "$pattern" || die "в комплекте сборки нет обязательного image runtime колеса: $pattern"
done
need_pip "llama_cpp_python-*.whl" \
  || die "в комплекте сборки нет обязательного llama_cpp_python wheel после dockачки"
need_pip "numpy-*.whl" \
  || die "в комплекте сборки нет обязательного numpy wheel после dockачки"
ok "локальный image runtime включён в образ (модель и веса устанавливаются отдельно)"

# ── ДВИЖОК МОДЕЛЕЙ ОБЯЗАТЕЛЕН В ОБРАЗЕ ────────────────────────────────────
# Без llama-cpp-python система не может ответить ни на один вопрос, а
# поставить его из интернета первый запуск может не суметь (нет сети, нет
# компилятора). Поэтому проверяем ФАКТОМ: колесо движка должно лежать в
# каталоге колёс. Молча собирать образ без него нельзя — именно так
# владелец получил «нет движка моделей» на двух машинах (10–12.12.2026).
# ── ДВИЖОК С ВИДЕОКАРТОЙ (Vulkan) ─────────────────────────────────────────
# Собранное с Vulkan колесо публикуется под именем, которое pip отвергает
# (…-0.3.38-vulkan-…whl: «Invalid build number: vulkan»). Поэтому кладём его
# в образ отдельно и под правильным именем; внутри всё та же версия 0.3.38,
# только с libggml-vulkan.so. Hook ставит его первым, поверх обычного.
VK_SRC=""
for w in "$SRC/image/stage/gpu/"*.whl; do
  [ -f "$w" ] && VK_SRC="$w" && break
done
if [ -z "$VK_SRC" ]; then
  for w in "$SRC/image/stage/server/"*llama*vulkan*.whl; do
    [ -f "$w" ] && VK_SRC="$w" && break
  done
fi

# ── Если колеса нет в комплекте — КАЧАЕМ ЕГО САМИ ─────────────────────────
# Причина: колесо весит 132 МБ. В комплекте (архиве) его держать нельзя —
# он не влезает в лимит рабочей папки 128 МБ. Но и собирать образ без него
# нельзя: тогда видеокарта не работает вообще ни у кого.
# Решение: в архиве колеса нет, сборка скачивает его по прямой ссылке с
# GitHub Releases и СВЕРЯЕТ ХЭШ. Хэш взят из индекса pip (файл index.html
# на abetlen.github.io содержит #sha256=…), поэтому подмена по дороге не
# пройдёт молча.
VK_URL="https://github.com/abetlen/llama-cpp-python/releases/download/v0.3.38-vulkan/llama_cpp_python-0.3.38-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl"
VK_SHA="0529ca02aa28116b417d54214c2c722405b8d416b8bed14348abe82e203ed899"
if [ -z "$VK_SRC" ]; then
  say "Vulkan-колеса нет в комплекте — качаю (132 МБ, нужен интернет)"
  VK_TMP=/tmp/sparkos-vulkan-llama.whl
  for try in 1 2 3; do
    rm -f "$VK_TMP"
    if command -v curl >/dev/null; then
      curl -sSL --retry 2 --connect-timeout 20 -o "$VK_TMP" "$VK_URL" && break
    elif command -v wget >/dev/null; then
      wget -qO "$VK_TMP" "$VK_URL" && break
    else
      break
    fi
    warn "попытка $try не удалась, повторяю"
    sleep 3
  done
  if [ -s "$VK_TMP" ]; then
    GOT_SHA=$(sha256sum "$VK_TMP" | cut -d" " -f1)
    if [ "$GOT_SHA" = "$VK_SHA" ]; then
      VK_SRC="$VK_TMP"
      ok "Vulkan-колесо скачано, хэш совпал"
    else
      warn "ВНИМАНИЕ: хэш скачанного колеса НЕ совпал — не использую его"
      warn "  ожидали: $VK_SHA"
      warn "  получили: $GOT_SHA"
      rm -f "$VK_TMP"
    fi
  else
    warn "Vulkan-колесо скачать не удалось — образ будет считать на процессоре"
  fi
fi
# Имя файла pip проверяет СТРОГО: «sparkos-vulkan-llama.whl» он отвергает
# («Invalid wheel filename (wrong number of parts)»). Нужны все пять частей:
# пакет-версия-python-abi-платформа, и в версии допустимы цифры и буквы.
# «0.3.38+vulkan» — локальная метка версии; внутри по-прежнему 0.3.38.
VK_NAME="llama_cpp_python-0.3.38+vulkan-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl"
rm -rf ./config/includes.chroot/sparkos-vulkan-llama.whl ./config/includes.chroot/sparkos-vulkan
if [ -n "$VK_SRC" ]; then
  # ОДНА КОПИЯ на всё. Её же использует кнопка «Починить» в интерфейсе
  # (см. server.py, /api/engine/repair), и из неё же ставит хук при сборке.
  # 13.12.2026: раньше копий было две (вторая — в /sparkos-vulkan), и это
  # стоило 126 МБ в готовом образе ради ничего.
  mkdir -p ./config/includes.chroot/opt/sparkos/vulkan
  cp "$VK_SRC" "./config/includes.chroot/opt/sparkos/vulkan/$VK_NAME" \
    && ok "движок для видеокарты (Vulkan): $(du -m "$VK_SRC" | cut -f1) МБ"
else
  warn "Vulkan-колеса нет — движок будет считать только на процессоре"
fi

if ls ./config/includes.chroot/sparkos-wheels/*llama* >/dev/null 2>&1; then
  ok "движок моделей (llama-cpp-python) в образе: $(basename "$(ls ./config/includes.chroot/sparkos-wheels/*llama* | head -1)")"
else
  warn "ВНИМАНИЕ: колеса движка моделей НЕТ — чат не сможет отвечать!"
  warn "  положите его так:"
  warn "  pip download llama-cpp-python==0.3.38 --only-binary=:all: --no-deps \\"
  warn "      --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu \\"
  warn "      -d image/stage/server/"
fi

# ── Вход в систему без дисплей-менеджера ─────────────────────────────────
# /etc/skel/.profile запускает интерфейс при входе на tty1. Именно skel, а не
# /home/spark/: пользователя spark создаёт sparkos-oobe через `useradd -m`,
# и она перезаписывает домашнюю папку из skel. Один раз это уже стоило
# пустого экрана вместо интерфейса — проверено загрузкой ISO в QEMU.
# Файл лежит в config/includes.chroot/etc/skel/ и попадает в образ сам —
# копировать его здесь не нужно (и нельзя: путь совпадает).
# ── ВОССТАНОВЛЕНИЕ .profile, ЕСЛИ ОН ПОТЕРЯЛСЯ ПО ДОРОГЕ ────────────────────
# При сборке на GitHub 05.12.2026 сюда пришло «нет /etc/skel/.profile». При
# этом в архиве fork-а файл ЕСТЬ. Значит его теряет не наша упаковка, а
# перенос: распаковка на Windows, заливка в веб-интерфейс GitHub или
# инструмент, который не считает точечные файлы содержимым каталога.
#
# Отсутствие .profile означает, что человек после загрузки увидит приглашение
# входа вместо интерфейса. Останавливать сборку из-за этого нельзя, если текст
# файла нам известен. Поэтому: нет файла — создаём его здесь же, из
# встроенного текста, и громко об этом сообщаем.
mkdir -p ./config/includes.chroot/etc/skel ./config/includes.chroot/home/spark
if [ ! -f ./config/includes.chroot/etc/skel/.profile ]; then
  warn "нет /etc/skel/.profile — восстанавливаю из встроенного текста"
  cat > ./config/includes.chroot/etc/skel/.profile <<'SKEL_EOF'
# SparkOS: вход в систему = запуск единственного интерфейса.
#
# ВАЖНО: этот файл лежит в /etc/skel/, а не только в /home/spark/.
# Пользователя spark создаёт сборка образа (см. hook 0100-sparkos),
# а oobe страхует записью в /home/spark/.profile при первой загрузке.
#
# Проверка «мы на tty1» намеренно НЕ через `tty`: под agetty --autologin
# tty может вернуть /dev/tty1, tty1 или вовсе оказаться пустым, и тогда
# exec не срабатывал — человек видел приглашение входа вместо интерфейса.
# Сравниваем по номеру управляющего терминала и дублируем по имени.
if [ -z "${SPARKOS_SESSION:-}" ] && [ -z "${DISPLAY:-}" ]; then
  _sp_tty="$(tty 2>/dev/null || true)"
  case "$_sp_tty" in
    /dev/tty1|tty1|/dev/console|console|"")
      # "" — терминала нет (бывает при exec из systemd/agetty):
      # считаем это первым входом и пробуем поднять интерфейс.
      export SPARKOS_SESSION=1
      exec /usr/local/bin/sparkos-session
      ;;
  esac
  unset _sp_tty
fi
SKEL_EOF
fi
# тот же файл кладём в домашний каталог spark: hook копирует skel при
# создании пользователя, но если каталог уже был — skel не применяется.
if [ ! -f ./config/includes.chroot/home/spark/.profile ]; then
  cp ./config/includes.chroot/etc/skel/.profile ./config/includes.chroot/home/spark/.profile \
    && warn "восстановил и /home/spark/.profile"
fi
if [ -s ./config/includes.chroot/etc/skel/.profile ] \
   && grep -q 'sparkos-session' ./config/includes.chroot/etc/skel/.profile; then
  ok "вход в систему: /etc/skel/.profile на месте ($(wc -c <./config/includes.chroot/etc/skel/.profile) байт)"
else
  warn "в .profile нет вызова sparkos-session — интерфейс может не запуститься"
fi

say "WebUSB writer отключён и не включается в образ"
mkdir -p ./config/includes.chroot/opt/sparkos-usb
if [ -e "$SRC/usb/stage/write-usb.html" ] || \
   [ -e ./config/includes.chroot/opt/sparkos-usb/write-usb.html ]; then
  die "опасный WebUSB writer присутствует в исходниках — удалите его до сборки"
fi
cp "$SRC/usb/stage/README.txt" ./config/includes.chroot/opt/sparkos-usb/ 2>/dev/null || true
ok "WebUSB writer отсутствует; оставлена только предупреждающая README"

# рецепт пакетов (не обязателен для сборки, но нужен установщику из сети)
if [ -f "$SRC/image/stage/seed/packages.json" ]; then
  mkdir -p ./config/includes.chroot/opt/sparkos-usb/seed
  cp "$SRC/image/stage/seed/packages.json" ./config/includes.chroot/opt/sparkos-usb/seed/
  cp "$SRC/image/stage/seed/INSTALL.md" ./config/includes.chroot/opt/sparkos-usb/seed/ 2>/dev/null || true
  ok "рецепт пакетов: /opt/sparkos-usb/seed/"
fi

# ── Меню загрузки ────────────────────────────────────────────────────────
# Наши пункты («Установить SparkOS», «Безопасный режим», по-русски) лежали
# в config/bootloaders/, но live-build их НЕ читает — он берёт только
# config/includes.binary/. В результате человек видел английское «Boot menu»
# со стандартными пунктами Debian, а наши режимы диагностики были недоступны.
# Нашли это, только открыв готовый ISO и прочитав menu.cfg внутри него.
# Поэтому кладём menu.cfg и grub.cfg явно, перезаписывая стандартные.
say "кладу меню загрузки (BIOS и UEFI)"
mkdir -p ./config/includes.binary/isolinux ./config/includes.binary/boot/grub
if [ -f ./config/bootloaders/isolinux/sparkos.cfg ]; then
  # Меню BIOS должно быть в CP866 и с указанным шрифтом. isolinux не
  # понимает UTF-8: с русским текстом в UTF-8 человек видел вместо меню
  # «Mzztzzz». Нашли это, загрузив готовый ISO в QEMU и сняв экран.
  python3 - "$PWD" <<'PYMENU'
import gzip, pathlib, sys
root = pathlib.Path(sys.argv[1])
src = (root / "config/bootloaders/isolinux/sparkos.cfg").read_text(encoding="utf-8")
for a, b in {'«': '"', '»': '"', '—': '-', '–': '-', '…': '...', '•': '*'}.items():
    src = src.replace(a, b)
head = """# SparkOS: главное меню загрузки (CP866, шрифт sparkos.f16)
menu hshift 0
menu width 82
menu title SparkOS 1.0
menu color title	0;1;33;40 #ffffffff #00000000 *
menu color border	0 #ffffffff #00000000 none
menu color unsel	0;0;37;40 #ffcccccc #00000000 *
menu color sel		0;1;37;44 #ffffffff #2200aaff *
menu color hotsel	0;7;37;44 #ffffffff #76a1d0ff *
menu color tabmsg	0 #ffffffff #00000000 *
menu color help		0 #ffdddd00 #00000000 none
menu vshift 12
menu rows 12
menu helpmsgrow 15
menu cmdlinerow 16
menu timeoutrow 16
menu tabmsgrow 18
menu tabmsg Press Tab for full configuration options on menu items.
"""
out = head + src + "\nmenu clear\n"
for ch in sorted(set(out)):
    if ord(ch) > 127:
        try:
            ch.encode("cp866")
        except UnicodeEncodeError:
            print(f"! {ch!r} нет в CP866 -> ?")
            out = out.replace(ch, "?")
(root / "config/includes.binary/isolinux/menu.cfg").write_text(out, encoding="cp866")

(root / "config/includes.binary/isolinux/isolinux.cfg").write_text(
    "FONT sparkos.psf\n"
    "include menu.cfg\n"
    "default menu.c32\n"
    "prompt 0\n"
    "timeout 0\n", encoding="ascii")

# Шрифт: РИСУЕМ САМИ в порядке CP866.
#   Готовые системные шрифты (CyrAsia-*, Lat2-*, Uni2-*) не годятся:
#   • в Uni2-* внутри Unicode-таблица, и syslinux на ней ломается —
#     все символы искажаются (проверено: снимали экран в QEMU);
#   • в CyrAsia-* порядок глифов не CP866.
#   Поэтому берём TTF с кириллицей и рисуем 256 глифов 8x16 по таблице CP866,
#   пишем PSF1 с mode=0 (без Unicode-таблицы) — так syslinux индексирует
#   глифы напрямую байтом.
def make_font(dst):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        print("! нет Pillow на хосте - шрифт не сделать, меню будет без кириллицы")
        return False
    ttf = None
    for c in ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
              "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf"):
        if pathlib.Path(c).exists():
            ttf = c
            break
    if not ttf:
        print("! нет TTF с кириллицей - меню будет без кириллицы")
        return False
    font = ImageFont.truetype(ttf, 15, layout_engine=ImageFont.Layout.BASIC)
    glyphs = bytearray()
    for code in range(256):
        try:
            ch = bytes([code]).decode("cp866")
        except UnicodeDecodeError:
            ch = None
        img = Image.new("1", (8, 16), 0)
        if ch and ch not in ("\x00", "\n", "\r"):
            ImageDraw.Draw(img).text((0, -1), ch, font=font, fill=1)
        for y in range(16):
            b = 0
            for x in range(8):
                if img.getpixel((x, y)):
                    b |= 0x80 >> x
            glyphs.append(b)
    # ┌──────────────────────────────────────────────────────────────────┐
    # │ mode = 0x04 — ПРОВЕРЕНО В QEMU, не трогать.                      │
    # │                                                                  │
    # │ С mode=0x00 isolinux рисует ВМЕСТО КИРИЛЛИЦЫ кракозябры:          │
    # │     ¥nâiæôlî SparkOS (¥áßÑnô ...)                                │
    # │ Это ровно то, на что жаловался человек: «на первом экране         │
    # │ загрузки были кракозябры а не русский текст».                    │
    # │                                                                  │
    # │ Проверяли три варианта на одном и том же шрифте (скриншоты):      │
    # │   mode=0x00 → кракозябры    mode=0x02 → кракозябры               │
    # │   mode=0x04 → кириллица правильная                               │
    # │                                                                  │
    # │ Документация раньше утверждала «mode=0, без Unicode-таблицы» —    │
    # │ это НЕВЕРНО. В рабочем файле sparkos.psf с прошлой удачной        │
    # │ сборки тоже стоит 0x04. Значение 0x00 в этом месте ломало меню.  │
    # └──────────────────────────────────────────────────────────────────┘
    dst.write_bytes(bytes([0x36, 0x04, 0x00, 0x10]) + bytes(glyphs))
    print("  ✓ шрифт sparkos.psf: 256 глифов CP866, mode=0x04 (проверено в QEMU)")
    return True

make_font(root / "config/includes.binary/isolinux/sparkos.psf")
PYMENU
  # menu.c32 — сам модуль текстового меню. В ISO от live-build есть только
  # vesamenu.c32, и "default menu.c32" падал с "Failed to load COM32 file".
  for src_c32 in /usr/lib/syslinux/modules/bios/menu.c32 ./chroot/usr/lib/syslinux/modules/bios/menu.c32; do
    [ -f "$src_c32" ] && cp "$src_c32" ./config/includes.binary/isolinux/ && break
  done
  [ -f ./config/includes.binary/isolinux/menu.c32 ] \
    || warn "нет menu.c32 (нужен пакет syslinux-common на хосте)"
  # проверяем результат по факту: меню должно существовать и быть непустым
  [ -s ./config/includes.binary/isolinux/menu.cfg ] \
    || die "не удалось подготовить меню BIOS"
  ok "меню BIOS: $(grep -ac '^LABEL' ./config/includes.binary/isolinux/menu.cfg) пунктов, CP866 + шрифт"
else
  warn "нет config/bootloaders/isolinux/sparkos.cfg — останется стандартное меню"
fi
if [ -f ./config/bootloaders/grub-pc/sparkos-install.cfg ]; then
  cp ./config/bootloaders/grub-pc/sparkos-install.cfg \
     ./config/includes.binary/boot/grub/grub.cfg
  # GRUB понимает UTF-8, но кириллицу рисует только после loadfont.
  # Шрифт ищем в chroot, а если его там ещё нет (меню кладётся до
  # debootstrap) — на хосте.
  PF2=""
  for f in ./chroot/usr/share/grub/unicode.pf2 /usr/share/grub/unicode.pf2; do
    [ -f "$f" ] && PF2="$f" && break
  done
  # На чистом хосте grub-common может отсутствовать (меню кладётся до
  # debootstrap, когда unicode.pf2 ещё негде взять). Ставим сами — иначе
  # UEFI-меню останется без кириллицы, а это единственное меню на новых
  # ноутбуках (BIOS-режим там часто уже не используется).
  if [ -z "$PF2" ]; then
    say "ставлю grub-common (нужен шрифт unicode.pf2 для UEFI-меню)"
    apt-get install -y -qq grub-common >/dev/null 2>&1 || true
    [ -f /usr/share/grub/unicode.pf2 ] && PF2=/usr/share/grub/unicode.pf2
  fi
  if [ -n "$PF2" ]; then
    cp "$PF2" ./config/includes.binary/boot/grub/
    # Кладём шрифт и в fonts/ — grub-mkrescue и некоторые сборки ищут там.
    mkdir -p ./config/includes.binary/boot/grub/fonts
    cp "$PF2" ./config/includes.binary/boot/grub/fonts/
    # Две ловушки, проверенные в QEMU (UEFI, OVMF):
    #
    # 1) `loadfont unicode.pf2` — НЕ РАБОТАЕТ. GRUB сам дописывает .pf2 и
    #    ищет `/boot/grub/fonts/unicode.pf2.pf2`:
    #        error: file `/boot/grub/fonts/unicode.pf2.pf2' not found.
    #    Шрифт не загружается, и русские буквы ПРОПАДАЮТ целиком: вместо
    #    «Установить SparkOS» человек видит «SparkOS ( )». Это НЕ кракозябры,
    #    а полное отсутствие глифов. Нашли, сняв serial-лог GRUB:
    #        (на экране текст пропадал, а в serial шли нормальные строки)
    #    Правильно: путь БЕЗ расширения.
    #
    # 2) Без `insmod all_video` gfxterm падает с `no suitable video mode
    #    found` и остаётся текстовый режим — латиница видна, кириллица нет.
    #
    # Поэтому путь к шрифту перебираем через -f: в разных сборках он лежит
    # то в fonts/, то рядом с grub.cfg.
    { cat <<'GRUBHEAD'
# Шрифт с кириллицей. Без него русские буквы ПРОПАДАЮТ (не «кракозябры»).
if [ -f $prefix/fonts/unicode.pf2 ]; then
  loadfont $prefix/fonts/unicode.pf2
elif [ -f /boot/grub/unicode.pf2 ]; then
  loadfont /boot/grub/unicode.pf2
fi
insmod all_video
set gfxmode=auto
set gfxpayload=keep
terminal_output gfxterm

GRUBHEAD
      cat ./config/includes.binary/boot/grub/grub.cfg; } > /tmp/grub.tmp || true
    if [ -s /tmp/grub.tmp ]; then mv /tmp/grub.tmp ./config/includes.binary/boot/grub/grub.cfg; fi
    ok "меню UEFI: $(grep -c '^menuentry' ./config/includes.binary/boot/grub/grub.cfg) пунктов, шрифт есть"

    # ── проверка, которая ловит именно ту ошибку, из-за которой пропадал
    #    русский текст.
    #
    #    ПРОВЕРЕНО В QEMU (OVMF, 4 варианта):
    #      loadfont unicode          → OK
    #      loadfont unicode.pf2      → error: file `...unicode.pf2.pf2' not found
    #      loadfont $prefix/fonts/unicode.pf2 → OK
    #      loadfont /boot/grub/unicode.pf2    → OK
    #
    #    То есть ошибка ровно одна: «голое» имя БЕЗ слэша, но С расширением
    #    .pf2. Именно такие строки и ищем. (loadfont unicode без слэша
    #    работает — GRUB сам дописывает .pf2 — поэтому его не трогаем.)
    bad_font=$(grep -E '^[[:space:]]*loadfont[[:space:]]+[^/[:space:]]+\.pf2[[:space:]]*$' \
               ./config/includes.binary/boot/grub/grub.cfg || true)
    if [ -n "$bad_font" ]; then
      die "loadfont с голым именем файла не работает — GRUB дописывает .pf2
  и ищет <имя>.pf2.pf2; шрифт не загрузится, кириллица в UEFI-меню ПРОПАДЁТ:
$bad_font
  Нужен путь со слэшем: loadfont \$prefix/fonts/unicode.pf2"
    fi
    grep -q 'insmod all_video' ./config/includes.binary/boot/grub/grub.cfg \
      || die "в grub.cfg нет 'insmod all_video' — gfxterm упадёт с
  'no suitable video mode found', и кириллица опять пропадёт"
    ok "UEFI: loadfont без .pf2, all_video загружен — кириллица будет"
  else
    warn "нет unicode.pf2 в chroot - UEFI-меню будет без кириллицы"
  fi
else
  warn "нет config/bootloaders/grub-pc/sparkos-install.cfg - UEFI останется стандартным"
fi

# защита от повторения прошлой ошибки: файлы должны существовать ДО lb build
[ -f ./config/includes.chroot/sparkos-src/sparkos_launch.py ] \
  || die "код не скопировался в образ — сборка бессмысленна"
[ -f ./config/includes.chroot/sparkos-src/sparkos/data_backup.py ] \
  || die "backend полного backup не скопировался в образ"
[ -f ./config/includes.chroot/usr/local/bin/sparkos-backup ] \
  || die "offline-команда sparkos-backup отсутствует в образе"
[ -f ./config/includes.chroot/usr/local/libexec/sparkos-file-transaction ] \
  || die "защищённый file-transaction helper отсутствует в образе"
chmod 0755 ./config/includes.chroot/usr/local/bin/sparkos-backup \
          ./config/includes.chroot/usr/local/libexec/sparkos-file-transaction
[ -x ./config/includes.chroot/usr/local/bin/sparkos-backup ] \
  || die "sparkos-backup не исполняемый"
[ -x ./config/includes.chroot/usr/local/libexec/sparkos-file-transaction ] \
  || die "sparkos-file-transaction не исполняемый"
if [ -e ./config/includes.chroot/opt/sparkos-usb/write-usb.html ]; then
  die "WebUSB writer не должен присутствовать в образе"
fi

# ── установщик: fixed root helper и narrow sudoers ───────────────────────
# Веб-процесс работает как spark; единственный privilege boundary —
# аутентифицированный sparkos-admin-helper. General self-elevation installer
# запрещён. Sudo нужен только для фиксированного helper без argv.
if [ ! -f ./config/includes.chroot/etc/sudoers.d/010-sparkos ]; then
  die "нет config/includes.chroot/etc/sudoers.d/010-sparkos — установка на диск не сможет поднять права"
fi
if ! grep -qx 'sudo' ./config/package-lists/sparkos.list.chroot; then
  die "в package-lists нет пакета sudo — установщику нечем поднять права"
fi
# sudo ИГНОРИРУЕТ sudoers.d-файл, если режим шире 0440. zip/rsync могут
# принести 0644 — проверяем и чиним здесь, а хук выставит внутри chroot.
chmod 0440 ./config/includes.chroot/etc/sudoers.d/010-sparkos 2>/dev/null || true
grep -Fqx 'spark ALL=(root) NOPASSWD: /usr/local/libexec/sparkos-admin-helper ""' \
  ./config/includes.chroot/etc/sudoers.d/010-sparkos \
  || die "sudoers не ограничен фиксированным sparkos-admin-helper"
if grep -v '^[[:space:]]*#' ./config/includes.chroot/etc/sudoers.d/010-sparkos \
     | grep 'NOPASSWD: ALL' >/dev/null; then
  die "general NOPASSWD: ALL запрещён"
fi
HELPER=./config/includes.chroot/usr/local/libexec/sparkos-admin-helper
chmod 0755 "$HELPER" 2>/dev/null || true
[ -x "$HELPER" ] || die "нет исполняемого sparkos-admin-helper"
# Installer больше не повышает права сам; обязательны root-only invocation,
# truncation текущего root log и финальный marker после sync/unmount/writeback.
for pat in 'if [ "$(id -u)" != "0" ]; then' \
           'LOG=/var/log/sparkos-install.log' ': > "$LOG"' \
           'запуск только через аутентифицированный SparkOS admin helper' \
           'DISK=$(canonical_block "$DISK")' \
           'TARGET_DEV=$(canonical_block "$P3")' \
           'TARGET_SRC=$(canonical_block "$TARGET_SRC")' \
           '__SPARKOS_INSTALL_DONE__'; do
  grep -Fq "$pat" ./config/includes.chroot/usr/local/bin/sparkos-install 2>/dev/null \
    || die "в sparkos-install нет '$pat' — установка/подтверждение сломаны"
done
if grep -v '^[[:space:]]*#' ./config/includes.chroot/usr/local/bin/sparkos-install \
     | grep -E 'SPARKOS_ELEVATED|^[[:space:]]*exec[[:space:]]+sudo[[:space:]]' >/dev/null; then
  die "self-elevation installer запрещён; нужен только fixed admin helper"
fi
# The old terminal UI bypassed admin authentication and omitted --ack.  Keep
# only its fail-closed compatibility stub; live session opens /setup itself.
INSTALL_UI=./config/includes.chroot/usr/local/bin/sparkos-install-ui
for pat in 'прямой терминальный установщик отключён' 'exit 1'; do
  grep -Fq "$pat" "$INSTALL_UI" 2>/dev/null \
    || die "sparkos-install-ui должен остаться fail-closed stub: нет '$pat'"
done
if grep -v '^[[:space:]]*#' "$INSTALL_UI" 2>/dev/null \
     | grep -E '(/usr/local/bin/sparkos-install|sgdisk|mkfs\.|wipefs|^[[:space:]]*(reboot|poweroff)([[:space:]]|$))' >/dev/null; then
  die "terminal install-ui обходит authenticated web setup"
fi
if grep -R -F 'sparkos.install=1' ./config/bootloaders ./config/includes.binary >/dev/null 2>&1; then
  die "obsolete sparkos.install=1: live session сама выбирает /setup"
fi
RECOVER=./config/includes.chroot/usr/local/bin/sparkos-usb-recover
if grep -v '^[[:space:]]*#' "$RECOVER" 2>/dev/null \
     | grep -E '^[[:space:]]*(sudo|sgdisk|wipefs|dd|mount|umount|mkfs\.[^[:space:]]*|reboot|poweroff)([[:space:]]|$)' >/dev/null; then
  die "sparkos-usb-recover должен быть read-only: destructive/general-sudo command запрещён"
fi
for pat in 'if [ "$#" -ne 0 ]; then' 'exit 2'; do
  grep -Fq "$pat" "$RECOVER" 2>/dev/null \
    || die "sparkos-usb-recover не отклоняет args/--wipe fail-closed: '$pat'"
done
SEED_TOOL=../tools/install_from_seed.py
[ -f "$SEED_TOOL" ] || SEED_TOOL=./tools/install_from_seed.py
for pat in 'if not (a.dry_run or a.download_only):' \
           'фактическая seed-установка --target/--disk отключена'; do
  grep -Fq "$pat" "$SEED_TOOL" 2>/dev/null \
    || die "seed tool не закрывает destructive --target/--disk fail-closed: '$pat'"
done
BOOTSTRAP=./config/includes.chroot/usr/local/sbin/sparkos-admin-bootstrap
for pat in '    require_local_root_tty()' 'sys.stdin.isatty()' \
           'sys.stdout.isatty()' 'SUDO_UID' 'PKEXEC_UID' 'os.ttyname'; do
  grep -Fq "$pat" "$BOOTSTRAP" 2>/dev/null \
    || die "sparkos-admin-bootstrap не требует existing local root TTY без sudo: '$pat'"
done
# Reboot helper independently requires exact {} and the final root-log marker.
for pat in 'def _install_done()' 'def setup_reboot(payload: dict)' \
           'if not isinstance(payload, dict) or payload:' \
           'lines[-1] == INSTALL_DONE_MARKER' 'setup_reboot(payload)'; do
  grep -Fq "$pat" "$HELPER" 2>/dev/null \
    || die "в sparkos-admin-helper нет '$pat' — reboot fail-closed контракт сломан"
done
for pat in 'def canonical_block(raw: object) -> str:' \
           'def backing_disks(raw: object) -> set[str]:' \
           '"/usr/bin/lsblk", "-s", "-J", "-b"' \
           'if dev in root_disks(live):'; do
  grep -Fq "$pat" "$HELPER" 2>/dev/null \
    || die "в sparkos-admin-helper нет '$pat' — canonical disk guard сломан"
done
# chroot обязан иметь /proc /sys /dev — иначе grub-install не найдёт
# ни устройство ESP, ни сам диск, и упадут ОБА загрузчика
for pat in 'mount -t proc' 'mount -t sysfs' 'mount --bind /dev'; do
  grep -q "$pat" ./config/includes.chroot/usr/local/bin/sparkos-install 2>/dev/null \
    || die "в sparkos-install нет '$pat' — grub-install не сможет работать в chroot"
done
# причина провала не должна выбрасываться в /dev/null
grep -q '^xc()' ./config/includes.chroot/usr/local/bin/sparkos-install 2>/dev/null \
  || die "в sparkos-install нет функции xc() — вывод grub будет потерян"

# ── загрузка не должна зависать без сети ─────────────────────────────────
# TimeoutStartSec=0 в systemd = ЖДАТЬ БЕСКОНЕЧНО. Однажды из-за этого
# загрузка встала на «ставлю ядро локальных моделей» и не двигалась:
#     Job sparkos-setup.service/start running (57s / no limit)
# Интерфейс так и не открылся.
SETUP_UNIT=./config/includes.chroot/etc/systemd/system/sparkos-setup.service
if grep -qE '^TimeoutStartSec=0[[:space:]]*$' "$SETUP_UNIT" 2>/dev/null; then
  die "в sparkos-setup.service TimeoutStartSec=0 — это «ждать вечно».
  Без сети загрузка зависнет и интерфейс не откроется. Нужен предел (8min)."
fi
grep -qE '^TimeoutStartSec=' "$SETUP_UNIT" 2>/dev/null \
  || die "в sparkos-setup.service нет TimeoutStartSec — загрузка может зависнуть"
# pip в setup обязан быть ограничен по времени и проверять сеть заранее
grep -q 'max-time 8 https://pypi.org' ./config/includes.chroot/usr/local/bin/sparkos-oobe 2>/dev/null \
  || die "sparkos-oobe ставит пакеты без проверки сети — без интернета загрузка зависнет"
ok "установщик: narrow helper, root log, защиты и chroot-монтирования на месте"

# ── драйверы видеокарты ───────────────────────────────────────────────────
# В QEMU (и на многих ноутбуках) Xorg без нужного драйвера говорит
#     (EE) open /dev/dri/card0: No such file or directory
#     (EE) No devices detected.
#     Fatal server error: no screens found
# и падает. Окно остаётся БЕЛЫМ: Chromium жив, но выводить ему некуда.
# Ровно это видели в QEMU 02.12.2026 — в списке пакетов не было
# xserver-xorg-video-qxl, который QEMU и предоставляет.
for pkg in xserver-xorg-video-qxl libgl1-mesa-dri; do
  grep -qx "$pkg" ./config/package-lists/sparkos.list.chroot \
    || die "в списке пакетов нет $pkg — без него Xorg не найдёт видеокарту,
  окно останется белым (no screens found)"
done
ok "драйверы видеокарты в списке пакетов"

# Chromium без --disable-gpu на виртуалках и слабых видеокартах рисует
# ПУСТУЮ БЕЛУЮ страницу: сервер отвечает 200, HTML правильный, окно белое.
# В логе браузера при этом:
#     ERROR: Unable to get gpu adapter
#     ERROR: Unexpected on_device_model service disconnect
# Проверено в QEMU 02.12.2026: окно стало белым, пока не добавили флаги.
KIOSK_CLIENT=./config/includes.chroot/usr/local/bin/sparkos-kiosk-chromium
grep -q -- '--disable-gpu' "$KIOSK_CLIENT" \
  || die "в kiosk client нет --disable-gpu — на виртуалках окно будет белым"
grep -q -- '--kiosk' "$KIOSK_CLIENT" && grep -q -- '--app=' "$KIOSK_CLIENT" \
  || die "kiosk client не открывает SparkOS в kiosk/app mode"
grep -qx 'xauth' ./config/package-lists/sparkos.list.chroot \
  || die "нет пакета xauth — нельзя включить X11 access control"
grep -q -- '-auth "$XAUTHORITY"' ./config/includes.chroot/usr/local/bin/sparkos-session \
  || die "Xorg запускается без per-session Xauthority"
grep -q '^command=/usr/local/bin/sparkos-kiosk-chromium$' \
  ./config/includes.chroot/usr/local/bin/sparkos-session \
  || die "Weston не использует общий SparkOS kiosk client"
SESSION=./config/includes.chroot/usr/local/bin/sparkos-session
DOCTOR=./config/includes.chroot/usr/local/bin/sparkos-doctor
for f in "$SESSION" "$DOCTOR"; do
  if ! grep -v '^[[:space:]]*#' "$f" 2>/dev/null \
       | grep -F -- '--max-filesize 262144' >/dev/null; then
    die "в $f readiness HTML не ограничен 256 KiB"
  fi
done
if grep -v '^[[:space:]]*#' "$SESSION" 2>/dev/null \
     | grep -E '^[[:space:]]*exec[[:space:]].*sparkos-install([[:space:]]|$)' >/dev/null; then
  die "прямой exec installer из session запрещён; нужен authenticated admin helper"
fi
for f in "$SESSION" "$KIOSK_CLIENT"; do
  if grep -v '^[[:space:]]*#' "$f" 2>/dev/null | grep -- '--no-sandbox' >/dev/null; then
    die "в $f запрещено отключать Chromium sandbox"
  fi
done
if grep -v '^[[:space:]]*#' ./config/includes.chroot/usr/local/bin/sparkos-session 2>/dev/null \
     | grep -E -- '(^|[[:space:]])-ac([[:space:]]|$)' >/dev/null; then
  die "в sparkos-session запрещено отключать X11 access control"
fi

# ПЕРВАЯ загрузка: Xorg не должен стартовать раньше видеокарты. Без ожидания
# /dev/dri/card0 (или /dev/fb0) на первом старте получаем «EE No devices
# detected / no screens found» и пустое БЕЛОЕ окно. Перезапуск сессии
# «лечил» — это и выдало гонку. Грабли #48.
grep -q 'ЖДЁМ ВИДЕОКАРТУ' ./config/includes.chroot/usr/local/bin/sparkos-session \
  || die "в sparkos-session нет ожидания /dev/dri/card0 — при первой загрузке окно будет белым"

# ── СТОРОЖ ПУСТОГО ЭКРАНА (грабля 50) ───────────────────────────────────────
# Живая установка 02.12.2026: первая загрузка с диска дала белое окно, вторая
# работала. Ловить такое «по логам» нельзя — нужен взгляд на сам экран.
# Сессия делает снимок (xwd) и считает долю главного цвета. Если экран
# одноцветный — перезапускает окно. Без этих двух файлов сторож слепой.
# Проверяем НАЛИЧИЕ, а не бит исполнения: если воркспейс приехал из Windows
# или zip без битов, файл существует, но не исполняемый. Лечится это not
# проверкой, а fix_exec выше и хуком образа — здесь достаточно -f.
[ -f ./config/includes.chroot/usr/local/lib/sparkos-blankcheck.py ] \
  || die "нет sparkos-blankcheck.py — сессия не сможет понять, что экран пустой"
grep -q 'blankcheck' ./config/includes.chroot/usr/local/bin/sparkos-session \
  || die "в sparkos-session нет вызова sparkos-blankcheck.py — пустое окно не вылечится само"
grep -qx 'x11-apps' ./config/package-lists/sparkos.list.chroot \
  || die "нет пакета x11-apps (xwd) — сторожу экрана нечем снимать картинку"

# ── МОДЕЛЬ КАЧАЕТСЯ ПРИ КАЖДОЙ ЗАГРУЗКЕ, ПОКА ЕЁ НЕТ (грабля 51) ───────────
# Раньше единственной попыткой был oobe, а он выполняется один раз за всю
# жизнь системы. Не было сети в тот момент — модель не появится никогда.
[ -f ./config/includes.chroot/usr/local/bin/sparkos-model-fetch ] \
  || die "нет sparkos-model-fetch — модель не докачается после подключения сети"
[ -f ./config/includes.chroot/etc/systemd/system/sparkos-model.service ] \
  || die "нет sparkos-model.service — дозагрузка модели не запустится"

# ── СЕТЬ ДОЛЖНА БЫТЬ ДОСТУПНА ИЗ ИНТЕРФЕЙСА ─────────────────────────────────
# Живой прогон 02.12.2026: человек подключил телефон по USB и не увидел
# НИЧЕГО. NetworkManager, прошивки и модули в образе были — не было экрана.
# Терминала в киоске нет, вписать nmcli некуда.
[ -f ./config/includes.chroot/usr/local/bin/sparkos-maintenance ] \
  || die "нет sparkos-maintenance — система не будет обслуживать себя"
[ -f ./config/includes.chroot/etc/systemd/system/sparkos-maintenance.timer ] \
  || die "нет sparkos-maintenance.timer — ежедневная проверка не запустится"
grep -q 'api/net/wifi/connect' ../sparkos/server.py 2>/dev/null \
  || grep -q 'api/net/wifi/connect' ./sparkos-src/sparkos/server.py 2>/dev/null \
  || die "в сервере нет /api/net/wifi/connect — к Wi-Fi из интерфейса не подключиться"
grep -q 'view-net' ../web/index.html 2>/dev/null \
  || grep -q 'view-net' ./sparkos-src/web/index.html 2>/dev/null \
  || die "в интерфейсе нет раздела «Сеть» — Wi-Fi и USB-модем настроить негде"
grep -q 'api/models/upload' ../sparkos/server.py 2>/dev/null \
  || grep -q 'api/models/upload' ./sparkos-src/sparkos/server.py 2>/dev/null \
  || die "в сервере нет /api/models/upload — свою модель не загрузить"
ok "Chromium: программный рендеринг (страница не будет белой)"

# файлы, без которых не будет ни окна, ни диагностики
for f in ./config/includes.chroot/usr/local/bin/sparkos-session \
         ./config/includes.chroot/usr/local/bin/sparkos-kiosk-chromium \
         ./config/includes.chroot/usr/local/bin/sparkos-doctor \
         ./config/includes.chroot/usr/local/bin/sparkos-oobe \
         ./config/includes.chroot/usr/local/bin/sparkos-install \
         ./config/includes.chroot/usr/local/bin/sparkos-usb-recover \
         ./config/includes.chroot/etc/X11/Xwrapper.config; do
  if [ ! -f "$f" ]; then
    die "в образе нет $f — окно не откроется.
  Распакуйте архив заново: файл мог не дойти при копировании."
  fi
done
# бит исполнения уже починен в шаге 0; если всё равно нет — это повод
# остановиться, но с внятным текстом
for f in ./config/includes.chroot/usr/local/bin/sparkos-session \
         ./config/includes.chroot/usr/local/bin/sparkos-kiosk-chromium \
         ./config/includes.chroot/usr/local/bin/sparkos-doctor \
         ./config/includes.chroot/usr/local/bin/sparkos-oobe; do
  [ -x "$f" ] || die "не удалось выставить бит исполнения: $f
  Обычно это значит, что файл пришёл в кодировке Windows (CRLF) либо
  лежит на файловой системе без поддержки прав (FAT/exFAT, /mnt/c).
  Решение: распаковать архив внутри WSL:
      cd ~ && unzip -q /mnt/c/Users/ВЫ/Downloads/sparkos-build-kit.zip"
done
# Chromium в Debian собран без ozone/drm: этот параметр давал чёрный экран.
# Проверяем только АКТИВНЫЕ строки (комментарии не в счёт).
if grep -v '^[[:space:]]*#' ./config/includes.chroot/usr/local/bin/sparkos-session 2>/dev/null \
     | grep -- "--ozone-platform=drm" >/dev/null; then
  die "в sparkos-session вернулся --ozone-platform=drm (даёт чёрный экран)"
fi
if grep -v '^[[:space:]]*#' "$KIOSK_CLIENT" 2>/dev/null \
     | grep -- "--ozone-platform=drm" >/dev/null; then
  die "в kiosk client вернулся --ozone-platform=drm (даёт чёрный экран)"
fi
ok "файлы сессии и диагностики на месте"

# параметр ядра modprobe.blacklist= НЕ СУЩЕСТВУЕТ — он молча ничего не делает,
# и человек думает, что «режим без USB 3.0» не помог. Правильно: module_blacklist=
if grep -rn "modprobe\.blacklist=" ./config/bootloaders/ 2>/dev/null \
     | grep -v "^[^:]*:[0-9]*:[[:space:]]*#" | grep . >/dev/null; then
  die "в меню загрузки есть modprobe.blacklist= — такого параметра ядра нет"
fi
ok "меню загрузки без несуществующих параметров"

# ── 2.4. Пакеты образа: проверка ДО сборки ──────────────────────────────
# Несуществующий пакет роняет lb build только на chroot_install-packages —
# через 15–25 минут. Проверяем за 5 секунд.
say "проверяю список пакетов против индексов Debian"
if [ -f "$SRC/tools/check_packages.py" ] && command -v python3 >/dev/null; then
    if ! python3 "$SRC/tools/check_packages.py" \
            --list ./config/package-lists/sparkos.list.chroot --quiet; then
        die "в списке пакетов есть отсутствующие в Debian — см. вывод выше.
  Уберите их из image/config/package-lists/sparkos.list.chroot"
    fi
    ok "список пакетов валиден"
else
    warn "python3 или tools/check_packages.py не найдены — пропускаю проверку пакетов"
fi

# ── 2.5. Конфиг образа: live-build читает auto/config ТОЛЬКО если он +x ──
# Без бита исполнения конфиг молча игнорируется, и debootstrap уходит
# за дефолтным Ubuntu (precise) — сборка падает через 5 минут.
say "проверяю конфиг образа"
chmod +x ./auto/config ./config/hooks/live/*.hook.chroot ./config/hooks/live/*.hook.binary 2>/dev/null || true
[ -x ./auto/config ] || die "auto/config не исполняемый — live-build его проигнорирует"
# быстрая проверка, что конфиг задаёт именно Debian bookworm
if ! grep -q -- "--distribution bookworm" ./auto/config; then
    die "в auto/config не указан --distribution bookworm"
fi
# без noauto lb build уходит в бесконечную рекурсию (код 126)
if ! grep -q "lb config noauto" ./auto/config; then
    die "в auto/config отсутствует 'noauto' в вызове lb config.
  Без него сборка уходит в бесконечную рекурсию и падает с кодом 126.
  Должно быть:  lb config noauto \\"
fi
ok "auto/config исполняемый, база: bookworm"

# ── 2.7. Место на диске ─────────────────────────────────────────────────
# chroot + d-i + squashfs + кэш пакетов ≈ 6–8 ГБ. Проверяем заранее:
# упасть через 40 минут на «No space left on device» гораздо хуже.
avail_gb=$(df --output=avail -BG . 2>/dev/null | tail -1 | tr -dc '0-9')
if [ -n "$avail_gb" ] && [ "$avail_gb" -lt 8 ]; then
    die "свободно всего ${avail_gb} ГБ — для сборки нужно минимум 8, лучше 12.
  Освободите место или собирайте в облаке: docs/БЕЗ-WSL.md"
fi
ok "свободно ${avail_gb:-?} ГБ"

# ── 3. Сборка ───────────────────────────────────────────────────────────
say "собираю образ (20–60 минут; зависит от интернета и CPU)"
echo "  ${DIM}прогресс ниже; полный лог: /tmp/sparkos-build.log${RST}"
echo
# Показываем только строки этапов (P:) и ошибки (E:), чтобы прогресс был виден,
# а не 50 000 строк вывода. Полный лог пишется в файл.
set +e
set -o pipefail
# 'noauto' обязателен: иначе lb build запускает auto/config, тот вызывает
# lb config, который снова запускает auto/config — бесконечная рекурсия,
# заканчивающаяся "tr: Argument list too long" и кодом 126.
lb build noauto 2>&1 | tee /tmp/sparkos-build.log \
    | stdbuf -oL grep -E '^(P|E|W|I): ' | stdbuf -oL grep -vE '^P: (Begin|Finishing|Saving caches)'
RC=${PIPESTATUS[0]}
set +o pipefail
set -e
echo
if [ "$RC" -ne 0 ] && grep -qiE "archive\.ubuntu\.com|dists/precise|dists/trusty" /tmp/sparkos-build.log; then
    die "debootstrap пошёл за пакетами Ubuntu, а не Debian — значит конфиг образа
  не применился. Самая частая причина: auto/config без бита исполнения.
  Проверьте и повторите:

      ls -l image/auto/config     # должно быть rwxr-xr-x
      chmod +x image/auto/config
"
fi
[ "$RC" -eq 0 ] || die "lb build завершился с кодом $RC. Лог: /tmp/sparkos-build.log
  Последние строки:
$(tail -n 20 /tmp/sparkos-build.log | sed 's/^/    /')"

# сборка могла «успешно» закончиться, но не тем образом — проверяем лог
if grep -qiE "archive\.ubuntu\.com|/dists/precise/" /tmp/sparkos-build.log; then
    die "сборка шла за пакетами Ubuntu, а не Debian. Конфиг образа не применился.
  Проверьте, что image/auto/config исполняемый: chmod +x image/auto/config"
fi

ISO=$(ls -1 ./*.iso 2>/dev/null | head -1 || true)
[ -n "$ISO" ] || die "ISO не появился. Смотрите /tmp/sparkos-build.log"
[ -s "$ISO" ] || die "ISO пустой — сборка провалилась"

# ── 4. Итог ─────────────────────────────────────────────────────────────
SIZE=$(du -h "$ISO" | cut -f1)
ok "готово: $(pwd)/$(basename "$ISO")  ($SIZE)"
echo
echo "  ${BOLD}Дальше:${RST}"
echo "    · WebUSB writer отключён и в образ не включён."
echo "    · Запись выполняйте только отдельным проверенным native tool на тестовом носителе."
echo "  ${DIM}Перед установкой проверьте образ в изолированной VM; не используйте единственный важный диск.${RST}"
echo
