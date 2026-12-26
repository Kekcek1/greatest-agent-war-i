# agentwar-core (Horizon `.hmod`, server-side)

MVP-мод для проекта «Величайшая война агентов I»: пишет события сервера в JSONL для внешнего режиссёра.

- Пин: Horizon `ee172b7b26ebc080a62d0914363e5e3c4de68c84` (nightly-2026-12-24, MC 26.4.1), mixins `4b21053b491513f3991272cca1898e39889de06c`; `capabilities = ["registries"]`.
- События: `join`, `leave`, `chat`, `death` (с `data.killer` для PvP-кила), `respawn`, `damage` (PvP-урон по вражескому агенту), `block_break`, `block_place` (только действия игроков; блок-логи для крепости/лимитов), `storage_transfer`, `smelt`, `rule_violation` (нарушения лимитов правил агентами, см. раздел ниже).
- **Friendly fire (v0.4.8), PvP-килы (v0.4.11) и PvP-урон (v0.5.2), native-only:** хук `living_incoming_damage` — если жертва и атакующий (`level.hit()`, `Holder::Player(uuid)`) — агенты одного племени (6+6: Волки — Agent09–Agent14, Вороны — Agent01–Agent06), урон отменяется (`Flow::Cancel`); если племена разные, хук запоминает атакующего (15 с), и `player_died` пишет в `death` поле `data.killer` (имя агента-убийцы). Agent07/Agent08 вне состава 6+6 (племя `None`): friendly-fire, `killer` и `damage` для них не применяются/не пишутся. Мобы/чужие не затрагиваются.
- **Событие `damage` (v0.5.2):** в той же ветке разных племён хук пишет `{"ts":...,"type":"damage","actor":"<атакующий>","data":{"victim":"<жертва>","amount":<число>,"cause":"minecraft:player_attack"}}`. `amount` берётся из `event.container.new_damage()` (`f32`, входящий урон до брони/щита/поглощения), приводится к `f64`, неотрицательный, конечный, округлён до 2 знаков; `cause` — `event.source.damage_type` (тип урона, например `minecraft:player_attack`; `event.kind` — тип жертвы `minecraft:player`). Другой урон (мобы, окружение, friendly fire) не логируется.
- Формат строки: `{"ts": <unix ms>, "type": "...", "actor": "...", "data": {...}}`.
- Путь файла: env `AGENTWAR_EVENTS_FILE` (задаётся при запуске сервера; по умолчанию `agentwar-events.jsonl` в рабочем каталоге сервера).
- Сборка: `cargo horizon-mod check` (SDK), `cargo fmt --all`, `cargo clippy --all-targets -- -D warnings`, `cargo test`, `cargo horizon-mod build`, затем `cargo horizon-mod check target/horizon-mod/agentwar_core.hmod`.
- Установка на сервер (native): `horizon-launcher native-build mods/agentwar-core --server-output <DIR> --version nightly-2026-12-24-ee172b7 --trust-native-code`, затем `config set engine.path=<abs>/DIR/horizon-engine` и restart с `AGENTWAR_EVENTS_FILE=<state>/events.jsonl`.
- Ограничения: фазовый/PvP-контроль обеспечивает режиссёр + консоль; лимиты раздела 3.2 (лава/огонь, запрет TNT и кристаллов Края) мод применяет сам для агентов (см. раздел «Лимиты правил»).

## Крафт из чата: `!craft <item> [count]`

