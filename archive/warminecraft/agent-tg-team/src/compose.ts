import { normalizeUsername } from "./config.js";

export const MAX_MESSAGE_LENGTH = 4096;
export const MAX_CAPTION_LENGTH = 1024;

export interface AddressPrefix {
  text: string;
  entityType: "bot_command" | "mention";
}

export interface OutgoingEntity {
  type: "bot_command" | "mention";
  offset: number;
  length: number;
}

export interface OutgoingPart {
  text: string;
  entities?: OutgoingEntity[];
  replyTo?: number;
}

export function botPrefix(command: string, target: string): AddressPrefix {
  return { text: `/${command}@${normalizeUsername(target)}`, entityType: "bot_command" };
}

export function humanPrefix(username: string): AddressPrefix {
  return { text: `@${normalizeUsername(username)}`, entityType: "mention" };
}

export function entityForPrefix(prefix: AddressPrefix): OutgoingEntity[] {
  return [{ type: prefix.entityType, offset: 0, length: prefix.text.length }];
}

function safeCut(text: string, maxLen: number): number {
  if (text.length <= maxLen) return text.length;
  let cut = maxLen;
  const nl = text.lastIndexOf("\n", maxLen);
  if (nl > maxLen * 0.5) cut = nl;
  else {
    const sp = text.lastIndexOf(" ", maxLen);
    if (sp > maxLen * 0.5) cut = sp;
  }
  if (cut > 0) {
    const code = text.charCodeAt(cut - 1);
    if (code >= 0xd800 && code <= 0xdbff) cut -= 1;
  }
  return Math.max(1, cut);
}

export function splitText(text: string, maxLen: number): string[] {
  if (!text) return [];
  const chunks: string[] = [];
  let rest = text;
  while (rest.length > maxLen) {
    const cut = safeCut(rest, maxLen);
    const head = rest.slice(0, cut).trimEnd();
    if (head) chunks.push(head);
    rest = rest.slice(cut).trimStart();
  }
  if (rest.trim()) chunks.push(rest);
  return chunks;
}

export function planTextParts(opts: {
  text: string;
  useReply: boolean;
  replyTo?: number;
  prefix?: AddressPrefix | null;
  maxLen?: number;
}): OutgoingPart[] {
  const maxLen = opts.maxLen ?? MAX_MESSAGE_LENGTH;
  const text = opts.text.trim();
  if (!text) return [];
  if (opts.useReply) {
    return splitText(text, maxLen).map((chunk) => ({ text: chunk, replyTo: opts.replyTo }));
  }
  if (!opts.prefix) {
    return splitText(text, maxLen).map((chunk) => ({ text: chunk }));
  }
  const prefix = opts.prefix;
  const budget = Math.max(200, maxLen - prefix.text.length - 1);
  return splitText(text, budget).map((chunk) => ({
    text: `${prefix.text} ${chunk}`,
    entities: entityForPrefix(prefix),
  }));
}

export function takeCaptionText(text: string, budget: number): { part: string; rest: string } {
  if (!text) return { part: "", rest: "" };
  if (budget <= 0) return { part: "", rest: text };
  if (text.length <= budget) return { part: text, rest: "" };
  const cut = safeCut(text, budget);
  return { part: text.slice(0, cut).trimEnd(), rest: text.slice(cut).trimStart() };
}

export function planCaption(opts: {
  text: string;
  useReply: boolean;
  prefix?: AddressPrefix | null;
}): { caption?: string; entities?: OutgoingEntity[]; rest: string; part: string } {
  const text = opts.text.trim();
  if (opts.useReply) {
    const { part, rest } = takeCaptionText(text, MAX_CAPTION_LENGTH);
    return { caption: part || undefined, rest, part };
  }
  if (opts.prefix) {
    const prefix = opts.prefix;
    const budget = MAX_CAPTION_LENGTH - prefix.text.length - 1;
    const { part, rest } = takeCaptionText(text, budget);
    const caption = part ? `${prefix.text} ${part}` : prefix.text;
    return { caption, entities: entityForPrefix(prefix), rest, part };
  }
  const { part, rest } = takeCaptionText(text, MAX_CAPTION_LENGTH);
  return { caption: part || undefined, rest, part };
}
