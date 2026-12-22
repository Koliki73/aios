# SparkOS v15 — железо и результаты QEMU install/boot

Дата checkpoint: 27 ноября 2026.

## Зафиксированное покрытие драйверов в образе

Это аудит рецепта образа, а не заявление о проверке на физическом ноутбуке.

### База ядра и прошивки

- `linux-image-amd64` — обычное Debian-ядро amd64.
- `firmware-linux-free` и `firmware-linux-nonfree`.
- Явно включены `firmware-amd-graphics`, `firmware-iwlwifi`,
  `firmware-realtek`, `firmware-atheros`, `firmware-brcm80211`.
- В build config включены Debian areas `main contrib non-free non-free-firmware`
  и `--firmware-binary true`, `--firmware-chroot true`.
- MediaTek не указан отдельным пакетом, потому что такого имени нет в Debian
  bookworm; ожидаемый fallback — `firmware-misc-nonfree` через общий non-free
  firmware набор.

### Графика и Vulkan

- Xorg: `xserver-xorg`, `xserver-xorg-core`, `xserver-xorg-video-amdgpu`,
  `xserver-xorg-video-intel`, `xserver-xorg-video-nouveau`, `fbdev`, `vesa`.
- Виртуальные адаптеры QEMU/VMware: `qxl`, `vmware`, `cirrus`.
- Vulkan: `libvulkan1` и `mesa-vulkan-drivers` — Mesa RADV для AMD, ANV для
  Intel и software lavapipe как fallback.
- `llama.cpp` включается отдельным Vulkan wheel; CPU path остаётся fallback.
- Проприетарный NVIDIA driver, CUDA и `nvidia-smi` в базовый образ не входят.
  Для NVIDIA сейчас заявляется только nouveau/Mesa-совместимость, а не CUDA.

### Сеть и USB

- `network-manager`, `wpasupplicant`, `iw`, `iproute2`, ping/curl.
- `udisks2`, `exfatprogs`, `ntfs-3g`, `usbutils`, `udev`, `kmod`.
- Ethernet и Wi-Fi покрыты через NetworkManager; USB storage монтируется через
  `udisksctl` только для конкретного раздела.
- USB-tethering зависит от kernel-модулей/конкретного телефона и ещё не
  проверен на физическом устройстве.

### Звук и периферия

- ALSA: `alsa-utils`.
- Пользовательский звук: `pulseaudio`.
- Камеры, Bluetooth, принтеры и полноценный Device Bus пока не являются
  закрытым acceptance criterion; их нужно проверять/добавлять отдельно.

## Результат QEMU P0 — установка и disk-only boot пройдены

Для sandbox-теста был собран временный ISO (после проверки удалён, не release
artifact): `/var/tmp/sparkos-install-test.iso`, SHA-256
`87c7dc76b2f008ab01e04ebd72290d6f23e6965ff9995b8af0f2d0c50defc4cf`.
Единственный target был временным qcow2 вне workspace:
`/var/tmp/sparkos-install-target.qcow2`, 16 GiB virtual, показан установщику как
`/dev/vda · 16G`. Других writable disks в установщике не было.

Установщик завершился с кодом 0 и показал экран «Готово». После остановки
первой VM `qemu-img check` подтвердил qcow2 без ошибок (`corrupt: false`),
virtual 16 GiB, файл 5.1 GiB, SHA-256 до первого boot
`fa835cedbd9f726430842db83a0361211a1a7742868846946f2f98035ca7b6c8`.
Отдельная QEMU VM загрузила **только этот диск**, без CD-ROM/ISO и без сети:
SeaBIOS загрузился с hard disk, GRUB стартовал; затем появился полноценный
SparkOS чат («Привет. Я Spark»). В UI модель отмечена как «не скачана» — это
ожидаемо и соответствует разделению runtime в ОС / модели отдельно.

После первого disk-only boot выполнен гостевой ACPI powerdown. QEMU завершился
кодом 0; повторный `qemu-img check` тоже без ошибок. Итоговый target file
5,481,234,432 bytes, SHA-256
`94046916a059f80c19af596677bc685c65408697a846ad6386b094cc48932d90`.
Все QEMU шаги выполнялись на TCG (`/dev/kvm` нет), `-cpu max`, 2 vCPU,
2.5 GiB guest RAM, `-nic none`; реальное физическое железо не тестировалось.

## Результаты acceptance criteria

- [x] ISO собран и checksum зафиксирован.
- [x] Runtime импортируется внутри target chroot.
- [x] QEMU доходит до установочного интерфейса и видит target disk.
- [x] SparkOS установлена на временный второй виртуальный диск.
- [x] Установленный qcow2 загружается без ISO/CD-ROM до основного чата.
- [ ] Физический ноутбук: USB/Wi-Fi/USB-tethering/GPU/экран/звук и устройство.

Временные ISO, qcow2 и swap после теста удалены; скриншоты доказательства
сохранены в `docs/DOCS/qemu-evidence/`. Release ZIP пересобран с wheels и
документацией, проверен `unzip -t`; его размер и SHA-256 записаны во внешнем
`release/SHA256.txt`. В ZIP не включались ISO и qcow2.

