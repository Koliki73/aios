# 04. Код и API

**Устройство Python-ядра, веб-интерфейса и протоколов.**
Для того, кто будет править или расширять систему.

---

## Структура проекта

```
sparkos/
├── sparkos/                    ← Python-ядро
│   ├── server.py           FastAPI, REST + WebSocket
│   ├── engine.py           общение с llama.cpp
│   ├── agent.py            цикл «модель → инструмент → ответ»
│   ├── tools.py            все инструменты ИИ (файлы, shell, железо)
│   ├── hardware.py         звук, яркость, Wi-Fi, диск, питание
│   ├── scheduler.py        задачи по расписанию и постановка запусков
│   ├── run_isolation.py    hard timeout, persistent subreaper, pidfd, bounded cleanup
│   ├── jobs.py             durable JSON-очередь, guarded recovery, cancel, dedup, verifier
│   ├── memory.py           факты и задачи между сессиями
│   ├── models.py           каталог моделей, скачивание
│   ├── files.py            извлечение текста из PDF/DOCX/XLSX
│   ├── chats.py            хранение истории (JSON-файлы)
│   ├── config.py           настройки, пути
│   └── install_wizard.py   установка на диск
├── web/                        ← интерфейс (~2 050 строк)
│   ├── index.html          чат и панели
│   ├── assets/app.js       логика чата и UI
│   └── wizard/index.html 426 мастер установки
├── image/                      ← сборка ISO
├── tools/                      ← утилиты (релиз, проверки)
└── docs/                       ← эта документация
```

---

## Сервер (sparkos/server.py)

FastAPI, слушает **только 127.0.0.1:7077**. Наружу не выставлен.

### Запуск

```bash
PYTHONPATH=/opt/sparkos /opt/sparkos/venv/bin/python -m sparkos.server
```

Переменные окружения:

| Переменная | Значение | Зачем |
|---|---|---|
| `SPARKOS_SERVER` | `1` | флаг «мы сервер» |
| `PYTHONPATH` | `/opt/sparkos` | чтобы нашёлся пакет |
| `XDG_RUNTIME_DIR` | `/run/user/1000` | для pulseaudio |

### REST API — основные маршруты

**Интерфейс и статус**
| Метод | Путь | Что делает |
|---|---|---|
| GET | `/` | HTML чата |
| GET | `/setup` | HTML мастера установки (открывается при загрузке с флешки) |
| GET | `/assets/{path}` | статика интерфейса |
| GET | `/favicon.svg` | иконка |
| GET | `/api/status` | готовность, модель, версия, железо |
| GET | `/api/journal` | журнал действий ИИ |

**Настройки**
| Метод | Путь | Что делает |
|---|---|---|
| GET/POST | `/api/config` | температура, контекст, GPU-слои, потоки |
| GET/POST | `/api/system_prompt` | «характер» ИИ |

**Чаты**
| Метод | Путь | Что делает |
|---|---|---|
| GET | `/api/chats` | список |
| POST | `/api/chats` | создать |
| GET | `/api/chats/{id}` | получить |
| DELETE | `/api/chats/{id}` | удалить |
| POST | `/api/chats/{id}/rename` | переименовать |
| GET | `/api/chats/{id}/export` | экспорт в Markdown |

**Файлы**
| Метод | Путь | Что делает |
|---|---|---|
| POST | `/api/upload` | загрузить файл |
| GET | `/api/files/{id}/download` | скачать |

**Модели**
| Метод | Путь | Что делает |
|---|---|---|
| GET | `/api/models` | каталог + установленные |
| POST | `/api/models/{id}/download` | скачать (в фоне) |
| GET | `/api/models/progress/{dl}` | прогресс |
| POST | `/api/models/progress/{dl}/cancel` | отменить |
| POST | `/api/models/{id}/activate` | переключить |
| POST | `/api/models/import` | подключить свой .gguf |
| POST | `/api/models/unload` | выгрузить из памяти |

**Память**
| Метод | Путь | Что делает |
|---|---|---|
| GET | `/api/memory` | факты и задачи |
| GET | `/api/memory/preview` | что попадёт в контекст |
| POST | `/api/memory/add` | запомнить |
| POST | `/api/memory/forget` | забыть |
| POST | `/api/memory/task_done` | задача выполнена |
| POST | `/api/memory/clear` | очистить всё |