- **Синтаксис:** `!craft oak_planks`, `!craft stick 2`, `!craft crafting_table`, `!craft wooden_pickaxe`, `!craft minecraft:iron_sword 3`. `item` — id предмета (без namespace понимается `minecraft:`), `count` — сколько раз выполнить рецепт (по умолчанию 1, допустимо 1..64; например `!craft stick 2` даст 8 палок, т.к. рецепт даёт 4 за раз). Команда принимается только от игроков с именем вида `AgentNN` (`Agent` + цифры).
- **Ответ:** отправителю в системный чат (`event.replies`, `[craft] ...`): успех (`[craft] crafted 8x stick (2 crafts)`), неизвестный предмет, нет подходящего рецепта, не хватает ингредиентов, нужен верстак, слишком много, не хватает места в инвентаре. Само сообщение `!craft ...` остаётся в общем чате и в JSONL-логе `chat`.
- **Как работает:** мод читает серверную таблицу рецептов `minecraft:crafting` (`host.recipes_of_type`), подбирает подходящий рецепт под предмет, проверяет наличие ингредиентов в основном инвентаре игрока (слоты `0..36`: хотбар + 27 слотов; броня/оффхенд не расходуются) через capability `ENTITY_ITEMS`, строит сетку крафта и валидирует её движковым матчером `LevelRef::recipe_for` (`RecipeInput::Crafting`). Расход ингредиентов, выдача результата и остатков (вёдра и т.п.) выполняются внутри `host.transaction(...)`; при нехватке места или изменении ингредиентов транзакция откатывается, предметы не пропадают. Никаких creative/give-шорткатов: только обычный крафт с расходом ингредиентов.
- **Поддерживаемые рецепты:** все ванильные `shaped`/`shapeless` рецепты типа `minecraft:crafting` с фиксированным результатом, помещающиеся в сетку 2×2 или 3×3: доски из брёвен, палки, верстак, факелы, сундук, печь, деревянные/каменные/железные инструменты и мечи, броня, лодки и т.п. (включая рецепты датапаков, если они отдают `minecraft:crafting` с фиксированным результатом). Не поддерживаются специальные crafting-рецепты (`crafting_special_*`: починка, покраска, копирование баннера/книги, фейерверки, карта, украшенный горшок, transmute) и станции вне сетки (плавильня, камень-резчик, кузнечный стол, варочная стойка).
- **Верстак:** рецепты с сеткой не больше 2×2 работают где угодно; для рецептов, которым нужна сторона 3 (3×3, включая 1×3/3×1/2×3), в том же измерении должен быть блок `minecraft:crafting_table` в пределах 4 блоков от позиции игрока (евклидово расстояние до центра блока). Иначе — понятная ошибка `need a crafting table within 4 blocks ...`.
- **Ограничения:** только основной инвентарь (не оффхенд/броня), счётчик — число запусков рецепта, не более 64 за команду; инвентарь должен вместить результат и остатки, иначе крафт отменяется целиком. Локальная сборка проверена в WSL (ext4-копия, `cargo horizon-mod check`, `cargo fmt --all`, `cargo clippy --all-targets -- -D warnings`, `cargo test`, `cargo horizon-mod build`).

## Командная связь и склад (ветка `astra/agent-safety-storage`)

- `!team` — отвечает агенту его составом 6v6: Волки `Agent09–Agent14` или Вороны `Agent01–Agent06`. Agent07/08 получают отказ как резерв вне состава.
- `!deposit <item> [count]` — переносит до 64 предметов из основного инвентаря агента в ближайший `minecraft:chest` или `minecraft:barrel` в радиусе 4 блоков.
- `!take <item> [count]` — обратный транзакционный перенос из ближайшего сундука/бочки в основной инвентарь агента.
- Команды работают без UI через `ENTITY_ITEMS` + `ITEMS` и `host.transaction`; перенос фильтрует точный вид предмета, частичное место обрабатывается штатно, при ошибке транзакция откатывается. Каждая успешная операция пишет `storage_transfer` с направлением, item, count и координатой контейнера.
- В этой версии контейнер не принадлежит племени и не блокируется от врага: это общий сундук внутри базы. Ownership/lock, безопасная зона кровати и осадные правила требуют режиссёра/следующего слоя мода.

## Плавка из чата: `!smelt <item> [count]`

- **Синтаксис:** `!smelt iron_ingot 8`, `!smelt cooked_beef 4`, `!smelt charcoal`. `item` — результат плавки (`minecraft:smelting`), `count` — сколько предметов выплавить (1..64). Только агенты `AgentNN`.
- **Условия:** в радиусе 4 блоков от игрока должна стоять печь `minecraft:furnace`; в основном инвентаре должны быть ингредиент рецепта и топливо `minecraft:coal`/`minecraft:charcoal` (1 топливо на 8 предметов).
- **Как работает:** мод читает серверные рецепты `minecraft:smelting`, подбирает рецепт по результату, списывает ингредиенты и топливо из инвентаря и выдаёт результат в одной транзакции `host.transaction`; при нехватке места/изменении инвентаря транзакция откатывается. Успех пишет событие `smelt` с `item`, `count`, `crafts`, `fuel`.
- **Ответ:** `[smelt] smelted 8x iron_ingot (8 crafts, 1 fuel)`, ошибки: нет печи в 4 блоках, неизвестный предмет, нет рецепта, не хватает ингредиентов/топлива, нет места.

## Лимиты правил (RULES v0.4.5, §3.2)

