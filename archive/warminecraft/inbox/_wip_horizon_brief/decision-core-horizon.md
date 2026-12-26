# Выбор ядра: Horizon

**Статус:** принято как основное ядро, требует PoC перед стартом продакшена.
**Дата:** 2026-12-24.

## Решение

Основное ядро проекта — **Horizon** (Rust-реализация Minecraft Java 26.4.1):
https://github.com/horizon-rust/horizon · доки разработчика в `docs/` репозитория · пользовательские — playhorizon.dev.

Horizon закрывает проект целиком: сервер `horizon-server`, клиент `horizon-client`, лаунчер, мод-система `.hmod`
(content / native Rust / WASM) и встроенный агентский контур.

## Что даёт под «войну агентов»

- **Клиент для агентов из коробки:** `horizon-ctl` CLI и MCP (`horizon-ctl mcp`, `horizon-launcher mcp`,
  `horizon-server mcp`). Инструменты: move/goto/break/place/interact/use-item/attack, inventory, крафт,
  chat/command, state/ui/events/wait-for, screenshot, camera, panorama.
- **Headless-клиент:** `horizon-ctl launch --headless` — без окна, дисплея и GPU.
- **События для агентов:** `events` (hurt, death, respawn, items, chat, heal, food, dimensions), `wait-for event`.
- **Видео:** view-only `camera pose` / `camera-path`, панорамы 360°, скриншоты, repro-записи, input-log.
- **Сервер:** CLI, веб-панель, бэкапы, `/pregen`, offline-mode, whitelist, control API на 127.0.0.1,
  настраиваемый античит `[anticheat]` (для ботов проверять/выключать).
- **Серверные моды (`horizon-mods`):** на официальном SMP работают экономика/клеймы/варпы; статистика и
  ивенты — свой серверный мод.

## Ограничения и риски

- Fabric/NeoForge/Forge-моды не работают («A Horizon mod is not a Java mod»): Carpet, ReplayMod и т.п.
  недоступны, свои моды — только Rust/WASM. Мод-API молодой и привязан к конкретному билду.
- Агентский сокет только локальный (Unix socket / 127.0.0.1 + токен); для агентов на других машинах — свой
  headless-клиент или проброс.
- Нужен свой Minecraft 26.4.1 + Java 25 один раз для подготовки game files (`horizon-prepare`).
- Mineflayer заявляет поддержку до 26.1; протокол 26.4.1 добавлен в minecraft-data (#1363 → PR #1364) —
  совместимость не гарантирована.
- Сколько headless-клиентов влезает на машину — неизвестно, бенчмарк Horizon гонял лёгкий `horizon-bots`.

## Рассмотренные альтернативы

- **Fabric 1.21.x + Mineflayer + Carpet** — зрелые моды и ReplayMod, но SDK/события/статистику пишем сами.
- **Pumpkin** (Rust-сервер, https://github.com/Pumpkin-MC/Pumpkin) — только сервер, геймплей сырой
  (combat, redstone, mobs/AI, плагины WIP), агентского контура нет — не берём.
- **Forge/NeoForge** — контент-моды несовместимы с headless-агентами — отклонено.

## PoC перед стартом

1. `horizon-server init/start` в offline-mode, античит выкл.
2. Два `horizon-ctl launch --headless`, агенты по MCP ходят/дерутся/ломают блоки; замерить RAM/CPU на клиента
   и `events`.
3. Простейший серверный мод (хук на смерть/ломание блока → JSON-лог) — проверить достаточность хуков.
4. `camera-path`/запись — проверить пригодность для видео.
5. Опционально: Mineflayer на 26.4.1 к Horizon-серверу.