## Checkpoint 1 — проверка среды

Проверка перед запуском показала, что в новом turn sandbox нет
`qemu-system-x86_64` и `qemu-img`; `socat` есть. QEMU-тест не запускался и
виртуальный диск не создан. Следующее действие — установить только host tools
`qemu-system-x86` и `qemu-utils`, затем повторить проверку команд. Это не
изменяет SparkOS и не трогает ISO.

## Checkpoint 2 — среда готова

Host tools установлены и проверены:

- `/usr/bin/qemu-system-x86_64`
- `/usr/bin/qemu-img`
- `/usr/bin/socat`

Создан временный `/var/tmp/sparkos-test-disk.qcow2`, 8 GiB, `corrupt: false`.
ISO и исходники не изменялись. VM ещё не запускалась после этого checkpoint.

## Checkpoint 3 — ISO нужен внутри этого turn

Запуск VM не состоялся: `out/` — исключённый из snapshot каталог, поэтому
после перехода в новый turn ранее сгенерированный ISO там отсутствует. Это
ожидаемое свойство workspace, а не ошибка SparkOS. QEMU и временный диск
остались вне проекта, но QEMU-тест нельзя продолжить без ISO.

Следующее безопасное действие: один раз пересобрать ISO из текущего build kit,
не публикуя его в workspace; после сборки сразу выполнить установочный QEMU
тест в том же turn, затем удалить большие generated artifacts. Если сборка или
Arena снова оборвутся, этот checkpoint означает, что установочный тест не
начат и его нельзя считать пройденным.

## Checkpoint 4 — продолжение в новой сессии

`qemu-system-x86_64`, `qemu-img` и `socat` сейчас доступны; исходный ISO и
временный qcow2 из предыдущей сессии отсутствуют (они лежали вне snapshot).
Workspace содержит исходники и build kit (~68 MiB без ISO). Предварительно
проверено около 20 GiB свободного места. План: записать здесь состояние до
сборки, создать временный swap, запустить ровно один live-build, дождаться его
завершения, провести QEMU install test и после этого удалить ISO/chroot/cache/
виртуальный диск. До завершения сборки ISO-install тест не считается начатым.

## Checkpoint 5 — подготовка текущего live-build

Подтверждено: ISO отсутствует; `qemu-system-x86_64`, `qemu-img`, `socat` и
passwordless sudo доступны; свободно около 20 GiB. В текущем turn ещё не
запущен QEMU installer test. Перед сборкой будет создан временный 4-GiB swap;
запускается один build, его ISO по завершении переносится в `/var/tmp`, чтобы
не сохранять крупный generated artifact в workspace. Следующий checkpoint
добавляется после фактического исхода сборки.

## Checkpoint 6 — live-build в процессе

Один background process `sparkos-iso-rebuild-for-qemu-ins-972e73b0` запущен.
Prechecks прошли: 71 Debian package валиден, runtime wheels разрешены (32 новых,
51 всего), Vulkan wheel скачан с совпавшим checksum, live-build дошёл до
bootstrap/configure. Build ещё выполняется; ISO-install test не запускался.
Лог live-build: `/tmp/sparkos-build.log`; ожидаем завершение того же процесса,
не запускаем второй.

## Checkpoint 7 — image runtime installed; kernel stage running

В chroot hook подтвердилось: web stack на месте, image runtime на месте
(torch/Diffusers/transformers/accelerate/safetensors/Pillow), Vulkan llama.cpp
установлен и проходит импорт после cleanup, setup/session services включены.
Chroot stage и installer stage завершились; live-build перешёл к
`P: Preparing squashfs image`. На предыдущей проверке было около 9,8 GiB
свободно, swap использован примерно 127 MiB. ISO ещё не готов, QEMU install
test не запускался. Продолжаем ждать этот build.

## Checkpoint 8 — squashfs compression active

`mksquashfs` работает уже около 6 минут, загружает доступные CPU (~190% на
2 vCPU). На последней проверке: chroot ~6,3 GiB, binary ~511 MiB, cache
~1,2 GiB; свободно ~7,4 GiB, swap 279 MiB занято. Процесс живой, ошибок в
build log не видно. Это медленный CPU-bound этап, не зависание; ISO ещё не
собран и QEMU install test не начат. Продолжаем ждать, не перезапускаем.

## Checkpoint 9 — пересборка ISO завершена

`lb build` завершился с `Build completed successfully`. ISO перенесён из
workspace в `/var/tmp/sparkos-install-test.iso`, размер 1 754 726 400 байт,
SHA-256 `87c7dc76b2f008ab01e04ebd72290d6f23e6965ff9995b8af0f2d0c50defc4cf`.
`file` определил ISO9660 с MBR/bootable; `xorriso` подтвердил El Torito,
BIOS/UEFI дерево (`isolinux`, `EFI`, `live`, `debian`).

Wrapper процесса завершился code 1 только потому, что проверка `sha256sum`
стояла до EXIT trap, который переносил ISO: билд уже успешно завершился, trap
перенёс ISO, checksum затем получен и ISO проверен. Это не ошибка live-build.

