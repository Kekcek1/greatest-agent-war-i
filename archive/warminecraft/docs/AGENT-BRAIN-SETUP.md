# Настройки «мозгов» и рантайма агентов (сборка 26.12.2026)

Актуально для 6+6: Волки `Agent09–Agent14`, Вороны `Agent01–Agent06`. Секреты, ключи, личные пути и адреса серверов сюда не входят.

## Что изменилось 26.12

- **Модель и режим:** провайдер CommandCode, `deepseek/deepseek-v4.1-flash`, `thinking=off` по умолчанию. `AW_SESSION_RESET_EVERY=0` — сессия Pi живёт непрерывно, без `new_session` по расписанию.
- **Такт вместо одного вызова и вместо минутного цикла:** `AW_ROUND_LIMIT=3`, `AW_TURN_TIMEOUT=25`. До трёх раундов с инструментами в одном ответе; затем `abort` (только после завершения инструментов последнего раунда) и свежий снимок в ту же сессию. `round_limit=0` — без лимита раундов, применять только с жёстким `AW_TURN_TIMEOUT`. Если `abort` не дал `agent_settled` за 2.5 с, процесс Pi пересоздаётся.
- **Результат MCP:** Pi кладёт ответ MCP в `result.structuredContent.content`; `agent_fieldcraft._decoded` разворачивает обёртку, `worksite`/`reason` попадают в память агента.
- **Сторож во время ответа:** `AW_WATCH_INTERVAL=0.4`, `AW_WATCH_ENTITIES=8`; `run_turn(on_poll=...)` проверяет `state`/`entities`, передаёт в `urgent_change`; при HP↓/`hurt_time`/смерти/новом мобе/крипере ≤5/сближении угрозы делает внеочередной `stop`, `abort` ответа и передаёт управление `quick_action`. Отключается `AW_WATCH_INTERVAL=0`.
- **Чат:** `ChatCursor` отдаёт в снимок только новые строки (стартовый хвост — один раз), без повторов; модель не должна вызывать `messages` ради чтения чата и не останавливает движение. `chat_fact` снова пропускает нормальную координацию (в т.ч. обращения «вождь»), режет только выдуманную механику, ролевые крики/спам; лимит 200 символов, cooldown 5 с (2 с тревога), повтор 30 с. Счётчик чата в памяти worker-процесса; после рестарта показывается короткий хвост заново.
- **Меньше скриптов:** `field.develop` не строит техдерево; `Scout` хранит только факт незавершённого участка, отметку о собранном булыжнике, цель, таблицу верстака и флаг выхода ниже Y55. Длинные промты заменены `prompts_unified/{base,brief}.md` (~3 и 2 КБ) и короткими ролями.
- **Движение и работа:** `agent_route.py` для `goto` — проверка ортогонального коридора, обход в три ортогональных отрезка по боковой линии (до 2 клеток, бюджет 64 чтения с кэшем), не срезает углы и не идёт через провал. Далёкий ручной `goto` прокси сам разбивает на проверенные сегменты `_checked_goto_travel` (≤10 блоков, тот же guard, проверка сдвига); занятая клетка/ствол → безопасный сосед `_checked_goto_approach`; высота блока вне ±2 → подбор пола под колонкой (17 вниз/8 вверх). `macro_travel x y z [near=1.5] [max_steps=12]` ведёт длинный путь короткими проверенными сегментами.
- **UI-экраны:** любой не-стартовый `screen` (container/inventory/…, кроме title/loading/disconnected/menu/select_world/connecting) автозакрывается `close` в prefetch, иначе был вечный `SKIP screen:inventory`.
- **`models.json` и thinking off:** в `local-runtime/pi-agent/models.json` при `reasoning:true` поле `thinkingLevelMap.off` обязано быть `"off"` (не `"none"`), иначе CommandCode отвечает 400 `invalid reasoning_effort`. Локальный `fix/warminecraft/local-runtime/pi-agent/models.json` содержит исправление, оригинал — в `G:\trash\2026-12-26\...`.
- **Память участка:** `Scout.feedback` принимает в `work` только словари с `kind` dig/build и координатами `start/edge`; обновление `{'wood': ...}` от `macro_chop_tree` — только ориентир и больше не вызывает `KeyError 'kind'` в потоке воркера. `macro_chop_tree` для ствола дальше 12 блоков сам вызывает `_travel` и возвращает поле `approach`. `macro_dig_stairs {cobble=3, max_steps=6, direction="auto"}` с киркой в руке проходит один связный спуск вниз (тело+ступень), собирает дроп и возвращает частичный прогресс при препятствии/опасности/лимите; руды, брёвна, песок, гравий и жидкости не копает.
- **Одна яма на команду:** `ActionGuard` получает `--coord-file state/team-worksites.json` (runtime передаёт сам). После успешного раскопа прокси атомарно публикует `{agent,start,edge,steps,ts}` своей команды; другой агент той же команды без собственного активного участка получает `team_site` с координатами общего спуска, если пытается копать не рядом с его краем (<1 по горизонтали, ≤2 по вертикали). Рядом (помогает в общей лестнице) можно; запись устаревает через 120 с; ошибки файла fail-open. Работает только в `peace`; в `war` не ограничивает.
- **Бюджет макросов:** каждый макрос ограничен 15–16 с (`AW_MACRO_BUDGET=20`, `AW_MCP_TIMEOUT=30`), чтобы не пережить 25-секундный такт; при `AW_TURN_TIMEOUT=0` и `AW_ROUND_LIMIT=0` рантайм сам включает страховку 25 с/3 раунда.
- **Осторожно с локальными часами:** в `_team_claim` проверка свежести использует `type(ts) in (int,float)` и `time.time()`, а не `number()`/`time.monotonic()`: `number()` отсекает Unix-время >1e9, а monotonic не общий для процессов.
- **Охота:** пассивные животные (`agent_safety.PASSIVE`) считаются едой и доступны для `hunt` при низком HP; враждебный моб — по-прежнему нет.

