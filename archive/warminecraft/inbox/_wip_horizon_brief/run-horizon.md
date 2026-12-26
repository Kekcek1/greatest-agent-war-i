# Как запускается Horizon

По чекауту `tmp/horizon` (main, 2026-12-24) и `docs/native-client.md`, `docs/hosting.md`, `docs/agent-control.md`,
`docs/api/launch-reference.md`. Чекаут и архивы удалены; остались только бинарники.

## Бинарники в проекте (готовые)

Скачано с `dl.playhorizon.dev`, тег `nightly-2026-12-24-ee172b7`, SHA-256 сверены с подписанным списком
`releases.json`; Linux x86_64 (glibc). Лежат в `tmp/` (в `.gitignore`):

- `tmp/horizon-bin/client/` — `horizon-client`, `horizon-ctl`, `horizon-prepare`, `horizon-server`,
  `horizon-wasm-std.wasm`, `research-lock.json`, `PLAY.txt` (+ `tools/`, `exporters/`, `crates/`).
- `tmp/horizon-bin/server/` — `horizon-server`, `horizon-engine` (движок без аудио/контроллеров), `horizon-prepare`.

Ресурсов Minecraft внутри нет: нужен `horizon-prepare --prepare --server-jar ...` со своей копией MC 26.4.1.
Ожидаемый путь ресурсов: `tmp/horizon-bin/client/.local/horizon-client/26.4.1` (`horizon-prepare --check`).


## Что нужно (один раз)

- **Minecraft Java Edition 26.4.1** — своя копия, один раз запущенная официальным лаунчером; плюс `server.jar` 26.4.1
  (ссылка `downloads.server.url` в `versions/26.4.1/26.4.1.json`).
- **JDK 25** — для `horizon-prepare` (экспортеры Mojang-данных).
- Для сборки из чекаута: **Rust 1.90+** (stable). Python 3.11+ нужен только харнессам разработки.
- Horizon сам не скачивает и не поставляет файлы Minecraft. Подготовленные ресурсы — приватные, в git не класть.

Подготовка ресурсов из чекаута:

```sh
cargo run --release -p horizon-prepare -- --prepare --server-jar ~/Downloads/server.jar
cargo run --release -p horizon-prepare -- sounds        # ~380 МБ звуков из ассет-стора лаунчера
# проверить готовность:
target/release/horizon-prepare --check
```

- `--minecraft-dir PATH` — если лаунчер держит игру в другом месте; `--java-home PATH` — свой JDK 25.
- Результат: `.local/horizon-client/26.4.1/` (из чекаута) или `game-files/` (после install-скрипта),
  либо `resources/` в папке сервера, либо `[engine] resources` в `server.toml`.

## Путь 1 — готовые бинарники (без компиляции)

Установщик серверной части: `curl -fsSL https://dl.playhorizon.dev/install/install.sh | sh`
(ставит `horizon-server` и `horizon-prepare` в `~/.local/bin` и `game-files/`).

Лаунчер (клиент, если нет Minecraft-инсталляции): скачать с playhorizon.dev/download, затем:

```sh
horizon-launcher install latest
horizon-launcher account sign-in          # device-code, для online-аккаунта
horizon-launcher prepare --download       # скачивает 26.4.1 сам (нужен аккаунт-владелец)
horizon-launcher play                     # запуск клиента
```

На headless-хосте (VPS) лаунчер может поднять и сервер:
`horizon-launcher servers set-up` → `horizon-launcher servers create --name "..." --player Alex --accept-eula`
→ `horizon-launcher servers run "..." -- start`.

## Путь 2 — сборка из чекаута (справочно, чекаут сейчас удалён)

Понадобится, если бинарников nightly не хватит или нужны свежие правки: `git clone --depth 1 https://github.com/horizon-rust/horizon tmp/horizon`.

```sh
# сервер + подготовка
cargo build --release --locked -p horizon-server -p horizon-prepare
# движок сервера: без аудио и контроллеров
cargo build --release --locked -p horizon-game --no-default-features --bin horizon-client
mkdir -p server-bin
cp target/release/horizon-server target/release/horizon-prepare server-bin/
cp target/release/horizon-client server-bin/horizon-engine     # три программы держать рядом
# клиент с рендером
cargo run --release -p horizon-game -- --render-distance 12
# быстрая линковка для разработки:
cargo build --profile fast -p horizon-game   # target/fast/horizon-client
```

Проверка опций конкретной сборки: `horizon-client --help`, `horizon-client --launch-api`,
`horizon-server version`, `horizon-ctl help`.

## Сервер

