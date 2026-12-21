# Taking your archive with you

[← Interlatch](../README.md) · [Docs index](README.md)

Your sessions and lessons are yours. `interlatch export --all` writes them to one `.zip` in a documented format, so
another tool, a script or a future you can read them without Interlatch:

```bash
interlatch export --all                                   # everything, to ./interlatch-archive-2026-12-18.zip
interlatch export --all -p billing-api --since 2026-10-01 # one project, sessions since 1 October
interlatch export --all --agent codex --out ~/Backups/    # only Codex's sessions and lessons, into that folder
interlatch export --all --raw                             # also each session's original transcript
```

| Option | What it does |
|---|---|
| `-p`, `--project NAME` | Only this project, by its name or its folder |
| `--since WHEN` | Sessions that started since then, and lessons made or changed since then: a date (`2026-12-01`) or an age (`30d`, `12h`, `2w`) |
| `--agent NAME` | Only this agent's sessions and lessons: `claude`, `codex`, `copilot`, `bob`, `antigravity`, `opencode`, `claude-ai`, `chatgpt`, `hark` or `muse` |
| `--raw` | Add each session's original transcript, as the agent wrote it |
| `--out PATH` | The `.zip` to write, or a folder to write it in (default: this folder) |

An existing file is never replaced: the export stops and says so. A filter that can't match (an unknown agent, a
project that isn't in the archive, a date it can't read) stops the export with a message instead of writing an empty
file. The zip is written one session at a time, so a large archive doesn't need much memory.

**What's left out:**

- Sessions and lessons in [excluded projects](configuration.md) (`sources.exclude_projects`).
- Lessons teammates shared with you through a [hub](join-a-hub.md): they are theirs to export.
- Lessons that were dismissed or replaced by a newer one.

**Privacy:** everything except the original transcripts is redacted, as in every other export: keys and tokens
Interlatch recognises are masked. The original transcripts (`--raw`) are the agents' own files, unredacted, so treat
an export made with `--raw` like the transcripts themselves.

To export a few sessions instead, as Markdown, JSON or their original transcripts, pass their ids:
`interlatch export 1a2b3c4d 5e6f7a8b --format json` ([Command line](cli.md)). The dashboard can do the same from a
session or a selection.

## The format

Version 1. A change that would break a reader raises `version`; new fields can appear without one.

```text
interlatch-archive/
├── manifest.json
├── lessons.jsonl
├── sessions/
│   └── 2026-12-01 Fix the login test <session id>.json   one per session
└── raw/                                             with --raw only
    └── 2026-12-01 Fix the login test <session id>.jsonl  the original transcript, decompressed
```

### manifest.json

| Field | Meaning |
|---|---|
| `schema` | Always `"interlatch-archive"` |
| `version` | The format's version, `1` |
| `session_format` | The format of each session file, `"chronicle_export 1"` (below) |
| `created_at` | When the export was made, in UTC (ISO 8601) |
| `interlatch_version` | The Interlatch version that made it |
| `filters` | The options it was made with: `project`, `since` (as a UTC timestamp), `agent`, `raw` |
| `counts` | `sessions`, `lessons`, `raw_transcripts` |
| `sessions` | One entry per session: `id`, `file` (its path in the zip), `raw` (whether its original transcript is included), `agent`, `project_name`, `started_at`, `title` |

### sessions/*.json

The same file as exporting one session with `--format json`:

| Field | Meaning |
|---|---|
| `chronicle_export` | The session format's version, `1` |
| `session` | The session's record: `id`, `agent`, `title`, `project_name`, `project_path`, `started_at`, `ended_at`, the analysis' `summary`, `outcome` and `goal`, token usage, models and tools, and the lessons drawn from it |
| `events` | Everything that happened, in order: `agent_id` (empty for the main thread, else the subagent's id), `seq`, `ts`, `role`, `kind` (`prompt`, `text`, `tool_use`, `tool_result`, `thinking`, ...), `tool_name`, `is_error`, `text` and `meta` |

### lessons.jsonl

One lesson per line, as JSON:

| Field | Meaning |
|---|---|
| `id` | The lesson's id in this archive |
| `kind` | `fix`, `gotcha`, `decision`, `fact`, `command`, `preference`, `learning`, `pattern`, `reference` or `todo` |
| `title`, `body`, `evidence` | What was learned, and what showed it |
| `tags`, `scope` | Its tags; `project` or `global` |
| `stage`, `stage_reason` | How far it has been confirmed: `wip`, `provisional`, `established` or `canonical`, and why ([analysis](analysis.md)) |
| `confidence`, `pinned` | The analysis' confidence; whether you pinned it |
| `project_name`, `project_path`, `agent` | Where it was learned, and by which agent |
| `origin` | `analysis` (drawn from a session), `memory` (an agent's own memory file) or `manual` |
| `source_session` | The id of the session it came from (empty for memory and manual lessons) |
| `confirmed_by` | Ids of later sessions that stated the same lesson |
| `created_at`, `updated_at` | In UTC |

`source_session` and `confirmed_by` point at sessions that may not be in the zip when you filtered by project, agent
or date: export without filters to keep every link.
