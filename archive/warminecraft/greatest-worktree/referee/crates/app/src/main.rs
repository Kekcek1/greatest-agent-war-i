//! Controller: env config → probes/bed events → pure use cases → status/events/console announcements.

use std::collections::HashMap;
use std::env;
use std::thread;
use std::time::Duration;

use aw_adapter_horizon::{
    HorizonConfig, append_jsonl, console_command, now_ms, probe_agent, read_bed_breaks,
    read_damage, read_deaths, respawn_agent, write_json_atomic,
};
use aw_domain::{BedPositions, Phase, PhaseSchedule, Team};
use aw_dto::{BedPositionsDto, DamageStatsDto, KillStatsDto, StatsDto};
use aw_usecase::{
    AgentProbe, AgentSpec, TransitionTracker, bed_winner, build_snapshot, parse_agents, phase_for,
    pvp_damage, pvp_kills, timeout_winner,
};

#[derive(Debug, Clone)]
struct Config {
    horizon: HorizonConfig,
    status_file: String,
    referee_file: String,
    game_events_file: String,
    tick_ms: u64,
    schedule: Option<PhaseSchedule>,
    fixed_phase: Phase,
    agents: Vec<AgentSpec>,
    beds: BedPositions,
    once: bool,
    announce: bool,
    set_pvp: bool,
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

fn env_pos(name: &str) -> Option<[i32; 3]> {
    let raw = env::var(name).ok()?;
    let parts: Vec<i32> = raw
        .split(|ch: char| ch == ',' || ch.is_whitespace())
        .filter(|part| !part.is_empty())
        .filter_map(|part| part.parse::<i32>().ok())
        .collect();
    if parts.len() == 3 {
        Some([parts[0], parts[1], parts[2]])
    } else {
        None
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
    let game_events_file = env_or(
        "AW_GAME_EVENTS_FILE",
        &format!("{}/events.jsonl", state_dir.trim_end_matches('/')),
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
    let beds = BedPositions {
        wolves: env_pos("AW_BED_WOLVES"),
        ravens: env_pos("AW_BED_RAVENS"),
    };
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
        game_events_file,
        tick_ms: env_parse::<u64>("AW_TICK_MS", 2_000).max(250),
        schedule,
        fixed_phase,
        agents,
        beds,
        once: env::args().any(|arg| arg == "--once") || env_bool("AW_ONCE", false),
        announce: env_bool("AW_ANNOUNCE", true),
        set_pvp: env_bool("AW_SET_PVP", true),
    }
}

fn is_dead(status: &str, health: Option<f64>) -> bool {
    if health.is_some_and(|value| value <= 0.0) {
        return true;
    }
    let lower = status.to_ascii_lowercase();
    lower == "death" || lower == "dead" || lower.contains("death_screen") || lower.contains("dead")
}

/// War phase window in unix ms; for a fixed phase (no schedule) bounds are open.
fn war_window(schedule: Option<&PhaseSchedule>) -> (Option<u64>, Option<u64>) {
    match schedule {
        Some(schedule) => {
            let start = schedule.match_start_ms.saturating_add(schedule.peace_ms);
            let end = start.saturating_add(schedule.war_ms);
            (Some(start), Some(end))
        }
        None => (None, None),
    }
}

fn main() {
    let cfg = load_config();
    eprintln!(
        "[aw-referee] start: agents={} status={} referee={} tick={}ms schedule={} phase={} beds={}/{}",
        cfg.agents.len(),
        cfg.status_file,
        cfg.referee_file,
        cfg.tick_ms,
        if cfg.schedule.is_some() {
            "timed"
        } else {
            "fixed"
        },
        cfg.fixed_phase.as_str(),
        cfg.beds.wolves.is_some(),
        cfg.beds.ravens.is_some()
    );

    let mut last_ok: HashMap<String, u64> = HashMap::new();
    let mut last_respawn: HashMap<String, u64> = HashMap::new();
    let mut tracker = TransitionTracker::new();
    let mut last_phase: Option<String> = None;
    let mut tick_count: u64 = 0;
    let mut winner: Option<Team> = None;
    let mut draw_announced = false;

    loop {
        let now = now_ms();
        let base_phase = phase_for(cfg.schedule.as_ref(), cfg.fixed_phase, now).phase;
        let (war_start, war_end) = war_window(cfg.schedule.as_ref());
        let deaths = if base_phase == Phase::Peace {
            Vec::new()
        } else {
            read_deaths(&cfg.game_events_file)
        };
        let kills = pvp_kills(&deaths, war_start, war_end);
        let damage_events = if base_phase == Phase::Peace {
            Vec::new()
        } else {
            read_damage(&cfg.game_events_file)
        };
        let damage = pvp_damage(&damage_events, war_start, war_end);

        if winner.is_none() && base_phase == Phase::War {
            let breaks = read_bed_breaks(&cfg.game_events_file);
            if let Some(team) = bed_winner(&breaks, &cfg.beds, true) {
                winner = Some(team);
                let line = format!(
                    "say [AgentWar] WINNER: {} (enemy bed broken)",
                    team.as_str()
                );
                if let Err(error) = console_command(&cfg.horizon, &line) {
                    eprintln!("[aw-referee] winner announce failed: {error}");
                }
            }
        }
        if winner.is_none() && base_phase == Phase::Ended && !draw_announced {
            if let Some(team) = timeout_winner(kills, damage) {
                winner = Some(team);
                let line = format!(
                    "say [AgentWar] WINNER: {} (timeout: pvp kills {}-{}, damage {:.2}-{:.2})",
                    team.as_str(),
                    kills.wolves,
                    kills.ravens,
                    damage.wolves,
                    damage.ravens
                );
                if let Err(error) = console_command(&cfg.horizon, &line) {
                    eprintln!("[aw-referee] timeout winner announce failed: {error}");
                }
            } else {
                draw_announced = true;
                let line = format!(
                    "say [AgentWar] TIMEOUT: draw (pvp kills wolves {} - ravens {}, damage wolves {:.2} - ravens {:.2})",
                    kills.wolves, kills.ravens, damage.wolves, damage.ravens
                );
                if let Err(error) = console_command(&cfg.horizon, &line) {
                    eprintln!("[aw-referee] timeout draw announce failed: {error}");
                }
            }
        }
        let phase = if winner.is_some() {
            "ended"
        } else {
            base_phase.as_str()
        };

        let mut probes: Vec<AgentProbe> = Vec::with_capacity(cfg.agents.len());
        for spec in &cfg.agents {
            let result = probe_agent(&cfg.horizon, &spec.name);
            if result.ok {
                last_ok.insert(spec.name.clone(), now);
                if is_dead(&result.status, result.health) {
                    let cooldown = 5_000u64;
                    if now.saturating_sub(last_respawn.get(&spec.name).copied().unwrap_or(0))
                        >= cooldown
                    {
                        last_respawn.insert(spec.name.clone(), now);
                        match respawn_agent(&cfg.horizon, &spec.name) {
                            Ok(_) => eprintln!("[aw-referee] respawn sent: {}", spec.name),
                            Err(error) => {
                                eprintln!("[aw-referee] respawn failed {}: {error}", spec.name)
                            }
                        }
                    }
                }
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
        let mut snapshot = build_snapshot(now, phase, server_ok, server_error, &probes);
        snapshot.bed_pos = Some(BedPositionsDto {
            wolves: cfg.beds.wolves,
            ravens: cfg.beds.ravens,
        });
        snapshot.winner = winner.map(|team| team.as_str().to_string());
        if base_phase != Phase::Peace {
            snapshot.stats = Some(StatsDto {
                kills: KillStatsDto {
                    wolves: kills.wolves,
                    ravens: kills.ravens,
                },
                damage: DamageStatsDto {
                    wolves: damage.wolves,
                    ravens: damage.ravens,
                },
            });
        }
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
            if cfg.set_pvp {
                let pvp = if phase == "war" { "true" } else { "false" };
                let line = format!("gamerule pvp {pvp}");
                if let Err(error) = console_command(&cfg.horizon, &line) {
                    eprintln!("[aw-referee] pvp gamerule failed: {error}");
                }
            }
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
        if tick_count.is_multiple_of(30) {
            eprintln!(
                "[aw-referee] tick={tick_count} phase={phase} online={online}/{} winner={} status={}",
                cfg.agents.len(),
                winner.map(Team::as_str).unwrap_or("-"),
                cfg.status_file
            );
        }
        thread::sleep(Duration::from_millis(cfg.tick_ms));
    }
}
