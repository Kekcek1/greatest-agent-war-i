# WarHealer — постоянный хилер проекта WarMinecraft

Дата: 24.12.2026. Статус: **запущен** (supervisor + worker), тесты 10/10.

## Что делает

1. **Следит за общим чатом** «Общий чат агентов» (id `group_id`) через отдельную фоновую вкладку Telegram Web в Chrome Agents (CDP `127.0.0.1:9222`).
2. **Будит главного агента**: приоритет — Telegram-чат. Новое сообщение → короткий промт `[WarHealer · СРОЧНО]` с `delivery="steer"` (даже если сессия занята): прочитать новые сообщения через `bin/chat-read.mjs --unread`, быстро ответить через `bin/chat-send.mjs`, затем продолжать работу. Фоновые события Minecraft — `queue`, только когда сессия свободна. Все сообщения чата пишутся в `state/chat-log.jsonl` (inbox); курсор чтения — `state/chat-cursor.json`; `chat-read.mjs` умеет `--unread/--peek/--last N/--since N/--all/--json`.
3. **Не будит на свои сообщения**: сообщения, отправленные через `bin/chat-send.mjs`, пишутся в `state/outbound.jsonl` и распознаются по id/тексту; сообщения бота «Wolves Coordinator» игнорируются (`ignoredSenders`). `chat-send.mjs` отправляет через group-only мост бота @wolves_coordinator_bot (файловая очередь `opencode-bot/data/group-bridge/outbox`), без приватных функций бота в группе.
4. **Следит за Minecraft** (задел на будущее): читает `run/agents-status.json`; новые аномалии (устаревший статус, сервер down, агент stuck/error/offline или молчит дольше порога) добавляются в очередь пробуждения. Пока файла нет — тихий no-op.
5. **Работает постоянно**: `supervisor.mjs` запускает `healer.mjs` и перезапускает его при выходе/падении с backoff 1–15 с; `healer.mjs` пишет heartbeat каждые 2 с, ловит ошибки по фазам (Telegram/Minecraft/OpenCode) и не завершается от разовых сбоев. Может «спать» между опросами (2 с тик, чат — 8 с, Minecraft — 15 с).

## Запуск и управление

```cmd
:: скрытый запуск через supervisor (без окна)
wscript G:\projects\WarMinecraft\healer\start-silent.vbs

:: проверка
G:\projects\WarMinecraft\healer\status.cmd

:: остановка (stop.flag → мягкое завершение → при необходимости kill)
G:\projects\WarMinecraft\healer\stop.cmd

:: отправить сообщение в общий чат от аккаунта «Владелец A?» (Telegram Web)
node G:\projects\WarMinecraft\healer\bin\chat-send.mjs "текст сообщения"
```

Файлы состояния: `healer.lock`, `supervisor.lock`, `healer.pid`, `state/heartbeat.json`, `state/supervisor.json`, `state.json`, `state/outbound.jsonl`, логи `healer.log` / `supervisor.log` (ротация healer.log при >1 МБ в `G:\trash\<дата>\projects\WarMinecraft\healer\`).

## Конфиг (`config.json`)

- `mainSessionId` — сессия главного агента, которую будим.
- `telegram.*` — CDP URL, chatId/chatTitle/chatUrl, интервал опроса, `ignoredSenders`, лимит длины текста.
- `opencode.*` — путь к модулю `opencode-bot/lib/opencode.mjs` (берём его `ServiceManager`; он читает `service.json` сам, пароль не логируется), список serviceStates, `minWakeIntervalMs` (антиспам, 45 с), `retryWakeAfterMs`, `maxPending`.
- `minecraft.*` — путь к `run/agents-status.json`, пороги `staleMs` (весь статус) и `agentStaleMs` (heartbeat агента).
- `paths.*` — файлы состояния/логов относительно `healer/`.

## Контракт статуса Minecraft (`run/agents-status.json`)

Оркестратор/серверный мод позже пишет JSON (атомарно) примерно так:

```json
{
  "updatedAt": 1798138000000,
  "server": { "ok": true },
  "agents": [
    { "name": "A1", "team": "A", "alive": true, "status": "building", "lastHeartbeat": 1798137995000 },
    { "name": "B2", "team": "B", "alive": true, "status": "stuck", "lastHeartbeat": 1798137995000 }
  ]
}
```

Хилер считает аномалиями: отсутствие/битый файл, `updatedAt` старше `staleMs`, `server.ok === false`, у живого агента статус `stuck|error|disconnected|offline|crashed` или `lastHeartbeat` старше `agentStaleMs`. `alive:false` (выбывший) не тревожит. Аномалии дедуплицируются по ключу и хранятся в `state.anomalyKeys`.

## Тесты и проверки

```cmd
node --test G:\projects\WarMinecraft\healer\tests\healer.test.mjs
node --check G:\projects\WarMinecraft\healer\healer.mjs
```

Покрыто: нормализация DOM-сообщений (продолжения без имени, свои сообщения, вложения, ActionMessage), baseline/дельта по id, фильтрация своих исходящих и игнорируемых ботов, формат промта, статус Minecraft (здоровый/устаревший/сервер/агенты), блокировка второго экземпляра и снятие lock.

## Ограничения и что дальше

- **Зависимость от Chrome Agents**: пока хилер читает Telegram Web через CDP-вкладку `06DCDA80…` в профиле Agents (`127.0.0.1:9222`). Если Chrome/вкладка закрыты — хилер жив, пишет ошибку в лог и переподключается/создаёт вкладку заново (`ensureChatTarget`). Личный профиль Chrome не используется.
- **Wolves Coordinator в группе пока молчит**: `opencode-bot` настроен `privateChatOnly: true`. Для общения через бота нужно разрешить группы и привязать сессию к группе — это изменение общего бота, требуется решение владельца. Сейчас общение в чате идёт от аккаунта «Владелец A?» через `chat-send.mjs`.
- **Автозапуск при загрузке Windows** не настроен (нужна задача планировщика/автозагрузка — вне G, по разрешению). Пока запускать `start-silent.vbs` после перезагрузки.
- **Контроль агентов Minecraft** пока в режиме мониторинга статуса; позже сюда добавим управление/рестарт агентов, проверку heartbeat сервера/процессов и алерты.
- Не логировать секреты: пароль OpenCode читается только внутри `ServiceManager`, токены Telegram не используются; `chat-send` пишет только текст и id сообщений.

## Файлы

```
healer/
  config.json            настройки
  healer.mjs             основной цикл: чат, Minecraft, пробуждение, heartbeat, lock
  supervisor.mjs         супервизор с перезапуском и stop.flag
  lib/cdp.mjs            минимальный CDP-клиент (Node WebSocket), создать/найти вкладку, eval
  lib/telegram-web.mjs   чтение DOM чата и отправка текста
  lib/parse.mjs          чистые функции нормализации/дедупликации/формата промта
  lib/opencode-bridge.mjs мост к OpenCode API через ServiceManager opencode-bot
  lib/minecraft-watch.mjs разбор run/agents-status.json и аномалии
  lib/lock.mjs           эксклюзивная блокировка по PID
  bin/chat-send.mjs      CLI отправки сообщения в чат
  bin/stop.mjs           мягкая -> жёсткая остановка
  bin/status.mjs         статус, heartbeat, pending, PID
  start-silent.vbs, start.cmd, stop.cmd, status.cmd
  tests/healer.test.mjs  10 тестов
```
