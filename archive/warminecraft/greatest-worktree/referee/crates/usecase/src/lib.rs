//! Pure use cases: no IO. Adapters translate these structures to Horizon/JSON.

use std::collections::{HashMap, HashSet};

use aw_domain::{
    BedBreakEvent, BedPositions, DamageEvent, DeathEvent, Phase, PhaseSchedule, PhaseView, Team,
    fixed_phase_view, team_for_agent,
};
use aw_dto::{AgentStatus, RefereeEvent, ServerStatus, StatusSnapshot};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AgentSpec {
    pub name: String,
    pub team: Team,
}

/// Состав 6+6 по умолчанию: Волки — Agent09–Agent14, Вороны — Agent01–Agent06.
pub const DEFAULT_AGENT_NAMES: [&str; 12] = [
    "Agent09", "Agent10", "Agent11", "Agent12", "Agent13", "Agent14", "Agent01", "Agent02",
    "Agent03", "Agent04", "Agent05", "Agent06",
];

pub fn default_agents() -> Vec<AgentSpec> {
    DEFAULT_AGENT_NAMES
        .iter()
        .filter_map(|name| {
            team_for_agent(name).map(|team| AgentSpec {
                name: (*name).to_string(),
                team,
            })
        })
        .collect()
}

/// Разбирает `AW_AGENTS`; имена вне состава 6+6 (включая Agent07/Agent08) игнорируются.
pub fn parse_agents(raw: &str) -> Vec<AgentSpec> {
    let mut result = Vec::new();
    for token in raw.split(|c: char| c.is_whitespace() || c == ',') {
        if token.is_empty() {
            continue;
        }
        let Some(team) = team_for_agent(token) else {
            continue;
        };
        result.push(AgentSpec {
            name: token.to_string(),
            team,
        });
    }
    if result.is_empty() {
        default_agents()
    } else {
        result
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct AgentProbe {
    pub name: String,
    pub team: Team,
    pub ok: bool,
    pub status: String,
    pub health: Option<f64>,
    pub error: Option<String>,
    pub last_ok_ms: Option<u64>,
    pub now_ms: u64,
}

pub fn build_snapshot(
    now_ms: u64,
    phase: &str,
    server_ok: bool,
    server_error: Option<String>,
    probes: &[AgentProbe],
) -> StatusSnapshot {
    let agents = probes
        .iter()
        .map(|probe| AgentStatus {
            name: probe.name.clone(),
            team: probe.team.as_str().to_string(),
            alive: true,
            status: probe.status.clone(),
            health: probe.health,
            last_heartbeat: probe.last_ok_ms.unwrap_or(now_ms),
        })
        .collect();
    StatusSnapshot {
        updated_at: now_ms,
        phase: phase.to_string(),
        winner: None,
        bed_pos: None,
        stats: None,
        server: ServerStatus {
            ok: server_ok,
            error: server_error,
        },
        agents,
    }
}

/// Enemy PvP kills inside the war window `[war_start_ms, war_end_ms)` (open bounds = all events).
pub fn pvp_kills(
    deaths: &[DeathEvent],
    war_start_ms: Option<u64>,
    war_end_ms: Option<u64>,
) -> KillStats {
    let mut kills = KillStats::default();
    for death in deaths {
        if war_start_ms.is_some_and(|start| death.ts < start)
            || war_end_ms.is_some_and(|end| death.ts >= end)
        {
            continue;
        }
        let Some(killer_team) = death.killer.as_deref().and_then(team_for_agent) else {
            continue;
        };
        let Some(victim_team) = team_for_agent(&death.victim) else {
            continue;
        };
        if killer_team == victim_team {
            continue;
        }
        match killer_team {
            Team::Wolves => kills.wolves = kills.wolves.saturating_add(1),
            Team::Ravens => kills.ravens = kills.ravens.saturating_add(1),
        }
    }
    kills
}

#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct DamageStats {
    pub wolves: f64,
    pub ravens: f64,
}

/// Enemy PvP damage dealt inside the war window `[war_start_ms, war_end_ms)` (open bounds = all events).
pub fn pvp_damage(
    hits: &[DamageEvent],
    war_start_ms: Option<u64>,
    war_end_ms: Option<u64>,
) -> DamageStats {
    let mut damage = DamageStats::default();
    for hit in hits {
        if war_start_ms.is_some_and(|start| hit.ts < start)
            || war_end_ms.is_some_and(|end| hit.ts >= end)
        {
            continue;
        }
        let Some(attacker_team) = team_for_agent(&hit.attacker) else {
            continue;
        };
        let Some(victim_team) = team_for_agent(&hit.victim) else {
            continue;
        };
        if attacker_team == victim_team {
            continue;
        }
        match attacker_team {
            Team::Wolves => damage.wolves += hit.amount,
            Team::Ravens => damage.ravens += hit.amount,
        }
    }
    damage
}

/// Timeout tiebreak: PvP kills, then PvP damage; equal both is a draw.
pub fn timeout_winner(kills: KillStats, damage: DamageStats) -> Option<Team> {
    const DAMAGE_EPSILON: f64 = 1e-6;
    match kills.wolves.cmp(&kills.ravens) {
        std::cmp::Ordering::Greater => Some(Team::Wolves),
        std::cmp::Ordering::Less => Some(Team::Ravens),
        std::cmp::Ordering::Equal => {
            if damage.wolves - damage.ravens > DAMAGE_EPSILON {
                Some(Team::Wolves)
            } else if damage.ravens - damage.wolves > DAMAGE_EPSILON {
                Some(Team::Ravens)
            } else {
                None
            }
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct KillStats {
    pub wolves: u32,
    pub ravens: u32,
}

/// Победа в «Войне»: ломание кровати противника (`block_break` в её координатах).
/// Кровать занимает две соседние клетки по x/z на том же y; `bed_pos` может быть любой
/// половиной, вторая принимается как соседняя на один шаг по x или z.
/// Взрыв/лаву без игрока-инициатора решает владелец/режиссёр вручную.
pub fn bed_winner(
    events: &[BedBreakEvent],
    beds: &BedPositions,
    phase_is_war: bool,
) -> Option<Team> {
    if !phase_is_war {
        return None;
    }
    let is_bed = |block: &str| block == "minecraft:bed" || block.ends_with("_bed");
    let on_bed = |pos: [i32; 3], bed: [i32; 3]| {
        pos == bed
            || (pos[1] == bed[1]
                && ((pos[0].abs_diff(bed[0]) == 1 && pos[2] == bed[2])
                    || (pos[2].abs_diff(bed[2]) == 1 && pos[0] == bed[0])))
    };
    for event in events {
        if !is_bed(&event.block) {
            continue;
        }
        let Some(actor_team) = team_for_agent(&event.actor) else {
            continue;
        };
        match actor_team {
            Team::Wolves if beds.ravens.is_some_and(|bed| on_bed(event.pos, bed)) => {
                return Some(Team::Wolves);
            }
            Team::Ravens if beds.wolves.is_some_and(|bed| on_bed(event.pos, bed)) => {
                return Some(Team::Ravens);
            }
            _ => {}
        }
    }
    None
}

pub fn phase_for(schedule: Option<&PhaseSchedule>, fixed: Phase, now_ms: u64) -> PhaseView {
    match schedule {
        Some(schedule) => schedule.phase_at(now_ms),
        None => fixed_phase_view(fixed),
    }
}

/// Отслеживает изменения фаз и статусов, чтобы писать события в referee.jsonl.
#[derive(Debug, Default)]
pub struct TransitionTracker {
    phase: Option<String>,
    statuses: HashMap<String, String>,
    errors: HashSet<String>,
}

impl TransitionTracker {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn observe(
        &mut self,
        now_ms: u64,
        phase: &str,
        probes: &[AgentProbe],
    ) -> Vec<RefereeEvent> {
        let mut events = Vec::new();
        if self.phase.as_deref() != Some(phase) {
            events.push(RefereeEvent {
                ts: now_ms,
                phase: phase.to_string(),
                kind: "phase".to_string(),
                actor: None,
                text: Some(phase.to_string()),
            });
            self.phase = Some(phase.to_string());
        }
        for probe in probes {
            let status = if probe.ok {
                probe.status.clone()
            } else {
                "disconnected".to_string()
            };
            let previous = self.statuses.insert(probe.name.clone(), status.clone());
            if previous.as_deref() != Some(status.as_str()) {
                events.push(RefereeEvent {
                    ts: now_ms,
                    phase: phase.to_string(),
                    kind: "agent_status".to_string(),
                    actor: Some(probe.name.clone()),
                    text: Some(status.clone()),
                });
            }
            if !probe.ok {
                let error = probe
                    .error
                    .clone()
                    .unwrap_or_else(|| "probe failed".to_string());
                if self.errors.insert(format!("{}|{}", probe.name, error)) {
                    events.push(RefereeEvent {
                        ts: now_ms,
                        phase: phase.to_string(),
                        kind: "agent_error".to_string(),
                        actor: Some(probe.name.clone()),
                        text: Some(error),
                    });
                }
            } else {
                self.errors
                    .retain(|key| !key.starts_with(&format!("{}|", probe.name)));
            }
        }
        events
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn probe(name: &str, ok: bool, status: &str, health: Option<f64>) -> AgentProbe {
        AgentProbe {
            name: name.to_string(),
            team: team_for_agent(name).unwrap_or(Team::Wolves),
            ok,
            status: status.to_string(),
            health,
            error: if ok {
                None
            } else {
                Some("socket timeout".to_string())
            },
            last_ok_ms: Some(1_000),
            now_ms: 2_000,
        }
    }

    #[test]
    fn snapshot_matches_healer_contract() {
        let probes = vec![
            probe("Agent09", true, "playing", Some(20.0)),
            probe("Agent01", false, "error", None),
        ];
        let snapshot = build_snapshot(2_000, "peace", true, None, &probes);
        assert_eq!(snapshot.updated_at, 2_000);
        assert_eq!(snapshot.phase, "peace");
        assert!(snapshot.server.ok);
        assert_eq!(snapshot.agents.len(), 2);
        assert_eq!(snapshot.agents[0].team, "wolves");
        assert_eq!(snapshot.agents[0].health, Some(20.0));
        assert_eq!(snapshot.agents[0].last_heartbeat, 1_000);
        assert_eq!(snapshot.agents[1].team, "ravens");
        assert_eq!(snapshot.agents[1].status, "error");
    }

    #[test]
    fn tracker_emits_only_changes() {
        let mut tracker = TransitionTracker::new();
        let first = tracker.observe(
            100,
            "peace",
            &[probe("Agent01", true, "playing", Some(20.0))],
        );
        assert!(first.iter().any(|e| e.kind == "phase"));
        assert!(first.iter().any(|e| e.kind == "agent_status"));
        let second = tracker.observe(
            200,
            "peace",
            &[probe("Agent01", true, "playing", Some(20.0))],
        );
        assert!(second.is_empty(), "no changes expected: {second:?}");
        let third = tracker.observe(300, "war", &[probe("Agent01", false, "error", None)]);
        assert!(
            third
                .iter()
                .any(|e| e.kind == "phase" && e.text.as_deref() == Some("war"))
        );
        assert!(
            third
                .iter()
                .any(|e| e.kind == "agent_status" && e.text.as_deref() == Some("disconnected"))
        );
        assert!(third.iter().any(|e| e.kind == "agent_error"));
        let fourth = tracker.observe(400, "war", &[probe("Agent01", false, "error", None)]);
        assert!(fourth.is_empty(), "errors deduplicated: {fourth:?}");
    }

    #[test]
    fn phase_selection_supports_fixed_and_schedule() {
        let fixed = phase_for(None, Phase::War, 0);
        assert_eq!(
            fixed,
            PhaseView {
                phase: Phase::War,
                ends_at_ms: None
            }
        );
        let schedule = PhaseSchedule {
            match_start_ms: 0,
            peace_ms: 10,
            war_ms: 20,
        };
        let view = phase_for(Some(&schedule), Phase::Peace, 15);
        assert_eq!(view.phase, Phase::War);
        assert_eq!(view.ends_at_ms, Some(30));
    }

    #[test]
    fn bed_winner_only_in_war_and_only_enemy_bed() {
        let beds = BedPositions {
            wolves: Some([10, 64, 10]),
            ravens: Some([-10, 64, -10]),
        };
        let break_raven_bed = BedBreakEvent {
            actor: "Agent09".to_string(),
            block: "minecraft:red_bed".to_string(),
            pos: [-10, 64, -10],
        };
        assert_eq!(
            bed_winner(std::slice::from_ref(&break_raven_bed), &beds, false),
            None
        );
        assert_eq!(
            bed_winner(std::slice::from_ref(&break_raven_bed), &beds, true),
            Some(Team::Wolves)
        );
        let own_bed = BedBreakEvent {
            actor: "Agent09".to_string(),
            block: "minecraft:red_bed".to_string(),
            pos: [10, 64, 10],
        };
        assert_eq!(bed_winner(&[own_bed], &beds, true), None);
        let wrong_block = BedBreakEvent {
            actor: "Agent09".to_string(),
            block: "minecraft:stone".to_string(),
            pos: [-10, 64, -10],
        };
        assert_eq!(bed_winner(&[wrong_block], &beds, true), None);

        let head_x = BedBreakEvent {
            actor: "Agent09".to_string(),
            block: "minecraft:red_bed".to_string(),
            pos: [-9, 64, -10], // соседняя половина по x+1
        };
        let head_z = BedBreakEvent {
            actor: "Agent09".to_string(),
            block: "minecraft:red_bed".to_string(),
            pos: [-10, 64, -11], // соседняя половина по z-1
        };
        assert_eq!(
            bed_winner(std::slice::from_ref(&head_x), &beds, true),
            Some(Team::Wolves)
        );
        assert_eq!(
            bed_winner(std::slice::from_ref(&head_z), &beds, true),
            Some(Team::Wolves)
        );
        assert_eq!(
            bed_winner(std::slice::from_ref(&head_x), &beds, false),
            None
        );

        for pos in [
            [-9, 64, -11],  // диагональ x+1,z+1
            [-10, 65, -10], // вертикальный сосед y+1
            [-10, 64, -12], // далеко по z при том же x
            [-12, 64, -10], // далеко по x при том же z
        ] {
            let miss = BedBreakEvent {
                actor: "Agent09".to_string(),
                block: "minecraft:red_bed".to_string(),
                pos,
            };
            assert_eq!(
                bed_winner(std::slice::from_ref(&miss), &beds, true),
                None,
                "pos {pos:?} must not win"
            );
        }

        let own_bed_head = BedBreakEvent {
            actor: "Agent09".to_string(),
            block: "minecraft:red_bed".to_string(),
            pos: [11, 64, 10],
        };
        assert_eq!(bed_winner(&[own_bed_head], &beds, true), None);
        let non_agent = BedBreakEvent {
            actor: "Zombie".to_string(),
            block: "minecraft:red_bed".to_string(),
            pos: [-9, 64, -10],
        };
        assert_eq!(bed_winner(&[non_agent], &beds, true), None);
        let excluded_agent = BedBreakEvent {
            actor: "Agent07".to_string(),
            block: "minecraft:red_bed".to_string(),
            pos: [-9, 64, -10],
        };
        assert_eq!(bed_winner(&[excluded_agent], &beds, true), None);
        let stone_head = BedBreakEvent {
            actor: "Agent09".to_string(),
            block: "minecraft:stone".to_string(),
            pos: [-9, 64, -10],
        };
        assert_eq!(bed_winner(&[stone_head], &beds, true), None);
    }

    #[test]
    fn bed_winner_accepts_either_half_for_both_teams() {
        let beds = BedPositions {
            wolves: Some([84, 132, -36]),
            ravens: Some([96, 136, -36]),
        };
        let break_wolves_foot = BedBreakEvent {
            actor: "Agent01".to_string(),
            block: "minecraft:red_bed".to_string(),
            pos: [84, 132, -36],
        };
        let break_wolves_head = BedBreakEvent {
            actor: "Agent02".to_string(),
            block: "minecraft:white_bed".to_string(),
            pos: [84, 132, -35],
        };
        let break_ravens_head = BedBreakEvent {
            actor: "Agent10".to_string(),
            block: "minecraft:red_bed".to_string(),
            pos: [96, 136, -35],
        };
        let break_ravens_side = BedBreakEvent {
            actor: "Agent11".to_string(),
            block: "minecraft:bed".to_string(),
            pos: [97, 136, -36],
        };
        assert_eq!(
            bed_winner(std::slice::from_ref(&break_wolves_foot), &beds, true),
            Some(Team::Ravens)
        );
        assert_eq!(
            bed_winner(std::slice::from_ref(&break_wolves_head), &beds, true),
            Some(Team::Ravens)
        );
        assert_eq!(
            bed_winner(std::slice::from_ref(&break_ravens_head), &beds, true),
            Some(Team::Wolves)
        );
        assert_eq!(
            bed_winner(std::slice::from_ref(&break_ravens_side), &beds, true),
            Some(Team::Wolves)
        );
        // Своя кровать (в том числе вторая половина) не даёт победы.
        let wolves_break_own_head = BedBreakEvent {
            actor: "Agent09".to_string(),
            block: "minecraft:red_bed".to_string(),
            pos: [84, 132, -35],
        };
        assert_eq!(bed_winner(&[wolves_break_own_head], &beds, true), None);
        let raven_breaks_own_head = BedBreakEvent {
            actor: "Agent05".to_string(),
            block: "minecraft:red_bed".to_string(),
            pos: [96, 136, -35],
        };
        assert_eq!(bed_winner(&[raven_breaks_own_head], &beds, true), None);
        // Вне войны не срабатывает даже точное попадание.
        assert_eq!(bed_winner(&[break_wolves_foot], &beds, false), None);
    }

    #[test]
    fn agents_parse_defaults_and_custom() {
        let defaults = default_agents();
        assert_eq!(defaults.len(), 12);
        assert_eq!(
            defaults
                .iter()
                .filter(|agent| agent.team == Team::Wolves)
                .count(),
            6
        );
        assert_eq!(
            defaults
                .iter()
                .filter(|agent| agent.team == Team::Ravens)
                .count(),
            6
        );
        let names: Vec<&str> = defaults.iter().map(|agent| agent.name.as_str()).collect();
        assert_eq!(names, DEFAULT_AGENT_NAMES);
        assert!(!names.contains(&"Agent07"));
        assert!(!names.contains(&"Agent08"));
        assert_eq!(parse_agents("").len(), 12);
        let custom = parse_agents("Agent09, Agent01");
        assert_eq!(custom.len(), 2);
        assert_eq!(custom[0].name, "Agent09");
        assert_eq!(custom[0].team, Team::Wolves);
        assert_eq!(custom[1].name, "Agent01");
        assert_eq!(custom[1].team, Team::Ravens);
        let filtered = parse_agents("Agent07 Agent08 Agent10,Agent02");
        assert_eq!(filtered.len(), 2);
        assert_eq!(filtered[0].name, "Agent10");
        assert_eq!(filtered[0].team, Team::Wolves);
        assert_eq!(filtered[1].name, "Agent02");
        assert_eq!(filtered[1].team, Team::Ravens);
        assert_eq!(parse_agents("Agent07 Agent08").len(), 12);
    }

    fn death(ts: u64, victim: &str, killer: Option<&str>) -> DeathEvent {
        DeathEvent {
            ts,
            victim: victim.to_string(),
            killer: killer.map(str::to_string),
        }
    }

    #[test]
    fn pvp_kills_count_enemy_agents_only_in_war_window() {
        let deaths = [
            death(1_500, "Agent01", Some("Agent09")), // wolves kill before war starts: ignored
            death(2_100, "Agent01", Some("Agent09")), // wolves kill in war: counted
            death(2_200, "Agent09", Some("Agent01")), // ravens kill in war: counted
            death(2_300, "Agent02", Some("Agent02")), // friendly: ignored
            death(2_400, "Agent03", None),            // mob/env death: ignored
            death(2_500, "Agent04", Some("Zombie")),  // non-agent killer: ignored
            death(2_600, "Agent07", Some("Agent09")), // Agent07 excluded: ignored
            death(2_700, "Agent01", Some("Agent08")), // Agent08 excluded: ignored
            death(3_100, "Agent05", Some("Agent10")), // after war end: ignored
        ];
        let kills = pvp_kills(&deaths, Some(2_000), Some(3_000));
        assert_eq!(
            kills,
            KillStats {
                wolves: 1,
                ravens: 1
            }
        );
        let zero = DamageStats::default();
        assert_eq!(
            timeout_winner(kills, zero),
            None,
            "equal kills+damage is a draw"
        );
    }

    #[test]
    fn timeout_winner_picks_more_kills_and_open_bounds() {
        let deaths = [
            death(10, "Agent01", Some("Agent09")),
            death(20, "Agent02", Some("Agent10")),
            death(30, "Agent09", Some("Agent01")),
        ];
        let kills = pvp_kills(&deaths, None, None);
        assert_eq!(
            kills,
            KillStats {
                wolves: 2,
                ravens: 1
            }
        );
        let huge_ravens_damage = DamageStats {
            wolves: 1.0,
            ravens: 999.0,
        };
        assert_eq!(
            timeout_winner(kills, huge_ravens_damage),
            Some(Team::Wolves),
            "kills outrank damage"
        );
        let reverse = KillStats {
            wolves: 0,
            ravens: 1,
        };
        assert_eq!(
            timeout_winner(reverse, DamageStats::default()),
            Some(Team::Ravens)
        );
    }

    fn hit(ts: u64, attacker: &str, victim: &str, amount: f64) -> DamageEvent {
        DamageEvent {
            ts,
            attacker: attacker.to_string(),
            victim: victim.to_string(),
            amount,
        }
    }

    #[test]
    fn pvp_damage_sums_enemy_agents_in_war_window() {
        let hits = [
            hit(1_500, "Agent09", "Agent01", 9.0),  // before war: ignored
            hit(2_100, "Agent09", "Agent01", 4.5),  // wolves in war
            hit(2_200, "Agent01", "Agent09", 2.25), // ravens in war
            hit(2_300, "Agent02", "Agent03", 9.0),  // same tribe: ignored
            hit(2_400, "Zombie", "Agent02", 5.0),   // non-agent attacker: ignored
            hit(2_500, "Agent04", "Zombie", 5.0),   // non-agent victim: ignored
            hit(2_600, "Agent07", "Agent09", 5.0),  // Agent07 excluded: ignored
            hit(2_700, "Agent09", "Agent08", 5.0),  // Agent08 excluded: ignored
            hit(3_000, "Agent05", "Agent09", 7.0),  // war end is exclusive: ignored
            hit(2_800, "Agent06", "Agent10", 0.0),  // zero damage: counted as zero
        ];
        let damage = pvp_damage(&hits, Some(2_000), Some(3_000));
        assert_eq!(
            damage,
            DamageStats {
                wolves: 4.5,
                ravens: 2.25
            }
        );
    }

    #[test]
    fn timeout_tiebreak_damage_on_equal_kills_and_draw_when_both_equal() {
        let kills = KillStats {
            wolves: 1,
            ravens: 1,
        };
        assert_eq!(
            timeout_winner(
                kills,
                DamageStats {
                    wolves: 10.0,
                    ravens: 9.5
                }
            ),
            Some(Team::Wolves)
        );
        assert_eq!(
            timeout_winner(
                kills,
                DamageStats {
                    wolves: 9.5,
                    ravens: 10.0
                }
            ),
            Some(Team::Ravens)
        );
        assert_eq!(
            timeout_winner(
                kills,
                DamageStats {
                    wolves: 10.0,
                    ravens: 10.0 + 1e-9
                }
            ),
            None,
            "float noise within epsilon is a draw"
        );
        assert_eq!(
            timeout_winner(
                kills,
                DamageStats {
                    wolves: 10.0,
                    ravens: 10.0
                }
            ),
            None
        );
    }
}
