"""search_sessions (the CLI's `interlatch search`) ranks sessions on the word index, scoring each session by its best
message as search_messages scores messages, and falls back to the trigram index when the word index finds nothing.
The dashboard's session filter keeps every word as typed (matching_sessions)."""

from interlatch.application.search import matching_sessions, search_sessions

from test_search_messages import CACHE, LOGIN, _session, archive  # noqa: F401  (archive is a fixture)

KEYS = {"session_id", "title", "project_name", "started_at", "outcome", "hits", "snippets", "score"}


def test_a_question_finds_its_session_with_its_best_messages(archive):  # noqa: F811
    conn, _ = archive
    question = "How did the redirect loop happen with the cookie?"
    found = search_sessions(conn, question, limit=5)
    assert found[0]["session_id"] == LOGIN and set(found[0]) == KEYS
    assert found[0]["hits"] >= 2 and found[0]["score"] > 0
    assert "«cookie»" in found[0]["snippets"][0]["text"] and found[0]["snippets"][0]["kind"] == "text"
    assert {"kind", "seq", "agent_id", "text"} == set(found[0]["snippets"][0])
    assert matching_sessions(conn, question) == []  # every word as typed ("How", "did") finds nothing
    assert [s["session_id"] for s in matching_sessions(conn, "cookie domain")] == [LOGIN]


def test_chinese_a_project_and_the_trigram_fallback(archive):  # noqa: F811
    conn, _ = archive
    assert search_sessions(conn, "用户登录的缓存")[0]["session_id"] == CACHE
    assert search_sessions(conn, "cookie", project="/nowhere") == []
    assert search_sessions(conn, "zzqx") == []
    hit = search_sessions(conn, "redirec")  # no word "redirec": the trigram index finds it inside "redirecting"
    assert [s["session_id"] for s in hit] == [LOGIN] and hit[0]["score"] == 0 and hit[0]["hits"] >= 1
    assert "«redirec»" in hit[0]["snippets"][0]["text"]


def test_limit(archive):  # noqa: F811
    conn, _ = archive
    assert len(search_sessions(conn, "cookie 用户", limit=1)) == 1
    assert {s["session_id"] for s in search_sessions(conn, "cookie 用户", limit=5)} == {LOGIN, CACHE}

