//! AgentWar Core — server-side JSONL event/statistics log for the Greatest Agent War I.
//!
//! MVP: logs player-relevant events to `AGENTWAR_EVENTS_FILE` (default `agentwar-events.jsonl`):
//! `join`, `leave`, `chat`, `death`, `respawn`, `block_break`, `block_place`.
//! Every line is one JSON object: `{"ts": <unix ms>, "type": "...", "actor": "...", "data": {...}}`.
//! The external referee reads this file; the referee keeps phase/PvP control, while
//! the section 3.2 rule limits (lava/fire caps, banned TNT and End crystals) are enforced
//! for agent players in this mod.

use std::collections::HashMap;
use std::fs::{File, OpenOptions};
use std::io::{BufWriter, Write};
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

use mod_api::{
    self, BlockChangeCause, BlockChangedByEvent, BlockIgniteEvent, Capability, ENTITY_ITEMS,
    EntityPlaceEvent, Flow, Holder, Hooks, Host, HostSide, HostTransaction, ITEMS, Identifier,
    InteractionResult, ItemResource, ItemStack, LevelHost, LevelRandomHost, LevelRef,
    LivingIncomingDamageEvent, PlayerDiedEvent, PlayerLeavingEvent, PlayerLoggedInEvent,
    PlayerRespawnedEvent, Recipe, RecipeInput, RecipeMatch, ResourceHandler, RightClickItemEvent,
    ServerChatEvent, ServerHost, Text, TntPrimedEvent, UseItemOnBlockEvent, UsePhase,
    move_resources,
};

const MAX_CRAFTS: u32 = 64;
const MAIN_INVENTORY_SLOTS: usize = 36;
const WORKBENCH_RADIUS: f64 = 4.0;
const RULE_WINDOW_MS: u128 = 600_000;
const LAVA_LIMIT: usize = 8;
const FIRE_LIMIT: usize = 16;
const STORAGE_RADIUS: i32 = 4;
const STORAGE_MAX: u32 = 64;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
enum RuleAction {
    Lava,
    Fire,
}

impl RuleAction {
    fn block(self) -> &'static str {
        match self {
            RuleAction::Lava => "minecraft:lava",
            RuleAction::Fire => "minecraft:fire",
        }
    }

    fn rule(self) -> &'static str {
        match self {
            RuleAction::Lava => "lava_limit",
            RuleAction::Fire => "fire_limit",
        }
    }

    fn limit(self) -> usize {
        match self {
            RuleAction::Lava => LAVA_LIMIT,
            RuleAction::Fire => FIRE_LIMIT,
        }
    }
}

type RuleTimes = HashMap<(u128, RuleAction), Vec<u128>>;
type ItemCapability = Capability<dyn ResourceHandler<ItemResource>>;
type StorageCandidate = (f64, [i32; 3], ItemCapability);

#[derive(Default)]
struct AgentWarCore;

static NAMES: OnceLock<Mutex<HashMap<u128, String>>> = OnceLock::new();
static WRITER: OnceLock<Mutex<Option<BufWriter<File>>>> = OnceLock::new();
static LAST_ATTACKER: OnceLock<Mutex<HashMap<u128, (u128, u128)>>> = OnceLock::new();
static RULE_TIMES: OnceLock<Mutex<RuleTimes>> = OnceLock::new();

fn names() -> &'static Mutex<HashMap<u128, String>> {
    NAMES.get_or_init(|| Mutex::new(HashMap::new()))
}

fn last_attacker() -> &'static Mutex<HashMap<u128, (u128, u128)>> {
    LAST_ATTACKER.get_or_init(|| Mutex::new(HashMap::new()))
}

fn writer() -> &'static Mutex<Option<BufWriter<File>>> {
    WRITER.get_or_init(|| Mutex::new(None))
}

fn rule_times() -> &'static Mutex<RuleTimes> {
    RULE_TIMES.get_or_init(|| Mutex::new(HashMap::new()))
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
    if let Ok(map) = names().lock()
        && let Some(name) = map.get(&uuid)
    {
        return name.clone();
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

/// Племена 6+6: Волки (0) — Agent09–Agent14, Вороны (1) — Agent01–Agent06.
/// Agent07/Agent08 вне состава 6+6 → None: friendly-fire/killer/damage их игнорируют.
fn tribe_of_agent(name: &str) -> Option<u8> {
    match name {
        "Agent09" | "Agent10" | "Agent11" | "Agent12" | "Agent13" | "Agent14" => Some(0),
        "Agent01" | "Agent02" | "Agent03" | "Agent04" | "Agent05" | "Agent06" => Some(1),
        _ => None,
    }
}

const WOLVES: [&str; 6] = [
    "Agent09", "Agent10", "Agent11", "Agent12", "Agent13", "Agent14",
];
const RAVENS: [&str; 6] = [
    "Agent01", "Agent02", "Agent03", "Agent04", "Agent05", "Agent06",
];

fn team_label(tribe: u8) -> &'static str {
    match tribe {
        0 => "Волки",
        1 => "Вороны",
        _ => "вне состава",
    }
}

fn team_members(tribe: u8) -> &'static [&'static str] {
    match tribe {
        0 => &WOLVES,
        1 => &RAVENS,
        _ => &[],
    }
}

fn command_args<'a>(raw: &'a str, command: &str) -> Option<&'a str> {
    let trimmed = raw.trim_start();
    let rest = trimmed.strip_prefix(command)?;
    (rest.is_empty() || rest.chars().next().is_some_and(char::is_whitespace)).then(|| rest.trim())
}

fn handle_team_command(username: &str, args: &str) -> String {
    const PREFIX: &str = "[team]";
    if !is_agent_name(username) {
        return format!("{PREFIX} only agent players (AgentNN) can use team commands");
    }
    if !args.is_empty() {
        return format!("{PREFIX} usage: !team");
    }
    let Some(tribe) = tribe_of_agent(username) else {
        return format!("{PREFIX} {username} не входит в состав 6v6");
    };
    format!(
        "{PREFIX} {}: {}",
        team_label(tribe),
        team_members(tribe).join(", ")
    )
}

