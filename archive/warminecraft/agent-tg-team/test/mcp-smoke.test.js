import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)));

test("MCP server lists tools over stdio", async () => {
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "agent-tg-team-mcp-"));
  const transport = new StdioClientTransport({
    command: process.execPath,
    args: [path.join(root, "dist", "index.js")],
    env: {
      PATH: process.env.PATH ?? "",
      TG_BOT_TOKEN: "123456:fake-token-for-smoke-test",
      TG_CHAT_ID: "-1001234567890",
      TG_PEERS: "other_agent_bot",
      TG_STATE_DIR: stateDir,
    },
    stderr: "pipe",
  });
  const client = new Client({ name: "smoke-test", version: "1.0.0" });
  await client.connect(transport);
  const { tools } = await client.listTools();
  const names = tools.map((t) => t.name).sort();
  assert.deepEqual(names, ["tg_api", "tg_download", "tg_history", "tg_inbox", "tg_media", "tg_media_group", "tg_poll", "tg_poll_results", "tg_send", "tg_watch_filter", "tg_whoami"]);
  await client.close();
  await transport.close();
});