**Расписание**
| Метод | Путь | Что делает |
|---|---|---|
| GET | `/api/schedule` | список задач |
| POST | `/api/schedule/add` | добавить |
| POST | `/api/schedule/preview` | как понята фраза |
| POST | `/api/schedule/{id}/toggle` | вкл/выкл |
| POST | `/api/schedule/{id}/run` | выполнить сейчас |
| GET | `/api/schedule/notifications` | что сработало |
| POST | `/api/schedule/notifications/clear` | очистить уведомления |

**Durable queue**
| Метод | Путь | Что делает |
|---|---|---|
| GET | `/api/jobs` | список фоновых запусков и счётчики состояний |
| GET | `/api/jobs/{id}` | состояние одного запуска |
| POST | `/api/jobs/{id}/cancel` | отменить queued/running/waiting запуск |
| POST | `/api/jobs/{id}/resume` | вернуть failed/cancelled/waiting запуск в очередь |
| POST | `/api/jobs/{id}/verify` | повторно выполнить встроенный verifier |

Запуски расписания получают `job_id`. Очередь хранится в `~/.sparkos/jobs.json`;
generic `running`-запуски после перезапуска возвращаются в `queued`, активные
одинаковые запуски объединяются по отпечатку dedup key. Для isolated schedule
run сохраняется allowlisted worker DTO (`pid`/`start_time` worker+supervisor
observed tree, escape и truncated flags). Requeue возможен только после
подтверждённой смерти всех записанных identities; live/unknown/missing/escape/
truncated tree остаётся `waiting(isolation_recovery)`, а `/resume` повторяет
проверку даже для failed row с сохранённым DTO. Cancel recovery не стирает
identities до подтверждённой смерти. Это at-least-once recovery, не exactly-once
гарантия для внешних side effects. `verifier` принимает
только встроенные типы (`result_field`, `result_contains`, `file_exists`,
`file_sha256`); произвольный Python или shell из JSON не исполняется.

**Инструменты и установка пакетов**
| Метод | Путь | Что делает |
|---|---|---|
| GET | `/api/tools` | список инструментов и уровней |
| POST | `/api/tools/level` | сменить уровень доступа |
| GET | `/api/install/requests` | запросы «разрешить установку» |
| POST | `/api/install/approve` | разрешить |

**Мастер установки** (session header обязателен; install/reboot дополнительно требуют admin unlock и одноразовое подтверждение точных параметров):
| Метод | Путь | Что делает |
|---|---|---|
| GET | `/api/setup/info` | диски, требования, инструменты |
| POST | `/api/setup/install` | начать установку только с `{"disk","ack","expected"}`; `ack` должен быть `ERASE AND INSTALL SPARKOS`, `expected` — точные `size_bytes` и `model` |
| GET | `/api/setup/progress` | прогресс; `done:true` принимается только после done-marker установщика |
| POST | `/api/setup/reboot` | `{"disk":"/dev/..."}`; разрешён только для того же диска с успешным done-marker |

WebUSB writer в remediation draft удалён и не является API установки. Не используйте старые browser writer из других сборок.

### WebSocket `/ws/chat`

**Клиент → сервер:**

```json
{"chat_id": "abc123", "text": "привет", "files": [{"id": "...", "path": "...", "name": "..."}]}
{"chat_id": "abc123", "regenerate": true}
{"action": "cancel"}
```

**Сервер → клиент:**

```json
{"type": "token",       "t": "фрагмент ответа"}
{"type": "tool_call",   "name": "read_file", "args": {"path": "..."}}
{"type": "tool_result", "name": "read_file", "ok": true, "result": "..."}
{"type": "done",        "chat": { ...полный чат... }}
{"type": "error",       "message": "...", "not_ready": true}
```

`not_ready: true` означает «модель не загружена» — интерфейс показывает
кнопку «Скачать модель».

---

## Движок (sparkos/engine.py)

Общается с `llama.cpp` через HTTP на localhost. Потоковая генерация:

```python
def stream(self, history, files=None):
    # ... запрос к llama.cpp ...
    yield {"type": "token", "t": piece}
    yield {"type": "done"}
```

