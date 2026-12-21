# Traces in Langfuse or LangSmith

Interlatch can send each recorded session as a trace to the observability tool your team already uses:
[Langfuse](https://langfuse.com), [LangSmith](https://smith.langchain.com), or any OpenTelemetry collector (Jaeger,
Grafana Tempo, Honeycomb, Datadog...). There your sessions sit next to your LLM apps' traces, with their cost, tokens
and failures. Interlatch keeps working from its own archive and never reads anything back. It is off unless you set
it up.

## Setting it up

1. Put the keys in `~/.interlatch/traces.env`, one per line, and `chmod 600` it:

   ```bash
   # Langfuse (cloud.langfuse.com by default; us.cloud.langfuse.com, jp.cloud.langfuse.com or your own server)
   LANGFUSE_PUBLIC_KEY=pk-lf-...
   LANGFUSE_SECRET_KEY=sk-lf-...
   LANGFUSE_BASE_URL=https://cloud.langfuse.com

   # LangSmith (api.smith.langchain.com by default; eu.api.smith.langchain.com, ...)
   LANGSMITH_API_KEY=lsv2_...
   LANGSMITH_PROJECT=coding-agents          # optional: the tracing project

   # Any OpenTelemetry collector (OTLP over HTTP)
   OTEL_EXPORTER_OTLP_ENDPOINT=https://collector.example.com:4318
   OTEL_EXPORTER_OTLP_HEADERS=authorization=Bearer%20...
   ```

   `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, a full URL, also overrides where Langfuse or LangSmith traces go (a
   self-hosted LangSmith takes them at `https://<host>/api/v1/otel/v1/traces`). The same names in the environment
   work too, but the background runs see only the file.

2. Choose where they go, test the connection, and look at what would go:

   ```bash
   interlatch config set traces.to langfuse      # or langsmith, otlp
   interlatch traces test                        # sends one test trace with no session data
   interlatch traces                             # where, what is included, how many sessions are due
   interlatch traces sync --dry-run              # count what would go now, send nothing
   ```

From then on, every background run (every 15 minutes) sends the sessions that are due. `interlatch traces sync`
sends them now, and `interlatch traces sync --session <id>` sends one session whatever its age.

## What a trace holds

One trace per session:

```text
Fix the failing login test        the session: agent, project, outcome, git branch, totals
├── Turn 1                        a prompt and the agent's answer: model, tokens (cache included), cost
│   ├── Bash                      a tool call: failed or not
│   └── Edit
└── Turn 2
```

In Langfuse the session id is the trace's session, so all of a session's turns sit together under **Sessions**; the
root is an agent observation, turns are generations (with their cost and token usage) and tool calls are tool
observations. In LangSmith the session id is the thread (`thread_id`), turns are LLM runs and tool calls are tool
runs. The agent and project are tags and metadata in both, to filter by.

What goes depends on `[traces] include`:

| | `"knowledge"` (default) | `"everything"` |
| --- | --- | --- |
| Title, agent, project, timing, outcome, git branch | yes | yes |
| Models, tokens and cost per turn; tool names; which tool calls failed | yes | yes |
| The analysis' goal (as input) and summary (as output) | yes | – |
| Your prompts and the agent's replies | – | yes, redacted, cut to 8,000 characters |
| Tool input and output (commands, file contents, results) | – | yes, redacted, cut to 2,000 characters |

The model's thinking is never sent. Sessions in excluded projects (`[sources] exclude_projects`) never go. Secrets are
redacted as everywhere in Interlatch ([Data and privacy](privacy.md)), but `"everything"` sends what you and your
agents wrote and read: choose it only for a tool you trust with that.

## Which sessions go, and when

- Sessions started in the last `[traces] days` days (30 by default; `0` for every session). The first run therefore
  sends the last month, not your whole archive; `interlatch traces sync --session <id>` sends an older one.
- A session goes once it has been idle for 30 minutes, so a running session isn't sent half done.
- It goes again when it changes, most often when its analysis lands (the goal and summary). The trace keeps the same
  ids, derived from the session id, so the tool updates it instead of adding a copy.
- At most 200 sessions per run; the rest go in the next runs.
- If the tool can't be reached or answers with an error, the run stops and says why (`interlatch traces`, and the
  background log); nothing is marked as sent, so those sessions go next time. A rejected key is not retried; a busy
  server (429, 5xx) or a timeout is retried twice.

## Settings

| Key | Default | |
| --- | --- | --- |
| `traces.to` | `""` | `langfuse`, `langsmith` or `otlp`; empty: off |
| `traces.include` | `"knowledge"` | `"everything"` adds prompts, replies and tool input and output (redacted) |
| `traces.days` | `30` | only sessions started in the last this many days; `0`: every session |

Set them with `interlatch config set traces.to langfuse`, or under `[traces]` in `config.toml`
([Configuration](configuration.md)). The traces go over HTTPS to the address you set; Interlatch sends them as OTLP
protobuf, which every OpenTelemetry collector takes.
