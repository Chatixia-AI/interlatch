"""Sessions as traces in an observability tool (`[traces] to`): Langfuse, LangSmith, or any OpenTelemetry collector.

One trace per session, sent over OTLP/HTTP (protobuf, core/otlp.py):

    session (root: title, agent, project, outcome, totals)
    ├── Turn 1  (a prompt and what the agent answered; model, tokens and cost of that turn's API calls)
    │   ├── Bash  (a tool call: its input and output, failed or not)
    │   └── Edit
    └── Turn 2 ...

Each span carries the attributes both Langfuse and LangSmith read: the session id as Langfuse's session and
LangSmith's thread, observation types (agent / generation / tool) and run kinds (chain / llm / tool), gen_ai.* model and
token usage, input.value / output.value. Ids derive from the session id, so sending a session again replaces it
instead of adding a copy.

What goes (`[traces] include`), the same split as the Postgres mirror:
- "knowledge" (default): titles, timing, models, tokens, cost, tool names and whether they failed, and the analysis'
  goal and summary. No prompts, replies or tool input and output.
- "everything": prompts, replies and tool input and output too, redacted and cut to a length.
Sessions in excluded projects never go. Thinking is never sent. Only sessions started in the last `[traces] days`
days go, once idle for IDLE_MINUTES, and again when they change (a session's analysis landing changes it).

Keys come from <interlatch home>/traces.env (KEY=value lines; chmod 600), then the environment:
- langfuse: LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, LANGFUSE_BASE_URL (or LANGFUSE_HOST; default the EU cloud)
- langsmith: LANGSMITH_API_KEY, LANGSMITH_ENDPOINT (default api.smith.langchain.com), LANGSMITH_PROJECT
- otlp: OTEL_EXPORTER_OTLP_TRACES_ENDPOINT or OTEL_EXPORTER_OTLP_ENDPOINT, OTEL_EXPORTER_OTLP_HEADERS
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT also overrides the Langfuse or LangSmith address (a self-hosted one at another path).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import random
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from .. import __version__
from ..core import otlp
from ..core.config import Config
from ..core.redact import redact
from ..core.util import file_lock, parse_ts, to_iso, utcnow, utcnow_iso
from ..storage.kv import kv_get, kv_set
from ..storage.postgres import read_env
from ..storage.sqlite import connect

log = logging.getLogger("interlatch.traces")

DESTINATIONS = ("langfuse", "langsmith", "otlp")
ENV_FILE = "traces.env"
VERSION = 1  # what a trace is made of; raising it sends every session again
IDLE_MINUTES = 30  # a session goes once nothing happened in it for this long
BATCH = 200  # sessions sent per run (the rest go next run)
MAX_SPANS = 1500  # per session: turns first, then tool calls, until this many
SPANS_PER_REQUEST = 500
TEXT_CHARS = 8000  # a prompt or reply, with include = "everything"
TOOL_CHARS = 2000  # a tool call's input or output
TIMEOUT = 30
ATTEMPTS = 3
LAST_KV = "traces:last"
LOCK = "traces.lock"
LANGFUSE_CLOUD = "https://cloud.langfuse.com"
LANGSMITH_CLOUD = "https://api.smith.langchain.com"


class TraceError(RuntimeError):
    pass


# ---------------------------------------------------------------- where traces go
def env_path(cfg: Config) -> Path:
    return cfg.home / ENV_FILE


def _env(cfg: Config) -> dict[str, str]:
    path = env_path(cfg)
    found = read_env(path) if path.exists() else {}
    return {**{k: v for k, v in os.environ.items() if k.startswith(("LANGFUSE_", "LANGSMITH_", "OTEL_"))}, **found}


def _headers_from(text: str) -> dict[str, str]:
    """OTEL_EXPORTER_OTLP_HEADERS: `key=value,key2=value2`, values URL-encoded."""
    out = {}
    for part in text.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[urllib.parse.unquote(k.strip())] = urllib.parse.unquote(v.strip())
    return out


def endpoint(cfg: Config, dest: str | None = None) -> tuple[str, dict[str, str]]:
    """(URL, headers) a trace request goes to. Raises TraceError naming what is missing. Headers hold keys: never log."""
    dest = dest or cfg.traces_to
    env = _env(cfg)
    override = env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
    headers = {"Content-Type": otlp.CONTENT_TYPE, "User-Agent": f"interlatch/{__version__}"}
    if dest == "langfuse":
        public, secret = env.get("LANGFUSE_PUBLIC_KEY", "").strip(), env.get("LANGFUSE_SECRET_KEY", "").strip()
        if not public or not secret:
            raise TraceError(f"LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are needed in {env_path(cfg)}")
        base = (env.get("LANGFUSE_BASE_URL") or env.get("LANGFUSE_HOST") or LANGFUSE_CLOUD).strip().rstrip("/")
        token = base64.b64encode(f"{public}:{secret}".encode()).decode()
        headers |= {"Authorization": f"Basic {token}", "x-langfuse-ingestion-version": "4"}
        return override or f"{base}/api/public/otel/v1/traces", headers
    if dest == "langsmith":
        key = env.get("LANGSMITH_API_KEY", "").strip()
        if not key:
            raise TraceError(f"LANGSMITH_API_KEY is needed in {env_path(cfg)}")
        base = (env.get("LANGSMITH_ENDPOINT") or LANGSMITH_CLOUD).strip().rstrip("/")
        headers["x-api-key"] = key
        if env.get("LANGSMITH_PROJECT", "").strip():
            headers["Langsmith-Project"] = env["LANGSMITH_PROJECT"].strip()
        return override or f"{base}/otel/v1/traces", headers
    if dest == "otlp":
        base = env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip().rstrip("/")
        url = override or (f"{base}/v1/traces" if base else "")
        if not url:
            raise TraceError(f"OTEL_EXPORTER_OTLP_ENDPOINT (or OTEL_EXPORTER_OTLP_TRACES_ENDPOINT) is needed in "
                             f"{env_path(cfg)}")
        return url, headers | _headers_from(env.get("OTEL_EXPORTER_OTLP_HEADERS", ""))
    raise TraceError(f"[traces] to is {dest!r}: set it to one of {', '.join(DESTINATIONS)}")


# ---------------------------------------------------------------- a session as spans
def _ns(ts: str | None) -> int | None:
    dt = parse_ts(ts) if ts else None
    return int(dt.timestamp() * 1_000_000_000) if dt else None


def _cut(text: str | None, limit: int) -> str:
    text = redact(text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


@dataclass
class _Turn:
    n: int
    start: int
    prompt: str = ""
    replies: list[str] = field(default_factory=list)
    end: int = 0
    tools: list[dict] = field(default_factory=list)


def _turns(conn: sqlite3.Connection, sid: str, start_ns: int) -> list[_Turn]:
    """The main thread's turns: each prompt, the agent's replies until the next prompt, and its tool calls."""
    rows = conn.execute(
        "SELECT ts, kind, tool_name, tool_use_id, is_error, text FROM events WHERE session_id = ? AND agent_id = '' "
        "AND kind IN ('prompt', 'text', 'tool_use', 'tool_result') ORDER BY seq", (sid,)).fetchall()
    turns: list[_Turn] = []
    open_tools: dict[str, dict] = {}
    last = start_ns
    for r in rows:
        ts = _ns(r["ts"]) or last
        last = max(last, ts)
        if r["kind"] == "prompt" or not turns:
            turns.append(_Turn(n=len(turns) + 1, start=ts, end=ts))
            if r["kind"] == "prompt":
                turns[-1].prompt = r["text"] or ""
                continue
        turn = turns[-1]
        turn.end = max(turn.end, ts)
        if r["kind"] == "text":
            turn.replies.append(r["text"] or "")
        elif r["kind"] == "tool_use":
            tool = {"name": r["tool_name"] or "tool", "input": r["text"] or "", "start": ts, "end": ts,
                    "output": "", "error": False, "id": r["tool_use_id"] or f"{turn.n}.{len(turn.tools)}"}
            turn.tools.append(tool)
            if r["tool_use_id"]:
                open_tools[r["tool_use_id"]] = tool
        elif r["kind"] == "tool_result":
            tool = open_tools.pop(r["tool_use_id"], None) if r["tool_use_id"] else None
            if tool:
                tool.update(end=max(tool["start"], ts), output=r["text"] or "", error=bool(r["is_error"]))
    return turns


def _usage(conn: sqlite3.Connection, sid: str, turns: list[_Turn]) -> list[dict]:
    """Each turn's API calls: model, tokens and cost of the calls made between its prompt and the next."""
    rows = [(_ns(r["ts"]) or 0, r) for r in conn.execute(
        "SELECT ts, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd FROM api_calls "
        "WHERE session_id = ? AND agent_id = '' ORDER BY ts", (sid,))]
    out = []
    for i, turn in enumerate(turns):
        until = turns[i + 1].start if i + 1 < len(turns) else None
        mine = [r for ts, r in rows if ts >= turn.start and (until is None or ts < until)] if i else \
               [r for ts, r in rows if until is None or ts < until]
        models = Counter(r["model"] for r in mine if r["model"])
        out.append({
            "model": models.most_common(1)[0][0] if models else None,
            "input": sum(r["input_tokens"] or 0 for r in mine), "output": sum(r["output_tokens"] or 0 for r in mine),
            "cache_read": sum(r["cache_read_tokens"] or 0 for r in mine),
            "cache_write": sum(r["cache_write_tokens"] or 0 for r in mine),
            "cost": round(sum(r["cost_usd"] or 0 for r in mine), 6), "calls": len(mine)})
    return out


