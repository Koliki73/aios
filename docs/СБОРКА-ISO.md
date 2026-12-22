# Сборка ISO SparkOS

## Сразу ответ: на чём можно собрать

| Ваша система | Можно? | Как |
|---|---|---|
| **Windows 10/11** | **Да**, через WSL 2 | `image\build-windows.bat` (двойной клик) |
| **Windows + Docker Desktop** | **Да** | `bash image/build-docker.sh` |
| **macOS** | **Да**, через Docker Desktop | `bash image/build-docker.sh` |
| **Linux (Debian/Ubuntu)** | **Да**, напрямую | `sudo bash image/build.sh` |
| **Вообще без установки** | **Да**, в облаке | GitHub Actions, `.github/workflows/build-iso.yml` |
| Android/планшет/iPad | Нет | нужен x86-64 ПК |

Нативно на Windows, без WSL и без Docker, собрать **нельзя**: `live-build`
монтирует loop-устройства, делает `mknod` и `chroot`. Windows этого не даёт.
Но WSL 2 — это настоящий Linux, и там всё работает.

---

## Что именно скачать

Скачайте единственный актуальный build kit: `sparkos-build-kit-v15-current.zip`.
Он включает исходники, конфигурацию образа, скрипты и офлайн Python wheels;
размер и SHA-256 сверяйте с `release/SHA256.txt`. В ZIP нет ISO и model weights.

Распакуйте архив и войдите в распакованную папку `sparkos`:

- Windows: правая кнопка → «Извлечь все».
- Linux/macOS: файловый архиватор или `unzip sparkos-build-kit-v15-current.zip`.

TAR и minimal-вариант сейчас не публикуются.

---

## Windows: через WSL 2 (рекомендую)

### 1. Установить WSL + Debian (один раз)

PowerShell **от имени администратора**:

```powershell
wsl --install -d Debian
```

Перезагрузиться. При первом запуске Debian попросит придумать логин и пароль
Linux — любые, они нужны только для сборки.

### 2. Собрать

Распакуйте архив и **дважды кликните** `image\build-windows.bat`.

Скрипт сам:
1. найдёт дистрибутив WSL (Debian или Ubuntu);
2. **скопирует проект внутрь Linux-файловой системы** — это критично:
   в `/mnt/c/...` сборка падает с `Cannot install into target mounted with noexec or nodev`;
3. поставит `live-build`, если его нет;
4. соберёт ISO и покажет прогресс;
5. **скопирует готовый `.iso` обратно** в папку рядом с `.bat`.

Результат: `live-image-amd64.iso` (~600 МБ) в корне проекта.

### Вручную, если скрипт не подошёл

```powershell
wsl -d Debian -u root
```

```bash
apt-get update && apt-get install -y live-build rsync
mkdir -p /root/sparkos-build && cd /root/sparkos-build
tar -xzf /mnt/c/Users/ВАШЕ_ИМЯ/Downloads/sparkos-build-kit.tar.gz
cd sparkos && bash image/build.sh
```

Забрать результат обратно в Windows:

```powershell
wsl -d Debian -u root cp /root/sparkos-build/sparkos/image/*.iso /mnt/c/Users/ВАШЕ_ИМЯ/Downloads/
```

### Если WSL ругается

| Ошибка | Причина | Решение |
|---|---|---|
| `Cannot install into target ... noexec or nodev` | сборка идёт в `/mnt/c/` | проект должен лежать в `~` внутри WSL (скрипт делает это сам) |
| `failed to setup loop device` | старый WSL | `wsl --update`, перезагрузка |
| `No space left on device` | мало места | нужно ~15 ГБ; `wsl --shutdown`, затем увеличить диск |
| `wsl` не найден | WSL не установлен | `wsl --install -d Debian` от администратора |
| Вместо установки печатается справка `wsl.exe` | WSL старой версии | `wsl --update`, затем `wsl --install -d Debian` |
| `Дистрибутив работает в WSL 1` | дистрибутив в режиме WSL 1 | скрипт переключает сам; вручную `wsl --set-version Ubuntu 2` |
| `0x80370102` / `Virtual Machine Platform` | выключена виртуализация | BIOS: Intel VT-x / AMD SVM; затем `dism ... VirtualMachinePlatform` |
| `Temporary failure resolving 'deb.debian.org'` | нет DNS внутри WSL | убрать `networkingMode=mirrored` из `%USERPROFILE%\.wslconfig`, `wsl --shutdown` |
| `Запустите от root` | запуск не от root | скрипт сам использует `-u root`; при ручном запуске — `sudo` |

