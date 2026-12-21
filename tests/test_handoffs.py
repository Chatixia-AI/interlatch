"""Handoffs (knowledge/handoffs.py): a session by one agent opening another agent's session through Interlatch's
get_session / get_transcript, as each agent spells those tools and records their input. Failed lookups, a session
opening itself, an id matching no session or several, and a lookup of a session that started later don't count; the
same agent's own sessions are counted apart. The CLI, Home's overview and the session page show the result."""

import json

import pytest

from interlatch.knowledge import handoffs

CODEX = "019da627-6330-7d40-a0f8-a90f31ac82da"
CLAUDE = "ce7cdebd-961d-499a-8edc-366e905aa2bd"
COPILOT = "001757cf-25b6-48e0-ab1e-8cd37b98da49"
LATER = "ce7cde00-0000-4000-8000-00000000beef"  # shares its first six characters with CLAUDE
BOB = "090629658a0c3e83a8169bdb0d89ca01"
PROJECT = "/work/handoffs"


@pytest.fixture()
def conn(env):
    from interlatch.storage.sqlite import connect

    c = connect(env["cfg"].db_path)
    yield c
    c.close()


def _session(conn, sid, agent, started, project=PROJECT):
    conn.execute("INSERT INTO sessions(id, source, agent, project_path, project_name, started_at, ended_at, title) "
                 "VALUES (?, 'transcript', ?, ?, ?, ?, ?, ?)",
                 (sid, agent, project, project.rsplit("/", 1)[-1], started, started, f"{agent} session"))


_seq = iter(range(1, 10_000))


def _call(conn, session, name, raw_input, ts, *, error=False, summary=None):
    """A tool call as the parsers record it: a tool_calls row and its tool_use event carrying the input."""
    n = next(_seq)
    tid = f"call-{n}"
    conn.execute("INSERT INTO tool_calls(session_id, tool_use_id, ts, name, summary, is_error) VALUES (?, ?, ?, ?, ?, ?)",
                 (session, tid, ts, name, summary if summary is not None else "", int(error)))
    meta = json.dumps({"input": raw_input}) if raw_input is not None else None
    conn.execute("INSERT INTO events(session_id, seq, ts, role, kind, tool_name, tool_use_id, meta_json) "
                 "VALUES (?, ?, ?, 'assistant', 'tool_use', ?, ?, ?)", (session, n, ts, name, tid, meta))


def _archive(conn):
    _session(conn, CODEX, "codex", "2026-10-16T13:10:00Z")
    _session(conn, CLAUDE, "claude", "2026-10-16T13:06:00Z")
    _session(conn, COPILOT, "copilot", "2026-10-19T08:00:00Z")
    _session(conn, BOB, "bob", "2026-10-20T08:00:00Z")
    _session(conn, LATER, "claude", "2026-11-01T00:00:00Z")
    conn.execute("INSERT INTO knowledge(session_id, project_path, project_name, kind, title, body, scope, source, "
                 "fingerprint, created_at, updated_at, status) VALUES (?, ?, 'handoffs', 'gotcha', 't', 'b', 'project', "
                 "'analysis', 'f1', '2026-10-17', '2026-10-17', 'active')", (CODEX, PROJECT))


def test_the_input_names_the_session_however_the_agent_spells_the_tool():
    assert handoffs.ids_in("mcp__interlatch__get_session", '{"session_id": "ce7cdebd"}') == [("get_session", "ce7cdebd")]
    assert handoffs.ids_in("mcp__chronicle__get_transcript", '{"session_id": "6e41f258", "limit": 12}') == [
        ("get_transcript", "6e41f258")]
    assert handoffs.ids_in("interlatch-get_session", '{"session_id": "b82235b4"}') == [("get_session", "b82235b4")]
    # a Codex code-mode script: every lookup in it, other tools ignored
    script = json.dumps({"script": 'const r=await Promise.allSettled([\ntools.mcp__interlatch__get_session({session_id:"ce7cdebd"}),\n'
                                   'tools.mcp__interlatch__get_transcript({session_id:"ce7cdebd",limit:35}),\n'
                                   'tools.exec_command({cmd:"rg session_id"})]);'})
    assert handoffs.ids_in("exec", script) == [("get_session", "ce7cdebd"), ("get_transcript", "ce7cdebd")]
    assert handoffs.ids_in("mcp__interlatch__get_session", json.dumps({"script": 'text(await tools.mcp__interlatch__get_session({session_id:"01a0fb22"}));'})) == [
        ("get_session", "01a0fb22")]
    # input cut short in the archive: the id is still read from the text
    assert handoffs.ids_in("mcp__interlatch__get_transcript", '{"session_id": "d183c89e", "include_tools": tr') == [
        ("get_transcript", "d183c89e")]
    # not a lookup, or nothing to read
    assert handoffs.ids_in("mcp__interlatch__search_knowledge", '{"query": "session_id abc12345"}') == []
    assert handoffs.ids_in("mcp__other__get_session", '{"session_id": "ce7cdebd"}') == []
    assert handoffs.ids_in("mcp__interlatch__get_session", None) == []
    assert handoffs.ids_in("exec", json.dumps({"script": 'tools.exec_command({cmd:"cat x"})'})) == []


