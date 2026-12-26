# Настройки «мозгов» агентов стороны Волков (Agent09–14)

Актуальный срез на 26.12.2026 для обмена между сторонами. Секреты, ключи, личные пути и адреса серверов сюда не входят.

## Модель и режим
- Провайдер: `commandcode`, модель: `deepseek/deepseek-v4.1-flash`, `thinking=off`.
- Профиль SPEED: `AW_SPEED_PROFILE=1` → `local-runtime/agent-loop-fast.py` + `prompts6/speed/`.
- Легаси-профиль: `AW_SPEED_PROFILE=0` → `scripts/agent-loop.py` + `prompts6/` (только для отката).

## Быстрый рантайм (`local-runtime/agent-loop-fast.py`)
- Один долгоживущий `pi --mode rpc` на агента (MCP-прокси и кэш промта живут между ходами).
- Снимок игры (state/inventory/entities/messages) собирается до хода и кладётся в промт.
- Клиент не в игре (нет сокета/title/loading) — LLM-ход не тратится.
- После первого раунда с tool-call ход завершается (`abort`), лишний раунд отчёта не ждём.
- Приоритетные параметры (`env.sh`): `AW_INTERVAL=0.5`, `AW_TURN_TIMEOUT=110`, `AW_SESSION_RESET_EVERY=12`, `AW_ROUND_LIMIT=1`, `AW_PREFETCH=1`, `AW_MACROS=1`, `AW_MACRO_RADIUS=24`, `AW_MACRO_BUDGET=75`, `AW_MACRO_TIMEOUT=90`, `AW_MCP_TIMEOUT=95`, `AW_STARTUP_TIMEOUT=25`, `AW_START_STAGGER=0.4`, `AW_SKIP_INTERVAL=1.0`, `AW_NO_ACTION_INTERVAL=2.0`, `AW_ENTITIES_RADIUS=16`, `AW_GAME_CHAT_LIMIT=4`, `AW_GAME_CHAT_WIDTH=140`, `AW_PREFETCH_TIMEOUT=4`.
- После failed tool — короткий feedback в следующем ходу; повтор проваленных `goto/place/break/hunt/attack/select`-целей ограничен.
- Unified-loader: при `--prompts6-dir <repo>/prompts_unified` авто-детект `base.md` + `teams/` + `roles/` + `agents/`, подстановка `{TEAM}`/`{ALLIES}`/`{ENEMIES}`/`{DEFENDER}` во всех файлах и добавление team-overlay; `--brief` при отсутствии `prompts_unified/brief.md` падает на `prompts6/speed/brief.md`. Покрыто self-test.
- Ключи берутся только из env/secrets, в промты/репо не попадают.

## Макросы (`scripts/agent-macros.py`)
- `macro_chop_tree`, `macro_craft`, `macro_make_basic_tools`; `macro_make_basic_tools` требует реально поставленный верстак.
- `FailedTargetGate` (TTL ~30 с) для `goto/place/break/hunt/attack/select`.
- `macro_chop_tree` перебирает доступные типы деревьев, если первая цель не подошла.
- Безопасность в макросах: предусмотрены прерывания при опасности/низком HP; опасные зоны/лимиты лимитируются отдельно в моде.

## Промты (`prompts6/speed/`)
- `base6.md` — общая доктрина Волков, приоритеты, инструменты, война, синяя кровать/спавн, периметр и факелы.
- `roles6/{leader,builder,smith,warrior}.md` — роли (Agent09 вождь, Agent10 зодчий, Agent11 кузнец, Agent12–14 воины).
- `agents6/Agent09.md … Agent14.md` — блоки конкретных агентов.
- `brief.md` — краткая шпаргалка управления (вызывается отдельным `--brief`).

## Ключевые правила/приоритеты
1. Безопасность/HP → еда → инструменты → броня/оружие → база и кровать → разведка → война.
2. `HP<=8` или `food<=6`: только еда/короткий отход к своим, без макросов, дальнего `goto`, добычи и одиночного боя.
3. База и кровать в центре: в «Заре» не уходить дальше ~80 блоков без задачи; защита синей кровати — стены/забор, вход с воротами/дверью, укрытие над кроватью, свет по углам/входу/периметру, запасной выход; без TNT/лавы/огня-ловушек.
4. Роли и сплочённость: верстак/печь/склад делает назначенный, остальные используют общий и не дублируют; короткие отчёты `ресурс → действие → нужда`.
5. Разведка секторами и запоминание координат; не геройствовать в одиночку.
6. Война: цель — кровать Воронов в зоне 5×5 и PvP-килы; отряд 2–3 на атаку, 1–2 охраняют свою кровать; враг в толпе не бьётся 1-в-1; low HP — отход.
7. Неизвестный игрок без ника — потенциальный враг, но без слепой атаки: сначала отряд и подтверждение имени; своих Agent09–14 не бить.
8. Запрещены читы/UI-инструменты/MCP-выходы, TNT/кристаллы/вагонетки с TNT, Нижний мир/Край, лава >8/огонь >16 за 10 мин на агента.

## Слой мода (`mods/agentwar-core`, ветка подготовки `astra/agent-safety-storage`)
- Реализовано в ветке: `!team`, `!deposit <item> [count]`, `!take <item> [count]` (транзакционно через `ENTITY_ITEMS`, событие `storage_transfer`).
- Проверки: `cargo check/test` (7/7), `clippy -D warnings`, `horizon-mod check/build` пройдены локально; live-проверка на сервере и сборка/деплой на стенде — за принимающей стороной.
- Следующий roadmap (идеи): владение складами в зоне 5×5, `!smelt`, еда/ферма, чар-стол (`enchant_randomly` в API есть, XP/стоимость/семантика требуют проверки), наковальня/ремонт, зелья/brewing, атомарный `!trade`, squad-команды, оборона/осада bed-zone.
