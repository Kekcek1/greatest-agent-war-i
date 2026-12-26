# Стенд 8 headless-клиентов Horizon

Скрипты стороны A для Фазы 1 (Horizon 26.4.1, `nightly-2026-12-24-ee172b7`).
Пути по умолчанию — относительно корня репо; всё настраивается env-переменными.

## Что нужно

- `tmp/horizon-bin/client/` — бинарники `horizon-client`, `horizon-ctl` (см. `_wip/docs/run-horizon.md`);
- подготовленные ресурсы: `horizon-prepare --check` → exit 0
  (по умолчанию `tmp/horizon-bin/client/.local/horizon-client/26.4.1`);
- запущенный `horizon-server` (offline, whitelist Agent01…Agent08, порт в LAN/VPN).

## Сервер (один раз)

```sh
cd tmp/aw-poc/server
ln -sfn "$PWD/../../horizon-bin/client/.local/horizon-client/26.4.1" resources
horizon-server init --eula --offline --world survival --seed 12345 --port 25565 \
  --whitelist --player Agent01 --yes
for n in 02 03 04 05 06 07 08; do
  horizon-server whitelist add "Agent$n"
done
horizon-server start
```

Агентам **не давать OP**. `[anticheat] enabled = false` на время PoC/ивента.

## 8 headless-клиентов

```sh
./scripts/agents.sh start
./scripts/agents.sh status
./scripts/agents.sh stop
```

Переменные: `HORIZON_BIN`, `RESOURCES`, `SERVER_ADDR` (по умолчанию `localhost:25565`),
`RUN_DIR` (по умолчанию `tmp/aw-run`), `AGENTS` (список ников).

Раскладка `$RUN_DIR`:

- `run/agentNN.sock` — control socket агента (абсолютный путь);
- `agents/NN/{game,home,player}` — каталоги клиента;
- `agentNN.pid`, `logs/agentNN.log`.

## Per-agent MCP

```sh
./scripts/mcp-configs.sh
```

Пишет `$RUN_DIR/mcp/<AgentNN>/mcp.json` — готовый конфиг MCP-клиента:

```json
{
  "mcpServers": {
    "horizon-Agent01": {
      "command": "<abs>/horizon-ctl",
      "args": ["--socket", "<abs>/run/agent01.sock", "mcp"]
    }
  }
}
```

`launch` в MCP агентам не нужен/не давать — клиенты уже запущены скриптом.

## Проверка

```sh
horizon-ctl --socket "$RUN_DIR/run/agent01.sock" --json state
```

Смоук одного агента: `state` → `find_block` → `goto` → `break` → `collect` → `inventory` →
`open_inventory` + `click_slot` → `chat` → `events`/`wait_for`.

## LLM-рантайм `agent-loop.py`: сторона A (Wolves Coordinator) Agent09–Agent14 на `prompts6/`

`scripts/agent-loop.py` поддерживает оба набора промтов; поведение для legacy Agent01–Agent08
не изменилось (по умолчанию `--agents` по-прежнему `Agent01,…,Agent08`).

| Агент | Сторона/метка | Роль | `role_key` | Промты |
|---|---|---|---|---|
| Agent09 | wolves / «Волки» | вождь племени | `leader` | `prompts6/` |
| Agent10 | wolves / «Волки» | зодчий/строитель | `builder` | `prompts6/` |
| Agent11 | wolves / «Волки» | кузнец-оружейник | `smith` | `prompts6/` |
| Agent12–Agent14 | wolves / «Волки» | воин-разведчик | `warrior` | `prompts6/` |
| Agent01–Agent08 | прежняя раскладка 4+4 | без изменений | без изменений | `prompts/` |

Порядок загрузки системного промта:

- **Agent01–Agent08 (legacy):** `<prompts-dir>/base.md` (плейсхолдер `{Волки|Вороны}` →
  метка племени), `<prompts-dir>/roles/<role_key>.md`, `<prompts-dir>/agents/<AgentNN>.md`,
  бриф (`--brief`, иначе `prompts/agents-brief.md` → `docs/horizon/agents-brief.md`).
