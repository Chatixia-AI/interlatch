- **Sessions as traces in Langfuse or LangSmith:** set `[traces] to = "langfuse"` (or `"langsmith"`, or `"otlp"` for
  any OpenTelemetry collector) and every background run sends each finished session as a trace: a span per turn with
  its model, tokens and cost, and a span per tool call. No prompts or replies go unless you set
  `include = "everything"`. `interlatch traces test` checks the connection
  ([Traces in Langfuse or LangSmith](docs/traces.md)).
