- **Claude Code and Codex plugins:** install Interlatch from inside your agent instead:
  `/plugin install interlatch --marketplace Chatixia-AI/interlatch` in Claude Code, or
  `codex plugin marketplace add Chatixia-AI/interlatch` and `codex plugin add interlatch@interlatch` in Codex. The
  plugin installs the `interlatch` command with uv, imports your past sessions and gives the agent the recall tools
  right away; lessons start once you run `interlatch install` and choose what analyzes sessions. A plugin and
  `interlatch install` never both run: whichever comes second hands over to the plugin
  ([The Claude Code plugin](docs/install.md#the-claude-code-plugin), [The Codex plugin](docs/install.md#the-codex-plugin)).
