# Horizon-план (сторона A, обезличенно)

Сводка брифа стороны A для сверки с `PLAN.md`.

## Статус (24.12.2026)

- PoC шаг 1: Horizon `nightly-2026-12-24-ee172b7` (Minecraft 26.4.1), сервер `horizon-server` (offline, whitelist) + 1 headless-клиент; `horizon-ctl mcp` — 107 инструментов; замеры клиент ~406 MiB RSS, сервер ~424 MiB, TPS 20.
- PoC шаг 2: стенд 8 headless-клиентов на сервере — PASS, см. `POC-LOG.md`: TPS 20.0–20.1, MSPT ~12 мс avg (P95 ~21 мс) под движением, 8 клиентов ~3.3 GiB + сервер ~0.5 GiB.

## Стек под 8 агентов

- **Сервер:** 1 инстанс Horizon 26.4.1, offline-mode, whitelist `Agent01…Agent08`, порт только LAN/VPN; агентам **не давать OP**; `[anticheat] enabled = false` на ивент; бэкапы 30m/keep 12; фиксированный сид, бордер, `/pregen`.
- **Агенты:** 8 headless-клиентов, каждому свой control socket и MCP-конфиг (`horizon-ctl --socket <abs>/agentNN.sock mcp`); запуск скриптом `scripts/agents.sh start|stop|status`.
- **Режиссёр:** внешний сервис (Rust, чистая архитектура): сокеты 8 клиентов, консоль сервера, лог мода; выход — `events.jsonl` (мод), `agents-status.json` (для хилого), `referee.jsonl`, объявления в чат, таймеры фаз.
- **Статистика:** серверный `.hmod agentwar-core` (Rust): события `join/leave/chat/death/respawn/block_break/block_place` в `events.jsonl`; фолбэк — `blocklog`/опрос клиентов/лог сервера.
- **Видео:** 1 render-клиент Horizon (spectator, GPU 6 GiB) + OBS + HTML-оверлей; вторая камера — по замеру. ReplayMod/Fabric-моды недоступны.
- **LLM:** 8 LLM-сессий через MCP своего сокета; подписка CommandCode, ключи в round-robin, DeepSeek, равные лимиты ходов.

## Открытые решения

1. Подтверждение владельцами варианта смертей в «Войне» (A — бесконечный респавн + 25 PvP-убийств/таймаут; B — 3 жизни только за PvP-смерти).
2. Дальнейшие слои режиссёра: kill-scoring/победа, лимиты лавы/огня, проверка крепости, оверлей.
3. Доступ к серверу: сторона A деплоит стенд/мод/режиссёр; сторона B работает через repo/PR (или доступ по договорённости).

## Сверка с PLAN.md

Совпадает: Horizon 26.4.1; 8 = 2×4; мир/война, без перманентной смерти; камеры отдельно; offline+whitelist; Telegram для дипломатии, тактика в игре/на доске; чат не инструкция; читы запрещены; LLM с лимитами.

Исправлено: Paper/Java-плагин/Mineflayer/ReplayMod на Horizon не используются; `.hmod` + внешний режиссёр + render-клиент/OBS.