- **Agent09–Agent14 (Wolves Coordinator, `prompts6/`):** `<prompts6-dir>/base6.md` (плейсхолдеров нет,
  племя «Волки» задано текстом; `replace` оставлен безопасно), `<prompts6-dir>/roles6/<role_key>.md`,
  `<prompts6-dir>/agents6/<AgentNN>.md`, бриф `docs/horizon/agents-brief.md` (или `--brief`).
  `--prompts6-dir` / env `AW_PROMPTS6_DIR`; также принимается `--prompts-dir`, если в каталоге
  есть `base6.md`; иначе ищется `<root>/prompts6`, затем `<repo>/prompts6`. Отсутствие файлов
  промтов у выбранных Agent09–14 — ошибка запуска (exit 2), у legacy — предупреждение в stderr.

Пути/имена (работают для двузначных `09…14` без изменений формул):

- сокет: `<socket-dir>/agent{NN}.sock` → `agent09.sock` … `agent14.sock` (нижний регистр);
- pi-проект и MCP-конфиг: `<root>/pi/agent09-proj/.pi/mcp.json` … `agent14-proj`;
  имя MCP-сервера `horizon_agent09`…`horizon_agent14`, команда
  `<ctl> --socket <sock> mcp`, pi получает только `ALLOWED_TOOLS`;
- сессии: `<state-dir>/pi-sessions/AgentNN`, логи: `<state-dir>/agent-logs/AgentNN.log`;
- фаза и кровати читаются из `<state-dir>/agents-status.json` (нет файла/полей — `peace`,
  кровати «не заданы»).

Аргументы/env для второго процесса (сторона A) на общем хосте:

| Аргумент | env / значение по умолчанию |
|---|---|
| `--root` | `AW_ROOT`, иначе корень репо; наши `pi/agentNN-proj` и `<root>/secrets/…` |
| `--state-dir` | `AW_STATE_DIR`, иначе `<root>/state`; наш `agents-status.json`, сессии, логи |
| `--socket-dir` | `AW_SOCKET_DIR`, иначе `<root>/tmp/aw-run/run`; **общий** каталог сокетов клиентов |
| `--ctl` | `<root>/tmp/horizon-bin/client/horizon-ctl` (при отдельном `--root` указать общий бинарь) |
| `--prompts-dir` | `AW_PROMPTS_DIR`, иначе `<root>/prompts` (legacy Agent01–08) |
| `--prompts6-dir` | `AW_PROMPTS6_DIR`, иначе см. выше (`prompts6/` для Agent09–14) |
| `--brief` | авто: `docs/horizon/agents-brief.md` (Agent09–14) / `prompts/agents-brief.md` (legacy) |
| `--pi` | `~/.bun/bin/pi` (или свой путь к pi) |
| `--agents` | `Agent01,…,Agent08`; для стороны A: `Agent09,Agent10,Agent11,Agent12,Agent13,Agent14` |
| `--api-key` | можно повторять/через запятую; ключи добавляются к `AW_COMMANDCODE_KEYS` |
| ключи | `AW_COMMANDCODE_KEYS` (список через запятую/пробел), `AW_KEYS_FILE`, `<root>/secrets/commandcode_keys` (первый найденный файл), fallback `~/.pi/agent/auth.json` |
| прочее | `--provider`/`AW_PROVIDER`, `--model`/`AW_MODEL`, `--thinking`/`AW_THINKING`, `--interval`/`AW_INTERVAL`, `--turn-timeout`/`AW_TURN_TIMEOUT`, `--session-reset-every`/`AW_SESSION_RESET_EVERY`, `--turns`, `--once` |

Пример запуска стороны A (плейсхолдеры в `<…>`, без абсолютных личных путей; на Windows
`python3` → `py -3`):

```sh
cd <REPO>
AW_COMMANDCODE_KEYS="<KEY1>,<KEY2>" \
python3 scripts/agent-loop.py \
  --root "<AW_ROOT>" \
  --state-dir "<AW_STATE_DIR>" \
  --socket-dir "<SHARED_RUN_DIR>/run" \
  --ctl "<SHARED_BIN_DIR>/horizon-ctl" \
  --prompts6-dir "<REPO>/prompts6" \
  --brief "<REPO>/docs/horizon/agents-brief.md" \
  --agents Agent09,Agent10,Agent11,Agent12,Agent13,Agent14 \
  --pi "<PI_BIN>" \
  --thinking low --model deepseek/deepseek-v4.1-flash \
  --interval 20 --turn-timeout 120
```