Фактически выполнены повторные target checks: весь Python runtime импортируется;
установлены Debian firmware, AMD/Intel/Nouveau Xorg, Mesa Vulkan, Wi-Fi,
NetworkManager, udisks2 и ALSA/PulseAudio. В `/home/spark` модели/weights не
найдены. QEMU установочный прогон ещё не запущен.

## Checkpoint 10 — подготовка безопасного target disk

Build products `image/chroot`, `image/cache`, `image/binary` удалены после
переноса ISO в `/var/tmp`; build swap тоже выключен и удалён. Workspace сейчас
~79 MiB, на файловой системе ~18 GiB свободно.

Создан единственный target `/var/tmp/sparkos-install-target.qcow2`, 16 GiB,
qcow2 `corrupt: false` (занимает сейчас ~196 KiB; это виртуальный диск,
созданный специально для этого теста, не пользовательский диск). QEMU
установлен, но `/dev/kvm` отсутствует, поэтому запуск будет через TCG и может
быть медленным. ISO SHA-256 повторно совпал с checkpoint 9. Создан временный 4-GiB swap
для TCG QEMU (он будет удалён после теста). План: загрузить ISO в QEMU с этим
target, `-nic none`, управлять UI через QMP/mouse.

## Checkpoint 11 — первый запуск QEMU не начался

Первая команда отказалась до старта VM: QEMU `-device usb-tablet` сообщил
`No 'usb-bus' bus found`. Ни ISO, ни qcow2 не были открыты гостем/изменены.
Причина — в аргументах отсутствует USB controller. Повторить запуск один раз
с `-usb` (создаёт USB bus) + `-device usb-tablet`; если это не поднимет VM,
перейти к QMP keyboard-only как fallback, не менять target disk.

## Checkpoint 12 — первый вход в мастер, далее чёрный экран; установка не начата

QEMU стартовал после добавления `-usb`; BIOS-меню показалось и загрузило live
SparkOS. Сначала был экран первой настройки, затем GUI установщика появился.
На welcome-странице установщик показывал всего `1.3 ГБ` RAM (ниже указанного
минимума 2 ГБ), хотя сами инструменты и sudo-доступ были отмечены готовыми.
После одного клика «Далее» изображение стало полностью чёрным и не
восстановилось после ожидания/QMP screen refresh. Шаг выбора диска достоверно
не подтверждён, «Установить» не нажималась.

VM остановлена штатным SIGTERM, не во время записи. Target остался незатронут:
`/var/tmp/sparkos-install-target.qcow2`, виртуальный размер 16 GiB, фактический
файл 196864 bytes (`qemu-img check`: `No errors were found on the image`,
`corrupt: false`); первоначальный хэш
`de001102cbc8ff7aa8eb6c69d750cf22b94104935a0de6277ec5f24509927745`.
Причина чёрного экрана не доказана; низкая память — гипотеза, не вывод.
Временный 4-GiB swap остаётся включён. Следующая попытка — тот же ISO и тот
же временный target, но `-m 2560` (чтобы гостевой `/proc/meminfo` мог достичь
минимума 2 GiB), headless QMP display; следить за памятью/состоянием VM и снова
проверить цель диска до любой операции форматирования.

## Checkpoint 13 — повторный запуск с достаточным объёмом RAM

Повторно проверены текущий ISO (SHA-256 совпал с checkpoint 9) и target
(`qemu-img check`: нет ошибок; 196864 bytes до старта). Запущен тот же ISO с
тем же временным qcow2, теперь QEMU TCG `-m 2560 -smp 2`, `-nic none`, VGA
через QMP screendump без внешнего окна. BIOS выбрал первый пункт мастера; Enter
отправлен через QMP. Через 1:27 VM дошла до текстового экрана «SparkOS · первая
загрузка / Настраиваю то, что нужно один раз»; графический экран ещё не
появился. QEMU `running`, ~810 MiB RSS, ~109% CPU; swap ~187 MiB, доступно
~496 MiB RAM. Это загрузка, не установка; target не форматировать, продолжаем
наблюдать эту же VM.

## Checkpoint 14 — OOBE завершился, но qemu64 не запустил сервер

На 05:10 live boot успел завершить first-run. Экран подтвердил гостевую память
`2467 MB` (достаточно для 2-GiB gate), но также показал `python-зависимости не
установились` при `-nic none`, отсутствие модели (ожидаемо в offline-test) и
затем конкретный сбой `/opt/sparkos/venv/bin/python -m sparkos.server`:
`Illegal instruction` (строка 119 `sparkos-session`). Значит GUI-установщик
недоступен в этой попытке; кнопку `Установить` не нажимали.

Это указывает на несовместимость инструкций выбранного эмулируемого CPU
`qemu64` с одним из импортируемых runtime-компонентов (гипотеза, ещё не
доказана), а не на подтверждённое отсутствие пакетов в release-образе:
chroot imports до этого проходили на CPU сборочного sandbox. Следующий тест —
та же VM-конфигурация/ISO/target с `-cpu max` и без NIC. До смены CPU VM надо
штатно остановить; target после остановки снова проверить `qemu-img check` и
хэш. Текущий screenshot сохранён во временном файле
`/tmp/sparkos-qemu-retry-setup3.png`.