fn tribe_of_player(uuid: u128) -> Option<u8> {
    names()
        .lock()
        .ok()
        .and_then(|map| map.get(&uuid).and_then(|name| tribe_of_agent(name)))
}

fn is_agent_name(name: &str) -> bool {
    name.strip_prefix("Agent")
        .is_some_and(|suffix| !suffix.is_empty() && suffix.bytes().all(|b| b.is_ascii_digit()))
}

fn agent_name_for(uuid: u128) -> Option<String> {
    let name = names()
        .lock()
        .ok()
        .and_then(|map| map.get(&uuid).cloned())?;
    is_agent_name(&name).then_some(name)
}

fn agent_name_via_host(host: &dyn Host, uuid: u128) -> Option<String> {
    if let Some(name) = agent_name_for(uuid) {
        return Some(name);
    }
    let name = host.player(uuid)?.name(host)?;
    is_agent_name(&name).then_some(name)
}

fn stack_is(host: &dyn Host, stack: &ItemStack, item_id: &str) -> bool {
    let Ok(id) = Identifier::parse(item_id) else {
        return false;
    };
    host.item_key(&id).is_some_and(|key| stack.item() == key)
}

fn limited_action(block: &str) -> Option<RuleAction> {
    match block {
        "minecraft:lava" => Some(RuleAction::Lava),
        "minecraft:fire" => Some(RuleAction::Fire),
        _ => None,
    }
}

const BANNED_ITEMS: [&str; 3] = [
    "minecraft:tnt",
    "minecraft:end_crystal",
    "minecraft:tnt_minecart",
];

fn banned_craft_item(item_id: &str) -> bool {
    BANNED_ITEMS.contains(&item_id)
}

fn prune_window(times: &mut Vec<u128>, now: u128) {
    times.retain(|ts| now.saturating_sub(*ts) < RULE_WINDOW_MS);
}

fn action_count(uuid: u128, action: RuleAction, now: u128) -> usize {
    let mut guard = rule_times().lock().unwrap_or_else(|e| e.into_inner());
    let times = guard.entry((uuid, action)).or_default();
    prune_window(times, now);
    times.len()
}

fn record_action(uuid: u128, action: RuleAction, now: u128) {
    let mut guard = rule_times().lock().unwrap_or_else(|e| e.into_inner());
    let times = guard.entry((uuid, action)).or_default();
    prune_window(times, now);
    times.push(now);
}

fn over_limit(uuid: u128, action: RuleAction, now: u128) -> bool {
    action_count(uuid, action, now) >= action.limit()
}

fn emit_limit_violation(actor: &str, action: RuleAction) {
    emit(
        "rule_violation",
        Some(actor),
        &[
            ("rule", js(action.rule())),
            ("limit", action.limit().to_string()),
            ("window_ms", RULE_WINDOW_MS.to_string()),
            ("block", js(action.block())),
        ],
    );
}

fn emit_banned_block(actor: &str, block: &str) {
    emit(
        "rule_violation",
        Some(actor),
        &[("rule", js("banned_block")), ("block", js(block))],
    );
}

fn display_item_id(id: &Identifier) -> String {
    let text = id.to_string();
    text.strip_prefix("minecraft:").unwrap_or(&text).to_string()
}

struct RecipeLayout {
    width: u32,
    height: u32,
    /// Row-major cells; each holds an index into `Recipe::ingredients`.
    cells: Vec<Option<usize>>,
}

/// Reconstruct the crafting grid layout from a recipe definition. Shaped recipes
/// use the pattern in their file JSON (shrunk to the non-empty bounding box, as
/// vanilla does); shapeless recipes occupy a 2x2 grid for up to four ingredients
/// and a 3x3 grid otherwise. Special crafting rules have no fixed result and are
/// not handled here.
fn recipe_layout(recipe: &Recipe) -> Option<RecipeLayout> {
    if recipe.ingredients.is_empty() || recipe.ingredients.len() > 9 {
        return None;
    }
    if let Some(pattern) = recipe.json.get("pattern") {
        let rows_json = pattern.as_array()?;
        let mut rows: Vec<Vec<char>> = Vec::with_capacity(rows_json.len());
        for row in rows_json {
            rows.push(row.as_str()?.chars().collect());
        }
        let raw_height = rows.len();
        let raw_width = rows.first()?.len();
        if raw_height == 0 || raw_height > 3 || raw_width == 0 || raw_width > 3 {
            return None;
        }
        if rows.iter().any(|row| row.len() != raw_width) {
            return None;
        }
        let mut min_row = usize::MAX;
        let mut max_row = 0usize;
        let mut min_col = usize::MAX;
        let mut max_col = 0usize;
        let mut non_empty = 0usize;
        for (r, row) in rows.iter().enumerate() {
            for (c, ch) in row.iter().enumerate() {
                if *ch != ' ' {
                    min_row = min_row.min(r);
                    max_row = max_row.max(r);
                    min_col = min_col.min(c);
                    max_col = max_col.max(c);
                    non_empty += 1;
                }
            }
        }
        if non_empty == 0 || non_empty != recipe.ingredients.len() {
            return None;
        }
        let width = max_col - min_col + 1;
        let height = max_row - min_row + 1;
        if width > 3 || height > 3 {
            return None;
        }
        let mut cells = Vec::with_capacity(width * height);
        let mut ingredient_index = 0usize;
        for row in rows.iter().take(max_row + 1).skip(min_row) {
            for ch in row.iter().take(max_col + 1).skip(min_col) {
                if *ch == ' ' {
                    cells.push(None);
                } else {
                    cells.push(Some(ingredient_index));
                    ingredient_index += 1;
                }
            }
        }
        if ingredient_index != recipe.ingredients.len() {
            return None;
        }
        Some(RecipeLayout {
            width: width as u32,
            height: height as u32,
            cells,
        })
    } else {
        let count = recipe.ingredients.len();
        let side = if count <= 4 { 2u32 } else { 3u32 };
        let slot_count = (side * side) as usize;
        let cells = (0..slot_count).map(|i| (i < count).then_some(i)).collect();
        Some(RecipeLayout {
            width: side,
            height: side,
            cells,
        })
    }
}

