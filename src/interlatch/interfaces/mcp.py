"""MCP server (stdio, JSON-RPC 2.0) that lets coding agents and other MCP clients query the Interlatch vault."""

from __future__ import annotations

import json
import os
import sys
import traceback
from datetime import timedelta

from .. import __version__
from ..core.config import Config
from ..core.profiles import WAITING
from ..core.agents import AGENTS, short_name, speaker
from ..core.artifact_records import KINDS as ARTIFACT_KINDS
from ..artifacts.queries import STATUS as ARTIFACT_STATUS
from ..storage.sqlite import connect
from ..sharing.pull import team_from
from ..knowledge.freshness import stale_note
from ..knowledge.ladder import stage_label
from ..core.redact import redact
from ..application.search import added_names, make_snippet, query_groups, search_knowledge, search_messages, summary_matches
from ..knowledge.synthesize import GLOBAL, kb_for_path
from ..core.util import human_duration, local_str, one_line, to_iso, truncate, utcnow
from ..application.records import resolve_session_id, session_record
from .exports.markdown import case_lines, session_markdown
from ..projects.labels import project_labels

SUPPORTED_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]

INSTRUCTIONS = (
    "Interlatch is the user's local archive of every past coding-agent session (Claude Code, Codex, GitHub Copilot, IBM Bob, Google Antigravity, OpenCode), "
    "plus chats imported from claude.ai and ChatGPT and tasks run in Codex Cloud, with AI-extracted knowledge "
    "(fixes, gotchas, decisions, project facts, commands, preferences), per-project knowledge bases, and the artifacts "
    "sessions made (documents, pages, diagrams, decks, published links, pull requests, commits). "
    "Use it to recall how something was solved before, why a decision was made, how a project is run or "
    "deployed, what the user prefers, or where an earlier deliverable is, before re-deriving it. "
    "When you start work in a project, call `resume` first: where the last session left things and what changed since."
)
# Codex starts a plugin's MCP server in the plugin's own folder, so this server can't see the agent's working directory
FOLDER_UNKNOWN_INSTRUCTIONS = (
    " This server runs outside your working directory: pass `project` (your working directory's full path) to "
    "`resume`, `project_knowledge` and the other tools that take one."
)
NEED_PROJECT_TEXT = ("Pass `project`: your working directory's full path. Interlatch's Codex plugin runs this server "
                     "outside it, so it can't tell which project you are in.")
PLUGIN_PROFILES_TEXT = ("Interlatch shows nothing through its Codex plugin on a computer with several hubs (named "
                        "profiles): the plugin's server can't tell which hub your folder belongs to. Ask the user to "
                        "run `interlatch connect codex`, which gives Codex a server that can.")


def folder_unknown() -> bool:
    """This server was started by Interlatch's Codex plugin, in the plugin's folder rather than the agent's."""
    from ..runtime.plugin import CODEX, via_plugin

    return via_plugin() == CODEX


def instructions() -> str:
    return INSTRUCTIONS + (FOLDER_UNKNOWN_INSTRUCTIONS if folder_unknown() else "")

_HERE = "the project of the folder the MCP server runs in"
_PROJECT_PROP = {"type": "string", "description": "Project path, folder name or label (`my-app` or `/Users/me/my-app`). "
                                                  "Omit for all projects."}
_AGENT_PROP = {"type": "string", "enum": list(AGENTS),
               "description": "Only sessions recorded from this agent: " + ", ".join(f"{k} ({v[0]})" for k, v in AGENTS.items())
               + ". Omit for all agents."}
_SESSION_PROP = {"type": "string", "description": "Session id, or a unique prefix of it such as the 8-character ids "
                                                  "the other tools show."}
_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}


def _count(what: str, default: int, maximum: int, minimum: int = 1) -> dict:
    """An integer argument: values outside minimum..maximum are moved to the nearest end."""
    return {"type": "integer", "default": default, "minimum": minimum, "maximum": maximum,
            "description": f"{what} ({minimum}–{maximum}). Default {default}."}