def session_spans(conn: sqlite3.Connection, sid: str, include: str, label: str | None = None) -> list[otlp.Span]:
    """The session's spans: the root, a span per turn, a span per tool call (at most MAX_SPANS in all)."""
    s = conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
    if not s:
        return []
    full = include == "everything"
    start = _ns(s["started_at"]) or _ns(s["ingested_at"]) or 0
    turns = _turns(conn, sid, start)
    end = max([_ns(s["ended_at"]) or start] + [t.end for t in turns] + [x["end"] for t in turns for x in t.tools])
    title = redact(s["llm_title"] or s["title"] or "untitled")[:200]
    project = label or (s["project_path"] or "").rstrip("/").rsplit("/", 1)[-1] or None
    tid = otlp.trace_id(sid)
    root_id = otlp.span_id(f"{sid}:root")
    common = {  # on every span: Langfuse reads trace-level fields from any of them
        "langfuse.session.id": sid, "session.id": sid, "langfuse.trace.name": title,
        "langfuse.trace.tags": ["interlatch", s["agent"]], "langfuse.trace.metadata.agent": s["agent"],
        "langfuse.trace.metadata.project": project, "langsmith.metadata.thread_id": sid,
        "langsmith.metadata.agent": s["agent"], "langsmith.metadata.project": project, "langsmith.trace.name": title,
    }
    root_attrs = {
        **common, "langfuse.observation.type": "agent", "langsmith.span.kind": "chain",
        "langfuse.observation.metadata.outcome": s["outcome"], "langfuse.observation.metadata.git_branch": s["git_branch"],
        "langsmith.metadata.outcome": s["outcome"], "langsmith.metadata.git_branch": s["git_branch"],
        "interlatch.session.source": s["source"], "interlatch.session.prompts": s["n_prompts"],
        "interlatch.session.tool_calls": s["n_tool_calls"], "interlatch.session.tool_errors": s["n_tool_errors"],
        "interlatch.session.cost_usd": float(s["est_cost_usd"] or 0),
    }
    if full and turns:
        root_attrs["input.value"] = _cut(turns[0].prompt, TEXT_CHARS)
        root_attrs["output.value"] = _cut(next((r for t in reversed(turns) for r in reversed(t.replies) if r), ""),
                                          TEXT_CHARS)
    else:  # the analysis' own words: what the session was for, and how it went
        root_attrs["input.value"] = _cut(s["goal"], TEXT_CHARS) if s["goal"] else None
        root_attrs["output.value"] = _cut(s["summary"], TEXT_CHARS) if s["summary"] else None
    spans = [otlp.Span(tid, root_id, title, start, end, attributes=root_attrs,
                       error=s["outcome"] if s["outcome"] in ("blocked", "abandoned") else None)]
    budget = MAX_SPANS - 1
    turn_spans: list[tuple[_Turn, bytes]] = []
    for turn, use in zip(turns, _usage(conn, sid, turns), strict=True):
        if budget <= 0:
            break
        tsid = otlp.span_id(f"{sid}:turn:{turn.n}")
        attrs = {**common, "langfuse.observation.type": "generation", "langsmith.span.kind": "llm",
                 "gen_ai.request.model": use["model"], "gen_ai.response.model": use["model"],
                 "gen_ai.usage.input_tokens": use["input"], "gen_ai.usage.output_tokens": use["output"],
                 "gen_ai.usage.cache_read.input_tokens": use["cache_read"],
                 "gen_ai.usage.cache_write.input_tokens": use["cache_write"],
                 "gen_ai.usage.cost": use["cost"] or None, "interlatch.turn.api_calls": use["calls"]}
        if full:
            attrs["input.value"] = _cut(turn.prompt, TEXT_CHARS)
            attrs["output.value"] = _cut("\n\n".join(r for r in turn.replies if r), TEXT_CHARS)
        spans.append(otlp.Span(tid, tsid, f"Turn {turn.n}", turn.start, turn.end, parent_id=root_id, attributes=attrs))
        turn_spans.append((turn, tsid))
        budget -= 1
    for turn, tsid in turn_spans:
        for i, tool in enumerate(turn.tools):
            if budget <= 0:
                break
            attrs = {**common, "langfuse.observation.type": "tool", "langsmith.span.kind": "tool",
                     "gen_ai.tool.name": tool["name"]}
            if full:
                attrs["input.value"] = _cut(tool["input"], TOOL_CHARS)
                attrs["output.value"] = _cut(tool["output"], TOOL_CHARS)
            error = (_cut(tool["output"], 300) if full else "failed") if tool["error"] else None
            spans.append(otlp.Span(tid, otlp.span_id(f"{sid}:tool:{turn.n}:{i}:{tool['id']}"), tool["name"],
                                   tool["start"], tool["end"], parent_id=tsid, attributes=attrs, error=error))
            budget -= 1
    return spans