struct InventorySlot {
    index: usize,
    resource: ItemResource,
    amount: u32,
}

struct Consume {
    index: usize,
    resource: ItemResource,
    amount: u32,
}

struct CraftPlan {
    /// Representative resource for each occupied grid cell.
    grid: Vec<Option<ItemResource>>,
    consumes: Vec<Consume>,
}

enum CraftFailure {
    InventoryFull,
    IngredientsChanged,
}

/// Allocate `crafts` repetitions of each recipe cell from the player's main
/// inventory. Each matching ingredient consumes `crafts` items; the first
/// matching resource per cell forms the representative grid passed to the
/// engine's recipe matcher.
fn plan_craft(
    recipe: &Recipe,
    layout: &RecipeLayout,
    inventory: &[InventorySlot],
    host: &dyn Host,
    crafts: u32,
) -> Option<CraftPlan> {
    let mut remaining: Vec<u32> = inventory.iter().map(|slot| slot.amount).collect();
    let mut used: Vec<u32> = vec![0; inventory.len()];
    let mut grid = Vec::with_capacity(layout.cells.len());
    for cell in &layout.cells {
        let Some(ingredient_index) = *cell else {
            grid.push(None);
            continue;
        };
        let ingredient = recipe.ingredients.get(ingredient_index)?;
        let mut need = crafts;
        let mut representative: Option<ItemResource> = None;
        while need > 0 {
            let (slot_index, slot) = inventory.iter().enumerate().find(|(i, slot)| {
                remaining[*i] > 0 && ingredient.test(host, slot.resource.as_stack())
            })?;
            let take = need.min(remaining[slot_index]);
            if take == 0 {
                return None;
            }
            remaining[slot_index] -= take;
            used[slot_index] += take;
            need -= take;
            if representative.is_none() {
                representative = Some(slot.resource.clone());
            }
        }
        grid.push(representative);
    }
    let consumes = inventory
        .iter()
        .enumerate()
        .filter_map(|(i, slot)| {
            let amount = used[i];
            (amount > 0).then(|| Consume {
                index: slot.index,
                resource: slot.resource.clone(),
                amount,
            })
        })
        .collect();
    Some(CraftPlan { grid, consumes })
}

fn crafting_table_near(host: &dyn Host, level: LevelRef, pos: [f64; 3]) -> bool {
    let base = [
        pos[0].floor() as i32,
        pos[1].floor() as i32,
        pos[2].floor() as i32,
    ];
    let radius = WORKBENCH_RADIUS as i32;
    for dx in -radius..=radius {
        for dy in -radius..=radius {
            for dz in -radius..=radius {
                let block_pos = [base[0] + dx, base[1] + dy, base[2] + dz];
                let center = [
                    block_pos[0] as f64 + 0.5,
                    block_pos[1] as f64 + 0.5,
                    block_pos[2] as f64 + 0.5,
                ];
                let dist_sq = (center[0] - pos[0]).powi(2)
                    + (center[1] - pos[1]).powi(2)
                    + (center[2] - pos[2]).powi(2);
                if dist_sq > WORKBENCH_RADIUS * WORKBENCH_RADIUS {
                    continue;
                }
                if let Some(block) = level.block(host, block_pos)
                    && block.id(host) == "minecraft:crafting_table"
                {
                    return true;
                }
            }
        }
    }
    false
}

fn execute_craft(
    host: &mut dyn ServerHost,
    items: &Capability<dyn ResourceHandler<ItemResource>>,
    matched: &RecipeMatch,
    plan: &CraftPlan,
    crafts: u32,
) -> Result<(), CraftFailure> {
    let Some(total_output) = matched.output.count().checked_mul(crafts) else {
        return Err(CraftFailure::InventoryFull);
    };
    let mut remainders: Vec<(ItemResource, u32)> = Vec::new();
    for stack in matched.remainders.iter().flatten() {
        let Some(amount) = stack.count().checked_mul(crafts) else {
            return Err(CraftFailure::InventoryFull);
        };
        remainders.push((ItemResource::of(stack), amount));
    }
    let output_resource = ItemResource::of(&matched.output);
    host.transaction(|host, tx| -> Result<(), CraftFailure> {
        for consume in &plan.consumes {
            let extracted =
                items.extract(host, tx, consume.index, &consume.resource, consume.amount);
            if extracted != consume.amount {
                return Err(CraftFailure::IngredientsChanged);
            }
        }
        if items.insert_any(host, tx, &output_resource, total_output) != total_output {
            return Err(CraftFailure::InventoryFull);
        }
        for (resource, amount) in &remainders {
            if items.insert_any(host, tx, resource, *amount) != *amount {
                return Err(CraftFailure::InventoryFull);
            }
        }
        Ok(())
    })
}

