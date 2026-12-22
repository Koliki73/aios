# Итоговый checkpoint — QEMU-установка SparkOS

Дата: 27 ноября 2026. Этот файл — точка восстановления; подробная история
шагов, сбоев и наблюдений сохранена в
`docs/DOCS/11-ЖЕЛЕЗО-И-QEMU-INSTALL.md`.

## Статус

QEMU install/boot acceptance test завершён успешно. SparkOS установлена на
единственный временный 16-GiB qcow2, затем этот же диск загружен **без ISO и
CD-ROM** до основного чата. Физическое железо в sandbox недоступно, поэтому
USB/Wi-Fi/GPU/экран/звук на ноутбуке не заявляются как проверенные.

Пользовательское ограничение: для установочных тестов использовать только
временный qcow2; никогда не очищать, подключать или менять реальный диск
пользователя.

## Результаты теста

- Использованный временный ISO: `/var/tmp/sparkos-install-test.iso`,
  1,754,726,400 bytes, SHA-256
  `87c7dc76b2f008ab01e04ebd72290d6f23e6965ff9995b8af0f2d0c50defc4cf`.
  ISO удалён после теста и не является release artifact.
- Единственный target: `/var/tmp/sparkos-install-target.qcow2`, 16 GiB virtual,
  installer UI показал `/dev/vda · 16G`. Экран «Готово» подтвердил завершение
  установки; скриншот сохранён в `docs/DOCS/qemu-evidence/installer-done.png`.
- После установки и остановки installer VM `qemu-img check` не нашёл ошибок;
  pre-boot SHA-256 target:
  `fa835cedbd9f726430842db83a0361211a1a7742868846946f2f98035ca7b6c8`.
- Disk-only QEMU запущен с `-boot order=c`, без `-cdrom`/ISO, без сети. SeaBIOS
  загрузился с диска, GRUB стартовал; затем показан полноценный SparkOS chat UI
  («Привет. Я Spark»). Снимок: `docs/DOCS/qemu-evidence/disk-only-booted-chat.png`.
  Модель в UI отмечена «не скачана» — это ожидаемо, model weights отдельно.
- После гостевого ACPI powerdown QEMU завершился с кодом 0. Повторный
  `qemu-img check` также без ошибок (`corrupt: false`); перед cleanup target был
  5,481,234,432 bytes, SHA-256
  `94046916a059f80c19af596677bc685c65408697a846ad6386b094cc48932d90`.
- Тест выполнялся на QEMU TCG (`-cpu max`, 2 vCPU, 2.5 GiB RAM, `-nic none`).

## Очистка и текущая среда

Обе QEMU VM остановлены; активного QEMU процесса нет. Временный swap выключен.
Тестовые ISO, qcow2 и swap удалены из `/var/tmp`; `qemu-img` check и оба hash
сохранены выше. Перманентные доказательства — два PNG в
`docs/DOCS/qemu-evidence/`.

## Release

Build kit пересобран с Python wheels, проверен `unzip -t` (ошибок нет). Архив:
`release/sparkos-build-kit-v15-current.zip`; размер и SHA-256 записаны во
внешнем `release/SHA256.txt`. В ZIP не входят тестовый ISO, qcow2 или модельные
weights; TAR-релиз не публикуется.

## Следующие действия

- QEMU install/boot test отметить завершённым в `docs/ROADMAP.md`.
- Следующий device acceptance test возможен только на физическом ноутбуке.
- Не пересобирать ISO автоматически и не подключать реальные пользовательские
  диски к QEMU.
