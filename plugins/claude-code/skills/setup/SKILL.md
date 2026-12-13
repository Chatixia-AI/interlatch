---
name: setup
description: Finish setting up Interlatch after installing its Claude Code plugin, or check that it works. Use when the user asks to set up, configure or check Interlatch, to turn on lesson extraction (analysis), the dashboard, background sync, knowledge injection, or other coding agents (Codex, Copilot, Bob, Antigravity, OpenCode).
---

# Set up Interlatch

The plugin already records each Claude Code session as it ends and gives you Interlatch's MCP tools
(`resume`, `search_sessions`, `get_transcript`, `search_knowledge`, ...). On its first session it imports the
sessions already on this computer.

What the plugin does not do on its own, because each needs the user's choice:

- **Lessons (analysis):** extracting fixes, gotchas and decisions from sessions uses a model, which costs money or
  plan usage, so nothing is analyzed until the user picks an engine.
- **Background sync and the dashboard** at http://localhost:11524, started at login.
- **Other agents:** Codex, GitHub Copilot, IBM Bob, Google Antigravity, OpenCode.
- **Knowledge injection:** the project's lessons added to the start of each session.

## Steps

1. Check what is there: run `interlatch status`. If `interlatch` is not found, the plugin is still installing it
   (`uv tool install interlatch`, logged in `~/.interlatch/logs/plugin-install.log`); wait a minute or run that
   command yourself.
2. The full setup asks questions, so ask the user to run it in their own terminal:

   ```bash
   interlatch install
   ```

   It asks which agents to record, which analysis engine to use, and whether to run in the background. It leaves
   Claude Code's hooks and MCP server to this plugin. If the user wants you to run it without questions, use
   `interlatch install -y` and say which defaults it picked (it shows them).
3. Knowledge injection on its own: `interlatch config set inject.session_start true`.

Docs: https://github.com/Chatixia-AI/interlatch/blob/main/docs/install.md