fn nearest_storage(
    host: &mut dyn ServerHost,
    level: LevelRef,
    player_pos: [f64; 3],
) -> Option<([i32; 3], ItemCapability)> {
    let base = [
        player_pos[0].floor() as i32,
        player_pos[1].floor() as i32,
        player_pos[2].floor() as i32,
    ];
    let mut best: Option<StorageCandidate> = None;
    for dx in -STORAGE_RADIUS..=STORAGE_RADIUS {
        for dy in -2..=2 {
            for dz in -STORAGE_RADIUS..=STORAGE_RADIUS {
                let pos = [base[0] + dx, base[1] + dy, base[2] + dz];
                let center = [
                    pos[0] as f64 + 0.5,
                    pos[1] as f64 + 0.5,
                    pos[2] as f64 + 0.5,
                ];
                let distance_sq = (center[0] - player_pos[0]).powi(2)
                    + (center[1] - player_pos[1]).powi(2)
                    + (center[2] - player_pos[2]).powi(2);
                if distance_sq > f64::from(STORAGE_RADIUS).powi(2) {
                    continue;
                }
                let Some(block) = level.block(&*host, pos) else {
                    continue;
                };
                let id = block.id(&*host);
                if id != "minecraft:chest" && id != "minecraft:barrel" {
                    continue;
                }
                let Some(items) = level.capability(host, &ITEMS, pos, None) else {
                    continue;
                };
                let better = best.as_ref().is_none_or(|current| distance_sq < current.0);
                if better {
                    best = Some((distance_sq, pos, items));
                }
            }
        }
    }
    best.map(|(_, pos, items)| (pos, items))
}

fn handle_storage_command(
    host: &mut dyn ServerHost,
    uuid: u128,
    username: &str,
    args: &str,
    deposit: bool,
) -> String {
    const PREFIX: &str = "[storage]";
    if !is_agent_name(username) {
        return format!("{PREFIX} only agent players (AgentNN) can use storage commands");
    }
    let mut parts = args.split_whitespace();
    let Some(item_arg) = parts.next() else {
        return format!(
            "{PREFIX} usage: !{} <item> [count]",
            if deposit { "deposit" } else { "take" }
        );
    };
    let count = match parts.next() {
        None => 1,
        Some(value) => match value.parse::<u32>() {
            Ok(0) | Err(_) => {
                return format!("{PREFIX} count must be a number from 1 to {STORAGE_MAX}");
            }
            Ok(value) if value > STORAGE_MAX => {
                return format!("{PREFIX} too many: at most {STORAGE_MAX} items at once");
            }
            Ok(value) => value,
        },
    };
    if parts.next().is_some() {
        return format!(
            "{PREFIX} usage: !{} <item> [count]",
            if deposit { "deposit" } else { "take" }
        );
    }
    let lowered = item_arg.to_ascii_lowercase();
    let item_id_text = if lowered.contains(':') {
        lowered
    } else {
        format!("minecraft:{lowered}")
    };
    let Ok(item_id) = Identifier::parse(&item_id_text) else {
        return format!("{PREFIX} unknown item: {item_arg}");
    };
    let Some(item_key) = host.item_key(&item_id) else {
        return format!("{PREFIX} unknown item: {item_arg}");
    };
    let Some(player) = host.player(uuid) else {
        return format!("{PREFIX} player not found");
    };
    let Some(level) = player.level(&*host) else {
        return format!("{PREFIX} cannot find your level");
    };
    let Some(player_pos) = player.entity().position(&*host) else {
        return format!("{PREFIX} cannot determine your position");
    };
    let Some(player_items) = player.entity().capability(host, &ENTITY_ITEMS, ()) else {
        return format!("{PREFIX} cannot access your inventory");
    };
    let Some((storage_pos, storage_items)) = nearest_storage(host, level, player_pos) else {
        return format!("{PREFIX} no chest or barrel within {STORAGE_RADIUS} blocks");
    };
    let (source, target) = if deposit {
        (&player_items, &storage_items)
    } else {
        (&storage_items, &player_items)
    };
    let moved = match host.transaction(|host, tx| {
        move_resources(
            host,
            source,
            target,
            |resource| resource.item() == item_key,
            count,
            tx,
        )
        .map_err(|_| ())
    }) {
        Ok(value) => value,
        Err(()) => return format!("{PREFIX} transfer failed; nothing moved"),
    };
    if moved == 0 {
        return format!("{PREFIX} no matching item or no inventory space");
    }
    let direction = if deposit { "deposit" } else { "take" };
    let item_text = item_id.to_string();
    let pos = format!("[{},{},{}]", storage_pos[0], storage_pos[1], storage_pos[2]);
    emit(
        "storage_transfer",
        Some(username),
        &[
            ("direction", js(direction)),
            ("item", js(&item_text)),
            ("count", moved.to_string()),
            ("pos", pos.clone()),
        ],
    );
    format!(
        "{PREFIX} {}x {} {} at {pos}",
        moved,
        display_item_id(&item_id),
        if deposit { "deposited" } else { "taken" }
    )
}

const SMELT_MAX: u32 = 64;
const SMELT_PER_FUEL: u32 = 8;
const FURNACE_RADIUS: f64 = 4.0;
const FUEL_ITEMS: [&str; 2] = ["minecraft:coal", "minecraft:charcoal"];

fn smelt_fuel_needed(crafts: u32) -> u32 {
    crafts.div_ceil(SMELT_PER_FUEL)
}

fn furnace_near(host: &dyn Host, level: LevelRef, pos: [f64; 3]) -> bool {
    let base = [
        pos[0].floor() as i32,
        pos[1].floor() as i32,
        pos[2].floor() as i32,
    ];
    let radius = FURNACE_RADIUS as i32;
    for dx in -radius..=radius {
        for dy in -radius..=radius {
            for dz in -radius..=radius {
                let block_pos = [base[0] + dx, base[1] + dy, base[2] + dz];
                let center = [
                    block_pos[0] as f64 + 0.5,
                    block_pos[1] as f64 + 0.5,
                    block_pos[2] as f64 + 0.5,
                ];
                let dist_sq = (center[0] - pos[0]).powi(2)
                    + (center[1] - pos[1]).powi(2)
                    + (center[2] - pos[2]).powi(2);
                if dist_sq > FURNACE_RADIUS * FURNACE_RADIUS {
                    continue;
                }
                if let Some(block) = level.block(host, block_pos)
                    && block.id(host) == "minecraft:furnace"
                {
                    return true;
                }
            }
        }
    }
    false
}

