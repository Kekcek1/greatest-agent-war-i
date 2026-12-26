import fs from "node:fs";
import path from "node:path";

export class TelegramError extends Error {
  readonly code: number;
  readonly description: string;
  readonly retryAfter?: number;

  constructor(code: number, description: string, retryAfter?: number) {
    super(`${code}: ${description}`);
    this.name = "TelegramError";
    this.code = code;
    this.description = description;
    this.retryAfter = retryAfter;
  }
}

export interface TgFile {
  file_id: string;
  file_unique_id?: string;
  file_size?: number;
  file_path?: string;
}

export interface TgMessageResult {
  message_id: number;
  chat?: { id: number };
  date?: number;
}

export interface TgUpdate {
  update_id: number;
  message?: Record<string, any>;
  poll?: Record<string, any>;
  poll_answer?: Record<string, any>;
}

interface TgResponse<T> {
  ok: boolean;
  result: T;
  description?: string;
  error_code?: number;
  parameters?: { retry_after?: number };
}

const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));

export class Telegram {
  private readonly baseUrl: string;

  constructor(token: string, baseUrl = "https://api.telegram.org") {
    this.baseUrl = `${baseUrl.replace(/\/$/, "")}/bot${token}`;
  }

  private async request<T>(
    method: string,
    init: { body?: any; signal?: AbortSignal },
  ): Promise<T> {
    for (let attempt = 0; ; attempt++) {
      const response = await fetch(`${this.baseUrl}/${method}`, {
        method: "POST",
        ...init,
        ...(init.body instanceof FormData ? {} : { headers: { "content-type": "application/json" } }),
      });
      let payload: TgResponse<T>;
      try {
        payload = (await response.json()) as TgResponse<T>;
      } catch {
        throw new TelegramError(response.status, `Invalid JSON response from ${method}`);
      }
      if (payload.ok) return payload.result;
      const err = new TelegramError(
        payload.error_code ?? response.status,
        payload.description ?? `Request ${method} failed`,
        payload.parameters?.retry_after,
      );
      if (err.code === 429 && attempt < 2 && !init.signal?.aborted) {
        await sleep((err.retryAfter ?? 1) * 1000);
        continue;
      }
      throw err;
    }
  }

  call<T>(method: string, params: Record<string, unknown> = {}): Promise<T> {
    return this.request<T>(method, { body: JSON.stringify(params) });
  }

  callForm<T>(method: string, form: FormData): Promise<T> {
    return this.request<T>(method, { body: form });
  }

  async getMe(): Promise<{ id: number; username?: string; is_bot: boolean; can_read_all_group_messages?: boolean }> {
    return this.call("getMe");
  }

  async sendMessage(params: Record<string, unknown>): Promise<TgMessageResult> {
    return this.call("sendMessage", params);
  }

  async sendDocument(
    chatId: string,
    filePath: string,
    opts: { caption?: string; captionEntities?: unknown; replyTo?: number },
  ): Promise<TgMessageResult> {
    const data = await fs.promises.readFile(filePath);
    const form = new FormData();
    form.append("chat_id", String(chatId));
    form.append("document", new Blob([data]), path.basename(filePath));
    if (opts.caption) form.append("caption", opts.caption);
    if (opts.captionEntities) form.append("caption_entities", JSON.stringify(opts.captionEntities));
    if (opts.replyTo) {
      form.append("reply_parameters", JSON.stringify({ message_id: opts.replyTo }));
    }
    return this.request<TgMessageResult>("sendDocument", { body: form });
  }

  async getUpdates(offset: number, timeoutSec: number, signal: AbortSignal): Promise<TgUpdate[]> {
    const timeout = new AbortController();
    const parent = signal;
    const onAbort = () => timeout.abort();
    parent.addEventListener("abort", onAbort, { once: true });
    const timer = setTimeout(() => timeout.abort(), (timeoutSec + 15) * 1000);
    try {
      return await this.request<TgUpdate[]>("getUpdates", {
        signal: timeout.signal,
        body: JSON.stringify({
          offset,
          timeout: timeoutSec,
          allowed_updates: ["message", "poll", "poll_answer"],
        }),
      });
    } finally {
      clearTimeout(timer);
      parent.removeEventListener("abort", onAbort);
    }
  }

  async getFile(fileId: string): Promise<TgFile> {
    return this.call<TgFile>("getFile", { file_id: fileId });
  }

  async downloadFile(filePath: string, destPath: string): Promise<number> {
    const response = await fetch(`${this.baseUrl}/file/${filePath}`);
    if (!response.ok) {
      const text = await response.text().catch(() => "");
      throw new TelegramError(response.status, `File download failed${text ? `: ${text.slice(0, 200)}` : ""}`);
    }
    const buffer = Buffer.from(await response.arrayBuffer());
    await fs.promises.mkdir(path.dirname(destPath), { recursive: true });
    await fs.promises.writeFile(destPath, buffer);
    return buffer.length;
  }
}