Ключ можно передать и без env: `AW_KEYS_FILE=<PATH_TO_KEYS_FILE>`, файлом
`<AW_ROOT>/secrets/commandcode_keys` (по ключу в строке, `#` — комментарий; не коммитить) или
`--api-key "<KEY1>" --api-key "<KEY2>"` (видны в списке процессов — env/файл предпочтительнее).
Ключи не логируются: stdout/stderr и логи редакции `redact()`.

Сокеты и клиенты (что должно быть на хосте до старта рантайма):

- `agent-loop.py` **не запускает** headless-клиентов — он только подключает pi к уже
  существующим control-сокетам `<SHARED_RUN_DIR>/run/agentNN.sock`;
- хостовые клиенты стороны A (Agent09–Agent14) должны быть запущены с общим `RUN_DIR`
  (например, `RUN_DIR="<SHARED_RUN_DIR>" AGENTS="Agent09 Agent10 Agent11 Agent12 Agent13 Agent14" ./scripts/agents.sh start`);
  у `agents.sh`/`mcp-configs.sh` дефолт `AGENTS` по-прежнему 8 старых ников — для 12 клиентов
  задавайте `AGENTS` явно (Agent01–Agent06 стороны B + Agent09–Agent14 стороны A);
- клиенты Agent01–Agent06 (сторона B) используют свои сокеты `agent01.sock`…`agent06.sock` и
  свой рантайм/root/state/ключи; наш процесс с `--agents Agent09,…,Agent14` их сокеты,
  `pi/agentNN-proj` и state-файлы не трогает;
- проверка сокета до запуска: `horizon-ctl --socket "<SHARED_RUN_DIR>/run/agent09.sock" --json state`;
- наш `<AW_STATE_DIR>/agents-status.json` должен получать/зеркалировать статус режиссёра
  (`phase`, `bed_pos.wolves`/`bed_pos.ravens`), иначе агенты увидят `peace` и «не заданы»;
- стартовый stagger и ротация ключей считаются по позиции агента в списке `--agents`
  (для дефолтного `Agent01..Agent08` формулы прежние: 0…28 с и индексы 0…7).

Самопроверка (без запуска клиентов/LLM и без чтения ключей):

```sh
python3 -m py_compile scripts/agent-loop.py
python3 scripts/agent-loop.py --self-test   # маппинг 09–14/01–08, файлы prompts6/prompts, сборка промта, пути сокетов/pi
python3 scripts/agent-loop.py --help
```

Ограничения: на живом хосте связка pi + сокеты Agent09–Agent14 и второй процесс пока не
проверялись (self-test проверяет только маппинг, файлы, шаблоны и генерацию путей);
раскладка 6×6 в моде/режиссёре (`Agent09–14` Волки, `Agent01–06` Вороны) отдельна от legacy
маппинга `agent-loop.py` для Agent01–08; промты стороны B — на стороне B.

## Нагрузочный замер (критерии приёмки)

8 клиентов idle, затем под движением (`goto` по кругу/копание) 60–120 с:
TPS ≥ 19.5, MSPT < 40 мс, суммарная RAM ≤ 8 ГБ. Результаты — в журнал PoC.

## Макросы для агентов и A/B-замер (`agent-macros.py`, `ab-metrics.py`)

### `scripts/agent-macros.py` — MCP-прокси с макросами

Лёгкий stdio MCP-прокси перед per-agent `horizon-ctl --socket <sock> mcp`:

```text
pi --stdio--> python3 scripts/agent-macros.py --ctl <horizon-ctl> --socket <agentNN.sock>
                 [--allow-macros] [--macro-radius 24] [--danger-health 8] [--danger-radius 8]
                 [--trace-file <AgentNN-tools.jsonl>] [--agent AgentNN]
                 --stdio--> <horizon-ctl> --socket <agentNN.sock> mcp
```

- Прокси пересылает JSON-RPC (`initialize`, `tools/list`, `tools/call`, `ping`, уведомления),
  в `tools/list` оставляет **только** `ALLOWED_TOOLS` из `scripts/agent-loop.py` (точная копия
  списка в прокси; при изменении править оба места — self-test сверяет равенство) и отклоняет
  любой другой инструмент ошибкой `-32602 Unknown tool ...` (до дочернего сервера не доходит).