## Checkpoint 15 — CPU max retry is booting

После штатной остановки `qemu64` target снова проверен: qcow2 `corrupt: false`,
`qemu-img check` без ошибок, файл 196864 bytes и SHA-256 всё ещё
`de001102cbc8ff7aa8eb6c69d750cf22b94104935a0de6277ec5f24509927745` — запись
не происходила. Та же VM-конфигурация запускается с `-cpu max` (TCG, 2560 MiB,
2 vCPU, `-nic none`, тот же ISO и временный диск), чтобы проверить гипотезу
Illegal instruction. QMP подключён, BIOS выбрал установочный пункт; Enter
отправлен, система сейчас загружается. Это ещё не установочный прогон.

## Checkpoint 16 — Arena turn recovered; installer lists only the temporary disk

Чтобы не потерять прогресс при падении чата, создана отдельная точка
восстановления `docs/DOCS/12-QEMU-CHECKPOINT-2026-11-27.md` с точной VM,
путями, результатами и безопасной командой продолжения.

QEMU process `sparkos-qemu-install-test-779208d0` (PID 222120) после
прерывания чата всё ещё `running`; QMP socket отвечает. Снимок
`/tmp/sparkos-qemu-after-arena-interrupt.png` показывает мастер «Куда
установить»: ровно один диск `/dev/vda · 16G`. Он соответствует временному
qcow2 `/var/tmp/sparkos-install-target.qcow2`. После QMP-клика по радио
`/tmp/sparkos-qemu-target-selected2.png` показал выбранную карточку (фиолетовая
рамка/галочка) и активную кнопку «Далее». После перехода на следующий шаг экран подтверждения показал `Диск:
/dev/vda · 16G · 0`, GPT с EFI 512 MB FAT32 и ext4 на остаток; красное
предупреждение явно говорит, что `/dev/vda` будет стёрт. Это единственный
временный qcow2, подключённый к VM, а не физический пользовательский диск.
Пользователь ранее разрешил подтверждать очистку только этого временного
qcow2. Установка ещё не запущена; актуальная точка восстановления —
`docs/DOCS/12-QEMU-CHECKPOINT-2026-11-27.md`. Следующий action — один клик
«Установить» и наблюдение прогресса.

В той же текущей попытке с `-cpu max` welcome прошёл с 2.4 ГБ гостевой RAM,
и UI работает (в отличие от `qemu64`, где ранее был Illegal instruction в
сервере). Последний host monitor: QEMU RSS около 1.44 GiB, CPU около 113%,
доступно примерно 68 MiB физической RAM; временный swap 4 GiB включён,
использовалось около 961 MiB. Тяжёлые параллельные действия не делать; `qemu-img`
не запускать, пока VM держит диск.

## Checkpoint 17 — подтверждён временный диск; запрос установки отправлен

На экране подтверждения повторно сверено: `Диск: /dev/vda · 16G · 0`, GPT,
EFI 512 MB FAT32 и ext4 на остаток. Красное предупреждение относится к
`/dev/vda`; это единственный временный target qcow2, пользователь ранее
разрешил стереть только его. Один QMP-клик по «Установить» выполнен. Через 2 с
кнопка показывала «Запускаю…», экран прогресса ещё не появился; QMP по-прежнему
`running`. Не повторять клик, не останавливать VM и не запускать `qemu-img`:
сначала проверить screenshot/UI снова, чтобы увидеть ответ API и ход установки
или получить явную ошибку. RAM sandbox почти исчерпана (около 76 MiB свободно,
около 977 MiB swap занято); избегать тяжёлых параллельных действий.
Резюмирующий файл: `docs/DOCS/12-QEMU-CHECKPOINT-2026-11-27.md`.

## Checkpoint 18 — install действительно идёт, стадия копирования

UI перешёл на шаг «Установка». Общий прогресс `45%`; выполняется перенос
содержимого на target (последняя строка: `52,524,630 27% 4.94MB/s 0:00:27`).
Снимок `/tmp/sparkos-qemu-install-progress-check.png`. QEMU `running`, ~1.51
GiB RSS, около 103% CPU; свободно ~96 MiB RAM, временный swap занят примерно
на 1.1 GiB; в cgroup OOM=0. Это уже запись на разрешённый временный
`/dev/vda`/qcow2. Не повторять «Установить», не останавливать VM и не запускать
`qemu-img`, пока идёт запись. Актуальный переносимый checkpoint:
`docs/DOCS/12-QEMU-CHECKPOINT-2026-11-27.md`.

## Checkpoint 19 — rsync продолжает копировать target

Следующий QMP снимок показывает общий progress still `45%` (это этап `копирую`),
при этом внутренний прогресс текущей операции вырос до `162,596,329` bytes /
`85%`, около `5.57 MB/s`, `xfr#17`, `ir-chk=1017/1058`; в логе UI строки
копирования дошли с 62 до 85%. Установщик жив, QMP `running`, явных ошибок/OOM
нет. QEMU около 1.55 GiB RSS; свободно ~94 MiB, временный swap занят ~1.4 GiB.
Это не финальные 45% установки и не зависание: идёт копирование; диск
продолжает записываться, не останавливать. Следующая точка восстановления
`docs/DOCS/12-QEMU-CHECKPOINT-2026-11-27.md`.

