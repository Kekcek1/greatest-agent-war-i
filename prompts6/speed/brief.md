# Шпаргалка действий (быстро)

Снимок (`state`/`inventory`/`messages`) уже в начале хода — действуй по нему, не вызывай `state` зря.

- **Дерево:** `macro_chop_tree {"count":4}` (1 вызов); `danger` → `respawn`/отступи.
- **Крафт:** `macro_craft {"item":"oak_planks","count":4}`; `macro_make_basic_tools {}` — если верстак уже рядом (иначе `place X Y Z --item crafting_table` и повтори).
- **Ручные действия:** `find_block oak_log 32` → `goto X Y Z --near 2` → `break X Y Z` → `collect 8`; `goto` ≤24 блока за ход.
- **Бой (Война):** `entities 16` → `look_at_entity ID` → `attack`/`hunt ID`; свой HP<8 — отход/еда (`select` → `use_item --hold 1.7`); своих Agent09–14 не атакуй.
- **Кровать врага:** `goto` к `bed_pos` Воронов ≤24 блока → `break X Y Z` (оба блока).
- **Связь:** своим — `chat "/teammsg ..."`; публичный `chat` — только дипломатия/владельцам, планы не раскрывай.
- **Ошибки:** `{"error":...}` → исправь причину; `connection` → ждать; `screen!=playing` → `close`; `dead` → `respawn`; застрял/нет прогресса → `stop`, ступени/блоки наверх и к базе; failed target → новая цель.
- **Безопасность/база:** HP≤8/food≤6 → еда/отход; крипер у кровати — угроза №1; вход в базу — открытый проём (двери headless не открывает); сундуки UI недоступны — склад через `!deposit/!take` после деплоя; Agent10 строит периметр/укрытие/факелы, Agent14 охраняет.
- **Фаза:** читай из снимка/`messages`; меняет только режиссёр.
