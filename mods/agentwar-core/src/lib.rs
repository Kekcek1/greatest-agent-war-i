//! AgentWar Core — server-side JSONL event/statistics log for the Greatest Agent War I.
//!
//! MVP: logs player-relevant events to `AGENTWAR_EVENTS_FILE` (default `agentwar-events.jsonl`):
//! `join`, `leave`, `chat`, `death`, `respawn`, `block_break`, `block_place`.
//! Every line is one JSON object: `{"ts": <unix ms>, "type": "...", "actor": "...", "data": {...}}`.
//! The external referee reads this file; the in-game rules (phases, friendly fire, limits)
//! are enforced by the referee + server console in a later iteration.

use std::collections::HashMap;
use std::fs::{File, OpenOptions};
use std::io::{BufWriter, Write};
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

use mod_api::{
    self, BlockChangeCause, BlockChangedByEvent, Flow, HitHost, Holder, Hooks, LevelHost,
    LevelRandomHost, LivingIncomingDamageEvent, PlayerDiedEvent, PlayerLeavingEvent,
    PlayerLoggedInEvent, PlayerRespawnedEvent, ServerChatEvent, ServerHost,
};

#[derive(Default)]
struct AgentWarCore;

static NAMES: OnceLock<Mutex<HashMap<u128, String>>> = OnceLock::new();
static WRITER: OnceLock<Mutex<Option<BufWriter<File>>>> = OnceLock::new();
static LAST_ATTACKER: OnceLock<Mutex<HashMap<u128, (u128, u128)>>> = OnceLock::new();

fn names() -> &'static Mutex<HashMap<u128, String>> {
    NAMES.get_or_init(|| Mutex::new(HashMap::new()))
}

fn last_attacker() -> &'static Mutex<HashMap<u128, (u128, u128)>> {
    LAST_ATTACKER.get_or_init(|| Mutex::new(HashMap::new()))
}

fn writer() -> &'static Mutex<Option<BufWriter<File>>> {
    WRITER.get_or_init(|| Mutex::new(None))
}

fn events_path() -> String {
    std::env::var("AGENTWAR_EVENTS_FILE").unwrap_or_else(|_| "agentwar-events.jsonl".to_string())
}

fn now_ms() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0)
}