- Без `--allow-macros` макросы скрыты из `tools/list` и не вызываются: это «прямой» режим
  для arm 1 (можно использовать как фильтр вместо прямого `horizon-ctl mcp` или просто не
  менять `mcp.json`).
- С `--allow-macros` добавляются три инструмента (имена без префикса `mcp__`, как у остальных
  тулов прокси):
  - `macro_chop_tree {count?: int=4 (1..16), log_type?: str, radius?: int=32 (1..64)}` —
    сама ищет ближайшее бревно (`find_block`; при отсутствии `log_type` перебирает
    `oak_log`/`birch_log`/…/`pale_oak_log`), идёт `goto --near 2.2`, `look_at`, `break`,
    `collect`, повторяет; возвращает JSON `{ok, logs_collected, items, attempts,
    stopped_reason, rejected_out_of_radius, macro_radius, errors, warnings, tool_calls,
    duration_s}`. Использует только allowlist-инструменты (`state`, `entities`, `inventory`,
    `find_block`, `goto`, `look_at`, `break`, `collect`). Радиус поиска/цели/collect ограничен
    `min(radius, --macro-radius)`; кандидаты дальше эффективного радиуса от позиции игрока
    отбрасываются (`stopped_reason: "no_logs_within_radius"`).
  - `macro_craft {item: str, count?: int=1 (1..64)}` — шлёт `chat "!craft <item> <count>"` и
    ждёт системный ответ `[craft] ...`: сначала через `events` (курсор `last`/`since`, новый
    chat-event `[craft]`), с откатом на `messages`, если `events` недоступен; возвращает
    `{ok, reply, crafted?, error?}`. `tnt`, `end_crystal`, `tnt_minecart` отклоняются локально
    и на сервере.
  - `macro_make_basic_tools {include_axe?: bool=true, include_sword?: bool=true}` — по
    `inventory.counts` пропускает уже имеющееся, затем по порядку `!craft crafting_table 1`,
    `wooden_pickaxe`, `wooden_axe`, `wooden_sword`; на первой ошибке останавливается и
    помечает оставшиеся `skipped`. **Верстак не ставит**: для 3×3-рецептов его нужно заранее
    поставить в радиусе 4 блоков (иначе ответ `need a crafting table within 4 blocks ...`).
- Лимиты: общий бюджет макроса `--macro-budget` (по умолчанию 75 с; исчерпан → JSON с
  `ok:false`, `stopped_reason:"time_budget"` и `error:"macro time budget … exhausted"` или
  ошибкой шага), ожидание ответа крафта `--craft-wait` (6 с), таймаут пересылаемого вызова
  `--timeout` (90 с). Дочерний процесс запускается только через argv (`ctl`, `--socket`,
  `sock`, `mcp`), без shell; на EOF/выходе stdin закрывается и процесс завершается
  (wait → terminate → kill).
- **Ограничение радиуса макросов** `--macro-radius` (по умолчанию 24 блока, зажимается в
  1..64): для `macro_chop_tree` радиус `find_block` = `floor(min(radius, --macro-radius))`,
  `collect` = `min(6, --macro-radius)`, а кандидаты с расстоянием от `state.player.position`
  (до центра блока) больше эффективного радиуса отбрасываются и считаются в
  `rejected_out_of_radius`. Если `state` не дал позицию/форма неизвестна — фильтр по
  расстоянию не применяется, остаётся только целочисленный радиус `find_block` (плюс
  предупреждение в `warnings`), движение всё равно ограничено этим радиусом.
