export const WATCH_FILTERS = ["all", "relevant", "owner", "addressed", "off"] as const;
export type WatchFilter = (typeof WATCH_FILTERS)[number];

export interface WatchFilterOverride {
  filter: WatchFilter;
  until?: number;
}

export interface WatchFilterRow {
  is_owner?: boolean | number;
  addressed?: boolean | number;
  chat_type?: string;
  chat_id?: string | number;
}

export function isWatchFilter(value: unknown): value is WatchFilter {
  return typeof value === "string" && (WATCH_FILTERS as readonly string[]).includes(value);
}

export function parseWatchFilterOverride(raw: string | null | undefined, now: number): WatchFilterOverride | null {
  if (!raw) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return isWatchFilter(raw) ? { filter: raw } : null;
  }
  if (typeof parsed === "string") return isWatchFilter(parsed) ? { filter: parsed } : null;
  if (!parsed || typeof parsed !== "object") return null;
  const record = parsed as Record<string, unknown>;
  if (!isWatchFilter(record.filter)) return null;
  const until = typeof record.until === "number" && Number.isFinite(record.until) ? record.until : undefined;
  if (until !== undefined && now >= until) return null;
  return until !== undefined ? { filter: record.filter, until } : { filter: record.filter };
}

export function effectiveWatchFilter(
  overrideRaw: string | null | undefined,
  fallback: WatchFilter,
  now: number,
): WatchFilter {
  const override = parseWatchFilterOverride(overrideRaw, now);
  return override?.filter ?? fallback;
}

export function matchesWatchFilter(filter: WatchFilter, row: WatchFilterRow): boolean {
  if (filter === "all") return true;
  if (filter === "off") return false;
  const isPrivate = row.chat_type === "private" || (!row.chat_type && /^\d+$/.test(String(row.chat_id ?? "")));
  const owner = Boolean(row.is_owner);
  const addressed = Boolean(row.addressed);
  if (filter === "owner") return owner;
  if (filter === "addressed") return addressed || isPrivate;
  return owner || addressed || isPrivate;
}
