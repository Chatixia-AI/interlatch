"""search_sessions over MCP shows messages: ranked on the word index (stemmed words, CJK as 2-character pieces) by bm25
with the exchange around each message counting too, every word first, each with its position for get_transcript and
the exchange around it (the prompt before, the reply after); the trigram index when the word index finds nothing."""

from pathlib import Path

import pytest

from interlatch.application.search import query_groups, search_messages
from interlatch.core.sessions import Event, ParsedSession
from interlatch.interfaces.mcp import Tools
from interlatch.storage.fts import any_word_terms, fts_query, word_terms, words_queries, words_query, words_text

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
    assert hits and all(h["match"] in ("any", "exchange") for h in hits)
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
    assert "   ▶ CLAUDE @1: The session «cookie» is set" in reply  # question filler isn't highlighted
    assert "get_transcript(session_id, offset=N)" in lines[-1]
    tool = Tools(cfg).search_sessions("src/auth/session.py cookie domain")
    assert "▶ TOOL @1 (include_tools): Read: «src/auth/session.py»" in tool
    assert Tools(cfg).search_sessions("zzqx").startswith("No sessions matched 'zzqx'.")


def test_words_text_cuts_cjk_runs_into_bigrams_and_leaves_words_to_the_tokenizer():
    assert words_text("用Python写用户登录接口，ok") == " 用 Python 写用 用户 户登 登录 录接 接口 ，ok"
    assert words_text(None) == "" and words_text("plain words") == "plain words"


def test_word_terms_drop_question_filler_keep_identifiers_and_two_letter_words():
    assert word_terms("How did the redirect loop happen with the cookie?") == ["redirect", "loop", "happen", "cookie"]
    assert word_terms("fix src/auth/session.py") == ["fix", "src", "auth", "session", "py"]  # parts, not also a phrase
    assert word_terms("登录") == ["登录"] and word_terms("什么缓存") == ["么缓", "缓存"]  # 什么: filler
    assert word_terms("Qual é a configuração do CI?") == ["configuração", "CI"]
    groups = [{"text": w, "names": [w], "term": None} for w in ["what", "is", "it"]]
    assert words_query(groups) == '"what" OR "is" OR "it"'  # nothing but filler: kept
    nasty = [{"text": w, "names": [w], "term": None} for w in ['x"y"z', "NEAR(a", "col:val*"]]
    assert words_query(nasty, every=True) == '"NEAR" AND "col" AND "val"'  # FTS5 operators can't get through
    term = {"text": "单点登录", "names": ["单点登录", "SSO"], "term": {"term": "SSO"}}
    assert words_query([term]) == '"单点 点登 登录" OR "SSO"'  # a glossary name is one phrase


def test_latin_and_digit_words_stop_at_japanese_text():
    # \\w matches kana and kanji, so a word that starts with a letter or digit used to run on into the Japanese after it
    assert word_terms("md2pdfで変換したい") == ["md2pdf", "で変", "変換", "換し", "した", "たい"]
    assert word_terms("1週間前に話した") == ["1", "週間", "間前", "前に", "に話", "話し", "した"]
    assert word_terms("3月にリリース") == ["3", "月に", "にリ", "リリ", "リー", "ース", "リリース"]
    assert word_terms("v0.31です。") == ["v0", "31", "です"] and word_terms("３月に") == ["３", "月に"]  # fullwidth too
    assert any_word_terms("md2pdfで変換") == ["md2pdf", "で変換"] and any_word_terms("3月にリリース")[0] == "月にリ"
    # what has no Japanese in it is unchanged
    assert word_terms("How did the redirect loop happen with the cookie?") == ["redirect", "loop", "happen", "cookie"]
    assert any_word_terms("foo.bar a-b c# path/x v0.31 snake_case") == ["foo.bar", "a-b", "path/x", "v0.31", "snake_case"]
    assert any_word_terms("foo.bar、path/xを見て") == ["foo.bar", "path/x", "を見て"]  # Japanese punctuation ends an identifier
    # the index side was never glued: words_text spaces CJK runs out before the tokenizer sees them
    assert words_text("md2pdfで変換") == "md2pdf で変 変換 "


