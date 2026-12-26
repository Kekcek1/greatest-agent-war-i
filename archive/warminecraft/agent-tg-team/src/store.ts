import fs from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import type { IncomingFile, IncomingMessage } from "./parser.js";

const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));

function pidAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (err: any) {
    return err?.code === "EPERM";
  }
}

export interface StoredMessage extends IncomingMessage {
  seq: number;
  received_at: number;
}

export class Store {
  readonly dbPath: string;
  private readonly db: DatabaseSync;

  constructor(stateDir: string) {
    fs.mkdirSync(stateDir, { recursive: true });
    this.dbPath = path.join(stateDir, "state.sqlite");
    this.db = new DatabaseSync(this.dbPath);
    this.db.exec("PRAGMA journal_mode = WAL;");
    this.db.exec("PRAGMA busy_timeout = 5000;");
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS messages (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id TEXT NOT NULL,
        chat_type TEXT NOT NULL DEFAULT '',
        chat_title TEXT NOT NULL DEFAULT '',
        chat_username TEXT NOT NULL DEFAULT '',
        message_id INTEGER NOT NULL,
        from_id INTEGER NOT NULL,
        from_username TEXT NOT NULL DEFAULT '',
        from_first_name TEXT NOT NULL DEFAULT '',
        from_is_bot INTEGER NOT NULL DEFAULT 0,
        is_owner INTEGER NOT NULL DEFAULT 0,
        addressed INTEGER NOT NULL DEFAULT 0,
        date INTEGER NOT NULL,
        text TEXT NOT NULL,
        files TEXT NOT NULL,
        reply_to TEXT,
        received_at INTEGER NOT NULL,
        UNIQUE(chat_id, message_id)
      );
      CREATE TABLE IF NOT EXISTS state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS polls (
        poll_id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL DEFAULT '',
        message_id INTEGER NOT NULL DEFAULT 0,
        question TEXT NOT NULL DEFAULT '',
        type TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        state TEXT,
        answers TEXT NOT NULL DEFAULT '[]'
      );
      CREATE TABLE IF NOT EXISTS lease (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        owner TEXT NOT NULL,
        pid INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
      );
    `);
    this.migrateColumns();
  }

  private migrateColumns(): void {
    const existing = new Set(
      (this.db.prepare("PRAGMA table_info(messages)").all() as Array<{ name: string }>).map((c) => c.name),
    );
    const columns: Array<[string, string]> = [
      ["chat_type", "TEXT NOT NULL DEFAULT ''"],
      ["chat_title", "TEXT NOT NULL DEFAULT ''"],
      ["chat_username", "TEXT NOT NULL DEFAULT ''"],
      ["from_first_name", "TEXT NOT NULL DEFAULT ''"],
      ["from_is_bot", "INTEGER NOT NULL DEFAULT 0"],
      ["is_owner", "INTEGER NOT NULL DEFAULT 0"],
      ["addressed", "INTEGER NOT NULL DEFAULT 0"],
    ];
    for (const [name, definition] of columns) {
      if (!existing.has(name)) this.db.exec(`ALTER TABLE messages ADD COLUMN ${name} ${definition}`);
    }
  }

  getState(key: string): string | null {
    const row = this.db.prepare("SELECT value FROM state WHERE key = ?").get(key) as
      | { value: string }
      | undefined;
    return row?.value ?? null;
  }

  setState(key: string, value: string): void {
    this.db
      .prepare(
        "INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
      )
      .run(key, value);
  }

  deleteState(key: string): void {
    this.db.prepare("DELETE FROM state WHERE key = ?").run(key);
  }

  getCursor(): number {
    return Number(this.getState("cursor") ?? 0);
  }

  setCursor(seq: number): void {
    this.setState("cursor", String(seq));
  }

  insertMessage(msg: IncomingMessage): number | null {
    const result = this.db
      .prepare(
        `INSERT OR IGNORE INTO messages
          (chat_id, chat_type, chat_title, chat_username, message_id, from_id, from_username, from_first_name,
           from_is_bot, is_owner, addressed, date, text, files, reply_to, received_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
      )
      .run(
        msg.chat_id,
        msg.chat_type ?? "",
        msg.chat_title ?? "",
        msg.chat_username ?? "",
        msg.message_id,
        msg.from_id,
        msg.from_username,
        msg.from_first_name,
        msg.from_is_bot ? 1 : 0,
        msg.is_owner ? 1 : 0,
        msg.addressed_to_me ? 1 : 0,
        msg.date,
        msg.text,
        JSON.stringify(msg.files),
        msg.reply_to ? JSON.stringify(msg.reply_to) : null,
        Date.now(),
      );
    if (result.changes === 0) return null;
    return Number(result.lastInsertRowid);
  }