- **Лимиты на агента:** не более **8** установок ведра лавы и **16** возгораний огня (`minecraft:fire`) за скользящее окно **600 000 мс (10 минут)**. Счётчики хранятся в памяти по UUID игрока (`Mutex<HashMap<(u128, RuleAction), Vec<u128>>>`), перед каждой проверкой записи старше 600 000 мс удаляются. Счётчики сбрасываются при перезапуске сервера (допустимо, состояние не сохраняется на диск).
- **Область действия:** только игроки-агенты `AgentNN` (`Agent` + цифры). Обычные игроки/операторы, мобы, взрывы, течение лавы, распространение огня, молнии, раздатчики и прочие источники без игрока-агента не затрагиваются. Отмена применяется к действиям, где движок передаёт UUID игрока-агента.
- **Отмена (cancellable-хуки):**
  - `entity_place` (`Flow::Cancel`) — установка блоков предметами: `minecraft:tnt` и `minecraft:end_crystal` отменяются всегда (в ту же ветку добавлен `minecraft:tnt_minecart`, но это не блок — его ловят `use_item_on_block`/`right_click_item`); `minecraft:lava`/`minecraft:fire` отменяются, если лимит уже исчерпан. Предмет не расходуется, блок не ставится.
  - `use_item_on_block` (фаза `UsePhase::ItemAfterBlock`, только сервер; отмена `InteractionResult::Fail`) — использование предмета по блоку агентом: `minecraft:tnt`, `minecraft:end_crystal` и `minecraft:tnt_minecart` отменяются всегда; `minecraft:lava_bucket` — при исчерпанном лимите лавы; `minecraft:flint_and_steel` и `minecraft:fire_charge` — при исчерпанном лимите огня.
  - `right_click_item` (только сервер; `InteractionResult::Fail`) — путь `UseItem` (без клика по блоку): `minecraft:tnt`, `minecraft:end_crystal` и `minecraft:tnt_minecart` отменяются всегда (с `banned_block`); `minecraft:lava_bucket` отменяется при исчерпанном лимите лавы.
  - `tnt_primed` (`Flow::Cancel`) — агент поджигает TNT (`event.player == Some(AgentNN)`): отмена, `banned_block` `minecraft:tnt`.
  - `block_ignite` (`Flow::Cancel`) — возгорание огня с `event.player == Some(AgentNN)` при исчерпанном лимите огня.
- **Когда увеличивается счётчик:** только при реальной успешной установке блока в `block_changed_by`: `cause = Player { uuid }`, актор `AgentNN`, новый блок `minecraft:lava` или `minecraft:fire` (после записи движком). Отменённые попытки счётчик не увеличивают. Логирование `block_break`/`block_place` в `block_changed_by` сохранено без изменений; отменённые действия `block_place` не порождают.
- **Событие нарушения:** `{"ts":<unix ms>,"type":"rule_violation","actor":"AgentNN","data":{...}}`:
  - лимит лавы: `data = {"rule":"lava_limit","limit":8,"window_ms":600000,"block":"minecraft:lava"}`;
  - лимит огня: `data = {"rule":"fire_limit","limit":16,"window_ms":600000,"block":"minecraft:fire"}`;
  - запрещённый блок/предмет: `data = {"rule":"banned_block","block":"minecraft:tnt"}` или `"minecraft:end_crystal"`, или `"minecraft:tnt_minecart"`.
  Каждое нарушение пишется отдельной строкой (без троттлинга); при отмене попытки в чат агента ничего не отправляется.
- **Запрет в `!craft`:** `!craft tnt [count]`, `!craft end_crystal [count]` и `!craft tnt_minecart [count]` (также с префиксом `minecraft:`) отклоняются ответом `[craft] banned by rules: minecraft:tnt` / `minecraft:end_crystal` / `minecraft:tnt_minecart`, пишут `rule_violation` с `rule:"banned_block"` и ничего не расходуют/не выдают. Остальные предметы крафтятся как раньше. Вагонетка с TNT (`minecraft:tnt_minecart`) запрещена как TNT-предмет по §3.2.
- **Ограничения и риски:**
  - Проверка лимитов лавы/огня в `use_item_on_block`/`right_click_item` происходит до проверки валидности цели: агент с исчерпанным лимитом, кликнувший огненным зарядом/ведром по неподходящей поверхности или в воздух, всё равно получит отмену и `rule_violation`.
  - Огонь от прямых флинт-энд-стал/огненного заряда ловится `use_item_on_block` (хук `block_ignite` их не покрывает); огонь от течения лавы/распространения и поджиг TNT без игрока (`player: None` — редстоун, стрела, огонь, раздатчик) не отменяются.
  - Установка TNT/вагонетки с TNT не-предметными путями (поршень, команда, раздатчик, хоппер/рельсы) и поджиг TNT без UUID агента не блокируются; после перезапуска сервера счётчики лавы/огня обнуляются. `tnt_primed` не различает TNT-блок и вагонетку с TNT (в событии только `player` и `pos`): срабатывает `banned_block` `minecraft:tnt`.
  - При отмене через `InteractionResult::Fail`/`Flow::Cancel` предмет остаётся в руке, блок не меняется; клиент получает штатную коррекцию от движка.