def test_japanese_pieces_with_kana_count_less_than_words_and_kanji(env):
    import interlatch.storage.fts as F
    from interlatch.ingestion.persistence import store_parsed
    from interlatch.storage.sqlite import connect

    def groups(q):
        return [{"text": w, "names": [w], "term": None} for w in q.split()]

    # a Japanese query is split by weight: words and kanji pieces count fully, pieces with kana in them half
    assert words_queries(groups("Kafkaを常駐させる")) == [(1.0, '"Kafka" OR "常駐"'),
                                                         (0.5, '"を常" OR "駐さ" OR "させ" OR "せる"')]
    # English and Chinese have no kana: one query, as before
    assert words_queries(groups("redirect loop")) == [(1.0, '"redirect" OR "loop"')]
    assert words_queries(groups("用户登录接口")) == [(1.0, words_query(groups("用户登录接口")))]
    # nothing but kana is kept, as one query (with the katakana word as one phrase: see the test below)
    assert words_queries(groups("コンシューマ")) == [(0.5, '"コン" OR "ンシ" OR "シュ" OR "ュー" OR "ーマ" OR '
                                                         '"コン ンシ シュ ュー ーマ"')]

    cfg = env["cfg"]
    conn = connect(cfg.db_path)
    ps = _session("dddd4444-0000-0000-0000-000000000004", [
        ("user", "prompt", "例を書いて"),
        ("assistant", "text", "常駐するKafkaの設定です"),
        ("user", "prompt", "天気はどう"),
        ("assistant", "text", "晴れです。"),
        ("user", "prompt", "README を直して"),
        ("assistant", "text", "コンシューマのことです"),
    ])
    store_parsed(conn, cfg, ps, claude_dir=Path(env["home"]), project_dir=None, transcript_path=Path(env["home"], ps.id),
                 archive_path=Path(env["home"], ps.id), files_sig="test", agent="claude")
    conn.commit()
    question = "Kafkaを常駐させるコンシューマの設定は？"
    # the message with Kafka, 常駐 and 設定 first, not the one that only shares the pieces of one katakana word
    assert search_messages(conn, question)[0]["seq"] == 1
    old = F.KANA_WEIGHT
    try:
        F.KANA_WEIGHT = 1.0  # every piece counting alike, the katakana word's five pieces won
        assert search_messages(conn, question)[0]["seq"] == 5
    finally:
        F.KANA_WEIGHT = old
    conn.close()


def test_a_katakana_word_is_also_looked_up_whole(env):
    import re

    import interlatch.storage.fts as F
    from interlatch.ingestion.persistence import store_parsed
    from interlatch.storage.sqlite import connect

    question = "プレースホルダーの件は？"
    assert word_terms(question) == ["プレ", "レー", "ース", "スホ", "ホル", "ルダ", "ダー", "ーの", "の件", "件は",
                                    "プレースホルダー"]
    assert word_terms("プレースホルダー名の置き換え")[-1] == "プレースホルダー"  # the katakana part of a longer run
    assert word_terms("ログ・アウト") == ["ログ", "グ・", "・ア", "アウ", "ウト", "アウト"]  # 3+ characters; ・ ends a word
    groups = [{"text": question, "names": [question], "term": None}]
    assert '"プレ レー ース スホ ホル ルダ ダー"' in words_queries(groups)[-1][1]  # as a phrase, weighted as kana

    cfg = env["cfg"]
    conn = connect(cfg.db_path)
    ps = _session("eeee5555-0000-0000-0000-000000000005", [
        ("user", "prompt", "例を書いて"),
        ("assistant", "text", "プレースホルダー。"),
        ("user", "prompt", "天気はどう"),
        ("assistant", "text", "晴れです。"),
        ("user", "prompt", "README を直して"),
        ("assistant", "text", "プレース、ホルダー、スホ。"),  # the same pieces, never the word
    ])
    store_parsed(conn, cfg, ps, claude_dir=Path(env["home"]), project_dir=None, transcript_path=Path(env["home"], ps.id),
                 archive_path=Path(env["home"], ps.id), files_sig="test", agent="claude")
    conn.commit()
    assert search_messages(conn, question)[0]["seq"] == 1
    old = F._KATAKANA_WORD
    try:
        F._KATAKANA_WORD = re.compile("(?!)")  # pieces only: a tie, the later message first
        assert search_messages(conn, question)[0]["seq"] == 5
    finally:
        F._KATAKANA_WORD = old
    conn.close()