# every tool only reads the local vault: clients may run them without asking, and nothing reaches the network.
# Each description says what the tool returns, when to use it rather than its neighbours, and what an empty result
# looks like; every argument has a description (tests/test_mcp_tools.py checks).
TOOLS = [
    {
        "name": "resume",
        "annotations": {"title": "Resume a project", **_READ_ONLY},
        "description": "Call this first when you start work in a project. Returns a short Markdown brief: where the "
                       "last session left things (its goal, outcome and open threads), what waits on the user, and, "
                       "given `agent`, what other sessions did and which lessons became trusted since your previous "
                       "session here. Fits `max_chars` by leaving out whole items and says how many it left out. For a "
                       "project's full knowledge base, use project_knowledge.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": f"Project path, folder name or label. Omit for {_HERE}."},
                "agent": {"type": "string", "enum": list(AGENTS),
                          "description": "You, the agent asking (" + ", ".join(f"{k}: {v[0]}" for k, v in AGENTS.items())
                          + "). Omit to use what your MCP client said it is when it connected."},
                "max_chars": _count("Longest reply, in characters", 6000, 20000, minimum=1000),
            },
        },
    },
    {
        "name": "search_knowledge",
        "annotations": {"title": "Search knowledge", **_READ_ONLY},
        "description": "Search the lessons extracted from past coding-agent sessions (fixes, gotchas, decisions, "
                       "facts, commands, preferences), including teammates' lessons when this computer shares with a "
                       "team hub. The best first stop for 'have we solved this before?'; search_sessions searches the "
                       "transcripts themselves. Returns Markdown, lessons about a named thing first, then the most "
                       "trusted, each with its kind, trust stage, project and source session. Words that name a "
                       "glossary term also find its other names, and the reply says which. When nothing matches, it "
                       "says which words the glossary knows and how much was searched.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to look for in lesson titles and bodies (substring "
                                                           "match; words of 3+ characters work best)."},
                "project": _PROJECT_PROP,
                "kind": {"type": "string", "enum": ["fix", "gotcha", "learning", "decision", "pattern", "command",
                                                    "fact", "preference", "reference", "todo"],
                         "description": "Only lessons of this kind. Omit for all kinds."},
                "limit": _count("Most lessons to return", 15, 50),
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_sessions",
        "annotations": {"title": "Search sessions", **_READ_ONLY},
        "description": "Full-text search across past session transcripts (prompts, the agent's replies, tool calls) "
                       "and session summaries, imported claude.ai and ChatGPT chats included. Use it when "
                       "search_knowledge finds nothing, or to see what was actually said. Plain words or a whole "
                       "question both work, in any language (Chinese and Japanese without spaces too): messages with "
                       "every word come first, then messages with any of them, ranked by relevance (BM25) counting "
                       "the exchange around each one, so a short reply like \"yes, do that\" is found by what it "
                       "answered. Returns Markdown, one entry per matching message (session "
                       "title, id, agent, project, date, outcome), showing the user's prompt before it, the match and "
                       "the agent's reply after it, each with its position: get_transcript(session_id, offset=N) "
                       "opens the conversation there. Sessions whose title or summary match follow. Words that name a "
                       "glossary term also find its other names.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words or a question to look for in prompts, replies, tool "
                                                           "calls and summaries (substring match; words of 3+ "
                                                           "characters work best)."},
                "project": _PROJECT_PROP,
                "agent": _AGENT_PROP,
                "limit": _count("Most messages to return", 8, 50),
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_session",
        "annotations": {"title": "Get session", **_READ_ONLY},
        "description": "Overview of one past session as Markdown: title, project and branch, when it ran, summary, "
                       "outcome, the lessons extracted from it, files changed and the user's prompts. Use it once "
                       "search_sessions, recent_sessions or search_knowledge gave you a session id; get_transcript "
                       "reads the conversation itself. Says so when no session, or more than one, matches the id.",
        "inputSchema": {
            "type": "object",
            "properties": {"session_id": _SESSION_PROP},
            "required": ["session_id"],
        },
    },
    {
        "name": "get_transcript",
        "annotations": {"title": "Get transcript", **_READ_ONLY},
        "description": "Read part of one past session's conversation, oldest first: the user's prompts and the "
                       "agent's replies, plus tool calls and their results with `include_tools`. Long messages are "
                       "cut (prompts and replies at 4000 characters, tool calls at 600). The reply says which "
                       "messages it shows out of how many, and the `offset` that reads the next part. Use "
                       "get_session first for an overview.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_PROP,
                "offset": {"type": "integer", "default": 0, "minimum": 0,
                           "description": "Index of the first message to return (0 is the start). Default 0."},
                "limit": _count("Most messages to return", 40, 200),
                "include_tools": {"type": "boolean", "default": False,
                                  "description": "Also return tool calls and their results. Default false."},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "project_knowledge",
        "annotations": {"title": "Project knowledge", **_READ_ONLY},
        "description": "A project's synthesized knowledge base as Markdown: architecture, how to run, test and "
                       "deploy it, gotchas, decisions and open threads. Use it to learn a project before working on "
                       "it; search_knowledge looks up one problem, resume says where the work stands. When the "
                       "project has no knowledge base yet, it lists the project's latest 25 lessons instead.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project path, folder name or label, or `global` for "
                                                             f"the cross-project playbook. Omit for {_HERE}."},
            },
        },
    },
    {
        "name": "glossary",
        "annotations": {"title": "Glossary", **_READ_ONLY},
        "description": "The developer's own vocabulary: internal system and service names, acronyms and domain terms, "
                       "translations included. With `term`: its definition, other names, how each project uses it, "
                       "sessions that mention it, and the lessons about it, most trusted first; it also knows the "
                       "deployed apps, databases and outside services of the Systems map. Without `term`: a project's "
                       "glossary, one line per term. Use it to learn what an unfamiliar name means before searching.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "term": {"type": "string", "description": "A term, other name or system name to look up. Omit to "
                                                          "list the glossary."},
                "project": {"type": "string", "description": "Project path, folder name or label. With `term`: only "
                                                             "that project's lessons about it. Without: that project's "
                                                             f"glossary (default: {_HERE})."},
            },
        },
    },
    {
        "name": "find_artifacts",
        "annotations": {"title": "Find artifacts", **_READ_ONLY},
        "description": "Find what past sessions made, newest first: documents, HTML pages, diagrams, decks, "
                       "spreadsheets, images, published links (claude.ai artifacts, docs), pull requests and commits. "
                       "Returns Markdown, one line per item: kind, title, path or URL, whether the file is still on "
                       "disk as written, project, date and the session that made it. Use it to find an earlier "
                       "deliverable instead of making it again.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words in the title, path or URL. Omit to list everything."},
                "kind": {"type": "string", "enum": list(ARTIFACT_KINDS),
                         "description": "Only items of this kind (`published` is a published link, `sheet` a "
                                        "spreadsheet). Omit for all kinds."},
                "project": _PROJECT_PROP,
                "limit": _count("Most items to return", 20, 100),
            },
        },
    },
    {
        "name": "recent_sessions",
        "annotations": {"title": "Recent sessions", **_READ_ONLY},
        "description": "List the sessions started in the last `days` days, newest first, optionally for one project "
                       "or one agent. Returns Markdown, one line per session: start time, title, project, agent, "
                       "outcome, prompts, active time and session id. Use it to see what was worked on lately; "
                       "search_sessions finds sessions by what was said, resume says where one project stands.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": _PROJECT_PROP,
                "agent": _AGENT_PROP,
                "days": _count("How many days back to look", 14, 36500),
                "limit": _count("Most sessions to return", 15, 100),
            },
        },
    },
]


