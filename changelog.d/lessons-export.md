- **Lessons as AGENTS.md or a skill:** `interlatch export --lessons agents` writes a project's trusted lessons to an
  `AGENTS.md`, one line each, and `--lessons skill` writes them, in full, as an Agent Skill (`SKILL.md`) that Claude
  Code and other agents load when it applies. It never overwrites a file you wrote. Add `--push context-hub` to send
  it to LangSmith's Context Hub as well ([Export lessons as a file](docs/suggestions.md#export-lessons-as-a-file)).
