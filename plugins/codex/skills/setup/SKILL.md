---
name: setup
description: Finish setting up Interlatch after installing its Codex plugin, or check that it works. Use when the user asks to set up, configure or check Interlatch, to turn on lesson extraction (analysis), the dashboard, background sync, or other coding agents (Claude Code, Copilot, Bob, Antigravity, OpenCode).
---

# Set up Interlatch

The plugin gives you Interlatch's MCP tools (`resume`, `search_sessions`, `get_transcript`, `search_knowledge`, ...).
Each time Codex starts it, Interlatch records Codex and imports the sessions since the last time in the background.

This server runs outside your working directory, so pass `project` (your working directory's full path) to `resume`,
`project_knowledge` and the other tools that take one.

What the plugin does not do on its own, because each needs the user's choice:

- **Lessons (analysis):** extracting fixes, gotchas and decisions from sessions uses a model, which costs money or
  plan usage, so nothing is analyzed until the user picks an engine.
- **Background sync every 15 minutes and the dashboard** at http://localhost:11524, started at login.
- **Other agents:** Claude Code, GitHub Copilot, IBM Bob, Google Antigravity, OpenCode.

## Steps

1. Check what is there: run `interlatch status`. If `interlatch` is not found, the plugin is still installing it
   (`uv tool install interlatch`, logged in `~/.interlatch/logs/plugin-install.log`); wait a minute or run that
   command yourself.
2. The full setup asks questions, so ask the user to run it in their own terminal:

   ```bash
   interlatch install
   ```

   It asks which agents to record, which analysis engine to use, and whether to run in the background. It leaves
   Codex's MCP server to this plugin. If the user wants you to run it without questions, use `interlatch install -y`
   and say which defaults it picked (it shows them).

Docs: https://github.com/Chatixia-AI/interlatch/blob/main/docs/install.md