  private rowToMessage(row: any): StoredMessage {
    return {
      seq: Number(row.seq),
      chat_id: row.chat_id,
      chat_type: row.chat_type ?? "",
      chat_title: row.chat_title ?? "",
      chat_username: row.chat_username ?? "",
      message_id: Number(row.message_id),
      from_id: Number(row.from_id),
      from_username: row.from_username ?? "",
      from_first_name: row.from_first_name ?? "",
      from_is_bot: Boolean(row.from_is_bot),
      is_owner: Boolean(row.is_owner),
      addressed_to_me: Boolean(row.addressed),
      date: Number(row.date),
      text: row.text,
      files: JSON.parse(row.files) as IncomingFile[],
      reply_to: row.reply_to ? JSON.parse(row.reply_to) : null,
      received_at: Number(row.received_at),
    };
  }

  listUnread(limit: number): StoredMessage[] {
    const cursor = this.getCursor();
    const rows = this.db
      .prepare("SELECT * FROM messages WHERE seq > ? ORDER BY seq ASC LIMIT ?")
      .all(cursor, limit) as any[];
    return rows.map((row) => this.rowToMessage(row));
  }

  unreadCount(): number {
    const row = this.db
      .prepare("SELECT COUNT(*) AS n FROM messages WHERE seq > ?")
      .get(this.getCursor()) as { n: number };
    return Number(row.n);
  }

  async waitForUnread(waitSeconds: number, limit: number): Promise<{ messages: StoredMessage[]; timed_out: boolean }> {
    const deadline = Date.now() + waitSeconds * 1000;
    for (;;) {
      const messages = this.listUnread(limit);
      if (messages.length > 0) return { messages, timed_out: false };
      if (Date.now() >= deadline) return { messages: [], timed_out: true };
      await sleep(200);
    }
  }

  private ensurePollRow(pollId: string, question = "", type = ""): void {
    this.db
      .prepare(
        `INSERT OR IGNORE INTO polls (poll_id, chat_id, message_id, question, type, created_at, state, answers)
         VALUES (?, '', 0, ?, ?, ?, NULL, '[]')`,
      )
      .run(pollId, question, type, Date.now());
  }

  rememberPoll(opts: { pollId: string; chatId: string; messageId: number; question: string; type?: string }): void {
    this.db
      .prepare(
        `INSERT INTO polls (poll_id, chat_id, message_id, question, type, created_at, state, answers)
         VALUES (?, ?, ?, ?, ?, ?, NULL, '[]')
         ON CONFLICT(poll_id) DO UPDATE SET
           chat_id = excluded.chat_id,
           message_id = excluded.message_id,
           question = excluded.question,
           type = excluded.type`,
      )
      .run(opts.pollId, opts.chatId, opts.messageId, opts.question, opts.type ?? "", Date.now());
  }

  recordPollState(poll: Record<string, any>): void {
    const pollId = String(poll?.id ?? "");
    if (!pollId) return;
    this.ensurePollRow(pollId, String(poll.question ?? ""), String(poll.type ?? ""));
    this.db
      .prepare("UPDATE polls SET state = ?, question = COALESCE(NULLIF(question, ''), ?), type = COALESCE(NULLIF(type, ''), ?) WHERE poll_id = ?")
      .run(JSON.stringify(poll), String(poll.question ?? ""), String(poll.type ?? ""), pollId);
  }

  recordPollAnswer(answer: Record<string, any>): void {
    const pollId = String(answer?.poll_id ?? "");
    if (!pollId) return;
    this.ensurePollRow(pollId);
    const row = this.db.prepare("SELECT answers FROM polls WHERE poll_id = ?").get(pollId) as { answers: string } | undefined;
    let answers: any[] = [];
    try {
      answers = JSON.parse(row?.answers ?? "[]");
    } catch {
      answers = [];
    }
    const user = answer.user ?? {};
    const voterChat = answer.voter_chat ?? {};
    const entry = {
      user_id: user.id,
      username: user.username,
      first_name: user.first_name,
      voter_chat_id: voterChat.id,
      voter_chat_title: voterChat.title,
      voter_chat_username: voterChat.username,
      option_ids: Array.isArray(answer.option_ids) ? answer.option_ids.map(Number) : [],
      at: Date.now(),
    };
    const key = (a: any) =>
      a.user_id !== undefined
        ? `u:${a.user_id}`
        : a.voter_chat_id !== undefined
          ? `c:${a.voter_chat_id}`
          : `x:${a.at}`;
    const entryKey = key(entry);
    answers = answers.filter((a) => key(a) !== entryKey);
    answers.push(entry);
    this.db.prepare("UPDATE polls SET answers = ? WHERE poll_id = ?").run(JSON.stringify(answers), pollId);
  }