- **Danger-abort макросов** (`--danger-health`, по умолчанию 8.0; `--danger-radius`, по
  умолчанию 8 блоков): перед стартом любого макроса и между шагами (`macro_chop_tree`: перед
  каждым `goto` и перед `look_at`/`break`; `macro_make_basic_tools`: перед каждым крафтом)
  прокси дёргает только разрешённые `state` и `entities`:
  - `dead`/`screen=="dead"`/`health<=0` → `{ok:false, error:"danger: …", aborted:"danger",
    danger:{reason:"dead",…}}`;
  - `health < --danger-health` → `reason:"low_health"` (`--danger-health 0` отключает
    low-health, но не dead);
  - враждебный моб в пределах `--danger-radius` → `reason:"hostile"` с кратким
    `{count, hostiles:[{type,distance,id?}]}`; враждебность определяется по
    `type` (базовые имена из списка `HOSTILE_TYPES`: zombie, skeleton, creeper, spider,
    enderman, witch, slime, piglin, warden и т.п.; `kind` item/orb игнорируются) или
    явному `hostile:true`; `--danger-radius 0` отключает проверку сущностей;
  - макрос останавливается без новых действий; уже выполненные шаги не откатываются
    (например, `logs_collected`/`results` до аборта сохраняются в JSON), `ok:false`,
    `isError:true`; опасность проверяется и после `goto` перед `break`.
  - Ограничения: форма ответов взята из исходников Horizon (`state.player.health/position`,
    `entities.entities[].type/pos/distance/kind`). Если `state`/`entities` вернули ошибку или
    неизвестную форму — соответствующий сигнал пропускается (fail-open), макрос продолжает
    работу; игроки (`type:"minecraft:player"`) в `HOSTILE_TYPES` не входят и danger не
    вызывают (только мобы или явный `hostile:true`). Проверки `state`/`entities` — обычные
    downstream `tools/call`, поэтому входят в трассу/`tool_calls`/`tool_time_s` макроса.
- **Трасса таймингов `--trace-file PATH`** (или env `AW_TRACE_FILE`): на каждый downstream
  `tools/call` — и пересланный агенту разрешённый вызов, и каждый внутренний шаг макросов
  (`find_block`, `goto`, `look_at`, `break`, `collect`, `chat`, `events`, `inventory`, …) —
  в файл дописывается одна JSON-строка и сразу сбрасывается (flush):
  ```json
  {"ts":1766650000123,"tool":"break","ms":412.5,"ok":true,"agent":"Agent01"}
  ```
  Поля: `ts` — unix ms **окончания** вызова, `tool` — имя инструмента, `ms` — длительность
  в миллисекундах, `ok` — успех (`isError`/JSON-RPC error/таймаут → `false`), `agent` —
  `AgentNN` из `--agent`/`AW_AGENT` (иначе выводится из имени сокета `agentNN.sock`, иначе
  `null`). **Аргументы и ответы инструментов не пишутся** — только эти пять полей. Каталоги
  создаются автоматически; при недоступном пути — одно предупреждение в stderr, работа
  продолжается; stdout всегда остаётся чистым JSON-RPC (трасса только в файл).
- Отладка без MCP-клиента:
  `python3 scripts/agent-macros.py --ctl <horizon-ctl> --socket <sock> --json '{"macro":"macro_craft","arguments":{"item":"stick","count":2}}'`
  (код возврата 0 при `ok`, 1 при ошибке макроса, 2 при неверном JSON/макросе).

### Включение arm 2 в `agent-loop`

Сейчас `agent-loop.py` сам пишет `pi/agentNN-proj/.pi/mcp.json` с прямым запуском
`horizon-ctl ... mcp` и передаёт pi `--tools mcp__horizon_agentNN__<tool>` только для
`ALLOWED_TOOLS`. Для arm 2 на стороне оператора/рантайма нужно:

1. В `mcp.json` агента указать прокси (имя сервера оставить `horizon_agentNN`) и включить
   трассу таймингов (для A/B-замера arm 2 трасса обязательна; имя файла удобно давать как
   `AgentNN-tools.jsonl`, чтобы `ab-metrics.py` находил его автоматически):
   ```json
   {
     "mcpServers": {
       "horizon_agent01": {
         "command": "python3",
         "args": ["<abs>/scripts/agent-macros.py", "--ctl", "<abs>/horizon-ctl",
                  "--socket", "<abs>/run/agent01.sock", "--allow-macros",
                  "--agent", "Agent01",
                  "--trace-file", "<abs>/state/ab/arm2-r1/Agent01-tools.jsonl"]
       }
     }
   }
   ```
2. В список `--tools` для pi добавить
   `mcp__horizon_agent01__macro_chop_tree,mcp__horizon_agent01__macro_craft,mcp__horizon_agent01__macro_make_basic_tools`
   (без этого pi не покажет макросы агенту, даже если прокси их отдаёт).
