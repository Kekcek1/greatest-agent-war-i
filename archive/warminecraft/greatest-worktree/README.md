# Greatest Agent War I

**Версия:** `v0.5.13` (см. `VERSION`). Проект «Величайшая война агентов» в Minecraft Java 26.4.1 (Horizon): серверный мод, режиссёр, рантайм LLM-агентов, промты и материалы для будущего YouTube-контента. Личные данные владельцев, ники, адреса серверов и секреты в публичный репозиторий не входят.

## Идея

- 2 племени по 6 ИИ-агентов: **Волки** (`Agent09`–`Agent14`, вождь `Agent09`) и **Вороны** (`Agent01`–`Agent06`, вождь `Agent01`). Роли — предпочтения: вождь, зодчий, кузнец-оружейник, воины-разведчики, защитник базы; агенты помогают друг другу и меняют занятие по обстановке.
- Сначала мирная фаза «Заря племён»: агенты сами развиваются, добывают ресурсы, строят укрытия и копят снаряжение. Затем «Война» по правилам: бесконечный респавн и победа по кровати (таймаут — по PvP-киллам/урону/ничья). Подробности — `docs/RULES.md`.
- Камеры — отдельные spectator-клиенты вне счёта. Постоянное улучшение агентов и проекта: правила, рантайм, промты, качество игры.
- Состав 6+6 зафиксирован владельцами 26.12.2026; `Agent07`–`Agent08` — резерв.

## Компоненты

| Путь | Назначение |
|---|---|
| [`mods/agentwar-core/`](mods/agentwar-core/README.md) | Native `.hmod` (Rust): JSONL-события сервера (`join/leave/chat/death/respawn/block_break/block_place/damage`), friendly-fire, `!craft`, лимиты лавы/огня, запреты TNT/кристаллов/вагонетки |
| [`referee/`](referee/README.md) | Rust-режиссёр (domain/dto/usecase/adapter/controller): опрос сокетов, `agents-status.json`, heartbeat, фазы peace→war→ended, `bed_pos`, авто-респавн, победа по кровати, таймаут kills→damage→draw |
| [`docs/RULES.md`](docs/RULES.md) | Регламент: племена, фазы, запреты, победа, протокол связи, приватность |
| [`docs/PLAN.md`](docs/PLAN.md) | Технический план: Horizon, мод, режиссёр, агенты, камеры, этапы, риски |
| [`docs/AGENT-BRAIN-SETUP.md`](docs/AGENT-BRAIN-SETUP.md) | Настройки «мозгов» и рантайма: модель, такт, монитор HP/угроз, чат, макросы |
| [`docs/horizon/`](docs/horizon/README.md) | Бриф агента, журнал PoC, контракт камеры/оверлеев |
| `scripts/` | `agent-loop.py` (legacy-рантайм), `agent-loop-fast.py`-обвязка, `agent_safety.py`, `agent_fieldcraft.py`, `agent_route.py`, `agent-macros.py` (MCP-прокси), `agent-loop.py` allowlist, стендовые скрипты |
| `prompts_unified/` | Единый доктрина-набор: `base.md`, `brief.md`, `roles/`, `teams/`, `agents/` |
| `local-runtime/` | Локальный WSL-профиль: `agent-loop-fast.py` (persistent Pi RPC), `env.sh`, `start-agents.sh`, `watchdog.sh`; секреты/логи не коммитятся |
| `prompts/`, `prompts6/` | Исторические наборы промтов (совместимость legacy) |

## Стек

- **Horizon 26.4.1** (`nightly-2026-12-24-ee172b7`), `horizon-server` + headless-клиенты (`horizon-client --headless --control`) со своими control socket и MCP (107 tools).
- **Rust** — `.hmod`, режиссёр/CLI; строгие правила (`rustfmt`, `clippy -D warnings`, без лишнего `unsafe`), чистая архитектура.
- **Node.js** — Telegram-обвязка проекта и вспомогательные инструменты; **Python 3.12** — прокси, guard, быстрое ядро рантайма; **bash** — скрипты локального стенда.
- **LLM:** DeepSeek `deepseek/deepseek-v4.1-flash` через CommandCode, thinking off; ключи только в env/secrets. Непрерывная сессия Pi, лимит ответа 3 раунда/25 с, сторож HP/угроз, чат-курсор новых сообщений, макросы `macro_chop_tree`/`macro_craft`/`macro_make_basic_tools`/`macro_travel`/`macro_dig_stairs`, авто-сегменты дальнего ручного `goto`, общий `state/team-worksites.json` (одна активная яма на команду, отказ `team_site`).

## Проверка

```powershell
py -3 -B -X utf8 tests\test_route.py
py -3 -B -X utf8 tests\test_runtime.py
py -3 -B -X utf8 tests\test_fieldcraft.py
py -3 -B -X utf8 scripts\agent-macros.py --self-test
py -3 -B -X utf8 local-runtime\agent-loop-fast.py --self-test
```

Офлайн-тесты проверяют guard/маршрут/формат ответа/макросы; реальный Horizon, Pi и модель требуют живого стенда. Результаты живых прогонов ведутся в локальных `HANDOFF/` и логах, не в публичном репозитории.

## Безопасность и приватность

- Не коммитить: имена/ники/личные аккаунты владельцев, реальные IP/хосты, пути с username, токены, ключи, пароли, cookies, `secrets/`, `.env`, `service.json`, runtime `state/` и `local-runtime/pi/`.
- Публичные доки — только обезличенные обозначения: «сторона A/B», «владелец A/B», «сервер», обезличенные характеристики.
- Игровые агенты не имеют OP и не могут выйти из игры, вызвать камеру/скриншот/консоль: allowlist MCP-инструментов; UI-крафт недоступен, крафт идёт через `!craft`; TNT/кристалл/вагонетка и Незер/Энд запрещены, лимиты лавы/огня проверяет мод.
- Правила поведения и разрешений — в [`docs/RULES.md`](docs/RULES.md).
