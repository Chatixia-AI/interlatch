"""search_sessions over MCP shows messages: every word first, then any word, ranked by bm25, each with its position
for get_transcript and the exchange around it (the prompt before, the reply after)."""

from pathlib import Path

import pytest

from interlatch.application.search import query_groups, search_messages
from interlatch.core.sessions import Event, ParsedSession
from interlatch.interfaces.mcp import Tools
from interlatch.storage.fts import any_word_terms, fts_query

LOGIN, CACHE = "aaaa1111-0000-0000-0000-000000000001", "bbbb2222-0000-0000-0000-000000000002"


def _session(sid: str, events: list[tuple[str, str, str]], **kw) -> ParsedSession:
    ps = ParsedSession(id=sid, project_path="/work/app", started_at="2026-12-01T10:00:00Z", **kw)
    for i, (role, kind, text) in enumerate(events):
        ps.events.append(Event("", i, f"2026-12-01T10:00:{i:02d}Z", role, kind, text,
                               tool_name="Read" if kind.startswith("tool") else None))
    ps.first_prompt = next(t for _, k, t in events if k == "prompt")
    ps.n_prompts = sum(k == "prompt" for _, k, _ in events)
    return ps


@pytest.fixture()
def archive(env):
    from interlatch.ingestion.persistence import store_parsed
    from interlatch.storage.sqlite import connect

    cfg = env["cfg"]
    conn = connect(cfg.db_path)
    sessions = [
        (_session(LOGIN, [
            ("user", "prompt", "Why does the login page keep redirecting?"),
            ("assistant", "tool_use", "Read: src/auth/session.py"),
            ("user", "tool_result", "def set_cookie(...): ..."),
            ("assistant", "text", "The session cookie is set on the wrong domain, so every redirect loops back."),
            ("user", "prompt", "ok, go with that"),
            ("assistant", "text", "Fixed: the cookie domain now comes from the config."),
        ]), "claude"),
        (_session(CACHE, [
            ("user", "prompt", "给用户登录接口加缓存"),
            ("assistant", "text", "缓存已经加到用户登录接口了，过期时间是五分钟。"),
        ]), "codex"),
    ]
    for ps, agent in sessions:
        store_parsed(conn, cfg, ps, claude_dir=Path(env["home"]), project_dir=None,
                     transcript_path=Path(env["home"], ps.id), archive_path=Path(env["home"], ps.id),
                     files_sig="test", agent=agent)
    conn.commit()
    yield conn, cfg
    conn.close()


def test_fts_query_all_words_or_any_word_always_quoted():
    groups = [{"text": w, "names": [w], "term": None} for w in ["login", "redirect?", "is"]]
    assert fts_query(groups) == '"login" AND "redirect?"'  # unchanged: every word, as typed
    assert fts_query(groups, any_word=True) == '"login" OR "redirect"'  # punctuation dropped, too short left out
    nasty = [{"text": w, "names": [w], "term": None} for w in ['x"y"z', "NEAR(a", "OR", "col:val*"]]
    assert fts_query(nasty, any_word=True) == '"NEAR" OR "col" OR "val"'  # FTS5 operators can't get through
    assert fts_query([{"text": 'say "hi" there', "names": ['say "hi" there'], "term": None}]) == '"say ""hi"" there"'
    # a glossary name stays one phrase; the same word twice (in any case) is one term
    term = {"text": "single sign-on", "names": ["single sign-on", "SSO"], "term": {"term": "SSO"}}
    assert fts_query([term, {"text": "Login", "names": ["Login"], "term": None},
                      {"text": "login", "names": ["login"], "term": None}], any_word=True) == \
        '"single sign-on" OR "SSO" OR "Login"'


def test_any_word_terms_cut_cjk_runs_into_trigrams_and_keep_identifiers():
    assert any_word_terms("用户登录接口") == ["用户登", "户登录", "登录接", "录接口"]
    assert any_word_terms("登录") == []  # too short for the trigram index
    assert any_word_terms("fix src/auth/session.py, now!") == ["fix", "src/auth/session.py", "now"]


