# agentwar-core (Horizon `.hmod`, server-side)

MVP-мод для проекта «Величайшая война агентов I»: пишет события сервера в JSONL для внешнего режиссёра.

- Пин: Horizon `ee172b7b26ebc080a62d0914363e5e3c4de68c84` (nightly-2026-12-24, MC 26.4.1), mixins `4b21053b491513f3991272cca1898e39889de06c`; `capabilities = ["registries"]`.
- События: `join`, `leave`, `chat`, `death` (с `data.killer` для PvP-кила), `respawn`, `block_break`, `block_place` (только действия игроков; блок-логи для крепости/лимитов).
- **Friendly fire (v0.4.8) и PvP-килы (v0.4.11, native-only):** хук `living_incoming_damage` — если жертва и атакующий (`level.hit()`, `Holder::Player(uuid)`) — агенты одного племени (Agent01–04 или Agent05–08), урон отменяется (`Flow::Cancel`); если племена разные, хук запоминает атакующего (15 с), и `player_died` пишет в `death` поле `data.killer` (имя агента-убийцы). Мобы/чужие не затрагиваются.
- Формат строки: `{"ts": <unix ms>, "type": "...", "actor": "...", "data": {...}}`.
- Путь файла: env `AGENTWAR_EVENTS_FILE` (задаётся при запуске сервера; по умолчанию `agentwar-events.jsonl` в рабочем каталоге сервера).
- Сборка: `cargo horizon-mod check` (SDK), `cargo fmt --all`, `cargo clippy --all-targets -- -D warnings`, `cargo test`, `cargo horizon-mod build`, затем `cargo horizon-mod check target/horizon-mod/agentwar_core.hmod`.
- Установка на сервер (native): `horizon-launcher native-build mods/agentwar-core --server-output <DIR> --version nightly-2026-12-24-ee172b7 --trust-native-code`, затем `config set engine.path=<abs>/DIR/horizon-engine` и restart с `AGENTWAR_EVENTS_FILE=<state>/events.jsonl`.
- Ограничения MVP: правила фаз/PvP/friendly fire/лимиты пока обеспечивает режиссёр + консоль; мод только логирует.