fn json_escape(value: &str) -> String {
    let mut out = String::with_capacity(value.len() + 8);
    for ch in value.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

fn js(value: &str) -> String {
    format!("\"{}\"", json_escape(value))
}

fn write_event(line: &str) {
    let mut guard = writer().lock().unwrap_or_else(|e| e.into_inner());
    if guard.is_none() {
        let path = events_path();
        match OpenOptions::new().create(true).append(true).open(&path) {
            Ok(file) => *guard = Some(BufWriter::new(file)),
            Err(error) => {
                eprintln!("[agentwar-core] cannot open {path}: {error}");
                return;
            }
        }
    }
    if let Some(out) = guard.as_mut() {
        let _ = out.write_all(line.as_bytes());
        let _ = out.write_all(b"\n");
        let _ = out.flush();
    }
}

fn emit(kind: &str, actor: Option<&str>, data: &[(&str, String)]) {
    let mut parts: Vec<String> = vec![
        format!("\"ts\":{}", now_ms()),
        format!("\"type\":{}", js(kind)),
    ];
    if let Some(name) = actor {
        parts.push(format!("\"actor\":{}", js(name)));
    }
    if !data.is_empty() {
        let fields: Vec<String> = data
            .iter()
            .map(|(key, value)| format!("{}:{}", js(key), value))
            .collect();
        parts.push(format!("\"data\":{{{}}}", fields.join(",")));
    }
    write_event(&format!("{{{}}}", parts.join(",")));
}

fn name_for(uuid: u128) -> String {
    if let Ok(map) = names().lock() {
        if let Some(name) = map.get(&uuid) {
            return name.clone();
        }
    }
    format!("{uuid:032x}")
}

fn block_id(state: &str) -> &str {
    state.split('[').next().unwrap_or(state)
}

fn is_air(id: &str) -> bool {
    matches!(
        id,
        "minecraft:air" | "minecraft:cave_air" | "minecraft:void_air"
    )
}

fn tribe_of_agent(name: &str) -> Option<u8> {
    match name {
        "Agent01" | "Agent02" | "Agent03" | "Agent04" => Some(0),
        "Agent05" | "Agent06" | "Agent07" | "Agent08" => Some(1),
        _ => None,
    }
}

fn tribe_of_player(uuid: u128) -> Option<u8> {
    names()
        .lock()
        .ok()
        .and_then(|map| map.get(&uuid).and_then(|name| tribe_of_agent(name)))
}

#[mod_api::horizon_mod]
impl Hooks for AgentWarCore {
    fn server_chat(&self, _host: &mut dyn ServerHost, event: &mut ServerChatEvent<'_>) -> Flow {
        emit(
            "chat",
            Some(event.username),
            &[("text", js(event.raw_text))],
        );
        Flow::Continue
    }

    fn player_logged_in(&self, _host: &mut dyn ServerHost, event: &mut PlayerLoggedInEvent<'_>) {
        if let Ok(mut map) = names().lock() {
            map.insert(event.player, event.name.to_string());
        }
        emit("join", Some(event.name), &[]);
    }

    fn player_leaving(&self, _host: &mut dyn ServerHost, event: &mut PlayerLeavingEvent<'_>) {
        emit("leave", Some(event.name), &[]);
    }

    fn player_died(&self, _host: &mut dyn ServerHost, event: &mut PlayerDiedEvent<'_>) {
        let name = name_for(event.player);
        let cause = event
            .cause
            .map(js_string)
            .unwrap_or_else(|| "null".to_string());
        let killer = last_attacker()
            .lock()
            .ok()
            .and_then(|mut map| map.remove(&event.player))
            .filter(|(_, ts)| now_ms().saturating_sub(*ts) <= 15_000)
            .map(|(uuid, _)| js(&name_for(uuid)));
        let mut data = vec![("cause", cause)];
        if let Some(killer) = killer {
            data.push(("killer", killer));
        }
        emit("death", Some(&name), &data);
    }

    fn player_respawned(&self, _host: &mut dyn ServerHost, event: &mut PlayerRespawnedEvent<'_>) {
        let name = name_for(event.player);
        emit("respawn", Some(&name), &[]);
    }

    /// Friendly fire: урон между агентами одного племени отменяется (native-сервер).
    fn living_incoming_damage(
        &self,
        level: &mut dyn LevelRandomHost,
        event: &mut LivingIncomingDamageEvent<'_>,
    ) -> Flow {
        if event.kind != "minecraft:player" {
            return Flow::Continue;
        }
        let Some(hit) = level.hit() else {
            return Flow::Continue;
        };
        let (Some(victim), Some(attacker)) = (hit.victim(), hit.causing()) else {
            return Flow::Continue;
        };
        let (Holder::Player(victim_uuid), Holder::Player(attacker_uuid)) =
            (victim.holder(), attacker.holder())
        else {
            return Flow::Continue;
        };
        match (tribe_of_player(victim_uuid), tribe_of_player(attacker_uuid)) {
            (Some(victim_tribe), Some(attacker_tribe)) if victim_tribe == attacker_tribe => {
                Flow::Cancel
            }
            (Some(_), Some(_)) => {
                if let Ok(mut map) = last_attacker().lock() {
                    map.insert(victim_uuid, (attacker_uuid, now_ms()));
                }
                Flow::Continue
            }
            _ => Flow::Continue,
        }
    }

    fn block_changed_by(&self, level: &dyn LevelHost, event: &mut BlockChangedByEvent<'_>) {
        let BlockChangeCause::Player { uuid } = event.cause else {
            return;
        };
        let Some(old_state) = level.state_string(event.old) else {
            return;
        };
        let Some(new_state) = level.state_string(event.new) else {
            return;
        };
        let old_id = block_id(&old_state);
        let new_id = block_id(&new_state);
        if old_id == new_id {
            return;
        }
        let actor = name_for(*uuid);
        let dimension = event.dimension.key().id();
        let (kind, block) = if is_air(new_id) {
            ("block_break", old_id)
        } else {
            ("block_place", new_id)
        };
        let pos = format!("[{},{},{}]", event.pos.x, event.pos.y, event.pos.z);
        emit(
            kind,
            Some(&actor),
            &[("block", js(block)), ("dim", js(dimension)), ("pos", pos)],
        );
    }
}

fn js_string(value: &str) -> String {
    js(value)
}
