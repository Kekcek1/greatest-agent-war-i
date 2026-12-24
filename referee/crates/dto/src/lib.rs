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

/// Формат `~/aw/state/agents-status.json`; его читает WarHealer.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct StatusSnapshot {
    #[serde(rename = "updatedAt")]
    pub updated_at: u64,
    pub phase: String,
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
