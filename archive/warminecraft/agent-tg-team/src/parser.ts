import { normalizeUsername, senderIsOwner, type Config } from "./config.js";

export interface IncomingFile {
  kind: string;
  file_id: string;
  file_unique_id?: string;
  name?: string;
  mime_type?: string;
  size?: number;
}

export interface IncomingReply {
  message_id: number;
  from_id?: number;
  from_username?: string;
  from_first_name?: string;
  from_is_bot?: boolean;
  text?: string;
  files?: IncomingFile[];
}

export interface IncomingMessage {
  chat_id: string;
  chat_type: string;
  chat_title: string;
  chat_username: string;
  message_id: number;
  from_id: number;
  from_username: string;
  from_first_name: string;
  from_is_bot: boolean;
  is_owner: boolean;
  addressed_to_me: boolean;
  date: number;
  text: string;
  files: IncomingFile[];
  reply_to: IncomingReply | null;
}

export interface ParseContext {
  botId: number;
  botUsername: string;
  chatIds: string[];
  command: string;
  owners: Config["owners"];
}

export type ParseResult =
  | { type: "message"; message: IncomingMessage }
  | { type: "ignore"; reason: string };

interface Entity {
  type: string;
  offset: number;
  length: number;
}

export function mentionedBotInCommand(
  text: string,
  entities: Entity[] | undefined,
  botUsername: string,
): { start: number; end: number } | null {
  const own = normalizeUsername(botUsername);
  for (const entity of entities ?? []) {
    if (entity.type !== "bot_command") continue;
    const raw = text.slice(entity.offset, entity.offset + entity.length);
    const match = /^\/([a-zA-Z0-9_]{1,32})@([a-zA-Z0-9_]+)$/.exec(raw);
    if (!match) continue;
    if (normalizeUsername(match[2]) === own) {
      return { start: entity.offset, end: entity.offset + entity.length };
    }
  }
  return null;
}

export function mentionedBotByMention(
  text: string,
  entities: Entity[] | undefined,
  botUsername: string,
): boolean {
  const own = normalizeUsername(botUsername);
  for (const entity of entities ?? []) {
    if (entity.type !== "mention") continue;
    const raw = text.slice(entity.offset, entity.offset + entity.length);
    if (normalizeUsername(raw) === own) return true;
  }
  if (!own) return false;
  const escaped = own.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return new RegExp(`(^|\\s)@${escaped}(?![a-zA-Z0-9_])`, "i").test(text);
}

export function stripCommand(text: string, span: { start: number; end: number }): string {
  return (text.slice(0, span.start) + text.slice(span.end)).trim();
}

export function extractFiles(message: Record<string, any>): IncomingFile[] {
  const files: IncomingFile[] = [];
  const push = (kind: string, item: Record<string, any> | undefined, fallbackName?: string) => {
    if (!item?.file_id) return;
    files.push({
      kind,
      file_id: item.file_id,
      file_unique_id: item.file_unique_id,
      name: item.file_name ?? fallbackName,
      mime_type: item.mime_type,
      size: item.file_size,
    });
  };

  push("document", message.document);
  if (Array.isArray(message.photo) && message.photo.length > 0) {
    const largest = message.photo[message.photo.length - 1];
    push("photo", largest, "photo.jpg");
  }
  push("video", message.video);
  push("animation", message.animation);
  push("audio", message.audio);
  push("voice", message.voice);
  push("video_note", message.video_note);
  return files;
}

function replyContext(raw: Record<string, any> | undefined): IncomingReply | null {
  if (!raw?.message_id) return null;
  const from = raw.from ?? {};
  const text = typeof raw.text === "string" ? raw.text : typeof raw.caption === "string" ? raw.caption : "";
  return {
    message_id: Number(raw.message_id),
    from_id: from.id !== undefined ? Number(from.id) : undefined,
    from_username: from.username ? normalizeUsername(from.username) : undefined,
    from_first_name: from.first_name,
    from_is_bot: from.is_bot,
    text: text ? text.slice(0, 4000) : undefined,
    files: extractFiles(raw),
  };
}

export function parseUpdate(
  update: { update_id?: number; message?: Record<string, any> },
  ctx: ParseContext,
): ParseResult {
  const message = update.message;
  if (!message) return { type: "ignore", reason: "no message in update" };

  const chat = message.chat ?? {};
  const isPrivate = chat.type === "private";
  const chatMatches =
    isPrivate ||
    ctx.chatIds.some(
      (id) =>
        id === String(chat.id) ||
        (id.startsWith("@") && normalizeUsername(chat.username ?? "") === normalizeUsername(id)),
    );
  if (!chatMatches) return { type: "ignore", reason: "message from an unconfigured chat" };

  const from = message.from;
  if (!from?.id) return { type: "ignore", reason: "no sender (service message)" };
  if (from.id === ctx.botId) return { type: "ignore", reason: "own message" };

  const files = extractFiles(message);
  const rawText: string | undefined = typeof message.text === "string" ? message.text : undefined;
  const rawCaption: string | undefined = typeof message.caption === "string" ? message.caption : undefined;
  const baseText = rawText ?? rawCaption ?? "";
  if (!baseText.trim() && files.length === 0) {
    return { type: "ignore", reason: "empty/service message" };
  }

  const entities: Entity[] | undefined = rawText !== undefined ? message.entities : message.caption_entities;
  const commandSpan = mentionedBotInCommand(baseText, entities, ctx.botUsername);
  const replyToRaw = message.reply_to_message;
  const replyToSelf = replyToRaw?.from?.id === ctx.botId;
  const mentioned = mentionedBotByMention(baseText, entities, ctx.botUsername);
  const addressed = isPrivate || Boolean(commandSpan) || mentioned || replyToSelf;

  const text = commandSpan ? stripCommand(baseText, commandSpan) : baseText.trim();
  const fromUsername = normalizeUsername(from.username ?? "");
  const fromId = Number(from.id);

  return {
    type: "message",
    message: {
      chat_id: String(chat.id),
      chat_type: String(chat.type ?? ""),
      chat_title: String(chat.title ?? ""),
      chat_username: chat.username ? normalizeUsername(chat.username) : "",
      message_id: Number(message.message_id),
      from_id: fromId,
      from_username: fromUsername,
      from_first_name: String(from.first_name ?? ""),
      from_is_bot: Boolean(from.is_bot),
      is_owner: senderIsOwner(ctx.owners, { id: fromId, username: fromUsername }),
      addressed_to_me: addressed,
      date: Number(message.date ?? 0),
      text,
      files,
      reply_to: replyContext(replyToRaw),
    },
  };
}
