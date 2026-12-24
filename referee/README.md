# AgentWar Referee (Rust, clean architecture)

MVP-режиссёр для проекта «Величайшая война агентов I». Чистое ядро (`domain`, `usecase`) без IO; тонкие адаптеры (`adapter-horizon`) дергают `horizon-ctl`/`horizon-server` и пишут файлы; контроллер — `crates/app`.

## Что делает MVP

- Опрашивает 8 агентов: `horizon-ctl --socket <sock> state` (без `--json`), обновляет heartbeat/status/health.
- Пишет атомарно `agents-status.json` (его читает WarHealer) каждые `AW_TICK_MS` (по умолчанию 2 с).
- Считает фазу: `peace` → `war` → `ended` по расписанию (`AW_MATCH_START` + `AW_PEACE_HOURS`=72 + `AW_WAR_HOURS`=24) **или** фиксированную `AW_PHASE` (`peace`/`war`/`ended`), если `AW_MATCH_START` не задан.
- Пишет `referee.jsonl`: события смены фазы/статуса агента/ошибок (без дублей).
- При смене фазы шлёт в чат консолью: `horizon-server --dir <AW_SERVER_DIR> cmd say [AgentWar] phase: <phase> ...` (`AW_ANNOUNCE=0` отключает).
- Пока не считает PvP-убийства/очки/лимиты — это следующий слой после `agentwar-core` events (`events.jsonl`).

## Сборка и тесты (WSL/Linux)

```sh
cd referee
cargo fmt --all -- --check
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace
cargo build --release -p aw-referee   # target/release/agentwar-referee
```

## Запуск на сервере

```sh
cd ~/aw/referee   # положить бинарник agentwar-referee и запускать, например, через systemd-run/nohup/supervisor
AW_CTL="$HOME/aw/tmp/horizon-bin/client/horizon-ctl" \
AW_SOCKET_DIR="$HOME/aw/tmp/aw-run/run" \
AW_SERVER_BIN="horizon-server" \
AW_SERVER_DIR="$HOME/aw/aw-poc/server" \
AW_STATE_DIR="$HOME/aw/state" \
AW_PHASE=peace \
./agentwar-referee
```

Проверка один тик: `./agentwar-referee --once` (или `AW_ONCE=1`).

## Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `AW_CTL` | `/home/hosaka/aw/tmp/horizon-bin/client/horizon-ctl` | путь к `horizon-ctl` |
| `AW_SOCKET_DIR` | `/home/hosaka/aw/tmp/aw-run/run` | каталог `agentNN.sock` |
| `AW_SERVER_BIN` | `horizon-server` | бинарник сервера для консоли |
| `AW_SERVER_DIR` | `/home/hosaka/aw/aw-poc/server` | `--dir` сервера |
| `AW_STATE_DIR` | `/home/hosaka/aw/state` | каталог состояния |
| `AW_STATUS_FILE` | `<state>/agents-status.json` | статус для хилого |
| `AW_REFEREE_FILE` | `<state>/referee.jsonl` | события режиссёра |
| `AW_AGENTS` | Agent01…Agent08 | список агентов через пробел/запятую |
| `AW_TICK_MS` | `2000` | период опроса |
| `AW_MATCH_START` | — | unix-время старта матча (сек); если задано — фазы по таймеру |
| `AW_PEACE_HOURS` | `72` | длительность «Зари» |
| `AW_WAR_HOURS` | `24` | длительность «Войны» |
| `AW_PHASE` | `peace` | фиксированная фаза, если нет `AW_MATCH_START` |
| `AW_ANNOUNCE` | `1` | объявления фаз в чат через консоль |
| `AW_ONCE` / `--once` | — | один тик и выход (для проверки) |

## Форматы

`agents-status.json`:
```json
{
  "updatedAt": 1798138000000,
  "phase": "peace",
  "server": { "ok": true },
  "agents": [
    { "name": "Agent01", "team": "wolves", "alive": true, "status": "playing", "health": 20.0, "lastHeartbeat": 1798137998000 }
  ]
}
```
`lastHeartbeat` — время последнего успешного опроса (unix ms); при недоступном сокете `status: "disconnected"`, в `referee.jsonl` — `agent_error`.

`referee.jsonl` — по строке JSON: `{"ts":<ms>,"phase":"peace","type":"phase|agent_status|agent_error","actor":"Agent01","text":"..."}`.

`events.jsonl` (путь `/home/hosaka/aw/state/events.jsonl`) пишет мод `mods/agentwar-core` (join/leave/chat/death/respawn/block_break/block_place); режиссёр его пока не читает (следующий шаг — kill-scoring/N-побед, лимиты лавы/огня, фазы PvP/ff).

## Ограничения MVP

- Нет kill-scoring/победы по N убийствам, нет enforcement PvP/friendly-fire/лимитов — это следующий шаг.
- `state` парсится гибко (ищет `health`/`screen`/`gamemode` в JSON); если Horizon изменит схему — адаптер поправим по логу.
- Консольная команда `say` передаётся токенами; если CLI требует иначе — поправим адаптер.