Ошибки:

```python
yield {"type": "error", "message": "...", "not_ready": True}   # модель не загружена
yield {"type": "error", "message": "..."}                       # прочее
```

---

## Агент (sparkos/agent.py)

Цикл «мысль → инструмент → наблюдение → ответ». Ограничен числом шагов,
чтобы не зациклиться.

Три уровня доступа (настраивается пользователем):

| Уровень | Что можно |
|---|---|
| **Читать** | читать файлы, искать, смотреть железо |
| **Работать** | + писать файлы, запускать команды |
| **Хозяйничать** | + выключение, перезагрузка, смена пароля |

Уровень проверяется в `tools.py` перед каждым вызовом.

---

## Инструменты (sparkos/tools.py, 1114 строк)

Разбиты по группам:

| Группа | Примеры |
|---|---|
| Файлы | `read_file`, `write_file`, `list_dir`, `search_files` |
| Команды | `run_command` (с таймаутом и белым списком) |
| Железо | `battery_status`, `set_volume`, `set_brightness`, `wifi_connect` |
| Диск | `disk_usage`, `list_disks` |
| Память | `remember_fact`, `list_tasks`, `mark_done` |
| Время | `schedule_task`, `list_schedules` |

**Безопасность:** `run_command` проверяет команду по белому списку и
требует уровень «Работать»+. Деструктивные операции — только «Хозяйничать».

---

## Модели (sparkos/models.py)

Каталог из 8 моделей, рекомендация по объёму RAM.

**Модель по умолчанию:** `Qwen2.5-1.5B-Instruct-Q4_K_M.gguf` (~1 ГБ).
Подходит для 2–4 ГБ RAM.

Путь: `~/.sparkos/models/`.

**Скачивание:** в фоне, с прогрессом через `/api/models/progress/{dl}`,
с возможностью отмены. Поддерживает докачку при обрыве.

**Свои модели:** POST `/api/models/import` с путём к `.gguf`.

---

## Файлы (sparkos/files.py)

Извлечение текста по расширению:

| Формат | Библиотека |
|---|---|
| PDF | pypdf |
| DOCX | python-docx (опционально) |
| XLSX | openpyxl (опционально) |
| PPTX | python-pptx (опционально) |
| CSV, TXT, код | чтение напрямую |

Опциональные библиотеки не входят в базовый образ — инструмент честно
скажет «установите» и попросит разрешения (`request_install`).

---

## Память (sparkos/memory.py)

Не база данных, а текстовые файлы в `~/.sparkos/memory/`:

```
memory/
├── facts.md      ← «пользователя зовут Алексей», «любит краткость»
└── tasks.md      ← открытые задачи
```

Человек может открыть и удалить любой файл вручную.

---

## Расписание и durable jobs (sparkos/scheduler.py, sparkos/jobs.py)

Планировщик понимает естественные формулировки, а каждый фактический запуск
передаёт в durable JSON-очередь. Поэтому `schedule.json` хранит правило, а
`jobs.json` — конкретный запуск, его lease, checkpoint, результат и verifier.
Обычный worker не подтверждает опасные действия вместо человека: такой запуск
переходит в `waiting`, а возобновление делается явно после решения человека.

Каждый scheduled run выполняется на Linux через fresh `spawn` supervisor и fresh
`spawn` worker. Worker pause’ится на `ready`, пока parent не проверит `/proc`
identities обоих процессов, не вызовет `on_ready` для durable worker+supervisor DTO
и не отправит `start`. Локальная модель загружается внутри worker и освобождается
при его exit; scheduled run не прогревает model engine родительского чата. Parent
engine атомарно резервируется: concurrent chat получает `busy`, idle parent model
reference снимается до запуска, а следующий chat после run загружает модель заново.
Parent сохраняет durable queue, heartbeat, cancel и authoritative approval authority.
Approval IPC повторяет policy через `tools.call(..., _preflight_only=True)` и
физически не может дойти до `tool.run()` в parent. HTTP approve только записывает
решение человека для exact durable `job_id + approval_id + tool name + args`;
отдельный explicit resume запускает задачу заново в новом isolated worker. Ранее
успешные безопасные действия могут повториться: это **at-least-once**, не exactly-once.
Consumed/rejected/mismatched grant не даёт automatic replay; raw admin token child
не передаётся.