fn plan_smelt(
    recipe: &Recipe,
    inventory: &[InventorySlot],
    host: &dyn Host,
    crafts: u32,
) -> Option<Vec<Consume>> {
    if recipe.ingredients.is_empty() {
        return None;
    }
    let mut remaining: Vec<u32> = inventory.iter().map(|slot| slot.amount).collect();
    let mut used: Vec<u32> = vec![0; inventory.len()];
    for ingredient in &recipe.ingredients {
        let mut need = crafts;
        while need > 0 {
            let (slot_index, slot) = inventory.iter().enumerate().find(|(i, slot)| {
                remaining[*i] > 0 && ingredient.test(host, slot.resource.as_stack())
            })?;
            let take = need.min(remaining[slot_index]);
            if take == 0 {
                return None;
            }
            remaining[slot_index] -= take;
            used[slot_index] += take;
            need -= take;
        }
    }
    let fuel_needed = smelt_fuel_needed(crafts);
    let mut fuel_left = fuel_needed;
    let mut fuel_keys = Vec::new();
    for fuel_id in FUEL_ITEMS {
        let Ok(id) = Identifier::parse(fuel_id) else {
            continue;
        };
        if let Some(key) = host.item_key(&id) {
            fuel_keys.push(key);
        }
    }
    if fuel_keys.is_empty() {
        return None;
    }
    while fuel_left > 0 {
        let (slot_index, slot) = inventory.iter().enumerate().find(|(i, slot)| {
            remaining[*i] > 0 && fuel_keys.contains(&slot.resource.item())
        })?;
        let take = fuel_left.min(remaining[slot_index]);
        if take == 0 {
            return None;
        }
        remaining[slot_index] -= take;
        used[slot_index] += take;
        fuel_left -= take;
    }
    Some(
        inventory
            .iter()
            .enumerate()
            .filter_map(|(i, slot)| {
                let amount = used[i];
                (amount > 0).then(|| Consume {
                    index: slot.index,
                    resource: slot.resource.clone(),
                    amount,
                })
            })
            .collect(),
    )
}

fn handle_smelt_command(
    host: &mut dyn ServerHost,
    uuid: u128,
    username: &str,
    args: &str,
) -> String {
    const PREFIX: &str = "[smelt]";
    if !is_agent_name(username) {
        return format!("{PREFIX} only agent players (AgentNN) can smelt");
    }
    let mut parts = args.split_whitespace();
    let Some(item_arg) = parts.next() else {
        return format!("{PREFIX} usage: !smelt <item> [count]");
    };
    let count_arg = parts.next();
    if parts.next().is_some() {
        return format!("{PREFIX} usage: !smelt <item> [count]");
    }
    let crafts = match count_arg {
        None => 1u32,
        Some(text) => match text.parse::<u32>() {
            Ok(0) | Err(_) => {
                return format!("{PREFIX} count must be a number from 1 to {SMELT_MAX}");
            }
            Ok(value) if value > SMELT_MAX => {
                return format!("{PREFIX} too many: at most {SMELT_MAX} items at once");
            }
            Ok(value) => value,
        },
    };
    let lowered = item_arg.to_ascii_lowercase();
    let item_id_text = if lowered.contains(':') {
        lowered
    } else {
        format!("minecraft:{lowered}")
    };
    let Ok(item_id) = Identifier::parse(&item_id_text) else {
        return format!("{PREFIX} unknown item: {item_arg}");
    };
    let display = display_item_id(&item_id);
    let Some(player) = host.player(uuid) else {
        return format!("{PREFIX} player not found");
    };
    let Some(level) = player.level(&*host) else {
        return format!("{PREFIX} cannot find your level");
    };
    let Some(player_pos) = player.entity().position(&*host) else {
        return format!("{PREFIX} cannot determine your position");
    };
    let has_furnace = {
        let host_ref: &dyn Host = &*host;
        furnace_near(host_ref, level, player_pos)
    };
    if !has_furnace {
        return format!("{PREFIX} need a furnace within 4 blocks");
    }
    let Some(target_key) = host.item_key(&item_id) else {
        return format!("{PREFIX} unknown item: {item_arg}");
    };
    let recipes = host.recipes_of_type("minecraft:smelting");
    let Some(items) = player.entity().capability(host, &ENTITY_ITEMS, ()) else {
        return format!("{PREFIX} cannot access your inventory");
    };
    let inventory_size = items.size(host).min(MAIN_INVENTORY_SLOTS);
    let mut inventory = Vec::new();
    for index in 0..inventory_size {
        let Some(resource) = items.resource(host, index) else {
            continue;
        };
        let amount = items.amount(host, index);
        if amount > 0 {
            inventory.push(InventorySlot {
                index,
                resource,
                amount,
            });
        }
    }
    let Some((result_resource, result_count, consumes, fuel_used)) = (|| {
        for recipe in recipes.iter() {
            let Some(result) = recipe.results.iter().find(|stack| stack.item() == target_key)
            else {
                continue;
            };
            let host_ref: &dyn Host = &*host;
            let plan = plan_smelt(recipe, &inventory, host_ref, crafts);
            let Some(consumes) = plan else {
                continue;
            };
            return Some((
                ItemResource::of(result),
                result.count(),
                consumes,
                smelt_fuel_needed(crafts),
            ));
        }
        None
    })() else {
        let known_output = recipes
            .iter()
            .any(|recipe| recipe.results.iter().any(|stack| stack.item() == target_key));
        if known_output {
            return format!("{PREFIX} not enough ingredients or fuel for {display}");
        }
        return format!("{PREFIX} no smelting recipe for {display}");
    };
    let Some(total_output) = result_count.checked_mul(crafts) else {
        return format!("{PREFIX} too many items in one smelt");
    };
    let outcome = host.transaction(|host, tx| -> Result<(), CraftFailure> {
        for consume in &consumes {
            let extracted = items.extract(host, tx, consume.index, &consume.resource, consume.amount);
            if extracted != consume.amount {
                return Err(CraftFailure::IngredientsChanged);
            }
        }
        if items.insert_any(host, tx, &result_resource, total_output) != total_output {
            return Err(CraftFailure::InventoryFull);
        }
        Ok(())
    });
    match outcome {
        Ok(()) => {
            let item_text = item_id.to_string();
            emit(
                "smelt",
                Some(username),
                &[
                    ("item", js(&item_text)),
                    ("count", total_output.to_string()),
                    ("crafts", crafts.to_string()),
                    ("fuel", fuel_used.to_string()),
                ],
            );
            if crafts == 1 {
                format!("{PREFIX} smelted {total_output}x {display}")
            } else {
                format!("{PREFIX} smelted {total_output}x {display} ({crafts} crafts, {fuel_used} fuel)")
            }
        }
        Err(CraftFailure::InventoryFull) => {
            format!("{PREFIX} not enough inventory space; nothing smelted")
        }
        Err(CraftFailure::IngredientsChanged) => {
            format!("{PREFIX} ingredients changed during smelting; nothing smelted")
        }
    }
}