def requests_for(spans: list[otlp.Span]) -> list[bytes]:
    resource = {"service.name": "interlatch", "service.version": __version__}
    return [otlp.export_request(spans[i:i + SPANS_PER_REQUEST], resource=resource, scope="interlatch",
                                version=__version__) for i in range(0, len(spans), SPANS_PER_REQUEST)]


# ---------------------------------------------------------------- which sessions go, and sending them
def _sig(s: sqlite3.Row, include: str) -> str:
    return hashlib.sha1(f"{VERSION}|{include}|{s['ingested_at']}|{s['analyzed_at']}|{s['files_sig']}".encode()).hexdigest()


def _key(dest: str, sid: str) -> str:
    return f"traces:{dest}:{sid}"


def candidates(conn: sqlite3.Connection, cfg: Config, *, dest: str, limit: int = BATCH,
               session_ids: list[str] | None = None) -> list[sqlite3.Row]:
    """Sessions to send now: started in the last [traces] days, idle IDLE_MINUTES, not excluded, new or changed since
    they last went to `dest`. With session_ids: those, whatever their age or whether they went already."""
    if session_ids:
        marks = ",".join("?" * len(session_ids))
        rows = conn.execute(f"SELECT * FROM sessions WHERE id IN ({marks})", session_ids).fetchall()
        return [r for r in rows if not cfg.is_excluded(r["project_path"])]
    idle = to_iso(utcnow() - timedelta(minutes=IDLE_MINUTES))
    where, params = ["COALESCE(ended_at, started_at) <= ?"], [idle]
    if cfg.traces_days:
        where.append("started_at >= ?")
        params.append(to_iso(utcnow() - timedelta(days=cfg.traces_days)))
    rows = conn.execute(f"SELECT * FROM sessions WHERE {' AND '.join(where)} ORDER BY started_at", params).fetchall()
    out = []
    for r in rows:
        if cfg.is_excluded(r["project_path"]) or kv_get(conn, _key(dest, r["id"])) == _sig(r, cfg.traces_include):
            continue
        out.append(r)
        if len(out) >= limit:
            break
    return out