```sh
mkdir my-server && cd my-server
horizon-server init --eula --offline --world survival --seed 12345 --port 25565 \
  --whitelist --player Agent01 --op Agent01 --yes      # --offline = online_mode false
horizon-server start                                    # или `run` — на переднем плане с консолью
horizon-server status                                   # TPS, MSPT, игроки, чанки, RAM
horizon-server logs -f
horizon-server cmd say hello
horizon-server stop
```

- `--offline` выключает проверку аккаунтов; такой сервер держать только в LAN/tailnet.
- Остальных агентов добавить: `horizon-server whitelist add AgentXX` (на offline-сервере пишется offline-UUID).
- Основные ключи `server.toml`: `[server] online_mode`, `whitelist`, `view_distance`; `[world]`; `[properties]`;
  `[engine] path/resources`; `[anticheat] enabled = false` (на PoC для агентов); изменения — после рестарта.
- Управление/агенты: `horizon-server mcp` (stdio), веб-панель `horizon-server panel`, control API `[api]`.

## Клиент агента

Игра запускается как `horizon-client` (или через `horizon-ctl launch ...`, или лаунчером). Ключевые опции:

| Опция | Что делает |
|---|---|
| `--headless` | без дисплея, окна и рендера; только команды через control socket (скриншотов нет) |
| `--offscreen` | рендер без окна; скриншоты работают |
| `--control` / `--control-socket PATH` | включить control socket / свой путь сокета |
| `--server HOST[:PORT]` (или `--quickPlayMultiplayer`) | зайти на сервер сразу при старте |
| `--name NAME` | ник в мультиплеере (иначе генерируется и хранится в `horizon-player.txt`) |
| `--game-dir DIR`, `--player-dir DIR`, `--home DIR` | изоляция нескольких игр: packs/моды, личные файлы игрока, логи |
| `--resources PATH` | подготовленные ресурсы |

Пример на агента (8 инстансов, у каждого свой сокет, ник и папки):

```sh
BIN="$PWD/tmp/horizon-bin/client"; RES="$BIN/.local/horizon-client/26.4.1"
$BIN/horizon-client --resources "$RES" --headless --control \
  --control-socket /run/user/1000/horizon-agent1.sock \
  --server 127.0.0.1:25565 --name Agent01 \
  --game-dir /srv/aw/agents/01/game --home /srv/aw/agents/01/home --player-dir /srv/aw/agents/01/player
```

Через CLI-обёртку (сама находит бинарник и ждёт готовности; лишние аргументы уходят в игру):

```sh
horizon-ctl launch --headless --server 127.0.0.1:25565 --name Agent01 --wait
# или: horizon-ctl launch --headless --quickPlayMultiplayer 127.0.0.1:25565 --name Agent01 --wait
```

## Управление агентом и MCP

- Сокет по умолчанию: `$HORIZON_CONTROL`, иначе `$XDG_RUNTIME_DIR/horizon-control.sock`; на Windows —
  localhost TCP + токен в JSON-файле. Свой путь — `--control-socket PATH` у клиента и `--socket PATH` у `horizon-ctl`.
- CLI: `horizon-ctl --socket PATH state`, `inventory`, `goto X Y Z`, `look-at`, `break X Y Z`, `place ...`, `attack`,
  `events`, `wait-for event hurt --timeout 30`, `chat ...`, `screenshot ...`, `quit`.
- MCP (stdio, JSON-RPC): `horizon-ctl --socket PATH mcp` — по одному серверу на агента:

```json
{"mcpServers":{"horizon-agent1":{"command":"horizon-ctl","args":["--socket","/run/user/1000/horizon-agent1.sock","mcp"]}}}
```

- `horizon-launcher mcp` — один MCP на лаунчер и `game_*`, `horizon-server mcp` — управление сервером.
- `--control` открывает сокет на время запущенной игры; включается только у игр, запущенных агентом/с `--control`
  или при Agent Control On в настройках; выключатель `noAi` отключает весь агентский контур.

## Подводные камни (проверить в PoC)

- 8 headless-клиентов на одном хосте: 8 процессов движка + 8 сокетов + 8 MCP-сессий; RAM/CPU на клиента неизвестны — замерить.
- Скриншоты/камера/панорамы требуют `--offscreen` или окно (`--headless` их не даёт).
- В `docs/anticheat.md`: у нативного мод-API пока нет хуков на движение игрока/тайминг пакетов; античит живёт в
  сервере, `[anticheat] enabled = false` его выключает.
- Серверные native-моды: в `horizon-mods` (отдельный репозиторий); чтобы сервер поднял native-мода экспорт,
  `horizon-launcher native-build FOLDER --server-output DIR --version TAG --trust-native-code` и
  `horizon-server config set engine.path=/abs/horizon-engine`, затем `restart`.
