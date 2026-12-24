//! Thin adapters: shell out to `horizon-ctl`/`horizon-server` and write JSON files.

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::Path;
use std::process::Command;
use std::time::{SystemTime, UNIX_EPOCH};

use serde::Serialize;
use serde_json::Value;

#[derive(Debug, Clone)]
pub struct HorizonConfig {
    pub ctl_path: String,
    pub socket_dir: String,
    pub server_bin: String,
    pub server_dir: String,
}

#[derive(Debug, Clone)]
pub struct ProbeResult {
    pub ok: bool,
    pub status: String,
    pub health: Option<f64>,
    pub error: Option<String>,
}

pub fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

pub fn socket_path(cfg: &HorizonConfig, agent: &str) -> String {
    let suffix = agent
        .strip_prefix("Agent")
        .unwrap_or(agent)
        .to_ascii_lowercase();
    format!(
        "{}/agent{}.sock",
        cfg.socket_dir.trim_end_matches('/'),
        suffix
    )
}

fn find_number(value: &Value, keys: &[&str]) -> Option<f64> {
    if let Some(object) = value.as_object() {
        for key in keys {
            if let Some(found) = object.get(*key) {
                if let Some(number) = found.as_f64() {
                    return Some(number);
                }
                if let Some(number) = found.as_i64() {
                    return Some(number as f64);
                }
            }
        }
        for child in object.values() {
            if let Some(number) = find_number(child, keys) {
                return Some(number);
            }
        }
    } else if let Some(array) = value.as_array() {
        for child in array {
            if let Some(number) = find_number(child, keys) {
                return Some(number);
            }
        }
    }
    None
}

fn find_string(value: &Value, keys: &[&str]) -> Option<String> {
    if let Some(object) = value.as_object() {
        for key in keys {
            if let Some(found) = object.get(*key)
                && let Some(text) = found.as_str()
            {
                return Some(text.to_string());
            }
        }
        for child in object.values() {
            if let Some(text) = find_string(child, keys) {
                return Some(text);
            }
        }
    } else if let Some(array) = value.as_array() {
        for child in array {
            if let Some(text) = find_string(child, keys) {
                return Some(text);
            }
        }
    }
    None
}

/// `horizon-ctl --socket <sock> state` → JSON (without any `--json` flag).
pub fn probe_agent(cfg: &HorizonConfig, agent: &str) -> ProbeResult {
    let socket = socket_path(cfg, agent);
    let output = match Command::new(&cfg.ctl_path)
        .arg("--socket")
        .arg(&socket)
        .arg("state")
        .output()
    {
        Ok(output) => output,
        Err(error) => {
            return ProbeResult {
                ok: false,
                status: "disconnected".to_string(),
                health: None,
                error: Some(format!("spawn {}: {error}", cfg.ctl_path)),
            };
        }
    };
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
        let detail = if stderr.is_empty() { stdout } else { stderr };
        return ProbeResult {
            ok: false,
            status: "disconnected".to_string(),
            health: None,
            error: Some(format!("horizon-ctl state failed: {detail}")),
        };
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    let value: Value = match serde_json::from_str(stdout.trim()) {
        Ok(value) => value,
        Err(error) => {
            return ProbeResult {
                ok: false,
                status: "error".to_string(),
                health: None,
                error: Some(format!("state JSON: {error}")),
            };
        }
    };
    let status = find_string(&value, &["screen", "gamemode"])
        .or_else(|| find_string(&value, &["status"]))
        .unwrap_or_else(|| "playing".to_string());
    let health = find_number(&value, &["health", "hp"]);
    ProbeResult {
        ok: true,
        status,
        health,
        error: None,
    }
}

/// `horizon-ctl --socket <sock> respawn` — вернуть агента в игру после смерти.
pub fn respawn_agent(cfg: &HorizonConfig, agent: &str) -> Result<String, String> {
    let socket = socket_path(cfg, agent);
    let output = Command::new(&cfg.ctl_path)
        .arg("--socket")
        .arg(&socket)
        .arg("respawn")
        .output()
        .map_err(|error| format!("spawn {}: {error}", cfg.ctl_path))?;
    if output.status.success() {
        Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
    } else {
        Err(format!(
            "respawn failed: {}",
            String::from_utf8_lossy(&output.stderr).trim()
        ))
    }
}

/// Консоль сервера: `horizon-server --dir <server_dir> cmd <...>`.
pub fn console_command(cfg: &HorizonConfig, line: &str) -> Result<String, String> {
    let mut command = Command::new(&cfg.server_bin);
    command.arg("--dir").arg(&cfg.server_dir).arg("cmd");
    for token in line.split_whitespace() {
        command.arg(token);
    }
    let output = command
        .output()
        .map_err(|error| format!("spawn {}: {error}", cfg.server_bin))?;
    if output.status.success() {
        Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
    } else {
        Err(format!(
            "console failed: {}",
            String::from_utf8_lossy(&output.stderr).trim()
        ))
    }
}