def post(url: str, headers: dict[str, str], body: bytes, *, attempts: int = ATTEMPTS) -> None:
    """POST one export request. Retries a timeout, a 429 or a 5xx with backoff and jitter (the ids make a repeat
    harmless); any other failure raises TraceError at once (a wrong key won't get better by asking again)."""
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                resp.read()
            return
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:300].decode("utf-8", "replace").strip()
            if exc.code != 429 and exc.code < 500 or attempt == attempts:
                raise TraceError(f"{url} answered {exc.code}: {redact(detail) or exc.reason}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt == attempts:
                raise TraceError(f"{url} can't be reached: {getattr(exc, 'reason', exc)}") from None
        time.sleep(min(8.0, 0.5 * 2 ** attempt) * random.uniform(0.5, 1.5))


class Report(dict):
    def summary(self) -> str:
        if self.get("error"):
            return f"not sent ({self['error']})" + (f"; {self['sent']} sent first" if self.get("sent") else "")
        if self.get("dry_run"):
            return f"{self['sessions']} sessions would go, {self['spans']} spans"
        return f"{self['sent']} sessions sent, {self['spans']} spans" if self.get("sent") else "nothing new"


def sync(cfg: Config, *, dest: str | None = None, limit: int = BATCH, session_ids: list[str] | None = None,
         dry_run: bool = False) -> Report:
    """Send the sessions due (or `session_ids`) to [traces] to. Never raises: what failed is in the report, and the
    sessions not sent go next run."""
    dest = dest or cfg.traces_to
    report = Report(dest=dest, sent=0, spans=0, sessions=0, dry_run=dry_run, at=utcnow_iso())
    try:
        url, headers = endpoint(cfg, dest)
    except TraceError as exc:
        report["error"] = str(exc)
        return report
    with file_lock(cfg.locks_dir / LOCK, blocking=False) as got:
        if not got:
            report["error"] = "another send is running"
            return report
        conn = connect(cfg.db_path)
        try:
            _send(cfg, conn, report, dest, url, headers, limit=limit, session_ids=session_ids, dry_run=dry_run)
        finally:
            if not dry_run:
                kv_set(conn, LAST_KV, json.dumps(dict(report)))
                conn.commit()
            conn.close()
    if report.get("error"):
        log.warning("traces: %s", report.summary())
    return report


def _send(cfg, conn, report, dest, url, headers, *, limit, session_ids, dry_run) -> None:
    from ..projects.labels import project_labels

    labels = project_labels(conn)
    rows = candidates(conn, cfg, dest=dest, limit=limit, session_ids=session_ids)
    report["sessions"] = len(rows)
    for r in rows:
        spans = session_spans(conn, r["id"], cfg.traces_include, labels.get(r["project_path"] or ""))
        if dry_run:
            report["spans"] += len(spans)
            continue
        try:
            for body in requests_for(spans):
                post(url, headers, body)
        except TraceError as exc:
            report["error"] = str(exc)
            return
        kv_set(conn, _key(dest, r["id"]), _sig(r, cfg.traces_include))
        conn.commit()
        report["sent"] += 1
        report["spans"] += len(spans)


def last(conn: sqlite3.Connection) -> dict | None:
    raw = kv_get(conn, LAST_KV)
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def check(cfg: Config, dest: str | None = None) -> str:
    """Send one small test trace (no session data) and say what came back. Raises TraceError."""
    url, headers = endpoint(cfg, dest)
    tid = otlp.trace_id(f"interlatch-test:{time.time()}")
    now = time.time_ns()
    span = otlp.Span(tid, otlp.span_id(f"test:{now}"), "Interlatch connection test", now - 1_000_000, now,
                     attributes={"langfuse.observation.type": "span", "langsmith.span.kind": "chain",
                                 "langfuse.trace.tags": ["interlatch", "test"]})
    post(url, headers, requests_for([span])[0], attempts=1)
    return f"sent a test trace to {url}"
