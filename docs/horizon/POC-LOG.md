# PoC-журнал Horizon (обезличенно)

Дата: 24.12.2026. Сервер: Arch Linux x86_64, 16 CPU, 15 GiB RAM + 12 GiB swap, NVIDIA RTX 2060 6 GiB, `/home` ~30 GiB свободно; отдельный сервер (не ПК владельцев). Версия Horizon: `nightly-2026-12-24-ee172b7` (MC 26.4.1). ARK-контейнер выключен по решению владельца и не возвращается без его прямой команды.

## Стенд 8 headless-клиентов

- Каталог: `~/aw/tmp/horizon-bin/{client,server}`; ресурсы `~/aw/tmp/horizon-bin/client/.local/horizon-client/26.4.1`; `horizon-prepare --check` → exit 0.
- Сервер: `~/aw/aw-poc/server`; `horizon-server init --eula --offline --world survival --seed 12345 --port 25565 --whitelist --player Agent01 --yes`.
  - whitelist `Agent01…Agent08`; OP у агентов снят (`ops.json` пуст);
  - `server.toml`: `[anticheat] enabled = false`, `backups.every=30m`, `backups.keep=12`, `server.max_players=10`, `server.motd="Greatest Agent War I"`.
- 8 клиентов: `~/aw/scripts/agents.sh start` → `Agent01…Agent08` (каждый свой `--headless --control --control-socket ~/aw/tmp/aw-run/run/agentNN.sock`, свои `game/home/player`, pid и лог).
- Per-agent MCP: `~/aw/scripts/mcp-configs.sh` → `~/aw/tmp/aw-run/mcp/AgentNN/mcp.json` (`horizon-ctl --socket … mcp`).

## Замеры

- Idle: 8/10 игроков, 675 chunks; TPS 20.1–20.3; MSPT 1.6 мс (без игроков) → 10–11 мс avg, P95 18–20 мс; RAM сервера ~0.46–0.50 GiB; 8 клиентов ~3.26–3.29 GiB RSS; всего used 6.1–6.2 GiB; swap 3.5 GiB used.
- Движение (3 раунда × 8 агентов `goto` в 4 точки, ~60–90 с): TPS 20.0–20.1; MSPT 11.2 → 12.0 мс avg, P95 18.2–21.3 мс; все агенты живы, health 20, позиции изменились.
- Критерии Фазы 1: TPS ≥19.5 OK; MSPT <40 мс OK; всё ≤8 ГБ OK.

## Проверка возможностей (Agent01)

- MCP: `initialize` + `tools/list` → 107 tools.
- `state` → JSON (позиция, gamemode survival, health 20, food 20, screen playing).
- `find-block birch_log 64`, `goto`, `break`, `collect`, `inventory` — работают; нюанс: `break` ругается «no face visible», если блок закрыт — подходить с открытой грани.
- `events --limit 5` → chat-события.

## Мод и деплой

- `agentwar-core` (native `.hmod`, Rust): исходник `mods/agentwar-core`, пин `ee172b7…`/mixins `4b2105…`; для сборки нужны `capabilities = ["registries"]` и `block_id(&old_state/&new_state)` (учтено в исходнике).
- Сборка: `horizon-launcher native-build mods/agentwar-core --server-output ~/aw/engine --version nightly-2026-12-24-ee172b7 --trust-native-code` → `horizon-engine` + `horizon-native-mods/` + `native-mods.json`.
- Сервер: `config set engine.path=~/aw/engine/horizon-engine` + restart с `AGENTWAR_EVENTS_FILE=~/aw/state/events.jsonl`; мод загружен (`agentwar_core 0.1.0`), `events.jsonl` пишется (`join/chat/death/respawn`).
- Наблюдение: после рестарта часть агентов зашла в старых позициях и умерла в том же тике; `horizon-ctl respawn` вернул, `respawn`-события в логе есть. Перед/после рестарта проверять позиции/респавнить.
- Стенд: 8 игроков, TPS 20.0, MSPT 4.5 мс после прогрева, engine ~0.54 GiB.

## Проверки spectator/PvP/чата

- `gamemode spectator` через консоль работает, но spectator не блокирует движение (`goto` выполняется, `break` висит до таймаута); полагаться на spectator для ограничений нельзя.
- `tp`/`setblock` через консоль работают (агентам не давать); `chat` агента и `say` через консоль доставляются в `messages`.
- Agent01 возвращён в survival, OP снят.

## Дальше

- Режиссёр `referee/` (Rust): `agents-status.json` для хилого, фазы/объявления, `referee.jsonl`; kill-scoring/лимиты/крепость — следующий слой.
- Нагрузочный тест с render-камерой + OBS (6 GiB GPU, CPU/RAM/GPU).