Supervisor/parent/worker IPC использует только bounded JSON DTO, без pickle и без
произвольной deserialization. Frame limit **256 KiB** проверяется incrementally до
и во время reads; дополнительно ограничены DTO depth/nodes/strings/integers,
duplicate keys и non-JSON values. Header/payload reads и write backpressure имеют
deadlines; oversized, partial, malformed или broken frames fail closed, не блокируя
process reaper. Write-side failure оставляет read side доступной для уже queued
`supervisor_stopped`. Worker frames получают supervisor-confirmed `_origin=worker`,
собственные control frames — `_origin=supervisor`; transport tag снимается перед
strict application callback. Cleanup proof дополнительно сверяет supervisor PID и
`/proc` start_time, включая post-exec fault до ready handshake. Approval/root
request и response имеют exact DTO: extra credential fields, cross-wired ID и
malformed result не игнорируются.

Hard timeout/cancel завершает process group и observed descendant tree. Direct child
— persistent Linux supervisor/subreaper и leader detached session; worker находится
в той же group/session. Supervisor остаётся жив после exit/SIGKILL worker leader,
поэтому orphaned и `setsid`/double-fork descendants не теряются при reparenting в
init; supervisor также собирает exit status worker и adopted children (reap), включая
финальный bounded drain unreaped zombies перед `supervisor_stopped`. Worker status
снимается через `multiprocessing.Process.join()` после `waitid(WNOWAIT)`, а orphans —
через specific-PID `waitpid`, без унифицированного `waitpid(-1)`. Registry использует
pidfd при доступности и start-time проверку `/proc` как fallback. Identity fields
в heartbeat перезаписываются parent’ом, поэтому progress не может подменить
recovery DTO. Cleanup имеет один shared deadline. Final result принимается только
после `worker_exit`, подтверждённого отсутствия survivors и `supervisor_stopped`;
escape, неполный `/proc`, truncated registry или неопределённый cleanup дают
`cleanup_complete=False`, подавляют value и `retryable=False`. При EOF parent
supervisor самостоятельно выполняет bounded local cleanup до своего exit.

Privileged isolated approval использует narrow one-time parent root-helper broker,
а не generic parent `tool.run()`. Child-local `admin_gate.run_root()` на broker branch
не вызывает `_require_session()` и не создаёт credential envelope. Parent сам выводит
единственный allowed `action/payload/timeout` из approved tool name/args и fixed
allowlist, сравнивает payload canonical JSON, потребляет право **до** входа в helper
и ограничивает helper timeout run deadline. Recursive parent broker, unknown action,
second/concurrent consume и mismatch отклоняются. Helper result проходит bounded
sanitizing DTO; crash, timeout, contradictory или uncertain output не делает операцию
replayable. Сырой token остаётся только в parent direct-helper path.

Это fault isolation, не security sandbox против вредоносного native code и не
dоказательство exactly-once для произвольных внешних side effects. SIGKILL самого
supervisor, power loss, unobserved clone/namespace escape и реальный hardware/
service crash recovery остаются отдельными gates; неопределённый recovery не
делает automatic replay. Non-Linux запуск fail-closed. Synthetic fault-injection
suites: `python3 tools/test_scheduler_isolation.py` (34 scene groups, включая real
session/double-fork escape, positive payload exec, leader SIGKILL, adopted
orphan/zombie reaping с сохранением worker exit/join, bounded/partial/backpressure
JSON IPC, forged supervisor timeout/stopped, post-exec startup fault, PID/PGID
identity reuse, `/proc` failure, survivor и recovery DTO);
`python3 tools/test_isolated_approval_continuity.py` (6 durable approval/recovery
scenes); `python3 tools/test_isolated_root_broker.py` (21 exact/mismatch/credential/
recursive/concurrent/malformed/helper-fault probes). Все используют synthetic
model/tools/helper/transport где указано; они не заменяют real model, privileged
helper operation, hardware, power-loss/crash/recovery и service runtime gates.

Понимает естественные формулировки:

| Фраза | Разбор |
|---|---|
| «каждое утро в 8» | ежедневно, 08:00 |
| «по будням в 9» | пн–пт, 09:00 |
| «через 2 часа» | одноразово |
| «каждый день в 9 проверяй папку» | ежедневно + задача |

Правила хранятся в `~/.sparkos/schedule.json`, а конкретные durable-запуски —
в `~/.sparkos/jobs.json`. После сбоя generic `running`-запуски восстанавливаются;
isolated runs проходят описанный выше identity guard и при неопределённости остаются
в `waiting(isolation_recovery)`. Одинаковый активный запуск не дублируется, а
результат проходит verifier.

---

## Установщик (sparkos/install_wizard.py)

Текущий supported path — authenticated web wizard, а не прямой Python/Shell call:

```python
list_disks()       # canonical identity и fail-closed live-disk marker
requirements()     # presence фиксированных installer commands
InstallJob.start() # атомарный single slot
InstallJob._run()  # admin_gate.run_root("installer.run", expected identity)
```

Server требует admin session, action-bound confirmation, точный
`ERASE AND INSTALL SPARKOS` и expected `size_bytes/model`. Helper независимо
проверяет canonical target, live/root backing disks и повторно вызывает только
root-only `/usr/local/bin/sparkos-install`. Тот создаёт ESP 512 МБ, BIOS-boot
1 МБ и root ext4, копирует систему, настраивает fstab/GRUB/initramfs и выводит
done-marker последним только после sync/unmount/writeback checks.

Legacy `flatten()` и терминальный installer bypass удалены. ⚠️ **Диск стирается
полностью** только после server+helper подтверждений.

**Не проверено на реальном диске в этом review:** доказательства static/synthetic,
не live installation; real hardware/VM gate остаётся обязательным.

---

## Веб-интерфейс (web/)

Без фреймворков, ванильный JS. Один файл `app.js`.

**Ключевые части `app.js`:**

| Функция | Что делает |
|---|---|
| `connect()` | WebSocket к `/ws/chat`, переподключение |
| `send()` | отправка сообщения или файла |
| `renderMarkdown()` | разметка ответа (таблицы, код, списки) |
| `toolBadge()` | показывает вызов инструмента в чате |
| `loadModels()` | каталог моделей |
| `downloadModel()` | прогресс-бар скачивания |

**Дизайн:** тёмная тема, один столбец, история слева. Шрифт системный,
иконки — inline SVG (не зависят от сети).

---

## Конфигурация (sparkos/config.py)

Все пути в одном месте:

```python
APP_DIR   = Path("/opt/sparkos")
HOME      = Path.home()                    # /home/spark
DATA_DIR  = HOME / ".sparkos"              # ← данные пользователя
MODELS_DIR = DATA_DIR / "models"
CHATS_DIR  = DATA_DIR / "chats"
UPLOADS_DIR= DATA_DIR / "files"
MEMORY_DIR = DATA_DIR / "memory"
```

**Правило:** ничего не писать вне `DATA_DIR`. Удаление папки = сброс.

---

## Как добавить новую возможность

### Пример: инструмент «погода»

1. **tools.py** — добавить функцию:

```python
@tool(name="get_weather", level="read")
def get_weather(city: str) -> str:
    """Погода в городе."""
    return requests.get(f"https://wttr.in/{city}?format=3").text
```

2. **agent.py** — ничего не нужно: описание берётся из докстринга.

3. **Пересобрать ISO** или положить файл в `/opt/sparkos/sparkos/` на
   живой системе и перезапустить сервер.

4. **Проверить:**

```bash
curl -s localhost:7077/api/status
# в чате: «какая погода в Москве»
```

### Пример: новая модель в каталоге

`sparkos/models.py`, список `CATALOG`:

```python
{"id": "qwen3-4b", "name": "Qwen3 4B",
 "url": "https://huggingface.co/.../model.gguf",
 "size_mb": 2500, "ram_min_mb": 4096, "recommended": False}
```

---

## Тесты и проверки

```bash
python3 tools/test_hardware.py    # проверка функций железа
python3 tools/test_stream.py      # потоковая генерация
python3 tools/check_packages.py   # сверка списка пакетов с Debian
python3 tools/verify_seed.py      # проверка seed-каталога
```

**Автотестов на UI нет** — проверка ручная по скриншотам QEMU.