def test_a_two_character_chinese_word_is_found(archive):
    conn, _ = archive
    hits = search_messages(conn, "缓存")  # too short for the trigram index
    assert hits and hits[0]["session_id"] == CACHE and hits[0]["match"] == "all"
    assert "«缓存»" in hits[0]["text"]


def test_stemming_finds_other_forms_of_a_word(archive):
    conn, _ = archive
    hits = search_messages(conn, "redirects looping")
    assert {h["seq"] for h in hits if h["session_id"] == LOGIN} >= {3}  # "redirect", "loops"


def test_a_terse_reply_ranks_on_its_exchange(env):
    from interlatch.ingestion.persistence import store_parsed
    from interlatch.storage.sqlite import connect

    cfg = env["cfg"]
    conn = connect(cfg.db_path)
    ps = _session("cccc3333-0000-0000-0000-000000000003", [
        ("user", "prompt", "Which queue should the billing worker read from?"),
        ("assistant", "text", "Two options: the Redis stream (simple) or the Kafka topic (replay). Which one?"),
        ("user", "prompt", "the first one, keep it simple"),
        ("assistant", "text", "Done."),
    ])
    store_parsed(conn, cfg, ps, claude_dir=Path(env["home"]), project_dir=None, transcript_path=Path(env["home"], ps.id),
                 archive_path=Path(env["home"], ps.id), files_sig="test", agent="claude")
    conn.commit()
    hits = search_messages(conn, "which queue for the billing worker, redis or kafka?", limit=8)
    shown = {(h["seq"], x) for h in hits for x in ("hit", "prompt", "reply") if (h if x == "hit" else h[x])}
    by_seq = {h["seq"]: h for h in hits}
    assert 2 in by_seq and by_seq[2]["match"] == "exchange"  # no word of its own: ranked on what it answers
    assert by_seq[2]["reply"]["text"] == "Done."
    assert shown
    import interlatch.application.search as S

    old = S.EXCHANGE_WEIGHT
    try:
        S.EXCHANGE_WEIGHT = 0
        assert 2 not in {h["seq"] for h in search_messages(conn, "which queue for the billing worker, redis or kafka?")}
    finally:
        S.EXCHANGE_WEIGHT = old
    conn.close()


def test_a_piece_of_a_word_falls_back_to_the_trigram_index(archive):
    conn, _ = archive
    hits = search_messages(conn, "redirec")  # no word "redirec": the trigram index finds it inside "redirecting"
    assert hits and hits[0]["session_id"] == LOGIN and hits[0]["match"] == "all"


def test_the_word_index_follows_inserts_deletes_and_edits(archive):
    from interlatch.storage.sqlite import index_pending_words

    conn, _ = archive

    def found(q):
        index_pending_words(conn)
        return {r[0] for r in conn.execute("SELECT rowid FROM events_words_fts WHERE events_words_fts MATCH ?", (q,))}

    rowid = conn.execute("SELECT id FROM events WHERE session_id = ? AND seq = 3", (LOGIN,)).fetchone()[0]
    assert rowid in found("cookie")
    conn.execute("UPDATE events SET text = 'nothing to see' WHERE id = ?", (rowid,))
    assert rowid not in found("cookie") and rowid in found("nothing")
    conn.execute("UPDATE events SET searchable = 0 WHERE id = ?", (rowid,))
    assert rowid not in found("nothing")
    conn.execute("DELETE FROM events WHERE session_id = ?", (CACHE,))
    assert not found("缓存")
    assert conn.execute("SELECT COUNT(*) FROM events_words_pending").fetchone()[0] == 0
    assert _vocab(conn) == _vocab_rebuilt(conn)


def _vocab(conn) -> dict:
    """The word index's terms and how many events have each (fts5vocab), to compare two indexes exactly."""
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.words_vocab USING fts5vocab(main, 'events_words_fts', 'row')")
    return {r[0]: r[1] for r in conn.execute("SELECT term, doc FROM temp.words_vocab")}


def _vocab_rebuilt(conn) -> dict:
    """_vocab of the word index rebuilt from scratch (the upgrade step), in a copy of the archive."""
    import sqlite3

    from interlatch.storage.migrations import index_event_words

    copy = sqlite3.connect(":memory:")
    conn.commit()
    conn.backup(copy)
    index_event_words(copy)
    return _vocab(copy)