def arguments(tool: dict, args) -> dict:
    """A tools/call's arguments checked against the tool's inputSchema: null means omitted, numbers may come as
    strings, integers move into their minimum..maximum. ValueError says what is wrong."""
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    props = tool["inputSchema"]["properties"]
    out = {}
    for name, value in args.items():
        if name not in props:
            raise ValueError(f"unknown argument {name!r} (takes {', '.join(props) or 'none'})")
        if value is None:
            continue
        spec = props[name]
        if spec["type"] == "integer":
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise ValueError(f"{name} must be an integer, not {value!r}")
            try:
                value = int(value)
            except (ValueError, OverflowError):
                raise ValueError(f"{name} must be an integer, not {value!r}") from None
            value = max(spec.get("minimum", value), min(spec.get("maximum", value), value))
        elif spec["type"] == "boolean":
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be true or false, not {value!r}")
        elif not isinstance(value, str):
            raise ValueError(f"{name} must be a string, not {value!r}")
        if "enum" in spec and value not in spec["enum"]:
            raise ValueError(f"{name} must be one of {', '.join(spec['enum'])}, not {value!r}")
        out[name] = value
    missing = [r for r in tool["inputSchema"].get("required", []) if r not in out]
    if missing:
        raise ValueError(f"missing {', '.join(missing)}")
    return out

