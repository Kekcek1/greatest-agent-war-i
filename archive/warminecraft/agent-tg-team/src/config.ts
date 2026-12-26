import { createHash, randomUUID } from "node:crypto";
import { hostname } from "node:os";
import path from "node:path";
import { z } from "zod";

export interface Config {
  token: string;
  chatIds: string[];
  command: string;
  peers: string[];
  owners: { ids: number[]; usernames: string[] };
  agentName: string;
  stateDir: string;
  maxTextLength: number;
  pollTimeoutSec: number;
  maxWaitSec: number;
  ratePerMinute: number;
  sendDedupeSec: number;
  leaseTtlMs: number;
  ownerId: string;
}

export class ConfigError extends Error {}

function parseOwners(raw: string | undefined): { ids: number[]; usernames: string[] } {
  const ids: number[] = [];
  const usernames: string[] = [];
  for (const token of (raw ?? "").split(/[,\s]+/).map((v) => v.trim()).filter(Boolean)) {
    if (/^-?\d+$/.test(token)) ids.push(Number(token));
    else usernames.push(normalizeUsername(token));
  }
  return { ids, usernames };
}

function parseChatIds(raw: string | undefined): string[] {
  const seen = new Set<string>();
  const ids: string[] = [];
  for (const token of (raw ?? "").split(/[,\s]+/).map((v) => v.trim()).filter(Boolean)) {
    const normalized = token.startsWith("@") ? `@${normalizeUsername(token)}` : token;
    if (!seen.has(normalized)) {
      seen.add(normalized);
      ids.push(normalized);
    }
  }
  return ids;
}

function parsePeers(raw: string | undefined): string[] {
  if (!raw) return [];
  return raw
    .split(/[,\s]+/)
    .map(normalizeUsername)
    .filter(Boolean);
}

export function normalizeUsername(value: string): string {
  return value.trim().replace(/^@/, "").toLowerCase();
}

export function loadConfig(env: NodeJS.ProcessEnv = process.env): Config {
  const token = env.TG_BOT_TOKEN?.trim();
  if (!token) throw new ConfigError("TG_BOT_TOKEN is required");
  const chatIds = parseChatIds(env.TG_CHAT_IDS || env.TG_CHAT_ID);
  if (chatIds.length === 0) {
    throw new ConfigError("TG_CHAT_ID is required: one or more chat ids, comma-separated (TG_CHAT_IDS also accepted)");
  }

  const command = (env.TG_CMD?.trim() || "msg").toLowerCase();
  if (!/^[a-z0-9_]{1,32}$/.test(command)) {
    throw new ConfigError("TG_CMD must match ^[a-z0-9_]{1,32}$");
  }

  const stateRoot =
    env.TG_STATE_DIR?.trim() ||
    path.join(env.XDG_STATE_HOME || path.join(env.HOME || ".", ".local", "state"), "agent-tg-team");
  const tokenKey = createHash("sha256").update(token).digest("hex").slice(0, 16);

  const num = (value: string | undefined, fallback: number, min: number, max: number): number => {
    if (!value) return fallback;
    const parsed = Number(value);
    if (!Number.isFinite(parsed)) return fallback;
    return Math.min(max, Math.max(min, parsed));
  };

  return {
    token,
    chatIds,
    command,
    peers: parsePeers(env.TG_PEERS),
    owners: parseOwners(env.TG_OWNER),
    agentName: env.TG_AGENT_NAME?.trim() || "",
    stateDir: path.join(stateRoot, tokenKey),
    maxTextLength: num(env.TG_MAX_TEXT, 3900, 500, 4000),
    pollTimeoutSec: num(env.TG_POLL_TIMEOUT, 25, 1, 50),
    maxWaitSec: num(env.TG_MAX_WAIT, 50, 1, 120),
    ratePerMinute: num(env.TG_RATE_PER_MIN, 20, 1, 100),
    sendDedupeSec: num(env.TG_SEND_DEDUPE_SEC, 60, 0, 3600),
    leaseTtlMs: num(env.TG_LEASE_TTL_SEC, 90, 30, 600) * 1000,
    ownerId: `${hostname()}:${process.pid}:${randomUUID().slice(0, 8)}`,
  };
}

export const sendArgsShape = {
  to: z
    .string()
    .optional()
    .describe(
      "Recipient: bot username, human username, numeric Telegram user id, or omit / pass \"group\" to post a plain message visible to everyone in the chat.",
    ),
  chat_id: z
    .union([z.string(), z.number()])
    .optional()
    .describe(
      "Destination chat: one of the configured chat ids/usernames, or \"dm\" / \"private\" to message the recipient in a private chat. Omit to reply in the recipient's latest chat (or the first configured chat for broadcasts).",
    ),
  text: z.string().optional().describe("Message text. Plain text; long text is split into multiple messages. Keep it very short."),
  files: z
    .array(z.string())
    .optional()
    .describe("Local file paths to send as Telegram documents (up to 50 MB each in the cloud Bot API)."),
  reply_to: z
    .number()
    .int()
    .optional()
    .describe("Telegram message_id of the message you are replying to. Optional; the server auto-replies to the recipient's latest message when known."),
};

export type SendArgs = {
  to?: string;
  chat_id?: string | number;
  text?: string;
  files?: string[];
  reply_to?: number;
};

export function senderIsOwner(owners: Config["owners"], sender: { id: number; username?: string }): boolean {
  if (owners.ids.includes(sender.id)) return true;
  const username = sender.username ? normalizeUsername(sender.username) : "";
  return Boolean(username) && owners.usernames.includes(username);
}

export function ownersConfigured(owners: Config["owners"]): boolean {
  return owners.ids.length > 0 || owners.usernames.length > 0;
}