## Состав

- `prompts_unified/base.md` — доктрина: сам выбираешь цель, факт важнее намерения, безопасность/угроза/команда/матч; без пошагового техдерева.
- `prompts_unified/brief.md` — факты инструментов, макросов и рецептов (справка, не приказ).
- `prompts_unified/roles/` — предпочтения ролей; `teams/` — состав/цвета; `agents/` — имена и роли.
- `scripts/agent-loop.py` — legacy-рантайм; его allowlist 25 тулов совпадает с прокси по `--self-test`.
- `scripts/agent-macros.py` — stdio MCP-прокси: allowlist + `--allow-macros` → `macro_chop_tree`, `macro_craft`, `macro_make_basic_tools`, `macro_travel`; guard станций/дублей/движения; trace JSONL без аргументов и текста.
- `scripts/agent_safety.py` — правила движения/станций/боя; `scripts/agent_fieldcraft.py` — разбор результата, рефлексы, `ChatCursor`, `urgent_change`, факты `Scout`/`develop`.
- `scripts/agent_route.py` — новый обход; импортирует `agent_safety`, обратный импорт только внутри `ActionGuard.check`.
- `local-runtime/agent-loop-fast.py` — persistent Pi RPC, prefetch, watch, чат-курсор, макросы.
- `local-runtime/env.sh` — значения по умолчанию; `local-runtime/start-agents.sh` пробрасывает новые аргументы; локальный `env.sh` стороны с адресом сервера не публиковать.

## Команды

```powershell
py -3 -B -X utf8 tests\test_route.py
py -3 -B -X utf8 tests\test_runtime.py
py -3 -B -X utf8 tests\test_fieldcraft.py           # 17
py -3 -B -X utf8 scripts\agent-macros.py --self-test    # 41
py -3 -B -X utf8 local-runtime\agent-loop-fast.py --self-test
wsl.exe -d Ubuntu-24.04 -- bash -n local-runtime/start-agents.sh local-runtime/env.sh
```

Живой чек-лист после запуска: `rc`, `wall_ms`, `llm_rounds`, `tools_count`, `work`, `aborted_after_round`, `WATCH`, `TIMEOUT`, `rpc_restart`; отдельно — `team_site` в трассах (значит общий раскоп работает), `macro_dig_stairs` `stopped_reason/partial progress`, `chat` без ложных `chat_facts/chat_cooldown`, отсутствие одновременных 60-секундных зависаний у шести агентов.

Перенос из `fix` в рабочие папки и live-перезапуск — по решению владельца. В живом прогоне сверять: `rc`, `wall_ms`, `llm_rounds`, `tools_count`, `work`, `aborted_after_round`, `WATCH`, `TIMEOUT`, `rpc_restart`. `ok` инструмента ещё не игровой результат.
