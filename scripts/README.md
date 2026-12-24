# Стенд 8 headless-клиентов Horizon

Скрипты со стороны Tolyan для Фазы 1 (Horizon 26.4.1, `nightly-2026-12-24-ee172b7`).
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

Переменные: `HORIZON_BIN`, `RESOURCES`, `SERVER_ADDR` (по умолчанию `127.0.0.1:25565`),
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

## Нагрузочный замер (критерии приёмки)

8 клиентов idle, затем под движением (`goto` по кругу/копание) 60–120 с:
TPS ≥ 19.5, MSPT < 40 мс, суммарная RAM ≤ 8 ГБ. Результаты — в журнал PoC.
