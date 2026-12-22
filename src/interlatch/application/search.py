"""Full-text search over transcripts and knowledge (FTS5 trigram, with LIKE for very short terms). With `glossary`,
words that name a glossary term also find the term's other names."""

from __future__ import annotations

import re
import sqlite3

from ..storage.fts import fts_query, short_terms
from ..knowledge.ladder import STAGE_ORDER_SQL, confirmations
from ..core.util import loads


def query_terms(query: str) -> list[str]:
    return [t.strip('"') for t in re.findall(r'"[^"]+"|\S+', query.strip()) if t.strip('"')]


TERM_WORDS = 5  # the most words a glossary name in a query is looked up as


def query_groups(conn: sqlite3.Connection, query: str, *, glossary: bool = False) -> list[dict]:
    """The query as groups that must all match, each a list of names any one of which will do: a word or quoted phrase,
    or with `glossary` the longest run of words (up to TERM_WORDS) that names a glossary term by its name or an alias,
    which then also finds the term's name and the aliases sessions used ("single sign-on" finds "SSO"). Each group:
    {"text": as typed, "names": [...], "term": the glossary term or None}. Names under 3 characters can't be looked up
    in the trigram index: a word that short stays on its own, a shorter other name is left out."""
    words = query_terms(query)
    if not glossary or not words:
        return [{"text": w, "names": [w], "term": None} for w in words]
    from ..knowledge.glossary import norm, search_names

    names = search_names(conn)
    groups, i = [], 0
    while i < len(words):
        for j in range(min(len(words), i + TERM_WORDS), i, -1):
            text = " ".join(words[i:j])
            entry = names.get(norm(text)) if len(text) >= 3 else None
            if entry:
                found = {norm(text): text}
                for n in entry["names"]:
                    if len(n) >= 3:
                        found.setdefault(norm(n), n)
                groups.append({"text": text, "names": list(found.values()), "term": entry})
                i = j
                break
        else:
            groups.append({"text": words[i], "names": [words[i]], "term": None})
            i += 1
    return groups


def added_names(groups: list[dict]) -> list[str]:
    """The names the glossary added to a query."""
    return [n for g in groups for n in g["names"][1:]]


def _like_groups(column: str, groups: list[dict]) -> tuple[str, list]:
    """Every group in `column`, any of its names."""
    return (" AND ".join("(" + " OR ".join(f"{column} LIKE ?" for _ in g["names"]) + ")" for g in groups),
            [f"%{n}%" for g in groups for n in g["names"]])