def test_a_question_finds_the_message_that_answers_it_with_its_exchange(archive):
    conn, cfg = archive
    question = "How did the redirect loop happen with the cookie?"
    assert [g["text"] for g in query_groups(conn, question)][:2] == ["How", "did"]  # no message has these
    hits = search_messages(conn, question)
    assert hits and all(h["match"] == "any" for h in hits)
    best = hits[0]
    assert (best["session_id"], best["seq"], best["kind"]) == (LOGIN, 3, "text")  # "redirect", "loop", "cookie"
    assert best["prompt"]["seq"] == 0 and best["prompt"]["text"].startswith("Why does the login page")
    assert best["reply"] is None  # the next reply comes after the next prompt: another exchange
    assert "«redirect»" in best["text"] and "«loop»s" in best["text"]
    # the position opens that very message in get_transcript
    tools = Tools(cfg)
    assert best["offset"] == 1 and best["prompt"]["offset"] == 0
    assert "wrong domain" in tools.get_transcript(LOGIN, offset=best["offset"], limit=1)
    # the prompt shown with the first hit is not shown again as a hit of its own
    assert (LOGIN, 0) not in {(h["session_id"], h["seq"]) for h in hits}


def test_every_word_comes_first_then_any_word(archive):
    conn, _ = archive
    hits = search_messages(conn, "cookie domain config")
    assert [(h["seq"], h["match"]) for h in hits][:2] == [(5, "all"), (3, "any")]
    assert hits[0]["prompt"]["text"] == "ok, go with that"
    assert len(search_messages(conn, "cookie domain config", limit=1)) == 1


def test_a_tool_call_hit_opens_with_tools_and_the_reply_after_it(archive):
    conn, cfg = archive
    [hit] = [h for h in search_messages(conn, "src/auth/session.py") if h["seq"] == 1]
    assert hit["kind"] == "tool_use" and hit["include_tools"] and hit["offset"] == 1
    assert hit["reply"]["seq"] == 3 and hit["reply"]["offset"] == 1  # without tools, the reply is the 2nd message
    assert "Read: src/auth/session.py" in Tools(cfg).get_transcript(LOGIN, offset=1, limit=1, include_tools=True)


def test_a_chinese_question_without_spaces_and_the_agent_filter(archive):
    conn, _ = archive
    hits = search_messages(conn, "用户登录接口的缓存过期时间是多少？")
    assert hits[0]["session_id"] == CACHE and hits[0]["seq"] == 1 and hits[0]["prompt"]["seq"] == 0
    assert {h["session_id"] for h in search_messages(conn, "login cookie 用户登录", agent="codex")} == {CACHE}
    assert search_messages(conn, "login cookie", agent="codex") == []


def test_fts_syntax_in_a_query_is_just_text(archive):
    conn, _ = archive
    for q in ['login" OR NEAR(x', "cookie*", "-redirect", "AND OR NOT", '"', "a:b"]:
        assert isinstance(search_messages(conn, q), list)
    assert search_messages(conn, "   ") == []


def test_mcp_reply_shows_positions_and_the_exchange(archive):
    conn, cfg = archive
    reply = Tools(cfg).search_sessions("How did the redirect loop happen with the cookie?")
    lines = reply.splitlines()
    assert lines[0].endswith(" message(s) matching 'How did the redirect loop happen with the cookie?':")
    assert lines[1] == "No message has every word; these have some of them, best first."
    assert f"`{LOGIN[:8]}`" in reply and "   USER @0: Why does the login page keep redirecting?" in reply
    assert "   ▶ CLAUDE @1: «The» session «cookie» is set" in reply
    assert "get_transcript(session_id, offset=N)" in lines[-1]
    tool = Tools(cfg).search_sessions("src/auth/session.py cookie domain")
    assert "▶ TOOL @1 (include_tools): Read: «src/auth/session.py»" in tool
    assert Tools(cfg).search_sessions("zzqx").startswith("No sessions matched 'zzqx'.")