  findPoll(opts: { pollId?: string; chatId?: string; messageId?: number }): {
    poll_id: string;
    chat_id: string;
    message_id: number;
    question: string;
    type: string;
    created_at: number;
    state: Record<string, any> | null;
    answers: any[];
  } | null {
    let row: any;
    if (opts.pollId) {
      row = this.db.prepare("SELECT * FROM polls WHERE poll_id = ?").get(opts.pollId);
    } else if (opts.messageId !== undefined && opts.chatId !== undefined) {
      row = this.db.prepare("SELECT * FROM polls WHERE chat_id = ? AND message_id = ? ORDER BY created_at DESC LIMIT 1").get(opts.chatId, opts.messageId);
    } else if (opts.messageId !== undefined) {
      row = this.db.prepare("SELECT * FROM polls WHERE message_id = ? ORDER BY created_at DESC LIMIT 1").get(opts.messageId);
    }
    if (!row) return null;
    let state: Record<string, any> | null = null;
    let answers: any[] = [];
    try {
      state = row.state ? JSON.parse(row.state) : null;
    } catch {
      state = null;
    }
    try {
      answers = row.answers ? JSON.parse(row.answers) : [];
    } catch {
      answers = [];
    }
    return {
      poll_id: row.poll_id,
      chat_id: row.chat_id,
      message_id: Number(row.message_id),
      question: row.question,
      type: row.type,
      created_at: Number(row.created_at),
      state,
      answers,
    };
  }

  history(opts: {
    peer?: string;
    chatId?: string;
    limit: number;
    beforeSeq?: number;
    afterSeq?: number;
  }): StoredMessage[] {
    const clauses: string[] = [];
    const params: Array<string | number> = [];
    if (opts.peer) {
      clauses.push("from_username = ?");
      params.push(opts.peer.replace(/^@/, "").toLowerCase());
    }
    if (opts.chatId !== undefined) {
      clauses.push("chat_id = ?");
      params.push(opts.chatId);
    }
    if (opts.afterSeq !== undefined) {
      clauses.push("seq > ?");
      params.push(opts.afterSeq);
    }
    if (opts.beforeSeq !== undefined) {
      clauses.push("seq < ?");
      params.push(opts.beforeSeq);
    }
    const where = clauses.length ? `WHERE ${clauses.join(" AND ")}` : "";
    if (opts.afterSeq !== undefined) {
      const rows = this.db
        .prepare(`SELECT * FROM messages ${where} ORDER BY seq ASC LIMIT ?`)
        .all(...params, opts.limit) as any[];
      return rows.map((row) => this.rowToMessage(row));
    }
    const rows = this.db
      .prepare(`SELECT * FROM messages ${where} ORDER BY seq DESC LIMIT ?`)
      .all(...params, opts.limit) as any[];
    return rows.reverse().map((row) => this.rowToMessage(row));
  }

  findBySeq(seq: number): StoredMessage | null {
    const row = this.db.prepare("SELECT * FROM messages WHERE seq = ?").get(seq) as any;
    return row ? this.rowToMessage(row) : null;
  }

  latestFromSender(sender: { id?: number; username?: string }): StoredMessage | null {
    let row: any;
    if (sender.id !== undefined) {
      row = this.db
        .prepare("SELECT * FROM messages WHERE from_id = ? ORDER BY seq DESC LIMIT 1")
        .get(sender.id);
    } else {
      const username = (sender.username ?? "").replace(/^@/, "").toLowerCase();
      row = this.db
        .prepare("SELECT * FROM messages WHERE from_username = ? AND from_username != '' ORDER BY seq DESC LIMIT 1")
        .get(username);
    }
    return row ? this.rowToMessage(row) : null;
  }

  tryAcquireLease(owner: string, pid: number, ttlMs: number): boolean {
    this.db.exec("BEGIN IMMEDIATE");
    try {
      const row = this.db.prepare("SELECT owner, pid, updated_at FROM lease WHERE id = 1").get() as
        | { owner: string; pid: number; updated_at: number }
        | undefined;
      const now = Date.now();
      const free = !row || row.owner === owner || now - Number(row.updated_at) > ttlMs || !pidAlive(Number(row.pid));
      if (free) {
        this.db
          .prepare(
            `INSERT INTO lease (id, owner, pid, updated_at) VALUES (1, ?, ?, ?)
             ON CONFLICT(id) DO UPDATE SET owner = excluded.owner, pid = excluded.pid, updated_at = excluded.updated_at`,
          )
          .run(owner, pid, now);
      }
      this.db.exec("COMMIT");
      return free;
    } catch (err) {
      this.db.exec("ROLLBACK");
      throw err;
    }
  }

  heartbeatLease(owner: string): void {
    this.db.prepare("UPDATE lease SET updated_at = ? WHERE id = 1 AND owner = ?").run(Date.now(), owner);
  }

  releaseLease(owner: string): void {
    this.db.prepare("DELETE FROM lease WHERE id = 1 AND owner = ?").run(owner);
  }

  leaseOwner(): string | null {
    const row = this.db.prepare("SELECT owner FROM lease WHERE id = 1").get() as
      | { owner: string }
      | undefined;
    return row?.owner ?? null;
  }

  close(): void {
    this.db.close();
  }
}
