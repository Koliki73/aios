# Собрать ISO без WSL

Если WSL не даёт сеть (DNS не работает) — это не приговор. Ниже пять путей,
и два из них не требуют ни установки, ни админских прав.

---

## Вариант 1 — GitHub Actions (проще всего, ничего не ставить)

У вас уже есть архив с готовым workflow. Интернет нужен только в браузере.

1. Зарегистрируйтесь на [github.com](https://github.com) (бесплатно).
2. Создайте **приватный** репозиторий, например `sparkos`.
3. Загрузите туда **содержимое** папки `sparkos` (не саму папку):
   распакуйте `sparkos-build-kit.zip`, войдите в `sparkos\`, выделите всё
   (Ctrl+A) → перетащите в браузер на страницу репозитория → Commit.
   *Файлы `.github\workflows\build-iso.yml` должны попасть в репозиторий —
   именно они запускают сборку.*
4. Вкладка **Actions** → слева «Сборка ISO» → кнопка **Run workflow** → Run.
5. Через 30–50 минут на странице запуска внизу появится **Artifacts**:
   `sparkos-iso.zip` (внутри ~600 МБ `.iso`).

Сборка идёт на серверах GitHub — ваш компьютер, ваша Windows и ваш DNS
не участвуют вообще.

Лимиты: бесплатно, приватный репозиторий — 2000 минут в месяц,
одна сборка ~40 минут. Артефакт хранится 30 дней.

---

## Вариант 2 — виртуальная машина (VirtualBox или VMware)

Нужен уже установленный Debian/Ubuntu в VM. Если VM нет — поставьте
Debian в VirtualBox (30 минут, инструкция не нужна — там всё «Далее»).

Внутри VM:

```bash
sudo apt update && sudo apt install -y live-build rsync
# скопируйте архив в VM (общая папка или перетаскивание)
tar -xzf sparkos-build-kit.tar.gz && cd sparkos
sudo bash image/build.sh
```

ISO забрать из VM через общую папку.

---

## Вариант 3 — Docker Desktop

```powershell
bash image\build-docker.sh
```

Требует Docker Desktop (~500 МБ). В отличие от WSL, свой сетевой стек,
так что проблемы с DNS обычно не повторяются.

Если Docker тоже без сети — задайте DNS в настройках Docker Desktop:
**Settings → Resources → Network → DNS server → `1.1.1.1`**.

---

## Вариант 4 — Live-USB с Debian/Ubuntu (без установки)

1. Скачайте `debian-live-12-amd64-gnome.iso` (или Ubuntu) и запишите на флешку
   через [Rufus](https://rufus.ie).
2. Загрузитесь с флешки (F12/F8/F2 при включении).
3. Откройте терминал:

```bash
sudo apt update && sudo apt install -y live-build rsync
# архив — на второй флешке или в папке Загрузки после подключения диска
cd ~/Downloads && tar -xzf sparkos-build-kit.tar.gz
cd sparkos && sudo bash image/build.sh
```

4. Готовый ISO скопируйте на флешку или на диск.

Плюс: живая система уже умеет всё. Минус: 1,4 ГБ скачать и 2 ГБ ОЗУ.

---

## Вариант 5 — второй ПК с Linux

Любой ноутбук/ПК с Linux (даже старый, 4 ГБ ОЗУ):

```bash
sudo apt install live-build
tar -xzf sparkos-build-kit.tar.gz && cd sparkos
sudo bash image/build.sh
```

---

## А можно починить DNS в WSL?

Можно, и это стоит попробовать — 5 минут. Порядок:

```powershell
# 1. какой файл настоящий
notepad %USERPROFILE%\.wslconfig

# 2. убрать mirror-режим сети (он и ломает DNS):
#    вместо networkingMode=mirrored написать networkingMode=nat

# 3. применить
wsl --shutdown
```

Или автоматически:

```
image\build-windows.bat -NetFix
```

Проверка после:

```powershell
wsl -d Debian -u root -- ping -c1 1.1.1.1
wsl -d Debian -u root -- getent hosts deb.debian.org
```

| Результат | Что значит |
|---|---|
| оба работают | DNS починен, запускайте `build-windows.bat` |
| ping по IP работает, по имени нет | именно DNS — `.wslconfig` или `/etc/resolv.conf` |
| не работает даже ping по IP | в WSL не пробрасывается сеть: VPN, прокси или политики Windows. Собирайте через вариант 1 |

---

## Что нужно в любом варианте

| Требование | Значение |
|---|---|
| Диск | ~15 ГБ |
| Интернет | ~700 МБ трафика (пакеты Debian) |
| Время | 20–60 минут |
| Архитектура | x86-64 (обычный ПК) |

## После любой сборки — одно и то же

```powershell
# Windows: записать на флешку
# Rufus → выбрать .iso → флешка → СТАРТ (режим записи образа, не распаковки)
```

Потом загрузка с флешки → мастер «Далее → диск → Установить → Готово».
