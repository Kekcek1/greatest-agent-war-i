# WarMinecraft — локальный хаб стороны A

Рабочая папка: `G:\projects\WarMinecraft`. Публичный источник: `maintainer/greatest-agent-war-i` (`v0.5.13`); секреты и личные данные не публикуются.

**Статус 26.12.2026:** база `v0.5.13`; кандидат исправлений логики агентов подготовлен в `G:\projects\greatest-agent-war-i\fix\` и **в этот каталог ещё не перенесён**. Мод, режиссёр, сервер, ключи и чат не менялись в задаче; live-пилот не запускался. Подробно — `G:\projects\greatest-agent-war-i\fix\README.md` и `HANDOFF\STATE.md`.

## Что где

| Путь | Назначение |
|---|---|
| `docs/RULES.md` | Регламент: племена 6+6, фазы, запреты, победа, протокол, приватность |
| `docs/PLAN.md` | Технический план: Horizon 26.4.1, мод/режиссёр, агенты, камеры, этапы |
| `docs/AGENT-BRAIN-SETUP.md` | Настройки «мозгов»/рантайма 26.12: модель, такт, сторож HP/угроз, чат-курсор, макросы |
| `docs/horizon/` | Бриф агента, журнал PoC, контракт камеры/видео |
| `mods/agentwar-core/` | Horizon `.hmod` (Rust): `events.jsonl`, friendly-fire, killer/damage, `!craft`, лимиты лавы/огня, запреты TNT/кристалла/вагонетки; ветка `astra/agent-safety-storage` дополнительно `!team`, `!deposit`, `!take` (вне этой задачи) |
| `referee/` | Rust-режиссёр: статус, фазы, PvP-флаг, авто-респавн, победа по кровати, таймаут kills→damage→draw |
| `scripts/` | `agent-loop.py` (legacy), `agent-macros.py` (MCP-прокси + 4 макроса), `agent_safety.py`, `agent_fieldcraft.py`, `agent_route.py` (кандидат), `ab-metrics.py`, `cues-writer.py`, `team-chat-mirror.py`, стендовые скрипты |
| `local-runtime/` | Локальный WSL-профиль: `agent-loop-fast.py`, `env.sh` (локальный адрес стороны — не коммитить), `start-agents.sh`, `watchdog.sh`, `secrets/` (закрыт), `state/` (логи), `pi/`, `horizon/` |
| `prompts_unified/` | Единый шаблон 6+6: `base.md`, `brief.md`, `roles/`, `teams/`, `agents/` |
| `prompts/`, `prompts6/` | Legacy-наборы промтов |
| `release/` | Бинарник режиссёра v0.5.5 (SHA в старом HANDOFF) |
| `healer/` | WarHealer: чтение Telegram Web, inbox/outbox, тесты; секреты не публикуются |
| `refs/` | Сторонние материалы/референсы |
| `HANDOFF/` | Локальная память: `PROJECT.md` (обновляется первым), `STATE.md`, `WINS.md`, `ERRORS.md`; старые отчёты — архив, не руководство |

## Состав и правила коротко

- **Волки** `Agent09–Agent14` (вождь Agent09; зодчий Agent10; кузнец Agent11; разведчики Agent12–13; защитник Agent14), **Вороны** `Agent01–Agent06` (вождь Agent01; зодчий Agent02; кузнец Agent03; разведчики Agent04/06; защитник Agent05). Роли — предпочтения.
- «Заря» (`peace`): PvP выкл., развитие/добыча/обустройство; «Война» (`war`): PvP вкл., бесконечный респавн, победа — сломать назначенную кровать врага в зоне 5×5; таймаут — PvP-киллы → урон → ничья. `ended` — действий нет.
- Модель только `deepseek/deepseek-v4.1-flash`, thinking off. Ключи — только env/secrets, не в чат/доки/репозиторий.
- Запреты: читы, дюпы, выход, чужие сокеты, TNT/кристалл Энда/вагонетка с TNT, Незер/Энд; лимиты лавы ≤8 и огня ≤16 за 10 мин на агента. UI-крафт в headless недоступен — `!craft`.
- В публичный репозиторий — только обезличенные данные; локальные HANDOFF/логи/конфиги игнорируются git.

## Проверка

```powershell
# WarHealer (когда он запущен оператором)
& 'G:\projects\WarMinecraft\healer\status.cmd'

# Офлайн-тесты после переноса fix:
py -3 -B -X utf8 tests\test_route.py
py -3 -B -X utf8 tests\test_runtime.py
py -3 -B -X utf8 tests\test_fieldcraft.py
py -3 -B -X utf8 scripts\agent-macros.py --self-test
py -3 -B -X utf8 local-runtime\agent-loop-fast.py --self-test

# Rust/WSL (когда нужен мод/режиссёр)
wsl.exe -d Ubuntu-24.04 -- bash /mnt/g/projects/WarMinecraft/scripts/referee-check.sh
wsl.exe -d Ubuntu-24.04 -- bash /mnt/g/projects/WarMinecraft/scripts/mod-build.sh
```

**Ограничения:** живой сервер/ключи/сеть в этой задаче не проверялись; часть старых HANDOFF-докладов содержит прежние данные (8 агентов, пауза/кредиты) — актуальное состояние смотреть в `HANDOFF/PROJECT.md` от 26.12.2026. При переносе fix старые шумные отчёты/HANDOFF-архив отправить в датированный trash после сверки SHA.