## Checkpoint 20 — более 470 MB перенесено

Следующий снимок спустя около минуты: шаг копирования; строка прогресса
`471,207,524 95% 3.93MB/s 0:01:54 (xfr#3109, ir-chk=1047/5326)`. Верхний
индикатор остаётся `45%`, это stage marker install_wizard для стадии «копирую»,
а не общий процент файла. QEMU `running`, ~1.45 GiB RSS, ~117% CPU, свободно
около 77 MiB RAM, swap ~2.0 GiB из 4 GiB; cgroup OOM counters остаются нулевыми.
Копирование продолжает продвигаться. Не прерывать и не проверять target через
`qemu-img` до штатной остановки VM. Полная точка восстановления:
`docs/DOCS/12-QEMU-CHECKPOINT-2026-11-27.md`.

## Checkpoint 21 — rsync продолжает, файловая проверка растёт

Новая точка: копирование показывает `683,509,547` bytes, `95%`, ~`2.83MB/s`,
временную оценку UI `0:03:50`, `xfr#10724`, `ir-chk=1011/13723`; общий step
marker 45% соответствует стадии копирования, не всему процессу. За около 90 с
счётчик продвинулся с 471 MB / xfr#3109 до 683 MB / xfr#10724, значит это
продолжающаяся работа, не зависание. QEMU RSS ~1.49 GiB, 127% CPU; свободно
~78 MiB, swap использовано ~2 GiB из 4; OOM counters 0. Держим VM включённой,
не повторяем кнопку и не трогаем qcow2 через qemu-img до конца записи.

## Checkpoint 22 — перенос данных дошёл до ~1.03 GB

Новый UI screenshot: стадия копирования, внутренний copy-progress
`1,027,965,565` bytes, `74%`, скорость ~`5.04MB/s`, UI ETA `0:01:09`; внешний
stage marker по-прежнему `45%` (копирование). QEMU `running`, ~1.52 GiB RSS,
~135% CPU, около 101 MiB RAM свободно; swap ~2.0 GiB, OOM=0. Работа явно
продвигается; target занят записью, не прерывать. Snapshot:
`/tmp/sparkos-qemu-install-progress-120s.png`.

## Checkpoint 23 — копирование ~1.43 GB, длинный хвост rsync

На новом снимке copy-progress достиг `1,430,804,617` bytes и `98%` с
~`2.87MB/s`; UI ETA динамически показывает `0:07:55`, `xfr#25057`,
`ir-chk=1002/29248`. Верхний процент остаётся 45% (этап переноса системы).
Число обнаруженных файлов выросло; ETA/процент rsync здесь не считать точным
общим ETA. Главное — счётчик bytes/xfr продолжает увеличиваться, значит
копирование живое. QEMU `running`, RSS ~1.49 GiB, ~138% CPU; RAM free ~70 MiB,
swap ~2.0/4 GiB; OOM=0. Не останавливать, не нажимать UI и не открывать target
через `qemu-img`.

## Checkpoint 24 — экран стал чёрным во время установки; состояние не потеряно

Через ~2 минуты после checkpoint 23 QMP screenshot показывает чёрный кадр
(`/tmp/sparkos-qemu-install-progress-120s-b.png` и повторный
`/tmp/sparkos-qemu-install-black-check.png`). QEMU остаётся `running`; CPU ~141%,
RSS ~1.49 GiB. Host `stat` (не qemu-img) показал размер target qcow2
2,008,088,576 байт; `/proc/222120/io` — `write_bytes=2,042,433,536`; значит во
время этого наблюдения процесс QEMU совершал запись. Это не доказывает ни
успешного завершения, ни текущего этапа. Host RAM свободно ~66 MiB, swap
занято ~2.0/4 GiB; OOM counters нулевые. Причина чёрного кадра неизвестна,
установку не объявлять завершённой. Не посылать ввод, не перезапускать VM и
не трогать qcow2 через qemu-img. Следующая безопасная проверка — дождаться
немного, повторить QMP status/screenshot и сравнить host `stat`/`/proc/222120/io`;
после возвращения UI зафиксировать точное состояние.

## Checkpoint 25 — target всё ещё пишется при чёрном кадре

Повторные screenshots по-прежнему чёрные, но наблюдаемая запись растёт:
`stat` размер qcow2 вырос с 2,008,088,576 до 2,080,178,176 байт за ~26 с;
QMP `query-blockstats` device `virtio0` показывает `wr_bytes=2,408,057,344`,
а `/proc/222120/io` `write_bytes=2,118,520,832`. QEMU `running`, ~142% CPU,
RSS ~1.44 GiB; RAM свободно ~73 MiB, swap ~2.1/4 GiB; OOM=0. Это подтверждает
активность, не успех. Не использовать qemu-img и не прерывать запись. Для
неразрушающей диагностики теперь допустим только hotkey Ctrl+Alt+F3 (переключение
виртуальной консоли; ранее в этом образе оно вернуло GUI), без кликов по
установщику.

