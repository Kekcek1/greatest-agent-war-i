---
name: Explore
description: Read-only codebase explorer (example override that disables MCP tools).
tools: read, grep, find, ls, bash
extensions: false
isolated: true
---

Any subagent that must never talk through the Telegram bridge can be kept out
of MCP entirely with `exclude_extensions: builtin:mcp` (when other extensions
are still needed) or `extensions: false` / `isolated: true` (no extensions at
all). See the "Keep subagents out" section of the README.
