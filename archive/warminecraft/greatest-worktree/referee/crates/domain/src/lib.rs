//! Pure domain types and rules for the Greatest Agent War referee. No IO, no frameworks.

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Team {
    Wolves,
    Ravens,
}

impl Team {
    pub fn as_str(self) -> &'static str {
        match self {
            Team::Wolves => "wolves",
            Team::Ravens => "ravens",
        }
    }
}

/// Стартовые племена 6+6: Волки — Agent09–Agent14, Вороны — Agent01–Agent06.
/// Agent07/Agent08 вне состава 6+6 и получают `None`.
pub fn team_for_agent(name: &str) -> Option<Team> {
    match name {
        "Agent09" | "Agent10" | "Agent11" | "Agent12" | "Agent13" | "Agent14" => Some(Team::Wolves),
        "Agent01" | "Agent02" | "Agent03" | "Agent04" | "Agent05" | "Agent06" => Some(Team::Ravens),
        _ => None,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Phase {
    Peace,
    War,
    Ended,
}

impl Phase {
    pub fn as_str(self) -> &'static str {
        match self {
            Phase::Peace => "peace",
            Phase::War => "war",
            Phase::Ended => "ended",
        }
    }

    pub fn parse(value: &str) -> Option<Phase> {
        match value.trim().to_ascii_lowercase().as_str() {
            "peace" | "zarya" | "заря" => Some(Phase::Peace),
            "war" | "война" => Some(Phase::War),
            "ended" | "end" | "finished" => Some(Phase::Ended),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PhaseView {
    pub phase: Phase,
    /// Когда фаза закончится (unix ms), если известен таймер.
    pub ends_at_ms: Option<u64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PhaseSchedule {
    pub match_start_ms: u64,
    pub peace_ms: u64,
    pub war_ms: u64,
}

impl PhaseSchedule {
    pub fn phase_at(&self, now_ms: u64) -> PhaseView {
        let peace_end = self.match_start_ms.saturating_add(self.peace_ms);
        let war_end = peace_end.saturating_add(self.war_ms);
        if now_ms < peace_end {
            PhaseView {
                phase: Phase::Peace,
                ends_at_ms: Some(peace_end),
            }
        } else if now_ms < war_end {
            PhaseView {
                phase: Phase::War,
                ends_at_ms: Some(war_end),
            }
        } else {
            PhaseView {
                phase: Phase::Ended,
                ends_at_ms: None,
            }
        }
    }
}

pub fn fixed_phase_view(phase: Phase) -> PhaseView {
    PhaseView {
        phase,
        ends_at_ms: None,
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct BedPositions {
    pub wolves: Option<[i32; 3]>,
    pub ravens: Option<[i32; 3]>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BedBreakEvent {
    pub actor: String,
    pub block: String,
    pub pos: [i32; 3],
}

/// Player death from the mod log; `killer` is set only for PvP hits (enemy agent name).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DeathEvent {
    pub ts: u64,
    pub victim: String,
    pub killer: Option<String>,
}

/// Enemy PvP hit from the mod log (`damage` event): `attacker` dealt `amount` to `victim`.
#[derive(Debug, Clone, PartialEq)]
pub struct DamageEvent {
    pub ts: u64,
    pub attacker: String,
    pub victim: String,
    pub amount: f64,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn teams_are_two_tribes_of_six_and_exclude_07_08() {
        for name in [
            "Agent09", "Agent10", "Agent11", "Agent12", "Agent13", "Agent14",
        ] {
            assert_eq!(team_for_agent(name), Some(Team::Wolves), "{name}");
        }
        for name in [
            "Agent01", "Agent02", "Agent03", "Agent04", "Agent05", "Agent06",
        ] {
            assert_eq!(team_for_agent(name), Some(Team::Ravens), "{name}");
        }
        for name in [
            "Agent07", "Agent08", "Agent00", "Agent15", "Agent99", "Zombie",
        ] {
            assert_eq!(team_for_agent(name), None, "{name}");
        }
    }

    #[test]
    fn schedule_peace_war_ended_boundaries() {
        let schedule = PhaseSchedule {
            match_start_ms: 1_000,
            peace_ms: 2_000,
            war_ms: 3_000,
        };
        assert_eq!(
            schedule.phase_at(0),
            PhaseView {
                phase: Phase::Peace,
                ends_at_ms: Some(3_000)
            }
        );
        assert_eq!(schedule.phase_at(2_999).phase, Phase::Peace);
        assert_eq!(
            schedule.phase_at(3_000),
            PhaseView {
                phase: Phase::War,
                ends_at_ms: Some(6_000)
            }
        );
        assert_eq!(schedule.phase_at(5_999).phase, Phase::War);
        assert_eq!(
            schedule.phase_at(6_000),
            PhaseView {
                phase: Phase::Ended,
                ends_at_ms: None
            }
        );
    }
}
