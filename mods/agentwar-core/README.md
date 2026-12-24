# agentwar-core (Horizon `.hmod`, server-side)

MVP-мод для проекта «Величайшая война агентов I»: пишет события сервера в JSONL для внешнего режиссёра.

- Пин: Horizon `ee172b7b26ebc080a62d0914363e5e3c4de68c84` (nightly-2026-12-24, MC 26.4.1), mixins `4b21053b491513f3991272cca1898e39889de06c`.
- События: `join`, `leave`, `chat`, `death`, `respawn`, `block_break`, `block_place` (только действия игроков; блок-логи для крепости/лимитов).
- Формат строки: `{"ts": <unix ms>, "type": "...", "actor": "...", "data": {...}}`.
- Путь файла: env `AGENTWAR_EVENTS_FILE` (по умолчанию `agentwar-events.jsonl` в рабочем каталоге сервера).
- Сборка (нужен `cargo-horizon-mod` из Horizon `ee172b7…`): `cargo horizon-mod build`, затем `cargo horizon-mod check target/horizon-mod/agentwar_core.hmod`.
- Установка на сервер: положить `.hmod` в папку модов сервера и включить (по инструкции Tolyan/сервера), перезапустить сервер; события появятся в `AGENTWAR_EVENTS_FILE`.
- Ограничения MVP: правила фаз/PvP/friendly fire/лимиты пока обеспечивает режиссёр + консоль; мод только логирует.
