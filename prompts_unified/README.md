# Unified-шаблон инструкций 6+6

Общий шаблон для обеих сторон (Волки Agent09–14 и Вороны Agent01–06), согласованный по issue #16 (Волки) и #17 (Вороны).

## Состав
- `base.md` — единая доктрина (цели, фазы, лестница приоритетов, safety HP≤8/food≤6, запрет шахт ниже y=52, база/периметр/факелы, teammsg, крафт, бой).
- `roles/leader.md`, `roles/builder.md`, `roles/smith.md`, `roles/warrior.md` — роли 1 вождь + 1 зодчий + 1 кузнец + 3 воина (один защитник).
- `teams/wolves.md`, `teams/ravens.md` — команды, роли, префиксы, союзники/враги.
- `agents/AgentNN.md` — 12 агентов (Agent01–06 Вороны, Agent09–14 Волки).

Плейсхолдеры base.md: `{TEAM}`, `{ALLIES}`, `{ENEMIES}`, `{DEFENDER}`; для рантайма можно заменить на данные из `teams/` или склеить base + team-overlay + role + agent.
Команды: `chat "/teammsg <текст>"` (приватно); склад `!deposit`/`!take`, печь `!smelt` — после деплоя мода; крафт `!craft`.
