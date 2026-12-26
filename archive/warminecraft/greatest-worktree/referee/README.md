# AgentWar Referee (Rust, clean architecture)

MVP-режиссёр для проекта «Величайшая война агентов I». Чистое ядро (`domain`, `usecase`) без IO; тонкие адаптеры (`adapter-horizon`) вызывают `horizon-ctl`/`horizon-server` и пишут файлы; контроллер — `crates/app`.

## Что делает MVP

- Опрашивает 12 агентов (6+6: Волки — `Agent09`–`Agent14`, Вороны — `Agent01`–`Agent06`; `Agent07`/`Agent08` вне состава 6+6 и игнорируются): `horizon-ctl --socket <sock> state` (без `--json`), обновляет heartbeat/status/health. Раскладка команд 6+6 используется и для подсчёта килов/урона/побед по кровати; имена вне 6+6 в `AW_AGENTS` пропускаются.
- Пишет атомарно `agents-status.json` для хилого каждые `AW_TICK_MS` (по умолчанию 2 с).
- Считает фазу: `peace` → `war` → `ended` по расписанию (`AW_MATCH_START` + `AW_PEACE_HOURS`=72 + `AW_WAR_HOURS`=24) **или** фиксированную `AW_PHASE`, если `AW_MATCH_START` не задан.
- **PvP-флаг (v0.4.7):** при смене фазы режиссёр отправляет консолью `gamerule pvp false` (peace/ended) или `gamerule pvp true` (war); отключается `AW_SET_PVP=0`.
- **Авто-респавн (v0.4.6):** если агент жив по сокету, но `health<=0` или `status` = death/dead — режиссёр вызывает `horizon-ctl --socket … respawn` (cooldown 5 с на агента; в обеих фазах, перманентной смерти нет); смерти от мобов не идут в зачёт победы.
- **Победа по кровати (v0.4.4, половины кровати с v0.5.5):** если заданы `AW_BED_WOLVES`/`AW_BED_RAVENS` (`x,y,z`), читает `AW_GAME_EVENTS_FILE` (по умолчанию `<state>/events.jsonl`, пишет мод `agentwar-core`) и ищет `block_break` с блоком-кроватью в координатах кровати противника во время `war`. Кровать занимает две соседние клетки по x/z на одном y: конфиг `bed_pos` — любая половина, вторая принимается как соседняя по x/z на том же y (формат `x,y,z` не меняется). При победе: `phase="ended"`, `winner="wolves"|"ravens"`, объявление `say [AgentWar] WINNER: …`, поле `bed_pos` в статусе пишется всегда (если координаты заданы).
- Пишет `referee.jsonl`: смены фазы/статуса агента/ошибок (без дублей).
- При смене фазы шлёт в чат консолью: `horizon-server --dir <AW_SERVER_DIR> cmd say [AgentWar] phase: <phase> ...` (`AW_ANNOUNCE=0` отключает).
- **PvP-килы, урон и таймаут (v0.4.11 / v0.5.2):** режиссёр читает `death`-события мода (`data.killer` — имя агента-атакующего) и `damage`-события (`actor` — атакующий, `data.victim`, `data.amount`), считает PvP-килы и PvP-урон врагов в окне `war` (свои, мобы/окружение игнорируются). При `ended` без победы по кровати победитель выбирается по килам; при равенстве килов — по нанесённому урону (эпсилон 1e-6); при равенстве обоих — `say [AgentWar] TIMEOUT: draw`. Объявления таймаута содержат килы и урон. В статусе в фазах `war`/`ended` появляется `stats: {kills: {wolves, ravens}, damage: {wolves, ravens}}`.
- Пока не считает лимиты лавы-огня, проверку крепости и не применяет правила фаз/PvP в моде — только логи и подсчёт.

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
cd ~/aw/referee   # положить бинарник agentwar-referee и запускать через supervisor/systemd-run/nohup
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
| `AW_CTL` | `$HOME/aw/tmp/horizon-bin/client/horizon-ctl` | путь к `horizon-ctl` |
| `AW_SOCKET_DIR` | `$HOME/aw/tmp/aw-run/run` | каталог `agentNN.sock` |
| `AW_SERVER_BIN` | `horizon-server` | бинарник сервера для консоли |
| `AW_SERVER_DIR` | `$HOME/aw/aw-poc/server` | `--dir` сервера |
| `AW_STATE_DIR` | `$HOME/aw/state` | каталог состояния |
| `AW_STATUS_FILE` | `<state>/agents-status.json` | статус для хилого |
| `AW_REFEREE_FILE` | `<state>/referee.jsonl` | события режиссёра |
| `AW_AGENTS` | `Agent09…Agent14, Agent01…Agent06` (12) | список агентов через пробел/запятую; имена вне 6+6 игнорируются |
| `AW_TICK_MS` | `2000` | период опроса |
| `AW_MATCH_START` | — | unix-время старта матча (сек); если задано — фазы по таймеру |
| `AW_PEACE_HOURS` | `72` | длительность «Зари» |
| `AW_WAR_HOURS` | `24` | длительность «Войны» |
| `AW_PHASE` | `peace` | фиксированная фаза, если нет `AW_MATCH_START` |
| `AW_BED_WOLVES` | — | координаты кровати Волков `x,y,z` (или через пробел) |
| `AW_BED_RAVENS` | — | координаты кровати Ворон `x,y,z` |
| `AW_GAME_EVENTS_FILE` | `<state>/events.jsonl` | JSONL-события мода `agentwar-core`: bed-win (`block_break`), PvP-килы (`death` + `killer`), PvP-урон (`damage`) |
| `AW_ANNOUNCE` | `1` | объявления фаз в чат через консоль |
| `AW_ONCE` / `--once` | — | один тик и выход (для проверки) |