## Checkpoint 26 — blank display, но QEMU продолжает писать qcow2

QMP status `running`; screenshot всё ещё чёрный даже после безопасного хоткея
Ctrl+Alt+F3 (UI не восстановился). Сравнение host-side метрик показывает
продолжение записи: размер target вырос до 2,299,723,776 bytes, `/proc/222120/io`
`write_bytes=2,337,013,760` (рост примерно на 220 MB от прошлого наблюдения).
QEMU ~143% CPU, RSS ~1.43 GiB. Инсталл активен, но его состояние/успех по
экрану не видны. Не использовать qemu-img, не останавливать, не повторять клики;
периодически снимать QMP `query-blockstats`/`stat` и смотреть, растут ли числа.

## Checkpoint 27 — продолжающаяся запись при чёрном экране

После дополнительных ~2 min host `stat` target вырос до 2,986,737,664 bytes,
QMP `query-blockstats` для `virtio0` — `wr_bytes=3,321,100,800` и 7064 writes,
`/proc/222120/io` — `write_bytes=3,029,422,080`. QEMU `running`, ~139% CPU,
RSS ~1.44 GiB; экран остаётся чёрным и Ctrl+Alt+F3 не восстановил изображение.
Текущая запись qcow2 продолжается, никаких завершительных сообщений нет.
Не останавливать; qemu-img оставить до штатного завершения/остановки.

## Checkpoint 28 — target вырос до ~3.6 GB, UI всё ещё чёрный

После ещё одной 120-секундной паузы QMP screenshot остаётся чёрным, однако
QMP query-blockstats для `virtio0` вырос до `wr_bytes=3,963,914,752` и
8392 операций; host target file length — 3,626,106,880 bytes, QEMU
`/proc/222120/io write_bytes=3,677,544,448`. QEMU `running`, ~136% CPU, ~1.45
GiB RSS; свободно ~89 MiB RAM, swap ~2.0 GiB, OOM counters 0. Диск активно
заполняется — не останавливать, не проверять `qemu-img`; подтверждения успеха
нет. Скриншот `/tmp/sparkos-qemu-black-later.png`.

## Checkpoint 29 — target перешёл за 4.4 GB

Через ещё ~2 min целевой qcow2 вырос до 4,401,528,832 bytes; QMP stats
`virtio0.wr_bytes=4,751,399,424`, `wr_ops=10258`, host process
`write_bytes=4,470,157,312`; QEMU `running`, ~134% CPU, ~1.52 GiB RSS. Экран
остаётся чёрным; Ctrl+Alt+F3 не восстановил GUI. Прирост подтверждает, что гостевая
установка продолжает запись. Свободно около 78 MiB, swap около 2 GiB, OOM=0.
Не прерывать и не использовать qemu-img; результаты не считать завершёнными.

## Checkpoint 30 — qcow2 уже ~4.9 GB, гостевая VM активна

Через ~2.5 min host-side `stat` target достиг 4,900,651,008 bytes; QMP
`virtio0.wr_bytes=5,292,591,616`, 12,688 writes; QEMU `/proc/222120/io`
`write_bytes=5,019,156,480`. QEMU `running`, ~133% CPU, ~1.48 GiB RSS.
Повторный screenshot чёрный; последний подтверждённый UI step был копирование,
но текущий внутренний этап неизвестен. Прирост I/O — доказательство активности,
не критерий завершения. Не останавливать VM и не использовать qemu-img.

## Checkpoint 31 — I/O продолжает расти, темп снизился

Через ещё ~2 min QMP `virtio0.wr_bytes=5,470,353,920`, `wr_ops=13,510`,
`rd_bytes=189,587,968`; host target length 5,068,357,632 bytes, QEMU process
`write_bytes=5,202,423,808`. Значения продолжают расти, хотя темп записи ниже,
а чтение target выросло; это может быть следующий этап установки, но точное
состояние неизвестно из-за чёрного кадра. QEMU `running`, ~131% CPU, RSS
~1.36 GiB; RAM свободно ~76 MiB, swap ~2.2/4 GiB; OOM=0. Не прерывать и не
проверять qcow2 через qemu-img. Если чат оборвётся — продолжать по файлу 12.

## Checkpoint 32 — qcow2 ~5.47 GB, непрерывный I/O

Новый замер спустя ~2 min: host target file 5,473,435,648 bytes; QMP
`virtio0.wr_bytes=5,914,615,296`, `rd_bytes=304,020,480`, `wr_ops=15,813`,
`flush=1789`; QEMU process `write_bytes=5,659,013,120`, `read_bytes=16,547,868,672`.
QEMU `running`, ~129% CPU, RSS ~1.50 GiB; экран чёрный; RAM свободно ~71 MiB,
swap ~2.0/4 GiB, OOM=0. Показатели I/O продолжают расти. Не прерывать; этап
и успешность ещё не подтверждены.