Проверить состояние: `image\build-windows.bat -Diagnose` — покажет версию
Windows, включена ли виртуализация, версию WSL и список дистрибутивов.

---

## Docker: Windows (Docker Desktop) и macOS

```bash
bash image/build-docker.sh
```

Скрипт собирает окружение `debian:bookworm` с live-build, запускает сборку в
привилегированном контейнере (`--privileged` нужен для loop-устройств и chroot)
и копирует ISO в корень проекта.

Требуется Docker Desktop и ~15 ГБ в его виртуальном диске.

---

## Облако: GitHub Actions — ничего не устанавливать

Файл `.github/workflows/build-iso.yml` уже в проекте (он входит в архив).

1. Создайте репозиторий на GitHub (можно приватный), загрузите туда проект.
2. Вкладка **Actions** → «Сборка ISO» → **Run workflow**.
3. Через 30–50 минут: на странице запуска → **Artifacts** → `sparkos-iso.zip`.

Ничего не собирается на вашем ПК, Windows подойдёт любая. Артефакт хранится
30 дней; лимит GitHub — 2 ГБ на артефакт, наш ISO ~600 МБ проходит.

---

## Linux: напрямую

```bash
sudo apt update && sudo apt install live-build
sudo bash image/build.sh
```

Результат: `image/live-image-amd64.iso` (~600 МБ), 20–60 минут.

---

## Что внутри архива

```
sparkos/
  sparkos/            код системы (сервер, чат, мастер установки)
  web/                интерфейс: чат и мастер
  image/
    build.sh          сборка на Linux
    build-windows.ps1 / .bat   сборка на Windows через WSL 2
    build-docker.sh   сборка в Docker (Windows/macOS/Linux)
    Dockerfile.builder
    auto/config       параметры образа live-build
    config/           списки пакетов, хуки, файлы внутрь образа
    stage/seed/       рецепт 384 пакетов
  usb/stage/          README с предупреждением; WebUSB writer удалён
  tools/              служебные скрипты
  .github/workflows/  сборка в облаке
  docs/               эта инструкция
```

---

## После сборки: запись на флешку

**Windows:** [Rufus](https://rufus.ie) → выбрать `.iso` → выбрать флешку → **СТАРТ**.
Схема разметки: GPT, целевая система: UEFI (или MBR/BIOS для старых ПК).

> Важно: Rufus может предложить «ISO-режим». Выбирайте **запись образа**
> (dd-режим), а не распаковку файлов — иначе загрузка не заработает.

**WebUSB writer отключён и удалён из draft.** Для Linux/macOS используйте
только отдельно проверенный native tool на тестовом носителе; пример ниже
не заменяет проверку identity устройства и backup:

```bash
sudo dd if=live-image-amd64.iso of=/dev/sdX bs=4M status=progress oflag=sync
```

---

## Загрузка и установка

1. Вставить флешку, при включении нажать F12/F8/F2/Esc → выбрать USB.
2. Загрузить live-режим; `sparkos-session` сама откроет `/setup` (kernel flag
   `sparkos.install=1` больше не используется).
3. В мастере разблокировать отдельный admin token, выбрать диск, сверить
   model/size и ввести точно `ERASE AND INSTALL SPARKOS`.
4. После финального done-marker нажать отдельную кнопку reboot. Прямой
   `sudo sparkos-install` и терминальный `sparkos-install-ui` не используются.

---

## Проверка перед сборкой

```bash
python3 tools/verify_seed.py image/stage/seed   # все 384 пакета доступны
df -h .                                          # нужно ~15 ГБ
```

## Если сборка упала

Полный лог: `/tmp/sparkos-build.log` (в WSL и в контейнере — тот же путь).

```bash
grep -E '^E:' /tmp/sparkos-build.log | head -20
```

`image/build.sh` проверяет ключевые файлы **до** сборки и падает с понятной
ошибкой, если код или мастер записи не попали в образ.

| Строка в логе | Что делать |
|---|---|
| `E: Cannot install into target ... noexec or nodev` | собираете в `/mnt/c/` — перенесите проект в `~` |
| `E: failed to fetch` / `W: Failed to fetch` | нет сети или недоступен deb.debian.org |
| `E: No space left on device` | нужно ~15 ГБ свободно |
| `E: Unable to locate package` | устарел рецепт → `python3 tools/make_image_seed.py` |
| `lb: command not found` | `apt install live-build` |
| `failed to setup loop device` | Docker запущен без `--privileged`, либо старый WSL (`wsl --update`) |
