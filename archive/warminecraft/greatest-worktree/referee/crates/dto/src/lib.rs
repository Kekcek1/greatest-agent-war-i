//! Data contracts shared with the healer and the mod's JSONL log.

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct AgentStatus {
    pub name: String,
    pub team: String,
    pub alive: bool,
    pub status: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub health: Option<f64>,
    #[serde(rename = "lastHeartbeat")]
    pub last_heartbeat: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ServerStatus {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct BedPositionsDto {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub wolves: Option<[i32; 3]>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ravens: Option<[i32; 3]>,
}

/// PvP kills counted during the war window (timeout tiebreak, first criterion).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct KillStatsDto {
    pub wolves: u32,
    pub ravens: u32,
}

/// PvP damage dealt during the war window (timeout tiebreak, second criterion).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct DamageStatsDto {
    pub wolves: f64,
    pub ravens: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct StatsDto {
    pub kills: KillStatsDto,
    pub damage: DamageStatsDto,
}

/// Формат `~/aw/state/agents-status.json`; его читает WarHealer.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct StatusSnapshot {
    #[serde(rename = "updatedAt")]
    pub updated_at: u64,
    pub phase: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub winner: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", rename = "bed_pos")]
    pub bed_pos: Option<BedPositionsDto>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub stats: Option<StatsDto>,
    pub server: ServerStatus,
    pub agents: Vec<AgentStatus>,
}

/// Строка `referee.jsonl` (события режиссёра: смены фаз и статусов).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct RefereeEvent {
    pub ts: u64,
    pub phase: String,
    #[serde(rename = "type")]
    pub kind: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub actor: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
}