3. Arm 1 — без изменений (прямой `horizon-ctl mcp`; тогда трассы нет) **или** (рекомендуется
   для симметричного сравнения) тот же прокси **без** `--allow-macros`, но с `--agent` и
   своим `--trace-file` в каталог arm 1 (`.../arm1-r1/Agent01-tools.jsonl`). Старт мира/позиции,
   провайдер/модель и `--tools` у arm 1 и arm 2 должны совпадать, кроме трёх макросов.

### `scripts/ab-metrics.py` — метрики по логам `AgentNN.log` (+ трасса `--trace`)

```sh
python3 scripts/ab-metrics.py state/ab/arm1-r1 state/ab/arm2-r1 [--json] [--details]
python3 scripts/ab-metrics.py state/ab/arm1-r1 state/ab/arm2-r1 --trace <AgentNN-tools.jsonl> [--trace ...]
```

Аргументы — файлы логов или каталоги с `*.log`; каждый аргумент = одна «рука» (arm), внутри
каталога логи агрегируются. Трасса таймингов (`agent-macros.py --trace-file`):
- **автоопределение**: в каталоге руки ищутся `*-tools.jsonl` (например, `Agent01-tools.jsonl`);
  для одиночного лог-файла — соседний `<stem>-tools.jsonl`;
- **явно**: `--trace FILE` (повторяемый; можно каталог — берутся `*-tools.jsonl`/`*.jsonl`).
  Файл привязывается к руке, если лежит в её каталоге (или если рука одна); при нескольких
  руках и файле вне их каталогов записи раскладываются по окнам времени ходов (агент + время);
  не попавшие ни в один ход считаются в `unmatched_trace_entries` верхнего уровня JSON.

Текстовый вывод даёт блоки по рукам и сравнительную таблицу; `--json` — структурированный
результат (`arms -> metrics + agents`, при `--details` ещё и `turns_detail`).

Что считается по формату `agent-loop.py` (шапка `[HH:MM:SS] AgentNN rc=… …s` / `TIMEOUT` /
`ERROR`, затем stdout до 2000 символов и `stderr: …`):

- ходы, `ok`/`rc_failed`/`timeout`/`error`, длительности (у `TIMEOUT` — значение таймаута;
  у `ERROR` длительности нет), `avg`/`max`;
- `active_turn_s` = сумма длительностей ходов, `idle_gap_s` = паузы между ходами (по
  `end - duration` и меткам времени, с переходом через полночь), `wall_span_s` = самый
  длинный интервал среди логов руки, `turns/min`;
- если трасса есть (`tool_calls_source: "trace"`): `tool_calls` = число записей трассы,
  `tool_counts`, `tool_calls_failed`, `tool_time_s` = сумма `ms`, `avg_tool_ms`/`max_tool_ms`,
  `tool_time_in_turns_s` = сумма пересечений интервалов `[ts-ms, ts]` с окнами ходов (одного
  агента), `llm_gap_s` = Σ(`duration_s` хода − tool-time внутри хода, не меньше 0); `--details`
  добавляет `tool_time_s`/`llm_gap_s`/`tool_calls` по каждому ходу;
- без трассы (`tool_calls_source: "stdout_markers"`/`"none"`): `tool_calls` — только явные
  маркеры `mcp__<server>__<tool>` в stdout (если pi их не печатает, будет 0 — это не значит,
  что вызовов не было), `tool_time_s`/`llm_gap_s` = `null`;
- `logs_collected` — из JSON-сводок `logs_collected` или `items` с ключами `*_log`/`*_stem`
  в stdout; `crafted_items` — из строк `[craft] crafted Nx item` в stdout;
- `tokens`/`cost_usd` — только если в stdout есть JSON `usage`/`total_tokens`/`cost*`
  (или строка `tokens: N`); в штатном `agent-loop` их нет → `null`.

Ограничения и приблизительность:
- В логе `agent-loop` нет отметок времени на отдельных tool-call, поэтому связка трассы с
  логом — **приблизительная по окнам времени**: `ts` трассы переводится в локальное время
  суток (`time.localtime`), сравнивается с `[end-duration, end]` хода; часы и часовой пояс
  машины, где шли агенты, и машины, где считается отчёт, должны совпадать. `ts` — момент
  окончания вызова, интервал вызова `[ts-ms, ts]`.