def make_snippet(text: str, terms: list[str], width: int = 180) -> str:
    """Window of `text` around the first matching term, with matches wrapped in «»."""
    if not text:
        return ""
    flat = re.sub(r"\s+", " ", text)
    lower = flat.lower()
    pos = min((i for i in (lower.find(t.lower()) for t in terms) if i >= 0), default=0)
    start = max(0, pos - width // 3)
    end = min(len(flat), start + width)
    snippet = ("…" if start else "") + flat[start:end] + ("…" if end < len(flat) else "")
    for t in sorted(terms, key=len, reverse=True):
        snippet = re.sub(re.escape(t), lambda m: f"«{m.group(0)}»", snippet, flags=re.I)
    return snippet


def _like_clause(column: str, terms: list[str]) -> tuple[str, list]:
    return " AND ".join(f"{column} LIKE ?" for _ in terms), [f"%{t}%" for t in terms]


def _matching_events(groups: list[dict], columns: str, ranked: bool, any_word: bool = False) -> tuple[str, list, list]:
    """SELECT over the events matching `groups` (FTS5 trigram, LIKE for short terms): sql, params, extra where clauses.
    `any_word`: any one word will do (storage.fts.fts_query); the words too short for the index are then left out,
    unless nothing else is left to look for."""
    fts = fts_query(groups, any_word=any_word)
    short = [] if fts and any_word else short_terms(groups)
    where, params = [], []
    if fts:
        sql = (f"SELECT {columns}{', bm25(events_fts) AS rank' if ranked else ''} "
               "FROM events_fts JOIN events e ON e.id = events_fts.rowid WHERE events_fts MATCH ?")
        params.append(fts)
    else:
        sql = f"SELECT {columns}{', 0 AS rank' if ranked else ''} FROM events e WHERE e.searchable = 1"
    if short:
        clause, p = _like_clause("e.text", short)
        where.append(clause)
        params += p
    return sql, params, where


def search_events(conn: sqlite3.Connection, query: str, *, project: str | None = None, session_id: str | None = None,
                  kinds: list[str] | None = None, limit: int = 50, glossary: bool = False,
                  groups: list[dict] | None = None, any_word: bool = False, agent: str | None = None,
                  width: int = 180, full_text: bool = False) -> list[dict]:
    """Matching events, best bm25 first. `any_word`: see _matching_events. `agent`: only that agent's sessions.
    `width`: snippet length. `full_text`: keep each event's whole text too, as `text`."""
    groups = groups if groups is not None else query_groups(conn, query, glossary=glossary)
    terms = [n for g in groups for n in g["names"]]
    if not terms:
        return []
    sql, params, where = _matching_events(groups, "e.id, e.session_id, e.agent_id, e.seq, e.ts, e.kind, e.tool_name, e.text",
                                          True, any_word)
    if session_id:
        where.append("e.session_id = ?")
        params.append(session_id)
    if kinds:
        where.append(f"e.kind IN ({','.join('?' * len(kinds))})")
        params += kinds
    if project:
        where.append("e.session_id IN (SELECT id FROM sessions WHERE project_path = ? OR project_name = ?)")
        params += [project, project]
    if agent:
        where.append("e.session_id IN (SELECT id FROM sessions WHERE COALESCE(NULLIF(agent, ''), 'claude') = ?)")
        params.append(agent)
    if where:
        sql += " AND " + " AND ".join(where)
    sql += " ORDER BY rank, e.ts DESC LIMIT ?"
    params.append(limit)
    try:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    except sqlite3.OperationalError:
        return []
    if not rows:
        return []
    meta = {r["id"]: dict(r) for r in conn.execute(
        f"SELECT id, title, project_name, project_path, started_at, outcome FROM sessions WHERE id IN "
        f"({','.join('?' * len({r['session_id'] for r in rows}))})", list({r["session_id"] for r in rows}))}
    for r in rows:
        r["snippet"] = make_snippet((r["text"] if full_text else r.pop("text")) or "", terms, width)
        s = meta.get(r["session_id"], {})
        r.update({"title": s.get("title"), "project_name": s.get("project_name"), "started_at": s.get("started_at"),
                  "outcome": s.get("outcome")})
    return rows


def summary_matches(conn: sqlite3.Connection, groups: list[dict], *, project: str | None = None,
                    agent: str | None = None, limit: int = 200) -> list[dict]:
    """Sessions whose title, summary, tags or first prompt hold every group (substring match), newest first."""
    clause, params = _like_groups("(COALESCE(title,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(tags_json,'') || ' ' || COALESCE(first_prompt,''))", groups)
    sql = f"SELECT id, title, project_name, started_at, outcome, summary, agent FROM sessions WHERE {clause}"
    if project:
        sql += " AND (project_path = ? OR project_name = ?)"
        params += [project, project]
    if agent:
        sql += " AND COALESCE(NULLIF(agent, ''), 'claude') = ?"
        params.append(agent)
    return [dict(r) for r in conn.execute(sql + " ORDER BY started_at DESC LIMIT ?", [*params, limit]).fetchall()]


def matching_sessions(conn: sqlite3.Connection, query: str, *, project: str | None = None, limit: int = 10,
                      glossary: bool = False) -> list[dict]:
    """Sessions with every word of the query in their transcript (trigram index) or their title/summary/tags, by how
    many matches (a title/summary match counts 5): the dashboard's session filter. search_sessions ranks instead."""
    groups = query_groups(conn, query, glossary=glossary)
    terms = [n for g in groups for n in g["names"]]
    if not terms:
        return []
    hits = search_events(conn, query, project=project, limit=400, groups=groups)
    by_session: dict[str, dict] = {}
    for h in hits:
        s = by_session.setdefault(h["session_id"], {
            "session_id": h["session_id"], "title": h["title"], "project_name": h["project_name"],
            "started_at": h["started_at"], "outcome": h["outcome"], "hits": 0, "snippets": [], "score": 0.0,
        })
        s["hits"] += 1
        s["score"] += 1.0
        if len(s["snippets"]) < 3:
            s["snippets"].append({"kind": h["kind"], "seq": h["seq"], "agent_id": h["agent_id"], "text": h["snippet"]})
    for r in summary_matches(conn, groups, project=project):
        s = by_session.setdefault(r["id"], {
            "session_id": r["id"], "title": r["title"], "project_name": r["project_name"], "started_at": r["started_at"],
            "outcome": r["outcome"], "hits": 0, "snippets": [], "score": 0.0,
        })
        s["score"] += 5.0
        if r["summary"] and len(s["snippets"]) < 3:
            s["snippets"].insert(0, {"kind": "summary", "seq": None, "agent_id": "", "text": make_snippet(r["summary"], terms)})
    ranked = sorted(by_session.values(), key=lambda s: (s["score"], s["started_at"] or ""), reverse=True)
    return ranked[:limit]


TRANSCRIPT_KINDS = ("prompt", "text", "command", "interrupt", "compact")  # what get_transcript shows by default
TOOL_KINDS = ("tool_use", "tool_result")  # what it adds with include_tools
HIT_CHARS, PROMPT_CHARS, REPLY_CHARS = 400, 300, 400  # how much of a hit, its prompt and the reply after it to show


def highlight(text: str, terms: list[str]) -> str:
    """`text` with every match of `terms` wrapped in «», overlapping matches as one."""
    spans = sorted((m.start(), m.end()) for t in terms if t for m in re.finditer(re.escape(t), text, flags=re.I))
    merged: list[list[int]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out, last = [], 0
    for a, b in merged:
        out += [text[last:a], "«", text[a:b], "»"]
        last = b
    return "".join(out) + text[last:]


def message_window(text: str, terms: list[str], width: int = HIT_CHARS) -> str:
    """Up to `width` characters of `text` (whitespace flattened) around its first match, matches highlighted."""
    flat = re.sub(r"\s+", " ", text or "").strip()
    lower = flat.lower()
    pos = min((i for i in (lower.find(t.lower()) for t in terms if t) if i >= 0), default=0)
    start = max(0, min(pos - width // 3, len(flat) - width))
    end = min(len(flat), start + width)
    return ("…" if start else "") + highlight(flat[start:end], terms) + ("…" if end < len(flat) else "")


def _head(text: str, width: int) -> str:
    flat = re.sub(r"\s+", " ", text or "").strip()
    return flat if len(flat) <= width else flat[:width - 1] + "…"


# How much the messages either side of a message count towards its own score (search_messages): picked from 0, .25,
# .5, .75 and 1 on a fixed 30% of huggingface/recall-eval's questions, kept below the message's own text.
EXCHANGE_WEIGHT = 0.75
WORD_POOL = 25  # best matches per hit asked for whose exchange is scored (with the turns either side of them)
WORD_SCORED = 50000  # the most matches scored per query: a turn beyond them adds nothing to its neighbours
EVERY_WORD_FIRST = True  # messages with every word of the query rank before the rest
CONVERSATION = ("prompt", "text")  # the turns of the conversation, what a message's exchange is made of


def _word_matches(conn: sqlite3.Connection, query: str, *, project: str | None, agent: str | None,
                  limit: int) -> list[tuple[int, float]]:
    """(event id, score) of the events matching a word-index query, best first; the score is FTS5 bm25 turned
    positive."""
    sql = ("SELECT e.id, -bm25(events_words_fts) AS score FROM events_words_fts JOIN events e ON e.id = events_words_fts.rowid "
           "WHERE events_words_fts MATCH ?")
    params: list = [query]
    if project:
        sql += " AND e.session_id IN (SELECT id FROM sessions WHERE project_path = ? OR project_name = ?)"
        params += [project, project]
    if agent:
        sql += " AND e.session_id IN (SELECT id FROM sessions WHERE COALESCE(NULLIF(agent, ''), 'claude') = ?)"
        params.append(agent)
    sql += " ORDER BY score DESC LIMIT ?"
    params.append(limit)
    try:
        return [(r[0], r[1]) for r in conn.execute(sql, params).fetchall()]
    except sqlite3.OperationalError:  # an archive without the word index, or a query FTS5 refuses
        return []


def _ranked_by_exchange(conn: sqlite3.Connection, groups: list[dict], *, project: str | None, agent: str | None,
                        limit: int, weight: float) -> list[tuple[int, str]]:
    """(event id, match) of _scored_by_exchange, best first."""
    return [(i, m) for i, m, *_ in _scored_by_exchange(conn, groups, project=project, agent=agent, limit=limit,
                                                        weight=weight)]


def _scored_by_exchange(conn: sqlite3.Connection, groups: list[dict], *, project: str | None, agent: str | None,
                        limit: int, weight: float) -> list[tuple[int, str, float, str, float]]:
    """(event id, match, score, session id, its own bm25) of the messages that best match on the word index, best first, each scored with its
    exchange: its own bm25 plus `weight` times that of the conversation turns either side of it (for an agent
    message, the prompt or reply before it and the one after; for a prompt, the agent message it answers and the reply
    to it). So "yes, do that" ranks on what it agreed to. Messages with every word come first ("all"), then those with
    any ("any"), then those only their exchange matches ("exchange"). [] when the word index finds nothing."""
    from ..storage.fts import words_queries, words_query, words_terms_of

    n_terms = len(words_terms_of(groups))
    if not n_terms:
        return []
    queries, allq = words_queries(groups), words_query(groups, every=True)
    if len(queries) == 1:  # one weight: scaling every score alike leaves the order as it is
        scored = dict(_word_matches(conn, queries[0][1], project=project, agent=agent, limit=WORD_SCORED))  # best first
    else:  # kana pieces count less (storage.fts.term_weight): bm25 sums over terms, so add each weight's share
        total: dict[int, float] = {}
        for w, q in queries:
            for i, s in _word_matches(conn, q, project=project, agent=agent, limit=WORD_SCORED):
                total[i] = total.get(i, 0.0) + w * s
        scored = dict(sorted(total.items(), key=lambda x: -x[1])[:WORD_SCORED])
    if not scored:
        return []
    pool = list(scored)[:max(limit, 1) * WORD_POOL]
    every = set(scored)  # one term: every match has every word
    if n_terms > 1:
        every = {i for i, _ in _word_matches(conn, allq, project=project, agent=agent, limit=len(pool))}
    meta: dict[int, tuple] = {}

    def load(ids):
        ids = [i for i in ids if i not in meta]
        for k in range(0, len(ids), 500):
            chunk = ids[k:k + 500]
            for r in conn.execute(f"SELECT id, session_id, agent_id, seq FROM events WHERE id IN ({','.join('?' * len(chunk))})",
                                  chunk):
                meta[r[0]] = (r[1], r[2], r[3])

    turn_sql = {before: f"SELECT id FROM events WHERE session_id = ? AND agent_id = ? AND seq {'<' if before else '>'} ? "
                f"AND kind IN ({','.join('?' * len(CONVERSATION))}) ORDER BY seq {'DESC' if before else 'ASC'} LIMIT 1"
                for before in (True, False)}
    sides: dict[int, list[int]] = {}

    def side(i):
        if i not in sides:
            sid, aid, seq = meta[i]
            sides[i] = [r[0] for b in (True, False) for r in conn.execute(turn_sql[b], [sid, aid, seq, *CONVERSATION])]
        return sides[i]

    candidates = set(pool) | every
    load(candidates)
    if weight:
        for i in list(candidates):
            candidates.update(side(i))  # the turns either side of a match can rank on it
        load(candidates)
    score = {i: scored.get(i, 0.0) + (weight * sum(scored.get(j, 0.0) for j in side(i)) if weight else 0.0)
             for i in candidates if i in meta}
    score = {i: v for i, v in score.items() if v > 0}

    def match(i):
        return "all" if i in every else "any" if i in scored else "exchange"

    tier = {"all": 0 if EVERY_WORD_FIRST else 1, "any": 1, "exchange": 1}
    return [(i, match(i), score[i], meta[i][0], scored.get(i, 0.0))
            for i in sorted(score, key=lambda i: (tier[match(i)], -score[i], -meta[i][2]))]


def _shown_terms(groups: list[dict]) -> list[str]:
    """What a search result highlights: glossary names, and the words looked up (question filler, and words under 3
    letters, would light up everywhere), CJK as the pieces the indexes look up; the names as typed if nothing is left."""
    from ..storage.fts import STOPWORDS, any_word_terms, word_terms

    looked = [t for g in groups if not g["term"] for t in word_terms(g["text"]) + any_word_terms(g["text"])
              if " " not in t and t.lower() not in STOPWORDS and (len(t) >= 3 or not t.isascii())]
    return list(dict.fromkeys([n for g in groups if g["term"] for n in g["names"]] + looked)) or \
        [n for g in groups for n in g["names"]]


def search_messages(conn: sqlite3.Connection, query: str, *, project: str | None = None, agent: str | None = None,
                    limit: int = 8, glossary: bool = False) -> list[dict]:
    """The transcript messages that best match the query, best first, each with the exchange around it.

    Ranked on the word index (events_words_fts: words stemmed, Chinese/Japanese as 2-character pieces) by FTS5 bm25
    (Japanese pieces with kana in them counting storage.fts.KANA_WEIGHT as much), each message with the turns either
    side of it counting EXCHANGE_WEIGHT as much (_ranked_by_exchange): messages with every word first, then any word,
    then those only their exchange matches. When the word index finds nothing (a piece of a word, an archive not yet
    indexed), the trigram index's matches instead: every word, then any word.
    Each hit: session_id, title, project_name, started_at, outcome, agent, seq, agent_id, kind, tool_name, `match`
    ("all", "any" or "exchange"), `text` (a window of the message around the match), `offset` (where get_transcript
    opens on it; with `include_tools` for a tool call or result; None in a subagent's transcript), and `prompt` /
    `reply`: the user's prompt before the message and the agent's next reply after it, before the next prompt (each
    seq, offset, text, or None). A message already shown as another hit's prompt or reply is not shown again as a hit."""
    groups = query_groups(conn, query, glossary=glossary)
    if not any(g["names"] for g in groups):
        return []
    from ..storage.sqlite import index_pending_words

    index_pending_words(conn)  # what an older Interlatch or plain sqlite3 wrote since (a long-lived MCP connection)
    shown_terms = _shown_terms(groups)
    hits: list[dict] = []
    shown: set[tuple] = set()

    def neighbour(sid: str, agent_id: str, kind: str, seq: int, before: bool, stop: int | None = None):
        sql = (f"SELECT seq, text FROM events WHERE session_id = ? AND agent_id = ? AND kind = ? AND seq {'<' if before else '>'} ?"
               + ("" if stop is None else " AND seq < ?") + f" ORDER BY seq {'DESC' if before else 'ASC'} LIMIT 1")
        return conn.execute(sql, [sid, agent_id, kind, seq, *([] if stop is None else [stop])]).fetchone()

    def offset(sid: str, agent_id: str, seq: int, tools: bool) -> int | None:
        if agent_id:
            return None
        kinds = TRANSCRIPT_KINDS + (TOOL_KINDS if tools else ())
        return conn.execute(f"SELECT COUNT(*) FROM events WHERE session_id = ? AND agent_id = '' AND seq < ? AND kind IN "
                            f"({','.join('?' * len(kinds))})", [sid, seq, *kinds]).fetchone()[0]

    def add(r: dict, match: str) -> None:
        sid, aid, seq = r["session_id"], r["agent_id"], r["seq"]
        if (sid, aid, seq) in shown:
            return
        prompt = None if r["kind"] == "prompt" else neighbour(sid, aid, "prompt", seq, True)
        nxt = neighbour(sid, aid, "prompt", seq, False)
        reply = neighbour(sid, aid, "text", seq, False, nxt["seq"] if nxt else None)
        hits.append({
            "session_id": sid, "title": r["title"], "project_name": r["project_name"], "started_at": r["started_at"],
            "outcome": r["outcome"], "seq": seq, "agent_id": aid, "kind": r["kind"], "tool_name": r["tool_name"],
            "match": match, "text": message_window(r["text"] or "", shown_terms),
            "offset": offset(sid, aid, seq, r["kind"] in TOOL_KINDS), "include_tools": r["kind"] in TOOL_KINDS,
            "prompt": prompt and {"seq": prompt["seq"], "offset": offset(sid, aid, prompt["seq"], False),
                                  "text": _head(prompt["text"], PROMPT_CHARS), "repeat": (sid, aid, prompt["seq"]) in shown},
            "reply": reply and {"seq": reply["seq"], "offset": offset(sid, aid, reply["seq"], False),
                                "text": _head(reply["text"], REPLY_CHARS), "repeat": (sid, aid, reply["seq"]) in shown},
        })
        shown.update((sid, aid, x) for x in (seq, prompt and prompt["seq"], reply and reply["seq"]) if x is not None)

    ranked = _ranked_by_exchange(conn, groups, project=project, agent=agent, limit=limit, weight=EXCHANGE_WEIGHT)
    if ranked:
        cols = "e.id, e.session_id, e.agent_id, e.seq, e.kind, e.tool_name, e.text, s.title, s.project_name, s.started_at, s.outcome"
        for k in range(0, len(ranked), 50):
            if len(hits) >= limit:
                break
            chunk = ranked[k:k + 50]
            rows = {r["id"]: dict(r) for r in conn.execute(
                f"SELECT {cols} FROM events e LEFT JOIN sessions s ON s.id = e.session_id WHERE e.id IN "
                f"({','.join('?' * len(chunk))})", [i for i, _ in chunk])}
            for i, match in chunk:
                if len(hits) >= limit:
                    break
                if i in rows:
                    add(rows[i], match)
    else:  # nothing on the word index: the trigram index, every word then any word
        pool = max(limit, 1) * 5  # events read per pass: several can collapse into one shown exchange
        read: set[int] = set()
        for any_word in (False, True):
            if len(hits) >= limit:
                break
            for r in search_events(conn, query, project=project, agent=agent, limit=pool, groups=groups,
                                   any_word=any_word, full_text=True):
                if len(hits) >= limit:
                    break
                if r["id"] not in read:
                    read.add(r["id"])
                    add(r, "any" if any_word else "all")
    if hits:
        ids = list({h["session_id"] for h in hits})
        agents = dict(conn.execute(f"SELECT id, agent FROM sessions WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall())
        for h in hits:
            h["agent"] = agents.get(h["session_id"])
    return hits


# How much a session's next best messages count towards its score (search_sessions): its best message's score (with
# its exchange) plus SESSION_WEIGHT times the bm25 of its next SESSION_DEPTH - 1 best messages, so a session that
# keeps coming back to the question beats one with a single good line (qenlo-memory's session aggregation). Picked on
# a fixed half of English LongMemEval-S: level with the best message alone on R_all@5 there, ahead on R_all@10 and
# NDCG@10; 0.1 was level, and 0.5 or the plain bm25 of the best three (qenlo's own form) did worse.
SESSION_WEIGHT = 0.25
SESSION_DEPTH = 3


def _session_row(conn: sqlite3.Connection, sid: str) -> dict:
    r = conn.execute("SELECT title, project_name, started_at, outcome FROM sessions WHERE id = ?", [sid]).fetchone()
    r = dict(r) if r else {}
    return {"session_id": sid, "title": r.get("title"), "project_name": r.get("project_name"),
            "started_at": r.get("started_at"), "outcome": r.get("outcome"), "hits": 0, "snippets": [], "score": 0.0}


def search_sessions(conn: sqlite3.Connection, query: str, *, project: str | None = None, limit: int = 10,
                    glossary: bool = False) -> list[dict]:
    """Sessions that best match the query, best first (the CLI's search; the MCP tool search_sessions shows messages:
    search_messages). Sessions whose title or summary hold every word come first; then sessions ranked on the word
    index (_scored_by_exchange, as search_messages scores messages) by their best message plus SESSION_WEIGHT times
    their next best ones. When the word index finds nothing, sessions the trigram index finds: every word, then any
    word. Each: session_id, title, project_name, started_at, outcome, `hits` (matching messages found), up to 3
    `snippets` ({kind, seq, agent_id, text}: a summary, then its best messages) and `scorescore`."""
    from ..storage.sqlite import index_pending_words

    groups = query_groups(conn, query, glossary=glossary)
    if not any(g["names"] for g in groups):
        return []
    index_pending_words(conn)
    terms = _shown_terms(groups)
    best: dict[str, float] = {}
    own: dict[str, list[float]] = {}
    top: dict[str, list[int]] = {}
    for i, _, score, sid, mine in _scored_by_exchange(conn, groups, project=project, agent=None, limit=limit,
                                                      weight=EXCHANGE_WEIGHT):
        best[sid] = max(best.get(sid, 0.0), score)
        if mine > 0:
            own.setdefault(sid, []).append(mine)
        top.setdefault(sid, []).append(i)  # best first: _scored_by_exchange's order

    def total(sid: str) -> float:
        rest = sorted(own.get(sid, []), reverse=True)[1:SESSION_DEPTH]
        return best[sid] + SESSION_WEIGHT * sum(rest)

    order = sorted(best, key=lambda sid: -total(sid))
    named = {r["id"]: r for r in summary_matches(conn, groups, project=project)}
    order = [sid for sid in order if sid in named] + [sid for sid in named if sid not in best] + \
        [sid for sid in order if sid not in named]
    found: dict[str, list[dict]] = {}
    if not best:  # nothing on the word index (a piece of a word, an archive not yet indexed): the trigram index
        for any_word in (False, True):
            for r in search_events(conn, query, project=project, limit=max(limit, 1) * 20, groups=groups,
                                   any_word=any_word):
                found.setdefault(r["session_id"], []).append(r)
            order += [sid for sid in found if sid not in order]
            if len(order) >= limit:
                break
    out = []
    for sid in order[:limit]:
        s = _session_row(conn, sid)
        s["score"] = round(total(sid), 4) if sid in best else 0.0
        if sid in named:
            r = named[sid]
            if r["summary"]:
                s["snippets"].append({"kind": "summary", "seq": None, "agent_id": "", "text": make_snippet(r["summary"], terms)})
        if sid in top:
            s["hits"] = len(top[sid])
            ids = top[sid][:3 - len(s["snippets"])]
            rows = {r["id"]: r for r in conn.execute(
                f"SELECT id, kind, seq, agent_id, text FROM events WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
            s["snippets"] += [{"kind": rows[i]["kind"], "seq": rows[i]["seq"], "agent_id": rows[i]["agent_id"],
                               "text": make_snippet(rows[i]["text"] or "", terms)} for i in ids if i in rows]
        elif sid in found:
            s["hits"] = len(found[sid])
            s["snippets"] += [{"kind": h["kind"], "seq": h["seq"], "agent_id": h["agent_id"], "text": h["snippet"]}
                              for h in found[sid][:3 - len(s["snippets"])]]
        out.append(s)
    return out


def search_knowledge(conn: sqlite3.Connection, query: str | None = None, *, project: str | None = None,
                     kind: str | None = None, include_inactive: bool = False, limit: int = 30,
                     sessions: tuple[str, list] | None = None, source: str | None = None,
                     cases: bool = False, lessons: bool = False, offset: int = 0, glossary: bool = False) -> list[dict]:
    """`sessions`: (SQL on the sessions table, its params) to keep the lessons of those sessions only. `source`: only
    items from there ('analysis', 'memory', 'team'), filtered before the limit. `cases`: only the ones with a case
    file (analysis.session.case_of). `lessons`: only the kinds a lesson is made of (learning.PRACTICE_SQL).
    `glossary`: see query_groups; lessons about a name the query holds come first (knowledge/links.py)."""
    where, params, first, first_params = [], [], "", []
    if query and query.strip():
        groups = query_groups(conn, query, glossary=glossary)
        if glossary:
            from ..knowledge.glossary import norm

            names = sorted({n for g in groups for n in g["names"]} | {g["term"]["term"] for g in groups if g["term"]})
            keys = sorted({norm(n) for n in names if norm(n)})
            first = (f"(k.id IN (SELECT knowledge_id FROM knowledge_links WHERE place = 'title' AND (norm IN "
                     f"({','.join('?' * len(keys))}) OR target IN ({','.join('?' * len(names))})))) DESC, ")
            first_params = [*keys, *names]
        fts = fts_query(groups)
        short = short_terms(groups)
        if fts:
            where.append("k.id IN (SELECT rowid FROM knowledge_fts WHERE knowledge_fts MATCH ?)")
            params.append(fts)
        if short:
            clause, p = _like_clause("(k.title || ' ' || COALESCE(k.body, ''))", short)
            where.append(clause)
            params += p
        if not fts and not short:
            return []
    if project:
        where.append("(k.project_path = ? OR k.project_name = ?)")
        params += [project, project]
    if kind:
        where.append("k.kind = ?")
        params.append(kind)
    if source:
        where.append("k.source = ?")
        params.append(source)
    if cases:
        from ..analysis.session import CASE_FILE_SQL

        where.append(CASE_FILE_SQL)
    if lessons:
        from ..knowledge.learning import PRACTICE_SQL

        where.append(PRACTICE_SQL)
    if sessions:
        where.append(f"k.session_id IN (SELECT id FROM sessions WHERE {sessions[0]})")
        params += sessions[1]
    if not include_inactive:
        where.append("k.status = 'active'")
    sql = "SELECT k.*, s.title AS session_title, s.started_at AS session_started FROM knowledge k LEFT JOIN sessions s ON s.id = k.session_id"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY {first}k.pinned DESC, {STAGE_ORDER_SQL}, COALESCE(s.started_at, k.created_at) DESC, k.id DESC LIMIT ? OFFSET ?"
    params.extend([*first_params, limit, max(0, offset)])
    try:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    except sqlite3.OperationalError:
        return []
    for r in rows:
        r["tags"] = loads(r.pop("tags_json", None), []) or []
        r["confirmations"] = len(confirmations(r))
    return rows


def search_all(conn: sqlite3.Connection, query: str, *, project: str | None = None, sort: str = "hits",
               offset: int = 0, limit: int = 25, per_session: int = 5) -> dict:
    """Every session that mentions the query, with how often, and its first few mentions in transcript order.

    All matching events are counted (ids only); text is read just for the mentions shown."""
    terms = query_terms(query)
    if not terms:
        return {"total": 0, "mentions": 0, "sessions": []}
    sql, params, where = _matching_events(query_groups(conn, query), "e.id, e.session_id, e.agent_id, e.seq", False)
    if project:
        where.append("e.session_id IN (SELECT id FROM sessions WHERE project_path = ? OR project_name = ?)")
        params += [project, project]
    if where:
        sql += " AND " + " AND ".join(where)
    hits: dict[str, list[tuple]] = {}
    try:
        for r in conn.execute(sql + " LIMIT 200000", params):
            hits.setdefault(r["session_id"], []).append((r["agent_id"] != "", r["agent_id"], r["seq"], r["id"]))
    except sqlite3.OperationalError:
        return {"total": 0, "mentions": 0, "sessions": []}
    # sessions whose title, summary or tags match count too, even with no transcript mention
    clause, p = _like_clause("(COALESCE(title,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(tags_json,''))", terms)
    meta_sql = f"SELECT id FROM sessions WHERE {clause}"
    if project:
        meta_sql += " AND (project_path = ? OR project_name = ?)"
        p += [project, project]
    named = {r[0] for r in conn.execute(meta_sql, p)}
    ids = list(hits.keys() | named)
    if not ids:
        return {"total": 0, "mentions": 0, "sessions": []}
    meta = {}
    for i in range(0, len(ids), 900):  # SQLite's parameter limit
        chunk = ids[i:i + 900]
        for r in conn.execute("SELECT id, title, project_name, project_path, started_at, outcome, agent, summary FROM sessions "
                              f"WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            meta[r["id"]] = dict(r)
    ids = [i for i in ids if i in meta]
    if sort == "newest":
        ids.sort(key=lambda i: meta[i]["started_at"] or "", reverse=True)
    elif sort == "oldest":
        ids.sort(key=lambda i: meta[i]["started_at"] or "")
    else:
        ids.sort(key=lambda i: (len(hits.get(i, ())), i in named, meta[i]["started_at"] or ""), reverse=True)
    page = ids[offset:offset + limit]
    shown = {i: sorted(hits.get(i, []))[:per_session] for i in page}
    event_ids = [h[3] for hs in shown.values() for h in hs]
    rows = {}
    if event_ids:
        rows = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT id, seq, agent_id, kind, tool_name, ts, text FROM events WHERE id IN ({','.join('?' * len(event_ids))})", event_ids)}
    out = []
    for i in page:
        m = meta[i]
        snippets = [{"seq": r["seq"], "agent_id": r["agent_id"], "kind": r["kind"], "tool_name": r["tool_name"], "ts": r["ts"],
                     "text": make_snippet(r["text"] or "", terms)} for r in (rows[h[3]] for h in shown[i] if h[3] in rows)]
        out.append({"session_id": i, "title": m["title"], "project_name": m["project_name"], "project_path": m["project_path"],
                    "started_at": m["started_at"], "outcome": m["outcome"], "agent": m["agent"], "hits": len(hits.get(i, ())),
                    "summary": make_snippet(m["summary"], terms) if i in named and m["summary"] else None, "snippets": snippets})
    return {"total": len(ids), "mentions": sum(len(v) for v in hits.values()), "sessions": out}