def test_handoffs_pair_two_agents_and_leave_out_what_proves_nothing(conn):
    _archive(conn)
    # Claude opens the Codex session twice (one handoff), in Claude Code's own spelling
    _call(conn, CLAUDE, "mcp__interlatch__get_session", '{"session_id": "019da627"}', "2026-10-16T14:03:13Z",
          summary='get_session {"session_id": "019da627"}')
    _call(conn, CLAUDE, "mcp__interlatch__get_transcript", '{"session_id": "019da627", "limit": 40}', "2026-10-16T17:45:35Z")
    # Codex opens the Claude session from a code-mode script
    _call(conn, CODEX, "exec", json.dumps({"script": 'tools.mcp__interlatch__get_session({session_id:"ce7cdebd"})'}),
          "2026-10-16T14:03:10Z", summary="exec_command, mcp__interlatch__get_session: rg x")
    # Copilot opens the Codex session, in Copilot's spelling
    _call(conn, COPILOT, "interlatch-get_session", '{"session_id": "019da627"}', "2026-10-19T08:16:05Z")
    # what doesn't count
    _call(conn, BOB, "mcp__chronicle__get_session", '{"session_id": "019da627"}', "2026-10-20T09:00:00Z", error=True)
    _call(conn, CLAUDE, "mcp__interlatch__get_session", f'{{"session_id": "{CLAUDE[:8]}"}}', "2026-10-16T15:00:00Z")  # itself
    _call(conn, CLAUDE, "mcp__interlatch__get_session", '{"session_id": "ce7"}', "2026-10-16T15:01:00Z")  # too short to read
    _call(conn, BOB, "mcp__interlatch__get_session", '{"session_id": "ce7cde"}', "2026-11-02T00:00:00Z")  # two sessions match
    _call(conn, BOB, "mcp__interlatch__get_session", '{"session_id": "deadbeef"}', "2026-10-20T09:01:00Z")  # no session
    _call(conn, CODEX, "mcp__interlatch__get_session", '{"session_id": "ce7cde00"}', "2026-10-16T16:00:00Z")  # starts later
    # the same agent's own earlier session: a lookup, not a handoff
    _call(conn, LATER, "mcp__interlatch__get_session", '{"session_id": "ce7cdebd"}', "2026-11-01T01:00:00Z")
    conn.commit()

    got = handoffs.report(conn)
    pairs = {(h["agent"], h["target_agent"], h["target"]) for h in got["handoffs"]}
    assert pairs == {("claude", "codex", CODEX), ("codex", "claude", CLAUDE), ("copilot", "codex", CODEX)}
    assert got["total"] == 3 and got["readers"] == 3 and got["same_agent"] == 1
    claude_route = next(r for r in got["routes"] if r["agent"] == "claude")
    assert claude_route == {"agent": "claude", "from_agent": "codex", "handoffs": 1, "sessions_read": 1, "lessons": 1}
    assert handoffs.route_text(claude_route) == "Claude opened 1 Codex session (1 lesson)"
    # newest first, each at its first lookup
    assert [h["ts"] for h in got["handoffs"]] == sorted((h["ts"] for h in got["handoffs"]), reverse=True)
    assert next(h for h in got["handoffs"] if h["agent"] == "claude")["ts"] == "2026-10-16T14:03:13Z"

    # a window and a project narrow it
    assert handoffs.report(conn, since="2026-10-18")["total"] == 1
    assert handoffs.report(conn, project="/work/elsewhere")["total"] == 0

    # the session page: who opened this session later, the same agent included and marked
    opened = handoffs.used_by(conn, CLAUDE)
    assert [(u["agent"], u["same_agent"]) for u in opened] == [("claude", True), ("codex", False)]
    assert [u["agent"] for u in handoffs.used_by(conn, CODEX)] == ["copilot", "claude"]


def test_the_cli_lists_handoffs(conn, capsys):
    from interlatch.cli import main

    _archive(conn)
    _call(conn, CLAUDE, "mcp__interlatch__get_session", '{"session_id": "019da627"}', "2026-10-16T14:03:13Z")
    conn.commit()
    assert main(["handoffs", "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["total"] == 1 and got["routes"][0]["from_agent"] == "codex"
    assert main(["handoffs"]) == 0
    out = capsys.readouterr().out
    assert "Claude opened 1 Codex session (1 lesson)" in out and "1 handoff by 1 session" in out
    assert main(["handoffs", "--days", "1"]) == 0
    assert "no handoffs in the last 1 days" in capsys.readouterr().out


def test_home_and_the_session_page_carry_them(env, conn):
    from interlatch.interfaces.web import api
    from interlatch.interfaces.web.app import App

    _archive(conn)
    _call(conn, CLAUDE, "mcp__interlatch__get_session", '{"session_id": "019da627"}', "2026-10-16T14:03:13Z")
    conn.commit()
    ctx = App(env["cfg"]).context()
    over = api.status.overview(ctx, {"days": "all"})
    assert over["handoffs"]["total"] == 1 and over["handoffs"]["routes"][0]["agent"] == "claude"
    assert "handoffs" not in over["handoffs"]  # Home gets the routes, not every lookup
    assert api.status.overview(ctx, {"days": "all"}, limited=True)["handoffs"] is None
    page = api.sessions.session(ctx, CODEX)
    assert [u["session"] for u in page["used_by"]] == [CLAUDE]