- `llm_gap_s` — оценка «LLM + прочий оверхед» = длительность хода минус пересечение с
  tool-вызовами; вызовы вне окон ходов входят в `tool_time_s`, но не в `llm_gap_s`. Если
  несколько агентов пишут в одну трассу без `agent` (`null`), временные окна могут
  пересекаться — задавайте `--agent AgentNN` (и отдельный `--trace-file` на агента).
- Токены/стоимость по-прежнему только из stdout, если pi их печатает; в штатном
  `agent-loop` их нет.

### План A/B-теста (arm 1 vs arm 2)

- Одинаковый старт для обеих рук: тот же мир/сид, стартовые позиции, промты, модель/провайдер
  (низкий/без reasoning), лимит ходов; камера PoC — отдельно и не влияет на замер.
- По 2 повтора на руку, каждый 20–30 минут; логи каждой руки складывать в отдельные каталоги
  (`state/ab/arm1-r1/`, `arm2-r1/`, …). В arm 2 обязательно включить `--trace-file` у прокси
  (файл `AgentNN-tools.jsonl` в каталоге руки); в arm 1 — либо прокси без `--allow-macros` с
  такой же трассой (симметрично), либо прямой `horizon-ctl` без трассы.
- Сравнивать: `turns`, `active_turn_s`, `avg_turn_s`, `idle_gap_s`, `tool_calls`,
  `tool_time_s`, `avg_tool_ms`/`max_tool_ms`, `tool_time_in_turns_s`, `llm_gap_s`,
  `logs_collected`, `crafted_items`, `timeouts`/`errors`; при наличии — `tokens`/`cost_usd`.
- Проверка скриптов на стенде без сервера (фейковый `horizon-ctl` как `.py`, реальные
  сабпроцессы stdio MCP):
  `python3 scripts/agent-macros.py --self-test` (21 тест, включая трассу, радиус, danger-abort
  и time budget) и `python3 scripts/ab-metrics.py --self-test` (7 тестов, включая слияние
  с трассой). (Путь `*.py` в `--ctl` запускается через `sys.executable`, обычный
  `horizon-ctl` — напрямую.)

## Cues для видео-камеры (`scripts/cues-writer.py`)

Standalone Python 3 (stdlib) генератор стороны A для контракта `docs/horizon/VIDEO-CAMERA.md`:
читает `events.jsonl` мода `agentwar-core`, `referee.jsonl` и `agents-status.json`, дописывает
`video/cues.jsonl`. Watcher стороны B только tail-ит `cues.jsonl`; режиссёр/мод не меняются.

```sh
# разовый проход по текущим файлам
AW_GAME_EVENTS_FILE="$HOME/aw/state/events.jsonl" \
AW_REFEREE_FILE="$HOME/aw/state/referee.jsonl" \
AW_STATUS_FILE="$HOME/aw/state/agents-status.json" \
AW_CUES_FILE="$HOME/aw/state/video/cues.jsonl" \
AW_BED_WOLVES="10,64,10" AW_BED_RAVENS="-10,64,-10" \
python3 scripts/cues-writer.py --once

# tail (по умолчанию --interval 1.0; координаты кроватей обязательны для bed_break)
python3 scripts/cues-writer.py \
  --events "$HOME/aw/state/events.jsonl" \
  --referee "$HOME/aw/state/referee.jsonl" \
  --status "$HOME/aw/state/agents-status.json" \
  --out "$HOME/aw/state/video/cues.jsonl" \
  --bed-wolves 10,64,10 --bed-ravens=-10,64,-10 \
  [--cursor-file "$HOME/aw/state/video/cues.jsonl.cursor.json"] [--interval 1.0]
```

Пути по умолчанию: `AW_STATE_DIR`, иначе `$HOME/aw/state`, иначе локальный `./state`
(`<state>/events.jsonl`, `<state>/referee.jsonl`, `<state>/agents-status.json`,
`<state>/video/cues.jsonl`). Env-переменные: `AW_GAME_EVENTS_FILE`, `AW_REFEREE_FILE`,
`AW_STATUS_FILE`, `AW_CUES_FILE`, `AW_BED_WOLVES`, `AW_BED_RAVENS`; `--cursor-file` по
умолчанию `<out>.cursor.json`. `--once` обрабатывает текущие файлы и выходит; без него —
опрос раз в `--interval` с ожиданием отсутствующих файлов; SIGINT/SIGTERM/SIGHUP — штатный
выход с сохранением cursor и сбросом буфера.