## Checkpoint 33 — target write counters стоят, guest CPU занят

За интервал около 2 min target host size остался 5,473,435,648 bytes; QMP
`virtio0` counters неизменны (`wr_bytes=5,914,615,296`, `rd_bytes=304,020,480`,
`wr_ops=15813`), `/proc/222120/io write_bytes` тоже без изменений; host
`read_bytes` вырос примерно на 5 MiB. QMP status `running`; QEMU CPU ~121%, RSS
~1.49 GiB; экран чёрный. Это может быть вычислительный этап после rsync
(например, `update-initramfs` в chroot, предусмотренный скриптом установки),
но диагноз не подтверждён. OOM counters 0. Не прерывать пока: дать ещё время,
проверить, возобновится ли I/O/появится UI или QEMU освободит CPU. Не использовать
qemu-img до остановки.

## Checkpoint 34 — длительная CPU-bound пауза, но VM жива

Ещё один ~2-min интервал: QMP `running`; target size остался 5,473,435,648 B,
QMP `virtio0` без изменений (`wr_bytes=5,914,615,296`, `rd_bytes=304,020,480`,
`wr_ops=15813`); host read_bytes вырос только примерно на 0.5 MiB, writes
стоят. QEMU всё ещё загружает CPU примерно на 113% (одна vCPU занята), RSS
~1.49 GiB. Экран чёрный, OOM=0. Это может быть длительная компрессия initramfs
или другой CPU-bound шаг (скрипт после копирования действительно запускает
`update-initramfs -u -k all`), но подтверждения в guest логах пока нет.
Продолжаем наблюдать; не прерывать и не проверять qcow2 до остановки.

## Checkpoint 35 — no disk I/O for ~4 min, QEMU vCPU remains busy

За интервал после cp34 ещё ~2 min target length и все QMP block stats остались
без изменений: target 5,473,435,648 B, `virtio0.wr_bytes=5,914,615,296`,
`rd_bytes=304,020,480`, `wr_ops=15,813`; host read_bytes прибавил только ~0.5 MiB.
При этом QEMU `running`, CPU ~106% (до этого ~113%), RSS ~1.49 GiB; экран всё
ещё чёрный. Следовательно, похоже на долгую CPU-bound операцию, однако её вид
и результат неизвестны; `update-initramfs` остаётся лишь возможным объяснением.
OOM=0. Не останавливать сейчас; дать гостю дополнительное время, чтобы не
оборвать обработку initramfs/загрузчика, затем повторить I/O и QMP checks.

## Checkpoint 36 — ещё ~2 min без I/O; VT hotkeys не восстановили экран

После cp35 QMP `running`, QEMU CPU ~100%, RSS ~1.49 GiB. За очередные ~2 min
не изменились host target file length (5,473,435,648 B) и QMP `virtio0`
(read 304,020,480 B; write 5,914,615,296 B; 15,813 writes); host read_bytes
прибавил ~0.2 MiB. Экран чёрный; безопасные Ctrl+Alt+F3 и Ctrl+Alt+F1 без
эффекта. OOM=0. Это длительная CPU-bound работа или зависание; данных для
различения пока недостаточно. Не завершать QEMU, пока даём этой установке
дополнительное окно обработки; следующая проверка — I/O counters и screenshot.

## Checkpoint 37 — установщик сообщил «Готово»

После длительной чёрной картинки QMP screenshot
![Экран завершения установки SparkOS](qemu-evidence/installer-done.png)

Снимок показывает мастер шага 5: зелёная галочка, «Готово», текст «SparkOS
установлена на диск» и кнопку «Перезагрузиться».
В SparkOS wizard этот экран показывается по ответу `/api/setup/progress` с
done=true; скрипт установки завершился кодом 0 и вывел marker
`__SPARKOS_INSTALL_DONE__` после sync/umount. То есть установка на временный
`/dev/vda · 16G` прошла по внутреннему критерию, но boot с диска пока не
проверен.

QMP всё ещё `running` (elapsed ~45:19). Последний `stat` target qcow2:
5,473,435,648 bytes; `query-blockstats` virtio0: `wr_bytes=5,914,615,296`,
`rd_bytes=304,020,480`, `wr_ops=15,813`, `flush=1789`; I/O counters стояли около
10 минут, что согласуется с финальным sync. Не нажимать UI «Перезагрузиться»
при подключённом ISO — загрузочный порядок выберет установочный носитель.
Безопасный следующий шаг: штатно остановить QEMU на экране success, после
остановки выполнить `qemu-img info/check`, зафиксировать hash; затем запустить
тот же qcow2 без `-cdrom`/ISO и проверить boot до OOBE/system UI. Временный
swap 4 GiB остаётся включён; последний мониторинг: 78 MiB RAM свободно,
~2.0 GiB swap использовано, cgroup OOM=0.

## Checkpoint 38 — QEMU остановлен, установленный qcow2 проверен