def _plain(cfg):
    """A connection like the sqlite3 shell's, or an older Interlatch's: no interlatch function registered, no schema
    work, nothing of storage.sqlite.connect."""
    import sqlite3

    return sqlite3.connect(cfg.db_path, timeout=10)


def test_plain_sqlite3_can_write_events_and_interlatch_indexes_them_later(archive):
    from interlatch.storage.sqlite import connect

    conn, cfg = archive
    plain = _plain(cfg)
    plain.execute("INSERT INTO events(session_id, agent_id, seq, ts, role, kind, searchable, text) "
                  "VALUES (?, '', 6, '2026-12-01T10:00:06Z', 'user', 'prompt', 1, 'the flamingo deploy broke staging')",
                  (LOGIN,))
    plain.execute("UPDATE events SET text = 'cookie domain from the platypus config' WHERE session_id = ? AND seq = 5",
                  (LOGIN,))
    plain.execute("DELETE FROM events WHERE session_id = ?", (CACHE,))  # what an older Interlatch's forget does
    plain.commit()
    plain.close()
    assert conn.execute("SELECT COUNT(*) FROM events_words_pending").fetchone()[0] > 0
    hits = search_messages(conn, "flamingo staging")  # a long-lived connection catches up as it searches
    assert hits and hits[0]["seq"] == 6 and hits[0]["match"] == "all"
    assert search_messages(conn, "platypus")[0]["seq"] == 5
    assert not [h for h in search_messages(conn, "缓存") if h["session_id"] == CACHE]
    fresh = connect(cfg.db_path)  # and so does opening the archive
    assert fresh.execute("SELECT COUNT(*) FROM events_words_pending").fetchone()[0] == 0
    assert _vocab(fresh) == _vocab_rebuilt(fresh)
    fresh.close()


def test_writes_from_an_older_client_are_indexed_when_interlatch_opens_the_archive(archive):
    """An older Interlatch (schema 25) on an archive Interlatch has upgraded: it leaves the schema alone, has no
    interlatch function, and inserts, re-ingests and forgets sessions with plain SQL."""
    from interlatch.storage.sqlite import connect

    conn, cfg = archive
    conn.close()
    old = _plain(cfg)
    assert old.execute("PRAGMA user_version").fetchone()[0] >= 26
    old.execute("DELETE FROM events WHERE session_id = ?", (LOGIN,))  # re-ingest: out, then back in, edited
    old.executemany("INSERT INTO events(session_id, agent_id, seq, ts, role, kind, searchable, text) "
                    "VALUES (?, '', ?, '2026-12-01T10:00:00Z', 'user', ?, ?, ?)",
                    [(LOGIN, 0, "prompt", 1, "Why does the login page keep redirecting to the walrus?"),
                     (LOGIN, 1, "tool_result", 0, "not searchable: never indexed"),
                     (LOGIN, 2, "text", 1, "The walrus cookie is set on the wrong domain.")])
    old.execute("UPDATE events SET searchable = 1 WHERE session_id = ? AND seq = 1", (LOGIN,))
    old.execute("UPDATE events SET text = 'grown' WHERE session_id = ? AND seq = 1", (LOGIN,))
    old.commit()
    old.close()
    new = connect(cfg.db_path)
    try:
        assert new.execute("SELECT COUNT(*) FROM events_words_pending").fetchone()[0] == 0
        assert _vocab(new) == _vocab_rebuilt(new)
        walrus = search_messages(new, "walrus")
        assert [(h["seq"], h["prompt"]["seq"]) for h in walrus] == [(2, 0)]  # the prompt shows with its reply
        assert not [h for h in search_messages(new, "redirecting cookie session.py") if h["seq"] == 3]  # the old text
        new.execute("INSERT INTO events_words_fts(events_words_fts) VALUES ('integrity-check')")
    finally:
        new.close()


def test_a_read_only_connection_leaves_the_queue_to_the_next_writable_one(archive):
    from interlatch.storage.sqlite import connect, index_pending_words

    conn, cfg = archive
    plain = _plain(cfg)
    plain.execute("INSERT INTO events(session_id, agent_id, seq, ts, role, kind, searchable, text) "
                  "VALUES (?, '', 9, '2026-12-01T10:00:09Z', 'user', 'prompt', 1, 'axolotl')", (LOGIN,))
    plain.commit()
    plain.close()
    ro = connect(cfg.db_path, readonly=True)
    assert index_pending_words(ro) == 0 and not ro.in_transaction
    assert ro.execute("SELECT COUNT(*) FROM events_words_pending").fetchone()[0] == 1
    ro.close()
    assert index_pending_words(conn) == 1 and search_messages(conn, "axolotl")[0]["seq"] == 9