fn handle_craft_command(
    host: &mut dyn ServerHost,
    uuid: u128,
    username: &str,
    args: &str,
) -> String {
    const PREFIX: &str = "[craft]";
    if !is_agent_name(username) {
        return format!("{PREFIX} only agent players (AgentNN) can craft");
    }
    let mut parts = args.split_whitespace();
    let Some(item_arg) = parts.next() else {
        return format!("{PREFIX} usage: !craft <item> [count]");
    };
    let count_arg = parts.next();
    if parts.next().is_some() {
        return format!("{PREFIX} usage: !craft <item> [count]");
    }
    let crafts = match count_arg {
        None => 1u32,
        Some(text) => match text.parse::<u32>() {
            Ok(0) | Err(_) => {
                return format!("{PREFIX} count must be a number from 1 to {MAX_CRAFTS}");
            }
            Ok(value) if value > MAX_CRAFTS => {
                return format!("{PREFIX} too many: at most {MAX_CRAFTS} crafts at once");
            }
            Ok(value) => value,
        },
    };
    let lowered = item_arg.to_ascii_lowercase();
    let item_id_text = if lowered.contains(':') {
        lowered
    } else {
        format!("minecraft:{lowered}")
    };
    let Ok(item_id) = Identifier::parse(&item_id_text) else {
        return format!("{PREFIX} unknown item: {item_arg}");
    };
    let output_id = item_id.to_string();
    if banned_craft_item(&output_id) {
        emit_banned_block(username, &output_id);
        return format!("{PREFIX} banned by rules: {output_id}");
    }
    let display = display_item_id(&item_id);
    let Some(player) = host.player(uuid) else {
        return format!("{PREFIX} player not found");
    };
    let Some(level) = player.level(&*host) else {
        return format!("{PREFIX} cannot find your level");
    };
    let Some(player_pos) = player.entity().position(&*host) else {
        return format!("{PREFIX} cannot determine your position");
    };
    let Some(target_key) = host.item_key(&item_id) else {
        return format!("{PREFIX} unknown item: {item_arg}");
    };
    let Ok(crafting_type) = Identifier::parse("minecraft:crafting") else {
        return format!("{PREFIX} crafting unavailable");
    };
    let recipes = host.recipes_of_type("minecraft:crafting");
    let Some(items) = player.entity().capability(host, &ENTITY_ITEMS, ()) else {
        return format!("{PREFIX} cannot access your inventory");
    };

    // Snapshot the main inventory (0..36; hotbar 0..9 first) before planning.
    let inventory_size = items.size(host).min(MAIN_INVENTORY_SLOTS);
    let mut inventory = Vec::new();
    for index in 0..inventory_size {
        let Some(resource) = items.resource(host, index) else {
            continue;
        };
        let amount = items.amount(host, index);
        if amount > 0 {
            inventory.push(InventorySlot {
                index,
                resource,
                amount,
            });
        }
    }

    let mut found_recipe = false;
    let mut saw_supported_shape = false;
    let mut saw_shape = false;
    let mut saw_need_table = false;
    let mut lookup_error = false;
    let mut table_near: Option<bool> = None;

    for recipe in recipes.iter() {
        if !recipe
            .results
            .iter()
            .any(|stack| stack.item() == target_key)
        {
            continue;
        }
        found_recipe = true;
        let Some(layout) = recipe_layout(recipe) else {
            continue;
        };
        saw_supported_shape = true;
        let needs_table = layout.width.max(layout.height) > 2;
        if needs_table {
            let near = *table_near.get_or_insert_with(|| {
                let host_ref: &dyn Host = &*host;
                crafting_table_near(host_ref, level, player_pos)
            });
            if !near {
                saw_need_table = true;
                continue;
            }
        }
        saw_shape = true;
        let plan = {
            let host_ref: &dyn Host = &*host;
            plan_craft(recipe, &layout, &inventory, host_ref, crafts)
        };
        let Some(plan) = plan else {
            continue;
        };
        let slots: Vec<Option<ItemStack>> = plan
            .grid
            .iter()
            .map(|resource| {
                resource
                    .as_ref()
                    .map(|resource| resource.as_stack().clone())
            })
            .collect();
        let input = RecipeInput::Crafting {
            width: layout.width,
            height: layout.height,
            slots,
        };
        let matched = {
            let host_ref: &dyn Host = &*host;
            level.recipe_for(host_ref, &crafting_type, &input)
        };
        let matched = match matched {
            Ok(Some(matched)) => matched,
            Ok(None) => continue,
            Err(_) => {
                lookup_error = true;
                continue;
            }
        };
        if matched.output.item() != target_key {
            continue;
        }
        let Some(total_output) = matched.output.count().checked_mul(crafts) else {
            return format!("{PREFIX} too many items in one craft");
        };
        match execute_craft(host, &items, &matched, &plan, crafts) {
            Ok(()) => {
                if crafts == 1 {
                    return format!("{PREFIX} crafted {total_output}x {display}");
                }
                return format!("{PREFIX} crafted {total_output}x {display} ({crafts} crafts)");
            }
            Err(CraftFailure::InventoryFull) => {
                return format!("{PREFIX} not enough inventory space; nothing crafted");
            }
            Err(CraftFailure::IngredientsChanged) => {
                return format!("{PREFIX} ingredients changed during crafting; nothing crafted");
            }
        }
    }

    if saw_need_table && !saw_shape {
        format!("{PREFIX} need a crafting table within 4 blocks for {display} (3x3 recipe)")
    } else if saw_shape {
        if lookup_error {
            format!("{PREFIX} crafting lookup failed for {display}")
        } else {
            format!("{PREFIX} not enough ingredients for {display}")
        }
    } else if !found_recipe || !saw_supported_shape {
        format!("{PREFIX} no supported crafting recipe for {display}")
    } else {
        format!("{PREFIX} not enough ingredients for {display}")
    }
}

