# PoC-журнал Horizon: стенд 8 headless-клиентов

Дата: 2026-12-24. Сервер: `hosaka` (LAN SSH), Arch Linux x86_64, 16 CPU, 15 GiB RAM + 12 GiB swap, NVIDIA RTX 2060 6 ГБ, `/home` 30 ГБ свободно.
Версия Horizon: `nightly-2026-12-24-ee172b7` (MC 26.4.1). ARK-контейнер `asa-server-1` (~10.7 GiB) остановлен владельцем на время стенда (`docker stop -t 120`, мир сохранён).

## Что поднято

- Каталог: `~/aw/tmp/horizon-bin/{client,server}`, ресурсы `~/aw/tmp/horizon-bin/client/.local/horizon-client/26.4.1`, `horizon-prepare --check` → exit 0.
- Сервер: `~/aw/aw-poc/server`, `horizon-server init --eula --offline --world survival --seed 12345 --port 25565 --whitelist --player Agent01 --yes`.
  - whitelist: Agent01…Agent08; OP у агентов **снят** (`deop Agent01`, `ops.json` пуст);
  - `server.toml`: `[anticheat] enabled = false`, `backups.every=30m`, `backups.keep=12`, `server.max_players=10`, `server.motd="Greatest Agent War I"`.
- 8 клиентов: `~/aw/scripts/agents.sh start` → `Agent01…Agent08` (каждый свой `--headless --control --control-socket ~/aw/tmp/aw-run/run/agentNN.sock`, свои `game/home/player`, pid и лог).
- Per-agent MCP: `~/aw/scripts/mcp-configs.sh` → `~/aw/tmp/aw-run/mcp/AgentNN/mcp.json` (`horizon-ctl --socket … mcp`).

## Замеры

**Idle (8 клиентов в мире, 0 movement):**

| Метрика | Значение |
|---|---|
| Игроков | 8/10, 675 chunks loaded |
| TPS | 20.1–20.3 |
| MSPT | 1.6 ms (сервер без игроков) → 10–11 ms avg, P95 18–20 ms (8 клиентов) |
| RAM сервера (`horizon-engine`) | 0.46–0.50 GB |
| RAM 8 × `horizon-client` | ~3.26–3.29 GiB RSS |
| RAM всего | used 6.1–6.2 GiB, available ~9.3 GiB (из 15 GiB) |
| Swap | 3.5 GiB used |

**Движение (3 раунда × 8 агентов `goto` в 4 точки вокруг спавна, ~60–90 с):**

| Метрика | Значение |
|---|---|
| TPS | 20.0–20.1 |
| MSPT | 11.2 → 12.0 ms avg, P95 18.2–21.3 ms |
| RAM сервера | 0.50 GB |
| RAM 8 клиентов | 3.29 GiB |
| Все агенты | живы, health 20, screen playing, позиции изменились (разошлись по точкам) |

Критерии Фазы 1: TPS ≥ 19.5 — **OK**; MSPT < 40 ms — **OK**; всё ≤ 8 ГБ — **OK** (по факту ~4 GiB клиенты+сервер, ~6.2 GiB used с GUI/swap).

## Проверка возможностей (Agent01, `horizon-ctl`)

- MCP: `initialize` + `tools/list` → **107 tools**.
- `state` → JSON (position, gamemode survival, health 20, food 20, screen playing).
- `find-block birch_log 64` → ближайшие блоки (`count=66`, nearest [89,139,-36]).
- `goto 89 139 -36 --near 2` → `arrived=true`.
- `break 90 139 -37` (лист) → `ok=true`, `drops={}`, `ticks=6`; `collect` → ok; `inventory` → пусто (лист без дропа).
- Ограничение: `break` ругается «no face visible», если ствол закрыт листвой — путь/выбор блока должен учитывать видимую грань; для агентов это нормальное поведение (нужно подходить с свободной стороны).
- `events --limit 5` → chat-события (`AgentNN joined the game`), `last=7`.

## Замечено / исправлено

- В `scripts/agents.sh` был `horizon-ctl --json state` — у `horizon-ctl` нет `--json`; заменено на `state` (вывод уже JSON). Исправление в этом же PR.
- `horizon-server` `init` по умолчанию делает Agent01 OP — снимаем `deop Agent01` (агентам OP не даётся).
- `[anticheat]` нет в `config`-списке (закомментирован в `server.toml`) — добавлен вручную `[anticheat] enabled=false`.
- На сервере 15 GiB RAM (в разговоре приписывали 16) — по факту; без остановки ARK свободно было 1.2 GiB, не хватило бы 8 клиентам.
- GPU RTX 2060 6 ГБ (не 7).

## Деплой agentwar-core (native .hmod, сборка Tolyan)

- Установлен `horizon-launcher` 0.2.124 (AppImage, `~/aw/squashfs-root/AppRun`), установлена версия `nightly-2026-12-24-ee172b7`, ресурсы подготовлены из PrismLauncher (`prepare --minecraft`), прокси Sparky `127.0.0.1:10707`.
- Сборка серверного экспорта: `horizon-launcher native-build ~/aw/mods/agentwar-core --server-output ~/aw/engine --version nightly-2026-12-24-ee172b7 --trust-native-code` → `~/aw/engine/horizon-engine` + `horizon-native-mods/` + `native-mods.json` (mod `agentwar_core` 0.1.0).
- Правки для сборки из исходника `mods/agentwar-core`: в `horizon-mod.toml` добавлено `capabilities = ["registries"]` (обязательное поле); в `src/lib.rs` — `block_id(&old_state)` / `block_id(&new_state)` (было `block_id(String)`).
- Сервер переключён: `config set engine.path=/home/hosaka/aw/engine/horizon-engine` + restart; `AGENTWAR_EVENTS_FILE=/home/hosaka/aw/state/events.jsonl`.
- Проверено: мод загружен, `~/aw/state/events.jsonl` пишется: `join`, `chat`, `death`, `respawn` (напр. `{"ts":...,"type":"join","actor":"Agent04"}`); события игрока с `data.cause`.
- Наблюдение: после рестарта сервера часть агентов зашла в позициях ниже земли и умерла (death в том же тике); `horizon-ctl respawn` вернул их в игру, `respawn`-события в логе есть. На проде перед/после рестарта — проверять позиции/делать `respawn`; для permadeath/правил выбывания это уже не актуально (без перманентной смерти).
- Сервер: 8 игроков, TPS 20.0, MSPT 4.5 мс (P95 6.9 мс) после прогрева; RAM engine 0.54 ГБ.

## Что дальше

- Deploy `.hmod agentwar-core` + режиссёра (Ai Hub) на `~/aw` и проверить счёт статистики/ивентов.
- Нагрузочный тест с render-камерой + OBS (6 ГБ GPU, CPU/RAM/GPU).
- Проверить friendly fire/PvP-флаг, `gamemode spectator` для permadeath (консоль `horizon-server cmd`).
- Стенд оставлен запущенным (сервер + 8 клиентов) для следующего шага; ARK остаётся остановленным.