## Форматы

`agents-status.json`:
```json
{
  "updatedAt": 1798138000000,
  "phase": "peace",
  "bed_pos": { "wolves": [10, 64, 10], "ravens": [-10, 64, -10] },
  "stats": {
    "kills": { "wolves": 2, "ravens": 1 },
    "damage": { "wolves": 18.50, "ravens": 12.25 }
  },
  "server": { "ok": true },
  "agents": [
    { "name": "Agent09", "team": "wolves", "alive": true, "status": "playing", "health": 20.0, "lastHeartbeat": 1798137998000 }
  ]
}
```
`lastHeartbeat` — время последнего успешного опроса (unix ms); при недоступном сокете `status: "disconnected"`, в `referee.jsonl` — `agent_error`.

`referee.jsonl` — по строке JSON: `{"ts":<ms>,"phase":"peace","type":"phase|agent_status|agent_error","actor":"Agent01","text":"..."}`.

`events.jsonl` (путь `~/aw/state/events.jsonl`) пишет мод `mods/agentwar-core` (`join/leave/chat/death/respawn/damage/block_break/block_place`); `death` в PvP содержит `data.killer`, `damage` — `actor` (атакующий), `data.victim`, `data.amount` (урон до брони/щита, 2 знака) и `data.cause` (тип урона). Режиссёр читает `block_break` (bed-win), `death` (PvP-килы) и `damage` (PvP-урон/таймаут).

## Ограничения MVP

- Победа по кровати и `bed_pos`/`winner` работают (v0.4.4; вторая половина кровати — v0.5.5); PvP-килы и таймаут по килам — v0.4.11; тайбрейк по PvP-урону — v0.5.2. Урон логируется до брони/щита/поглощения (входящий урон из `living_incoming_damage`), поэтому это не «эффективный» урон по здоровью. Нет лимитов лавы-огня, проверки крепости и enforcement friendly-fire на стороне режиссёра (friendly-fire — в моде, v0.4.8).
- `state` парсится гибко (ищет `health`/`screen`/`gamemode` в JSON); если Horizon изменит схему — адаптер поправим по логу.
- Консольная команда `say` передаётся токенами; если CLI требует иначе — поправим адаптер.
