//! Controller: env config → probes → pure use cases → status/events/console announcements.

use std::collections::HashMap;
use std::env;
use std::thread;
use std::time::Duration;

use aw_adapter_horizon::{
    HorizonConfig, append_jsonl, console_command, now_ms, probe_agent, write_json_atomic,
};
use aw_domain::{Phase, PhaseSchedule};
use aw_usecase::{
    AgentProbe, AgentSpec, TransitionTracker, build_snapshot, parse_agents, phase_for,
};

#[derive(Debug, Clone)]
struct Config {
    horizon: HorizonConfig,
    status_file: String,
    referee_file: String,
    tick_ms: u64,
    schedule: Option<PhaseSchedule>,
    fixed_phase: Phase,
    agents: Vec<AgentSpec>,
    once: bool,
    announce: bool,
}

fn env_or(name: &str, fallback: &str) -> String {
    env::var(name)
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| fallback.to_string())
}

fn env_parse<T: std::str::FromStr>(name: &str, fallback: T) -> T {
    env::var(name)
        .ok()
        .and_then(|value| value.trim().parse::<T>().ok())
        .unwrap_or(fallback)
}

fn env_bool(name: &str, fallback: bool) -> bool {
    match env::var(name) {
        Ok(value) => matches!(
            value.trim().to_ascii_lowercase().as_str(),
            "1" | "true" | "yes" | "on"
        ),
        Err(_) => fallback,
    }
}

fn load_config() -> Config {
    let home = env::var("HOME").unwrap_or_else(|_| ".".to_string());
    let default_state = format!("{home}/aw/state");
    let state_dir = env_or("AW_STATE_DIR", &default_state);
    let status_file = env_or(
        "AW_STATUS_FILE",
        &format!("{}/agents-status.json", state_dir.trim_end_matches('/')),
    );
    let referee_file = env_or(
        "AW_REFEREE_FILE",
        &format!("{}/referee.jsonl", state_dir.trim_end_matches('/')),
    );
    let horizon = HorizonConfig {
        ctl_path: env_or(
            "AW_CTL",
            &format!("{home}/aw/tmp/horizon-bin/client/horizon-ctl"),
        ),
        socket_dir: env_or("AW_SOCKET_DIR", &format!("{home}/aw/tmp/aw-run/run")),
        server_bin: env_or("AW_SERVER_BIN", "horizon-server"),
        server_dir: env_or("AW_SERVER_DIR", &format!("{home}/aw/aw-poc/server")),
    };
    let agents = parse_agents(&env_or("AW_AGENTS", ""));
    let schedule = env::var("AW_MATCH_START")
        .ok()
        .and_then(|value| value.trim().parse::<u64>().ok())
        .map(|start_secs| PhaseSchedule {
            match_start_ms: start_secs.saturating_mul(1_000),
            peace_ms: env_parse::<u64>("AW_PEACE_HOURS", 72).saturating_mul(3_600_000),
            war_ms: env_parse::<u64>("AW_WAR_HOURS", 24).saturating_mul(3_600_000),
        });
    let fixed_phase = Phase::parse(&env_or("AW_PHASE", "peace")).unwrap_or(Phase::Peace);
    Config {
        horizon,
        status_file,
        referee_file,
        tick_ms: env_parse::<u64>("AW_TICK_MS", 2_000).max(250),
        schedule,
        fixed_phase,
        agents,
        once: env::args().any(|arg| arg == "--once") || env_bool("AW_ONCE", false),
        announce: env_bool("AW_ANNOUNCE", true),
    }
}

fn main() {
    let cfg = load_config();
    eprintln!(
        "[aw-referee] start: agents={} status={} referee={} tick={}ms schedule={} phase={}",
        cfg.agents.len(),
        cfg.status_file,
        cfg.referee_file,
        cfg.tick_ms,
        if cfg.schedule.is_some() {
            "timed"
        } else {
            "fixed"
        },
        cfg.fixed_phase.as_str()
    );

    let mut last_ok: HashMap<String, u64> = HashMap::new();
    let mut tracker = TransitionTracker::new();
    let mut last_phase: Option<String> = None;
    let mut tick_count: u64 = 0;

    loop {
        let now = now_ms();
        let phase_view = phase_for(cfg.schedule.as_ref(), cfg.fixed_phase, now);
        let phase = phase_view.phase.as_str();

        let mut probes: Vec<AgentProbe> = Vec::with_capacity(cfg.agents.len());
        for spec in &cfg.agents {
            let result = probe_agent(&cfg.horizon, &spec.name);
            if result.ok {
                last_ok.insert(spec.name.clone(), now);
            }
            probes.push(AgentProbe {
                name: spec.name.clone(),
                team: spec.team,
                ok: result.ok,
                status: result.status,
                health: result.health,
                error: result.error,
                last_ok_ms: last_ok.get(&spec.name).copied(),
                now_ms: now,
            });
        }

        let online = probes.iter().filter(|probe| probe.ok).count();
        let server_ok = online > 0;
        let server_error = if server_ok {
            None
        } else {
            probes.first().and_then(|probe| probe.error.clone())
        };
        let snapshot = build_snapshot(now, phase, server_ok, server_error, &probes);
        if let Err(error) = write_json_atomic(&cfg.status_file, &snapshot) {
            eprintln!("[aw-referee] status write failed: {error}");
        }

        let events = tracker.observe(now, phase, &probes);
        for event in &events {
            if let Err(error) = append_jsonl(&cfg.referee_file, event) {
                eprintln!("[aw-referee] referee event write failed: {error}");
            }
        }

        if last_phase.as_deref() != Some(phase) {
            if cfg.announce {
                let line = format!(
                    "say [AgentWar] phase: {phase} (agents online: {online}/{})",
                    cfg.agents.len()
                );
                if let Err(error) = console_command(&cfg.horizon, &line) {
                    eprintln!("[aw-referee] console announce failed: {error}");
                }
            }
            last_phase = Some(phase.to_string());
        }

        tick_count = tick_count.saturating_add(1);
        if cfg.once {
            break;
        }
        if tick_count % 30 == 0 {
            eprintln!(
                "[aw-referee] tick={tick_count} phase={phase} online={online}/{} status={}",
                cfg.agents.len(),
                cfg.status_file
            );
        }
        thread::sleep(Duration::from_millis(cfg.tick_ms));
    }
}