@pytest.mark.skipif(not __import__("shutil").which("sqlite3"), reason="no sqlite3 shell")
def test_the_sqlite3_shell_can_write_to_an_upgraded_archive(archive):
    import subprocess

    conn, cfg = archive
    conn.commit()
    sql = ("INSERT INTO events(session_id, agent_id, seq, ts, role, kind, searchable, text) VALUES "
           f"('{LOGIN}', '', 7, '2026-12-01T10:00:07Z', 'user', 'prompt', 1, 'quokka'); "
           f"UPDATE events SET text = 'quokka too' WHERE session_id = '{LOGIN}' AND seq = 4; "
           f"DELETE FROM events WHERE session_id = '{CACHE}';")
    done = subprocess.run(["sqlite3", str(cfg.db_path), sql], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert {h["seq"] for h in search_messages(conn, "quokka") if h["match"] == "all"} == {7, 4}
    assert not [h for h in search_messages(conn, "缓存") if h["session_id"] == CACHE]


def test_portuguese_text_is_stemmed_so_other_forms_of_a_word_match(env):
    from interlatch.ingestion.persistence import store_parsed
    from interlatch.storage.fts import is_portuguese, stem_pt
    from interlatch.storage.sqlite import connect

    assert is_portuguese("Por que o painel não mostrava todos os modos?")
    assert not is_portuguese("Why does the panel not show every mode?") and not is_portuguese("")
    assert stem_pt("mostrava") == stem_pt("mostrando") == "mostr" and stem_pt("arquivos") == stem_pt("arquivo")
    assert stem_pt("opcoes") == stem_pt("opcao")
    assert words_text("Corrigido: o painel está mostrando as opções") == "corrig: o painel est mostr as opca"
    assert words_text("Fixed: the panel showing the options") == "Fixed: the panel showing the options"
    cfg = env["cfg"]
    conn = connect(cfg.db_path)
    ps = _session("dddd4444-0000-0000-0000-000000000004", [
        ("user", "prompt", "No painel só aparecem 3 modos, deviam aparecer todos"),
        ("assistant", "text", "Corrigido: o painel está mostrando as cinco opções de execução agora."),
        ("assistant", "text", "The panel now lists every execution option."),
    ])
    store_parsed(conn, cfg, ps, claude_dir=Path(env["home"]), project_dir=None, transcript_path=Path(env["home"], ps.id),
                 archive_path=Path(env["home"], ps.id), files_sig="test", agent="claude")
    conn.commit()
    groups = query_groups(conn, "por que o painel não mostrava as opções?")
    assert words_query(groups, every=True) == '"painel" AND "nao" AND ("mostrava" OR "mostr") AND ("opções" OR "opca")'
    hits = search_messages(conn, "por que o painel mostrava as opções de execução?")
    assert hits[0]["seq"] == 1 and hits[0]["match"] == "all"  # "mostrando", "opções": the same stems
    assert 2 in {h["seq"] for h in search_messages(conn, "o painel lista as opções de execution?")}  # English too
    conn.close()


def test_an_older_archive_gets_its_transcripts_into_the_word_index(archive):
    from interlatch.storage.migrations import init_schema

    conn, _ = archive
    n = conn.execute("SELECT COUNT(*) FROM events WHERE searchable = 1").fetchone()[0]
    conn.execute("INSERT INTO events_words_fts(events_words_fts) VALUES ('delete-all')")  # as before the index existed
    conn.execute("DELETE FROM migrations WHERE name = 'index-event-words'")
    conn.commit()

    def indexed():
        return conn.execute("SELECT COUNT(*) FROM events_words_fts WHERE events_words_fts MATCH ?",
                            ('"cookie" OR "缓存" OR "src" OR "the" OR "ok"',)).fetchone()[0]

    assert indexed() == 0
    init_schema(conn)
    assert indexed() == n and search_messages(conn, "缓存")[0]["match"] == "all"