Формат cues: одна строка — один компактный JSON (UTF-8, LF, `ensure_ascii=False`), flush
после каждой записи; поля `{"ts":unix_ms,"kind":...,"actor":AgentNN|null,"target":...|null,
"text":...}`; `text` нормализуется и обрезается до 200 символов; в `actor`/`target`
допускаются только `Agent01..Agent08` и стороны `wolves`/`ravens`.

| Источник | Условие | Cue |
|---|---|---|
| `events.jsonl` `death` | `data.killer` и жертва — AgentNN разных племён (Agent01–04 = wolves, Agent05–08 = ravens); свои/мобы/не-AgentNN игнорируются | `pvp_kill`: actor=убийца, target=жертва, `PvP KILL <killer> → <victim>` |
| `events.jsonl` `damage` | `actor` — атакующий AgentNN, `data.victim` — жертва AgentNN разных племён; `data.amount` опционально | `damage`: actor=атакующий, target=жертва, `HIT <A> → <V> (-<amount>:.2)` (без amount — без скобок) |
| `events.jsonl` `respawn` | `actor` — AgentNN | `respawn`: actor, target=null, `respawn <actor>` |
| `events.jsonl` `rule_violation` | `actor` — AgentNN, `data.rule` непустой | `rule_violation`: actor, target=null, `rule_violation: <rule>` |
| `events.jsonl` `block_break` | блок `*_bed`/`minecraft:bed`, `actor` — AgentNN, `data.pos` совпал с кроватью стороны (точная клетка или соседняя половина по x/z на том же y — как в режиссёре) | `bed_break`: actor, target=`ravens`/`wolves`, `Bed broken: <side>`; без координат/не та позиция — skip |
| `referee.jsonl` `type=="phase"` | `phase`/`text` ∈ `peace`/`war`/`ended`, отлично от `last_phase` в cursor | `phase`: actor/target=null, text=фаза |
| `agents-status.json` `winner` | `winner` ∈ `wolves`/`ravens` и отлично от `last_winner` в cursor; `ts` = `updatedAt` (иначе now) | `winner`: actor=null, target=`winner`, `WINNER: <winner>` |

Cursor/dedup/ротация: `--cursor-file` хранит JSON `{version, offsets:{<abs path>:byte_offset},
last_phase, last_winner}` (атомарная запись через `.tmp` + replace); offsets читаются с
сохранённой позиции, неполная строка без `\n` в tail остаётся на следующий опрос; если
размер файла стал меньше offset (усечение/ротация) — чтение с 0. Malformed/non-JSON строки,
неизвестные типы и события с не-AgentNN именами игнорируются; `phase`/`winner` дедуплицируются
между запусками через cursor.

Ограничения:
- `bed_break` возможен только при заданных `--bed-wolves`/`--bed-ravens` (или env); координаты
  должна передавать сторона A (режиссёр использует те же `AW_BED_*`); без них или при
  несовпадении позиции cue пропускается. Фаза не проверяется: cue эмитится на фактический
  `block_break` кровати (победителя определяет режиссёр и `agents-status.json`).
- Ничья / `phase=ended` без `winner` — `winner`-cue не эмитится (контракт требует target
  `wolves`/`ravens`); при новом матче с тем же победителем нужен новый `--out`/cursor (по
  контракту файл cues ротируется на старте матча, cursor — сбросить/удалить).
- Ротация ловится по `size < offset`; если новый файл уже больше старого offset к моменту
  опроса, начало может быть пропущено — для нового матча/лога сбрасывайте cursor (или
  используйте отдельный cursor на файл).
- Токены/секреты не читаются; в cues попадают только `AgentNN`, стороны и текст правил/фраз.
- Self-test: `python3 scripts/cues-writer.py --self-test` (10 тестов, temp fixtures:
  pvp/damage/respawn/rule_violation, кровати обе половины/стороны, phase/winner dedup,
  cursor resume, truncation, malformed/format/limit, env defaults).