pub fn write_json_atomic<T: Serialize>(path: &str, value: &T) -> Result<(), String> {
    if let Some(parent) = Path::new(path).parent() {
        fs::create_dir_all(parent)
            .map_err(|error| format!("mkdir {}: {error}", parent.display()))?;
    }
    let temporary = format!("{path}.tmp");
    let bytes = serde_json::to_vec_pretty(value).map_err(|error| format!("json: {error}"))?;
    fs::write(&temporary, bytes).map_err(|error| format!("write {temporary}: {error}"))?;
    fs::rename(&temporary, path).map_err(|error| format!("rename {temporary}: {error}"))
}

/// Читает `events.jsonl` мода (`agentwar-core`) и возвращает события ломания кроватей.
pub fn read_bed_breaks(path: &str) -> Vec<aw_domain::BedBreakEvent> {
    let text = match fs::read_to_string(path) {
        Ok(text) => text,
        Err(_) => return Vec::new(),
    };
    let mut result = Vec::new();
    for line in text.lines() {
        let Ok(value) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        if value.get("type").and_then(Value::as_str) != Some("block_break") {
            continue;
        }
        let Some(actor) = value.get("actor").and_then(Value::as_str) else {
            continue;
        };
        let Some(data) = value.get("data") else {
            continue;
        };
        let Some(block) = data.get("block").and_then(Value::as_str) else {
            continue;
        };
        let Some(pos_value) = data.get("pos").and_then(Value::as_array) else {
            continue;
        };
        if pos_value.len() != 3 {
            continue;
        }
        let (Some(x), Some(y), Some(z)) = (
            pos_value[0].as_i64(),
            pos_value[1].as_i64(),
            pos_value[2].as_i64(),
        ) else {
            continue;
        };
        result.push(aw_domain::BedBreakEvent {
            actor: actor.to_string(),
            block: block.to_string(),
            pos: [x as i32, y as i32, z as i32],
        });
    }
    result
}

/// Parse `death` events (`actor` = victim, optional `data.killer` = attacking agent name).
pub fn read_deaths(path: &str) -> Vec<aw_domain::DeathEvent> {
    let text = match fs::read_to_string(path) {
        Ok(text) => text,
        Err(_) => return Vec::new(),
    };
    let mut result = Vec::new();
    for line in text.lines() {
        let Ok(value) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        if value.get("type").and_then(Value::as_str) != Some("death") {
            continue;
        }
        let Some(ts) = value.get("ts").and_then(Value::as_u64) else {
            continue;
        };
        let Some(victim) = value.get("actor").and_then(Value::as_str) else {
            continue;
        };
        let killer = value
            .get("data")
            .and_then(|data| data.get("killer"))
            .and_then(Value::as_str)
            .map(str::to_string);
        result.push(aw_domain::DeathEvent {
            ts,
            victim: victim.to_string(),
            killer,
        });
    }
    result
}

/// Parse `damage` events (`actor` = attacker, `data.victim`, `data.amount`).
pub fn read_damage(path: &str) -> Vec<aw_domain::DamageEvent> {
    let text = match fs::read_to_string(path) {
        Ok(text) => text,
        Err(_) => return Vec::new(),
    };
    let mut result = Vec::new();
    for line in text.lines() {
        let Ok(value) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        if value.get("type").and_then(Value::as_str) != Some("damage") {
            continue;
        }
        let Some(ts) = value.get("ts").and_then(Value::as_u64) else {
            continue;
        };
        let Some(attacker) = value.get("actor").and_then(Value::as_str) else {
            continue;
        };
        let Some(data) = value.get("data") else {
            continue;
        };
        let Some(victim) = data.get("victim").and_then(Value::as_str) else {
            continue;
        };
        let Some(amount) = data.get("amount").and_then(Value::as_f64) else {
            continue;
        };
        if !amount.is_finite() || amount < 0.0 {
            continue;
        }
        result.push(aw_domain::DamageEvent {
            ts,
            attacker: attacker.to_string(),
            victim: victim.to_string(),
            amount,
        });
    }
    result
}

pub fn append_jsonl<T: Serialize>(path: &str, value: &T) -> Result<(), String> {
    if let Some(parent) = Path::new(path).parent() {
        fs::create_dir_all(parent)
            .map_err(|error| format!("mkdir {}: {error}", parent.display()))?;
    }
    let mut file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .map_err(|error| format!("open {path}: {error}"))?;
    let line = serde_json::to_string(value).map_err(|error| format!("json: {error}"))?;
    writeln!(file, "{line}").map_err(|error| format!("write {path}: {error}"))
}