# a folder that waits for you to choose its hub (two could claim it, or its group let it go): agents get nothing
# from the archive until you do
WAITING_TEXT = ("Interlatch shows nothing for this folder: it waits for you to choose which of your hubs it belongs to "
                "(`interlatch group waiting`, then `interlatch group choose <folder> <hub|personal>`, or put it in a "
                "connected group).")


class Tools:
    def __init__(self, cfg: Config):
        from ..projects.scope import scoped_for

        self.cfg = cfg
        self.conn = connect(cfg.db_path)
        self.cwd = os.getcwd()
        self.folder_known = not folder_unknown()
        if self.folder_known:
            # named profiles: only what the agent's folder owns (Personal's, a profile's, or nothing while it waits)
            self.owner = scoped_for(cfg, self.conn, self.cwd)
        else:  # with named profiles, whose folder the agent is in is unknown: show nothing rather than guess
            from ..core.profiles import RegistryError
            from ..projects.scope import scope

            try:
                has_profiles = cfg.profiles is not None
            except RegistryError:
                has_profiles = True
            self.owner = WAITING if has_profiles else None
            if self.owner:
                scope(self.conn, self.owner)
        self.client: str | None = None  # the MCP client's own name, from `initialize`

    def _resolve_project(self, project: str | None) -> str | None:
        if not project:
            return None
        row = self.conn.execute(
            "SELECT project_path FROM sessions WHERE project_path = ? OR project_name = ? LIMIT 1", (project, project)
        ).fetchone()
        if row:
            return row[0]
        for path, label in project_labels(self.conn).items():
            if label.lower() == project.lower() or path.lower().endswith("/" + project.lower()):
                return path
        return project

    def resume(self, project: str | None = None, agent: str | None = None, max_chars: int = 6000) -> str:
        from ..projects.resume import agent_of_client, resume_text
        from ..runtime.hooks import _project_here

        if not project and not self.folder_known:
            return NEED_PROJECT_TEXT
        path = self._resolve_project(project) if project else _project_here(self.conn, self.cwd)
        name = project_labels(self.conn).get(path) or path.rstrip("/").rsplit("/", 1)[-1]
        agent = agent if agent in AGENTS else agent_of_client(self.client)
        return resume_text(self.conn, path, name, agent=agent, limit=max_chars)

    def _also(self, groups: list[dict]) -> str:
        added = added_names(groups)
        return f" (also searched: {', '.join(added)}, from the glossary)" if added else ""

    def _not_found(self, headline: str, groups: list[dict], path: str | None, *, lessons: bool,
                   agent: str | None = None) -> str:
        """An empty result that helps tell a wrong word from a gap in the archive: which words the glossary knows (and
        what they mean), which it doesn't, and how much was searched (`lessons`: knowledge, else transcripts; `agent`:
        that agent's sessions only)."""
        lines = [headline]
        for g in groups:
            if g["term"]:
                lines.append(f"- {g['text']!r} is the glossary term **{g['term']['term']}**: "
                             f"{one_line(g['term']['definition'] or '', 200)}")
        unknown = [repr(g["text"]) for g in groups if not g["term"]]
        if unknown:
            lines.append(f"- Not in the glossary: {', '.join(unknown)}. The archive may use another name for "
                         f"{'it' if len(unknown) == 1 else 'them'}; the glossary tool lists a project's terms.")
        n, done = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(analysis_status = 'done'), 0) FROM sessions WHERE (? IS NULL OR project_path = ?) "
            "AND (? IS NULL OR COALESCE(agent, 'claude') = ?)", (path, path, agent, agent)).fetchone()
        scope = f"in {project_labels(self.conn).get(path) or path}" if path else "across all projects"
        whose = f"{short_name(agent)} " if agent else ""
        if path and not n:
            lines.append(f"Interlatch has no {whose}sessions recorded {scope}.")
        elif lessons:
            k = self.conn.execute("SELECT COUNT(*) FROM knowledge WHERE status = 'active' AND (? IS NULL OR project_path = ?)",
                                  (path, path)).fetchone()[0]
            lines.append(f"Searched {k} lessons {scope}, from {done} of {n} sessions analyzed. "
                         "search_sessions searches the transcripts themselves.")
        else:
            lines.append(f"Searched the transcripts of {n} {whose}sessions {scope}.")
        return "\n".join(lines)

    def search_knowledge(self, query: str, project: str | None = None, kind: str | None = None, limit: int = 15) -> str:
        path = self._resolve_project(project)
        groups = query_groups(self.conn, query, glossary=True)
        rows = search_knowledge(self.conn, query, project=path, kind=kind, limit=limit, glossary=True)
        if not rows:
            return self._not_found(f"No {kind + ' ' if kind else ''}knowledge found for {query!r}{self._also(groups)}.",
                                   groups, path, lessons=True)
        out = [f"{len(rows)} knowledge item(s) for {query!r}{self._also(groups)}:\n"]
        for k in rows:
            src = f"session {k['session_id'][:8]} ({local_str(k.get('session_started'), '%Y-%m-%d')})" if k["session_id"] else k["source"]
            if k["source"] == "team":  # a teammate's lesson the team hub sent: whose sessions stated it
                src = "teammates' sessions" + (f" on {', '.join(who)}" if (who := team_from(k)) else "") + ", via the team hub"
            trust = stage_label(k) + (f" ({k['stage_reason']})" if k.get("stage_reason") else "")
            trust += stale_note(k.get("project_path"), k.get("sources_json"))
            out.append(f"## [{k['kind']} · {stage_label(k)}] {k['title']}\n_{k.get('project_name') or '-'} · {trust} · "
                       f"{k.get('confidence') or '-'} confidence · {src}_\n\n{truncate(k.get('body') or '', 1500)}\n"
                       + "".join(f"{line}\n" for line in case_lines(k)))
        return "\n".join(out)

    def search_sessions(self, query: str, project: str | None = None, agent: str | None = None, limit: int = 8) -> str:
        path = self._resolve_project(project)
        groups = query_groups(self.conn, query, glossary=True)
        hits = search_messages(self.conn, query, project=path, agent=agent, limit=limit, glossary=True)
        seen = {h["session_id"] for h in hits}
        named = [r for r in summary_matches(self.conn, groups, project=path, agent=agent, limit=3 + len(seen))
                 if r["id"] not in seen][:3] if any(g["names"] for g in groups) else []
        if not hits and not named:
            return self._not_found(f"No {short_name(agent) + ' ' if agent else ''}sessions matched {query!r}{self._also(groups)}.",
                                   groups, path, lessons=False, agent=agent)
        some = sum(h["match"] != "all" for h in hits)
        out = [f"{len(hits)} message(s) matching {query!r}{self._also(groups)}:",
               ("Best first." if not some else "No message has every word; these have some of them, best first."
                if some == len(hits) else f"Best first: {len(hits) - some} with every word, then {some} with some of them.")
               + "\n"]
        label = {"prompt": "USER", "command": "COMMAND", "interrupt": "INTERRUPT", "compact": "COMPACTION",
                 "tool_use": "TOOL", "tool_result": "RESULT", "bash_input": "SHELL"}

        def at(offset: int | None, tools: bool = False) -> str:
            return "" if offset is None else f" @{offset}{' (include_tools)' if tools else ''}"

        for i, h in enumerate(hits, 1):
            who = speaker(h["agent"])
            out.append(f"{i}. **{h['title']}** — `{h['session_id'][:8]}` · {short_name(h['agent'])} · {h.get('project_name')} · "
                       f"{local_str(h.get('started_at'), '%Y-%m-%d')} · {h.get('outcome') or 'not analyzed'}"
                       + (" · in a subagent" if h["agent_id"] else ""))
            p, r = h["prompt"], h["reply"]
            if p:
                out.append(f"   USER{at(p['offset'])}: {'(shown above)' if p['repeat'] else p['text']}")
            kind = who if h["kind"] == "text" else label.get(h["kind"], h["kind"].upper())
            out.append(f"   ▶ {kind}{at(h['offset'], h['include_tools'])}: {h['text']}")
            if r:
                out.append(f"   {who}{at(r['offset'])}: {'(shown above)' if r['repeat'] else r['text']}")
        if named:
            terms = [n for g in groups for n in g["names"]]
            out.append("\nSessions whose title or summary match:" if hits else "Sessions whose title or summary match:")
            for r in named:
                out.append(f"- **{r['title']}** — `{r['id'][:8]}` · {short_name(r['agent'])} · {r.get('project_name')} · "
                           f"{local_str(r.get('started_at'), '%Y-%m-%d')} · {r.get('outcome') or 'not analyzed'}")
                if r["summary"]:
                    out.append(f"  - (summary) {make_snippet(r['summary'], terms)}")
        out.append("\n@N is the message's position: get_transcript(session_id, offset=N) opens there (add include_tools=true "
                   "where marked). get_session gives a session's overview.")
        return "\n".join(out)

    def get_session(self, session_id: str) -> str:
        sid = resolve_session_id(self.conn, session_id)
        if not sid:
            return f"No unique session matches {session_id!r}."
        return session_markdown(session_record(self.conn, sid))

    def get_transcript(self, session_id: str, offset: int = 0, limit: int = 40, include_tools: bool = False) -> str:
        sid = resolve_session_id(self.conn, session_id)
        if not sid:
            return f"No unique session matches {session_id!r}."
        kinds = ["prompt", "text", "command", "interrupt", "compact"] + (["tool_use", "tool_result"] if include_tools else [])
        rows = self.conn.execute(
            f"SELECT ts, kind, tool_name, is_error, text FROM events WHERE session_id = ? AND agent_id = '' "
            f"AND kind IN ({','.join('?' * len(kinds))}) ORDER BY seq LIMIT ? OFFSET ?",
            [sid, *kinds, limit, offset],
        ).fetchall()
        total = self.conn.execute(
            f"SELECT COUNT(*) FROM events WHERE session_id = ? AND agent_id = '' AND kind IN ({','.join('?' * len(kinds))})",
            [sid, *kinds],
        ).fetchone()[0]
        agent = self.conn.execute("SELECT agent FROM sessions WHERE id = ?", (sid,)).fetchone()[0]
        label = {"prompt": "USER", "text": speaker(agent), "command": "COMMAND", "interrupt": "INTERRUPT",
                 "compact": "COMPACTION", "tool_use": "TOOL", "tool_result": "RESULT"}
        out = [f"Messages {offset}–{offset + len(rows) - 1} of {total} (session {sid[:8]}):\n"]
        for r in rows:
            text = truncate(r["text"] or "", 4000 if r["kind"] in ("prompt", "text") else 600)
            err = " (error)" if r["is_error"] else ""
            out.append(f"[{local_str(r['ts'], '%m-%d %H:%M')}] {label.get(r['kind'], r['kind'])}{err}: {text}\n")
        if offset + len(rows) < total:
            out.append(f"…more: call again with offset={offset + len(rows)}")
        return "\n".join(out)

    def project_knowledge(self, project: str | None = None) -> str:
        if project and project.lower() in ("global", GLOBAL):
            row = self.conn.execute("SELECT * FROM project_kb WHERE project_path = ?", (GLOBAL,)).fetchone()
            return row["markdown"] if row else "No global playbook has been synthesized yet."
        if not project and not self.folder_known:
            return NEED_PROJECT_TEXT
        path = self._resolve_project(project) if project else None
        kb = None
        if path:
            row = self.conn.execute("SELECT * FROM project_kb WHERE project_path = ?", (path,)).fetchone()
            kb = dict(row) if row else None
        else:
            from ..runtime.hooks import _project_here

            kb = kb_for_path(self.conn, self.cwd)
            path = kb["project_path"] if kb else _project_here(self.conn, self.cwd)
        if kb:
            return kb["markdown"]
        items = search_knowledge(self.conn, None, project=path, limit=25)
        if not items:
            return f"No knowledge recorded yet for {path}."
        lines = [f"No synthesized knowledge base yet for {path}; latest knowledge items:\n"]
        lines += [f"- [{k['kind']} · {stage_label(k)}] **{k['title']}** — {one_line(k.get('body') or '', 300)}"
                  + (" (from teammates)" if k["source"] == "team" else "") for k in items]
        return "\n".join(lines)

    def glossary(self, term: str | None = None, project: str | None = None) -> str:
        from ..knowledge.glossary import also, glossary_entries, lookup, norm

        if term:
            e = lookup(self.conn, term)
            path = self._resolve_project(project) if project else None
            # lookup falls back to a term whose definition merely contains the words: that is not this term
            named = e is not None and norm(term) in {e["norm"], *(norm(a) for a in e["aliases"])}
            if not named:
                about = self._lessons_about([term], path)
                closest = (f"\n\nThe closest glossary entry only mentions it: **{e['term']}** ({e['category']}): "
                           f"{one_line(e['definition'] or '', 200)}") if e else ""
                if about:  # a Systems map part, or a name the glossary doesn't hold that lessons are linked to
                    return f"{term!r} is not in the glossary, but lessons are about it.\n\n" + about + closest
                return f"{term!r} is not in the glossary." + closest
            lines = [f"**{e['term']}** ({e['category']})" + (f" — {also(e)}" if e["aliases"] else ""),
                     "", e["definition"] or ""]
            for u in e["usage"]:
                if u["context"]:
                    lines.append(f"- {u['project_name']}: {u['context']}")
            if e["related"]:
                lines.append("Related: " + ", ".join(e["related"]))
            if e["n_sessions"]:
                lines.append(f"Mentioned in {e['n_sessions']} sessions ({local_str(e['first_seen'], '%Y-%m-%d')} → "
                             f"{local_str(e['last_seen'], '%Y-%m-%d')}): " + ", ".join(
                                 f"{s['title']} `{s['id'][:8]}`" for s in e["top_sessions"][:3]))
            about = self._lessons_about([e["term"], *e["aliases"]], path)
            if about:
                lines += ["", about]
            return "\n".join(lines)
        path = (self._resolve_project(project) if project
                else (kb_for_path(self.conn, self.cwd) or {}).get("project_path") if self.folder_known else None)
        entries = glossary_entries(self.conn, project=path) if path else glossary_entries(self.conn)
        if not entries:
            return "No glossary yet."
        return "\n".join(f"- **{e['term']}** ({e['category']}): {one_line(e['definition'] or '', 200)}" for e in entries[:120])

    def _lessons_about(self, names: list[str], project: str | None = None, limit: int = 10) -> str:
        """The lessons whose title names any of `names` (knowledge/links.py), in `project` or everywhere, most trusted
        first; across several projects, how many each has; and how many more mention it. "" when none is about it."""
        from collections import Counter

        from ..knowledge.ladder import STAGE_ORDER_SQL
        from ..knowledge.links import lessons_about

        about = lessons_about(self.conn, names)
        if not about:
            return ""
        rows = [dict(r) for r in self.conn.execute(
            f"SELECT k.*, s.started_at AS session_started FROM knowledge k LEFT JOIN sessions s ON s.id = k.session_id "
            f"WHERE k.id IN ({','.join('?' * len(about))}) ORDER BY k.pinned DESC, {STAGE_ORDER_SQL}, "
            f"COALESCE(s.started_at, k.created_at) DESC", about)]
        if project:
            rows = [k for k in rows if k["project_path"] == project]
            if not rows:
                return f"No lessons about it in {project_labels(self.conn).get(project) or project}."
        lines = [f"Lessons about it ({len(rows)}):"]
        per = Counter(k.get("project_name") or "-" for k in rows)
        if len(per) > 1:  # an agent working in one of them narrows with project=
            lines.append("By project: " + ", ".join(f"{name} {n}" for name, n in per.most_common(8))
                         + ". Pass project= (with this term, or to search_knowledge) for one project's.")
        for k in rows[:limit]:
            lines.append(f"- [{k['kind']} · {stage_label(k)}] {k['title']} — {k.get('project_name') or '-'}: "
                         f"{one_line(k.get('body') or '', 220)}")
        more = len(set(lessons_about(self.conn, names, place=None)) - set(about))
        rest = len(rows) - limit
        if rest > 0 or more:
            lines.append(" ".join(x for x in (f"{rest} more about it." if rest > 0 else "",
                                              f"{more} more mention it." if more else "") if x)
                         + " search_knowledge finds them.")
        return "\n".join(lines)

    def find_artifacts(self, query: str | None = None, kind: str | None = None, project: str | None = None, limit: int = 20) -> str:
        from ..artifacts.queries import query as find
        from ..core.machine import local_machine_id

        path = self._resolve_project(project) if project else None
        items, _ = find(self.conn, kind=kind or None, project=path, q=(query or "").strip() or None,
                        local_machine=local_machine_id(self.cfg))
        if not items:
            return "No artifacts match." if query or kind or project else "No artifacts recorded yet."
        lines = []
        for a in items[:limit]:
            where = a["url"] or a["path"] or (f"commit {a['meta']['sha'][:7]}" if a["meta"].get("sha") else "")
            more = f" · made in {a['sessions']} sessions" if a["sessions"] > 1 else ""
            lines.append(f"- [{a['kind']}] **{a['title'] or where}** · {where} · {ARTIFACT_STATUS[a['status']]} · "
                         f"{a['project_name'] or '–'} · {local_str(a['ts'])} · session `{a['session_id'][:8]}`{more}")
        if len(items) > limit:
            lines.append(f"… and {len(items) - limit} more")
        return "\n".join(lines)

    def recent_sessions(self, project: str | None = None, agent: str | None = None, days: int = 14, limit: int = 15) -> str:
        since = to_iso(utcnow() - timedelta(days=days))
        params: list = [since]
        sql = ("SELECT id, started_at, title, project_name, outcome, n_prompts, active_s, agent FROM sessions "
               "WHERE started_at >= ?")
        path = self._resolve_project(project)
        if path:
            sql += " AND project_path = ?"
            params.append(path)
        if agent:
            sql += " AND COALESCE(agent, 'claude') = ?"
            params.append(agent)
        rows = self.conn.execute(sql + " ORDER BY started_at DESC LIMIT ?", [*params, limit]).fetchall()
        if not rows:
            return "No sessions in that window."
        return "\n".join(
            f"- {local_str(r['started_at'])} · **{r['title']}** · {r['project_name']} · {short_name(r['agent'])} · "
            f"{r['outcome'] or 'not analyzed'} · "
            f"{r['n_prompts']} prompts · {human_duration(r['active_s'])} · `{r['id'][:8]}`" for r in rows
        )