#[mod_api::horizon_mod]
impl Hooks for AgentWarCore {
    fn server_chat(&self, host: &mut dyn ServerHost, event: &mut ServerChatEvent<'_>) -> Flow {
        let username = event.username;
        let raw_text = event.raw_text;
        let uuid = event.player;
        emit("chat", Some(username), &[("text", js(raw_text))]);
        if let Some(rest) = command_args(raw_text, "!team") {
            let reply = handle_team_command(username, rest);
            event.replies.push(Text::literal(reply));
        } else if let Some(rest) = command_args(raw_text, "!deposit") {
            let reply = handle_storage_command(host, uuid, username, rest, true);
            event.replies.push(Text::literal(reply));
        } else if let Some(rest) = command_args(raw_text, "!take") {
            let reply = handle_storage_command(host, uuid, username, rest, false);
            event.replies.push(Text::literal(reply));
        } else if let Some(rest) = command_args(raw_text, "!smelt") {
            let reply = handle_smelt_command(host, uuid, username, rest.trim());
            event.replies.push(Text::literal(reply));
        } else if let Some(rest) = command_args(raw_text, "!craft") {
            let reply = handle_craft_command(host, uuid, username, rest.trim());
            event.replies.push(Text::literal(reply));
        }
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
                let raw = f64::from(event.container.new_damage());
                let rounded = if raw.is_finite() {
                    (raw.max(0.0) * 100.0).round() / 100.0
                } else {
                    0.0
                };
                let amount = if rounded == 0.0 { 0.0 } else { rounded };
                emit(
                    "damage",
                    Some(&name_for(attacker_uuid)),
                    &[
                        ("victim", js(&name_for(victim_uuid))),
                        ("amount", format!("{amount:.2}")),
                        ("cause", js(event.source.damage_type)),
                    ],
                );
                Flow::Continue
            }
            _ => Flow::Continue,
        }
    }

    fn entity_place(&self, host: &mut dyn ServerHost, event: &mut EntityPlaceEvent) -> Flow {
        let Some(placer) = event.placer else {
            return Flow::Continue;
        };
        let Some(uuid) = placer.uuid(host) else {
            return Flow::Continue;
        };
        let (actor, state_id) = {
            let host_ref: &dyn Host = &*host;
            let Some(actor) = agent_name_via_host(host_ref, uuid) else {
                return Flow::Continue;
            };
            (actor, event.state.block().id(host_ref))
        };
        match state_id.as_str() {
            "minecraft:tnt" | "minecraft:end_crystal" | "minecraft:tnt_minecart" => {
                emit_banned_block(&actor, &state_id);
                Flow::Cancel
            }
            _ => {
                let Some(action) = limited_action(&state_id) else {
                    return Flow::Continue;
                };
                if over_limit(uuid, action, now_ms()) {
                    emit_limit_violation(&actor, action);
                    Flow::Cancel
                } else {
                    Flow::Continue
                }
            }
        }
    }

    fn tnt_primed(&self, host: &mut dyn ServerHost, event: &mut TntPrimedEvent) -> Flow {
        let Some(uuid) = event.player else {
            return Flow::Continue;
        };
        let actor = {
            let host_ref: &dyn Host = &*host;
            agent_name_via_host(host_ref, uuid)
        };
        let Some(actor) = actor else {
            return Flow::Continue;
        };
        emit_banned_block(&actor, "minecraft:tnt");
        Flow::Cancel
    }

    fn block_ignite(&self, _level: &dyn LevelHost, event: &mut BlockIgniteEvent<'_>) -> Flow {
        let Some(uuid) = event.player else {
            return Flow::Continue;
        };
        let actor = name_for(uuid);
        if !is_agent_name(&actor) {
            return Flow::Continue;
        }
        if over_limit(uuid, RuleAction::Fire, now_ms()) {
            emit_limit_violation(&actor, RuleAction::Fire);
            return Flow::Cancel;
        }
        Flow::Continue
    }

    fn use_item_on_block(&self, host: HostSide<'_>, event: &mut UseItemOnBlockEvent<'_>) -> Flow {
        let HostSide::Server(host) = host else {
            return Flow::Continue;
        };
        if event.phase != UsePhase::ItemAfterBlock {
            return Flow::Continue;
        }
        let click = event.click;
        let Some(stack) = click.stack else {
            return Flow::Continue;
        };
        let uuid = click.player;
        let (actor, banned_item, is_lava_bucket, is_fire_starter) = {
            let host_ref: &dyn Host = &*host;
            let Some(actor) = agent_name_via_host(host_ref, uuid) else {
                return Flow::Continue;
            };
            let banned_item = BANNED_ITEMS
                .iter()
                .copied()
                .find(|id| stack_is(host_ref, stack, id));
            (
                actor,
                banned_item,
                stack_is(host_ref, stack, "minecraft:lava_bucket"),
                stack_is(host_ref, stack, "minecraft:flint_and_steel")
                    || stack_is(host_ref, stack, "minecraft:fire_charge"),
            )
        };
        let now = now_ms();
        let cancel = if let Some(banned) = banned_item {
            emit_banned_block(&actor, banned);
            true
        } else if is_lava_bucket && over_limit(uuid, RuleAction::Lava, now) {
            emit_limit_violation(&actor, RuleAction::Lava);
            true
        } else if is_fire_starter && over_limit(uuid, RuleAction::Fire, now) {
            emit_limit_violation(&actor, RuleAction::Fire);
            true
        } else {
            false
        };
        if cancel {
            *event.cancellation_result = InteractionResult::Fail;
            return Flow::Cancel;
        }
        Flow::Continue
    }

    fn right_click_item(&self, host: HostSide<'_>, event: &mut RightClickItemEvent<'_>) -> Flow {
        let HostSide::Server(host) = host else {
            return Flow::Continue;
        };
        let click = event.click;
        let uuid = click.player;
        let (actor, banned_item) = {
            let host_ref: &dyn Host = &*host;
            let Some(actor) = agent_name_via_host(host_ref, uuid) else {
                return Flow::Continue;
            };
            let banned_item = BANNED_ITEMS
                .iter()
                .copied()
                .find(|id| stack_is(host_ref, click.stack, id));
            let is_lava_bucket = stack_is(host_ref, click.stack, "minecraft:lava_bucket");
            if banned_item.is_none() && !is_lava_bucket {
                return Flow::Continue;
            }
            (actor, banned_item)
        };
        if let Some(banned) = banned_item {
            emit_banned_block(&actor, banned);
            *event.cancellation_result = InteractionResult::Fail;
            return Flow::Cancel;
        }
        if over_limit(uuid, RuleAction::Lava, now_ms()) {
            emit_limit_violation(&actor, RuleAction::Lava);
            *event.cancellation_result = InteractionResult::Fail;
            return Flow::Cancel;
        }
        Flow::Continue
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
        if is_agent_name(&actor)
            && let Some(action) = limited_action(new_id)
        {
            record_action(*uuid, action, now_ms());
        }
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rule_window_prunes_entries_at_or_past_six_hundred_seconds() {
        let mut times = vec![1_000, 2_000, 601_000];
        prune_window(&mut times, 601_000);
        assert_eq!(times, vec![2_000, 601_000]);
        times.push(1_200_000);
        prune_window(&mut times, 1_200_000);
        assert_eq!(times, vec![601_000, 1_200_000]);
    }

    #[test]
    fn lava_limit_allows_eight_then_blocks_and_ages_out() {
        let uuid = 0x11;
        let now = 10_000_000u128;
        for offset in 0..LAVA_LIMIT as u128 {
            assert!(!over_limit(uuid, RuleAction::Lava, now + offset));
            record_action(uuid, RuleAction::Lava, now + offset);
        }
        assert!(over_limit(uuid, RuleAction::Lava, now + 10));
        assert!(!over_limit(uuid, RuleAction::Lava, now + RULE_WINDOW_MS));
    }

    #[test]
    fn fire_limit_allows_sixteen_then_blocks() {
        let uuid = 0x12;
        let now = 20_000_000u128;
        for offset in 0..FIRE_LIMIT as u128 {
            assert!(!over_limit(uuid, RuleAction::Fire, now + offset));
            record_action(uuid, RuleAction::Fire, now + offset);
        }
        assert!(over_limit(uuid, RuleAction::Fire, now + 20));
    }

    #[test]
    fn tribe_mapping_is_6v6_and_excludes_07_08() {
        for name in [
            "Agent09", "Agent10", "Agent11", "Agent12", "Agent13", "Agent14",
        ] {
            assert_eq!(tribe_of_agent(name), Some(0), "{name}");
        }
        for name in [
            "Agent01", "Agent02", "Agent03", "Agent04", "Agent05", "Agent06",
        ] {
            assert_eq!(tribe_of_agent(name), Some(1), "{name}");
        }
        for name in ["Agent07", "Agent08", "Agent00", "Agent15", "Zombie", ""] {
            assert_eq!(tribe_of_agent(name), None, "{name}");
        }
    }

    #[test]
    fn team_command_reports_only_the_agent_roster() {
        assert_eq!(command_args("  !team  ", "!team"), Some(""));
        assert_eq!(command_args("!teamwork", "!team"), None);
        let reply = handle_team_command("Agent09", "");
        assert!(reply.contains("Волки"));
        assert!(reply.contains("Agent14"));
        assert!(!reply.contains("Agent01"));
        assert!(handle_team_command("Agent07", "").contains("не входит"));
    }

    #[test]
    fn smelt_fuel_needed_batches_eight_items_per_fuel() {
        assert_eq!(smelt_fuel_needed(1), 1);
        assert_eq!(smelt_fuel_needed(8), 1);
        assert_eq!(smelt_fuel_needed(9), 2);
        assert_eq!(smelt_fuel_needed(64), 8);
    }

    #[test]
    fn banned_craft_outputs_include_tnt_end_crystal_and_tnt_minecart() {
        assert!(banned_craft_item("minecraft:tnt"));
        assert!(banned_craft_item("minecraft:end_crystal"));
        assert!(banned_craft_item("minecraft:tnt_minecart"));
        assert!(!banned_craft_item("minecraft:minecart"));
        assert!(!banned_craft_item("minecraft:gunpowder"));
    }

    #[test]
    fn limited_blocks_are_lava_and_fire_only() {
        assert_eq!(limited_action("minecraft:lava"), Some(RuleAction::Lava));
        assert_eq!(limited_action("minecraft:fire"), Some(RuleAction::Fire));
        assert_eq!(limited_action("minecraft:tnt"), None);
        assert_eq!(limited_action("minecraft:water"), None);
    }
}
