"""Handoffs: when a session by one agent opened another agent's session through Interlatch's MCP tools.

The signal is an explicit lookup: a `get_session` or `get_transcript` call (also under the old `chronicle` server
name, and as each agent spells MCP tools: `mcp__interlatch__get_session`, Copilot's `interlatch-get_session`, or a
Codex code-mode script that calls `tools.mcp__interlatch__get_session({...})`) whose `session_id` names exactly one
recorded session. The id comes from the call's input as the transcript recorded it (events.meta_json).

What is not counted: lessons an agent read in search results (`search_knowledge`, `project_knowledge`, `resume`),
because a result's text is cut short in the archive and does not name the session a lesson came from; lookups that
failed; a session opening itself; an id that matches no session, or more than one; and a lookup of a session that
started after it. A lookup of the same agent's earlier work is kept apart (`same_agent`), so `handoffs` only ever
pairs two different agents. No model is involved and nothing is stored: it is worked out from the archive each time.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict

from ..core.agents import short_name

LOOKUPS = ("get_session", "get_transcript")
# a lookup tool's own name, however the agent spells the MCP server and tool
_TOOL_RE = re.compile(r"(?:^|[_.\-/])(?:interlatch|chronicle)(?:__|[_.\-/])(get_session|get_transcript)$")
# a lookup inside a code-mode script, up to the end of its argument object
_SCRIPT_RE = re.compile(r"(?:interlatch|chronicle)__(get_session|get_transcript)\s*\(\s*\{([^}]*)\}")
_ID_RE = re.compile(r"""session_id["']?\s*[:=]\s*["']?([A-Za-z0-9][A-Za-z0-9_\-]{5,80})""")
# where to look: tool calls named after a lookup, or a code-mode exec whose summary mentions one
_CANDIDATES = ("(t.name LIKE '%get_session' OR t.name LIKE '%get_transcript' OR "
               "(t.name = 'exec' AND (t.summary LIKE '%get_session%' OR t.summary LIKE '%get_transcript%')))")


def ids_in(name: str | None, raw_input: str | None) -> list[tuple[str, str]]:
    """The sessions one tool call looked up -> [(tool, session id or prefix)], from its name and recorded input.
    The input is what the transcript recorded: a JSON object, a code-mode script, or text cut short."""
    if not raw_input:
        return []
    m = _TOOL_RE.search(name or "")
    data = None
    try:
        data = json.loads(raw_input)
    except ValueError:
        pass
    if isinstance(data, dict) and isinstance(data.get("script"), str):
        raw_input, data = data["script"], None
    if m:
        if isinstance(data, dict):
            sid = data.get("session_id")
            return [(m.group(1), sid.strip())] if isinstance(sid, str) and sid.strip() else []
        found = _ID_RE.search(raw_input)
        if found and not _SCRIPT_RE.search(raw_input):
            return [(m.group(1), found.group(1))]
    out = []
    for call in _SCRIPT_RE.finditer(raw_input):
        found = _ID_RE.search(call.group(2))
        if found:
            out.append((call.group(1), found.group(1)))
    return list(dict.fromkeys(out))


def _resolve(conn: sqlite3.Connection, ref: str, cache: dict) -> dict | None:
    """A session id or prefix -> its session, only when exactly one matches."""
    if ref not in cache:
        # a range on the primary key, not LIKE (case-insensitive, so it can't use the index)
        rows = conn.execute("SELECT id, agent, title, llm_title, project_path, project_name, started_at FROM sessions "
                            "WHERE id >= ? AND id < ? ORDER BY id LIMIT 2", (ref, ref + "\U0010ffff")).fetchall()
        exact = [r for r in rows if r["id"] == ref]
        cache[ref] = dict(exact[0]) if exact else (dict(rows[0]) if len(rows) == 1 else None)
    return cache[ref]


def lookups(conn: sqlite3.Connection, since: str | None = None, project: str | None = None,
            target: str | None = None) -> list[dict]:
    """Every successful lookup of one recorded session from another, oldest first.
    `project` keeps lookups made from sessions in that project; `target` keeps lookups of that one session."""
    where, params = [_CANDIDATES, "t.is_error = 0"], []
    if since:
        where.append("t.ts >= ?")
        params.append(since)
    if project:
        where.append("s.project_path = ?")
        params.append(project)
    if target:  # a call whose summary shows its arguments must name this session; Codex's summaries don't show them
        where.append("(t.summary LIKE ? OR COALESCE(t.summary, '') NOT LIKE '%session_id%')")
        params.append(f"%{target[:8]}%")
    rows = conn.execute(
        "SELECT t.session_id, t.tool_use_id, t.ts, t.name, s.agent, s.project_path, s.project_name, "
        "COALESCE(s.llm_title, s.title) title FROM tool_calls t JOIN sessions s ON s.id = t.session_id "
        f"WHERE {' AND '.join(where)} ORDER BY t.ts", params).fetchall()
    cache: dict = {}
    out = []
    for r in rows:
        if not r["tool_use_id"]:
            continue
        # the call and its event share a timestamp, so (kind, ts) finds it without reading the session's whole transcript
        ev = conn.execute("SELECT meta_json FROM events WHERE kind = 'tool_use' AND ts IS ? AND session_id = ? "
                          "AND tool_use_id = ? LIMIT 1", (r["ts"], r["session_id"], r["tool_use_id"])).fetchone()
        meta = {}
        try:
            meta = json.loads(ev["meta_json"]) if ev and ev["meta_json"] else {}
        except ValueError:
            pass
        raw = meta.get("input") if isinstance(meta, dict) else None
        for tool, ref in ids_in(r["name"], raw if isinstance(raw, str) else None):
            hit = _resolve(conn, ref, cache)
            if not hit or hit["id"] == r["session_id"]:
                continue
            if target and hit["id"] != target:
                continue
            if hit["started_at"] and r["ts"] and hit["started_at"] > r["ts"]:
                continue
            out.append({
                "ts": r["ts"], "tool": tool,
                "session": r["session_id"], "agent": r["agent"] or "claude", "title": r["title"],
                "project_path": r["project_path"], "project_name": r["project_name"],
                "target": hit["id"], "target_agent": hit["agent"] or "claude",
                "target_title": hit["llm_title"] or hit["title"], "target_project_name": hit["project_name"],
                "target_started_at": hit["started_at"],
            })
    return out


def summarize(rows: list[dict], lessons: dict[str, int] | None = None) -> dict:
    """Lookups -> handoffs between two different agents (one per reading session and session read, at its first
    lookup) and the count of same-agent lookups. `lessons`: active lessons per session read, when known."""
    first: dict[tuple[str, str], dict] = {}
    for r in rows:
        first.setdefault((r["session"], r["target"]), r)
    pairs = list(first.values())
    cross = [p for p in pairs if p["agent"] != p["target_agent"]]
    lessons = lessons or {}
    by_route: dict[tuple[str, str], dict] = defaultdict(lambda: {"handoffs": 0, "sessions_read": set(), "lessons": 0})
    for p in cross:
        route = by_route[(p["agent"], p["target_agent"])]
        route["handoffs"] += 1
        route["sessions_read"].add(p["target"])
    routes = []
    for (to_agent, from_agent), v in by_route.items():
        routes.append({"agent": to_agent, "from_agent": from_agent, "handoffs": v["handoffs"],
                       "sessions_read": len(v["sessions_read"]),
                       "lessons": sum(lessons.get(s, 0) for s in v["sessions_read"])})
    routes.sort(key=lambda r: (-r["handoffs"], r["agent"], r["from_agent"]))
    handoffs = [dict(p, lessons=lessons.get(p["target"], 0)) for p in reversed(cross)]  # newest first
    return {
        "handoffs": handoffs, "routes": routes,
        "total": len(cross), "same_agent": len(pairs) - len(cross),
        "readers": len({p["session"] for p in cross}),
        "agents": dict(Counter(p["agent"] for p in cross)),
    }


def lesson_counts(conn: sqlite3.Connection, sessions) -> dict[str, int]:
    """Active lessons drawn from each of these sessions (to-dos left out)."""
    ids = list(dict.fromkeys(sessions))
    out: dict[str, int] = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        out.update(conn.execute(f"SELECT session_id, COUNT(*) FROM knowledge WHERE status = 'active' AND kind != 'todo' "
                                f"AND session_id IN ({','.join('?' * len(part))}) GROUP BY session_id", part).fetchall())
    return out


def report(conn: sqlite3.Connection, since: str | None = None, project: str | None = None) -> dict:
    rows = lookups(conn, since=since, project=project)
    return summarize(rows, lesson_counts(conn, (r["target"] for r in rows)))


def used_by(conn: sqlite3.Connection, session_id: str) -> list[dict]:
    """The later sessions, by any other agent or the same one, that opened this session: newest first, one row each."""
    seen: dict[str, dict] = {}
    for r in lookups(conn, target=session_id):
        seen.setdefault(r["session"], r)
    return [{"session": r["session"], "agent": r["agent"], "title": r["title"], "ts": r["ts"],
             "same_agent": r["agent"] == r["target_agent"]} for r in reversed(list(seen.values()))]


def route_text(route: dict) -> str:
    """'Claude opened 3 Codex sessions (12 lessons)'."""
    n = route["sessions_read"]
    text = f"{short_name(route['agent'])} opened {n} {short_name(route['from_agent'])} session{'s' if n != 1 else ''}"
    return text + (f" ({route['lessons']} lesson{'s' if route['lessons'] != 1 else ''})" if route["lessons"] else "")