def _write(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve(cfg: Config) -> int:
    tools = Tools(cfg)
    handlers = {t["name"]: getattr(tools, t["name"]) for t in TOOLS}
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            _write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        if isinstance(msg, list):  # JSON-RPC batch (allowed by protocol 2025-03-26)
            replies = [r for r in (_handle(m, handlers) for m in msg) if r is not None]
            if replies:
                sys.stdout.write(json.dumps(replies, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            continue
        if isinstance(msg, dict) and msg.get("method") == "initialize":
            tools.client = ((msg.get("params") or {}).get("clientInfo") or {}).get("name")
        reply = _handle(msg, handlers)
        if reply is not None:
            _write(reply)
    return 0


def _handle(msg, handlers) -> dict | None:
    """Handle one JSON-RPC message; returns the response, or None for notifications."""
    if not isinstance(msg, dict) or "method" not in msg:
        return None
    mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if mid is None:  # notification (initialized, cancelled, ...)
        return None
    try:
        if method == "initialize":
            requested = params.get("protocolVersion")
            result = {
                "protocolVersion": requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "interlatch", "version": __version__},
                "instructions": instructions(),
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name = params.get("name")
            fn = handlers.get(name)
            if not fn:
                result = {"content": [{"type": "text", "text": f"Unknown tool {name}"}], "isError": True}
            elif getattr(fn, "__self__", None) is not None and getattr(fn.__self__, "owner", None) == WAITING:
                text = WAITING_TEXT if getattr(fn.__self__, "folder_known", True) else PLUGIN_PROFILES_TEXT
                result = {"content": [{"type": "text", "text": text}], "isError": False}
            else:
                tool = next((t for t in TOOLS if t["name"] == name), None)
                try:
                    args = arguments(tool, params.get("arguments") or {}) if tool else params.get("arguments") or {}
                except ValueError as exc:
                    result = {"content": [{"type": "text", "text": redact(f"Bad arguments: {exc}")}], "isError": True}
                else:
                    try:
                        # results go into the client's conversation, i.e. to its model provider: same redaction as
                        # digests
                        result = {"content": [{"type": "text", "text": redact(fn(**args))}], "isError": False}
                    except Exception as exc:  # a fault in the tool, not in the call: say so, keep serving
                        traceback.print_exc(file=sys.stderr)
                        result = {"content": [{"type": "text", "text": redact(f"{name} failed: {exc}"[:500])}],
                                  "isError": True}
        elif method in ("resources/list", "resources/templates/list"):
            result = {"resources": [] if method == "resources/list" else [], "resourceTemplates": []}
        elif method == "prompts/list":
            result = {"prompts": []}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    except Exception as exc:  # keep serving
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": redact(str(exc)[:500])}}