После экрана success VM была остановлена через Arena `stop_process` (SIGTERM
QEMU), без запроса reboot с всё ещё подключённым ISO. Процесс завершился;
`qemu-img info` показывает qcow2, virtual size 16 GiB, allocated file size 5.1
GiB (5,473,435,648 bytes), `corrupt: false`. `qemu-img check`:
`No errors were found on the image`, 31.85% allocated, 6.76% fragmented,
0.00% compressed clusters. Новый SHA-256 target:
`fa835cedbd9f726430842db83a0361211a1a7742868846946f2f98035ca7b6c8`.
Установщик тем самым завершён и диск структурно читается. Основной критерий
P0 ещё не закрыт: нужно запустить именно этот qcow2 без ISO/CD-ROM и увидеть
OOBE/system UI. Тестовый ISO не пересобирался и релизный ZIP не трогался.

## Checkpoint 39 — первая загрузка установленного диска без ISO

После `qemu-img check` тот же qcow2 запущен отдельной VM **без `-cdrom` и без
ISO**, с `-boot order=c`, QEMU TCG `-cpu max -m 2560 -smp 2`, `-nic none`.
Экран `/tmp/sparkos-qemu-disk-only-start.png` показывает `SeaBIOS: Booting from
Hard Disk`, затем `GRUB loading`, `Welcome to GRUB!`. Это подтверждает, что
BIOS/GRUB на установленном диске запускаются; загрузка ядра и SparkOS OOBE ещё
не подтверждены. QMP `running`; Arena process id
`sparkos-installed-disk-boot-test-f1af46fd`, QEMU PID 284342. Продолжаем ждать
того же boot, не открываем диск через `qemu-img` во время работы.

## Checkpoint 40 — диск загрузил GRUB; ранняя стадия boot, UI пока пуст

Disk-only VM после ~1:36: первый screenshot подтвердил SeaBIOS → hard disk →
GRUB → `Welcome to GRUB!`; последующий screenshot
`/tmp/sparkos-qemu-disk-only-60s.png` показывает тёмный пустой экран с курсором,
без текста и desktop UI. QEMU всё ещё `running`, CPU ~140%, RSS ~1.41 GiB;
цель выросла примерно на 5.5 MB после первой загрузки. QMP virtio0: прочитано
~604.7 MB, записано ~22.1 MB / 1161 операции; serial log пуст. Ранний kernel/OOBE
boot ещё может выполняться, поэтому не объявлять ни успех, ни отказ; наблюдать
ту же VM, не вводить команды и не запускать qemu-img пока target открыт.

## Checkpoint 41 — acceptance пройдена: установленная система открывает чат без ISO

Через ~3:40 disk-only boot QMP screenshot показывает SparkOS chat UI на установленном
qcow2: «Привет. Я Spark», боковая панель чата/сети/моделей/медиа/задач,
кнопка выбора модели. В шапке — «модель не скачана»; отсутствие model artifact
ожидаемо, веса в образ не включались.

![SparkOS чат после загрузки установленного диска без ISO](qemu-evidence/disk-only-booted-chat.png)

VM действительно запущена с `-boot order=c`
только с `/var/tmp/sparkos-install-target.qcow2`, **без CD-ROM/ISO**, `-nic none`.
Ранее этот же boot показал SeaBIOS → Hard Disk → GRUB.

Это закрывает QEMU P0 acceptance: временный второй диск установлен, qcow2
проверен до первого boot, установленная ОС загружается без ISO в основной чат.
QEMU всё ещё `running`, PID 284342, Arena process
`sparkos-installed-disk-boot-test-f1af46fd`; first boot добавил несколько MB
записей. Не читать qcow2 через qemu-img, пока VM открыта. Следом остановить VM,
повторно проверить `qemu-img check`, убрать временный swap и внешние test files,
затем обновить roadmap/статус и пересобрать release ZIP/checksum (не включать
временный ISO). Физический ноутбук/USB/Wi-Fi/GPU остаётся не проверен.

## Checkpoint 42 — VM штатно выключена, cleanup и release обновлены

После фиксации SparkOS chat UI в disk-only запуск подан QMP `system_powerdown`.
Arena process завершился с кодом 0. Повторный `qemu-img check` после первого
boot сообщил `No errors were found on the image`, `corrupt: false`; target
составлял 5,481,234,432 bytes, SHA-256
`94046916a059f80c19af596677bc685c65408697a846ad6386b094cc48932d90`.

Затем временный swap отключён и удалены только тестовые файлы
`/var/tmp/sparkos-install-test.iso`, `/var/tmp/sparkos-install-target.qcow2` и
`/var/tmp/sparkos-qemu.swap`. Скриншоты «Готово» и работающего SparkOS чата
сохранены в `docs/DOCS/qemu-evidence/`; никаких реальных пользовательских
дисков не подключали и не меняли. Активных QEMU VM после теста нет.

Обновлены roadmap, v15 state и release-справка; ZIP build kit собран с wheels,
`unzip -t` прошёл без ошибок. Текущий архив —
`release/sparkos-build-kit-v15-current.zip`; его актуальный размер и SHA-256
записаны во внешнем `release/SHA256.txt`. Временный ISO/qcow2 в него не
включены. Следующий невыполненный тест — только на реальном ноутбуке
пользователя; физическое устройство sandbox недоступно.
