"""A project's page on a team hub (api.projects.project, `team`): the team's knowledge first, and who it came from.

A hub with people keeps lessons and session summaries from several people's computers. The page reads them for a
teammate: what changed since this person last looked, what is moving and what is stuck topic by topic, who to ask about
each topic, which lessons are due a check, the decisions and what replaced them, the mix of work week by week, what the
knowledge base says and whose sessions taught each part, the lessons two people hit separately (side by side, as cases)
and, for someone new to the project, where to start. All of it is read from the archive as the request's connection sees it (someone limited
to projects sees only theirs); no model writes any of it.

People are credited as the ones a lesson was learned from, never counted: no lessons, sessions or time per person
(per-person tallies turn into a scoreboard and give people a reason to hold sessions back).
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from datetime import timedelta

from ..core.util import loads, parse_ts, to_iso, utcnow
from ..knowledge.ladder import STAGE_RANK, confirmations
from ..storage.kv import kv_get, kv_set
from .progress import ASK, week_of

LANE_WEEKS = 8  # weeks of sessions in "Who's working on it"
LANE_PEOPLE = 8  # people with a lane of their own; the rest share "Others"
NEW_SHOWN = 8  # new lessons listed under "Since your last visit"
CASES = 5  # lessons more than one person hit, shown side by side
START_ITEMS = 5  # entries in each "Start here" list
TOPICS = 6  # topics shown for each person
SOLO_MIN = 2  # sessions on a topic before "only one person has worked on it" is said
REPLACED_SHOWN = 50
REVISIT = timedelta(minutes=30)  # a gap this long starts a new visit: what came before it is "since your last visit"
START_KINDS = {"gotcha": "gotchas", "fix": "gotchas", "decision": "decisions", "command": "commands"}
VISIT_KV = "project-visit:"  # + viewer key + ":" + project path
TOPIC_ROWS = 30  # topics listed, the most recent first (the board shows those active in the last LANE_WEEKS)
TOPIC_DOTS = 6  # a topic's latest sessions, shown as their outcomes
STUCK_ENDS = {"partial", "blocked", "abandoned"}  # a run of these as a topic's latest outcomes: it may be stuck
STALLED = {"blocked", "abandoned"}  # one of these as the latest outcome is enough
ASK_WAIT = timedelta(days=7)  # an open question this old with no later session on its topic is waiting
CHECK_AFTER = timedelta(days=90)  # a gotcha, fix or command not confirmed for this long, on a topic still worked on
CHECK_KINDS = {"gotcha", "fix", "command"}
STILL_ACTIVE = timedelta(days=30)  # a topic with a session this recent is still worked on
REWORK = timedelta(days=14)  # a fix on a topic this soon after a feature session there counts as rework
DECISIONS = 100  # decisions in the log, the newest
# a session's kind of work, by its first work type (analysis.session.WORK_TYPES): the week-by-week mix
MIX = {"feature": "build", "bugfix": "fix", "debugging": "fix", "refactor": "upkeep", "docs": "upkeep",
       "testing": "upkeep", "review": "upkeep", "ops": "upkeep", "deploy": "upkeep", "config": "upkeep",
       "research": "explore", "exploration": "explore", "planning": "explore", "learning": "explore",
       "design": "explore", "data": "explore"}


def who_of(who: dict, machine_id: str | None) -> tuple[str, str]:
    """(name, key) of a session's computer, as api.common.label_who names it: its person's, else the computer's."""
    return who.get(machine_id) or (who[None] if not machine_id else (machine_id[:8], f"m:{machine_id}"))


def visit(conn: sqlite3.Connection, viewer: str, path: str) -> dict | None:
    """Record that `viewer` is looking at the project now, and return when they last looked before this visit:
    {"at": iso, "kid": the newest lesson id then}, None on a first visit. Pages opened within REVISIT of each other
    are one visit, so reloading doesn't empty "Since your last visit". The caller commits."""
    key = f"{VISIT_KV}{viewer}:{path}"
    now = utcnow()
    kid = conn.execute("SELECT COALESCE(MAX(id), 0) FROM knowledge WHERE project_path = ?", (path,)).fetchone()[0]
    try:
        st = json.loads(kv_get(conn, key) or "{}")
    except ValueError:
        st = {}
    seen = parse_ts(st.get("seen")) if isinstance(st, dict) else None
    if not seen:
        new = {"seen": to_iso(now), "kid": kid, "prev": None, "prev_kid": None}
    elif now - seen > REVISIT:
        new = {"seen": to_iso(now), "kid": kid, "prev": st["seen"], "prev_kid": st.get("kid")}
    else:
        new = {**st, "seen": to_iso(now), "kid": kid}
    kv_set(conn, key, json.dumps(new))
    return {"at": new["prev"], "kid": new["prev_kid"] or 0} if new["prev"] else None


def team_view(conn: sqlite3.Connection, path: str, who: dict, viewer: str, *, kb: dict | None, since: dict | None,
              prs: bool = True) -> dict:
    """The team's side of a project's page. `who`: api.common.who_labels; `viewer`: the key of who is looking (p:<id>,
    or m:<id> at the hub itself); `kb`: the project's project_kb row; `since`: visit()'s last visit; `prs`: count the
    pull requests sessions list (not for someone limited to projects, who isn't shown them)."""
    sessions = {}
    for r in conn.execute(
            "SELECT id, machine_id, started_at, ingested_at, active_s, outcome, outcome_note, analysis_status, "
            "COALESCE(llm_title, title) title, tags_json, work_types_json, prs_json, open_threads_json FROM sessions "
            "WHERE project_path = ? AND source != 'history'", (path,)):
        d = dict(r)
        d["who"], d["key"] = who_of(who, d.pop("machine_id"))
        d["topics"] = _tags(d["tags_json"]) or _tags(d["work_types_json"])
        d["asks"] = _asks(d)
        sessions[d["id"]] = d
    lessons = [dict(r) for r in conn.execute(
        "SELECT id, session_id, kind, title, body, stage, confirmed_json, basis, status, superseded_by, superseded_reason, "
        "superseded_at, created_at FROM knowledge WHERE project_path = ? AND status IN ('active', 'superseded') "
        "ORDER BY id DESC", (path,))]
    by_id = {k["id"]: k for k in lessons}

    def people(k: dict) -> list[dict]:  # whose sessions state the lesson, first finder first, each person once
        out, seen = [], set()
        for sid in confirmations(k):
            s = sessions.get(sid)
            if s and s["key"] not in seen:
                seen.add(s["key"])
                out.append({"who": s["who"], "key": s["key"]})
        return out

    learned = {k["id"]: people(k) for k in lessons}
    active = [k for k in lessons if k["status"] == "active"]
    brief = lambda k: {"id": k["id"], "kind": k["kind"], "title": k["title"], "learned_by": learned[k["id"]]}  # noqa: E731
    trusted = lambda k: (-STAGE_RANK.get(k["stage"] or "provisional", 1), -len(confirmations(k)), -k["id"])  # noqa: E731
    now = utcnow()
    worked = {}  # topic -> its latest session, for "still worked on"
    for x in sessions.values():
        for tag in x["topics"]:
            worked[tag] = max(worked.get(tag) or "", x["started_at"] or "")
    latest = max((x["started_at"] or "" for x in sessions.values()), default="")

    def fresh(k: dict) -> dict:
        """When a lesson was last stated by a session, and whether it is due a check: a gotcha, fix or command no
        session has stated for CHECK_AFTER, on a topic (or, with no topics, a project) still worked on."""
        own = [sessions[sid] for sid in confirmations(k) if sid in sessions]
        at = max((x["started_at"] or "" for x in own), default="") or k["created_at"]
        tags = {tag for x in own for tag in x["topics"]}
        recent = max((worked[tag] for tag in tags), default="") if tags else latest
        old = (parse_ts(at) or now) < now - CHECK_AFTER
        return {"confirmed_at": at, "check": bool(k["kind"] in CHECK_KINDS and old
                                                    and (parse_ts(recent) or now - STILL_ACTIVE * 2) > now - STILL_ACTIVE)}

    cases = []
    for k in sorted((k for k in active if len(learned[k["id"]]) > 1), key=trusted)[:CASES]:
        firsts = {}
        for sid in confirmations(k):  # each person's first session that states it
            s = sessions.get(sid)
            if s and s["key"] not in firsts:
                firsts[s["key"]] = {"who": s["who"], "key": s["key"], "session": {
                    "id": s["id"], "title": s["title"], "outcome": s["outcome"], "outcome_note": s["outcome_note"],
                    "started_at": s["started_at"]}}
        cases.append({**brief(k), "body": k["body"], "stage": k["stage"], "people": list(firsts.values())})

    news = None
    if since:
        cut = parse_ts(since["at"])
        came = [s for s in sessions.values() if (parse_ts(s["ingested_at"] or s["started_at"]) or cut) > cut]
        new = [k for k in active if k["id"] > (since["kid"] or 0)]
        moved = [k for k in lessons if k["status"] == "superseded" and (parse_ts(k["superseded_at"]) or cut) > cut]

        def replaced(k: dict) -> dict:
            by = by_id.get(k["superseded_by"])
            old = learned[k["id"]]
            return {**brief(k), "reason": k["superseded_reason"], "by": brief(by) if by else None,
                    "mine": any(p["key"] == viewer for p in old)}

        came.sort(key=lambda s: s["started_at"] or "", reverse=True)
        names = list(dict.fromkeys(s["who"] for s in came))
        new.sort(key=lambda k: (k["kind"] not in START_KINDS, -k["id"]))  # gotchas, fixes, decisions and commands first
        news = {"at": since["at"], "sessions": len(came), "people": names,
                "lessons": [brief(k) for k in new[:NEW_SHOWN]], "lessons_total": len(new),
                "asks": [{"text": a, "session_id": s["id"], "at": s["started_at"], "who": s["who"], "key": s["key"]}
                         for s in came for a in s["asks"]][:NEW_SHOWN],
                "replaced": [replaced(k) for k in moved if k["superseded_reason"] in ("outdated", "contradicted")],
                "confirmed": [replaced(k) for k in moved if k["superseded_reason"] == "duplicate"][:NEW_SHOWN],
                "prs": len({u for s in came for u in _pr_urls(s["prs_json"])}) if prs else None}

    topics, last = defaultdict(Counter), {}
    for s in sessions.values():
        topics[s["key"]].update(s["topics"])
        last[s["key"]] = max(last.get(s["key"]) or "", s["started_at"] or "")
    names = {s["key"]: s["who"] for s in sessions.values()}
    crew = [{"who": names[key], "key": key, "last": last[key] or None,
             "topics": [tag for tag, _ in topics[key].most_common(TOPICS)]}
            for key in sorted(last, key=lambda key: last[key], reverse=True)]
    board = topic_board(sessions, prs=prs, team=len(crew) > 1)

    decided = lambda k: (sessions.get(k["session_id"]) or {}).get("started_at") or k["created_at"] or ""  # noqa: E731
    start = {"gotchas": [], "decisions": [], "commands": []}
    for k in sorted((k for k in active if k["kind"] in START_KINDS), key=trusted):
        bucket = start[START_KINDS[k["kind"]]]
        if len(bucket) < START_ITEMS:
            bucket.append({**brief(k), "body": k["body"], "stage": k["stage"], "confirmations": len(confirmations(k)),
                           **fresh(k)})

    from_ = to_iso(utcnow() - timedelta(weeks=LANE_WEEKS))
    lanes = defaultdict(list)
    for s in sessions.values():
        if (s["started_at"] or "") >= from_:
            lanes[s["key"]].append({"id": s["id"], "at": s["started_at"], "active_s": s["active_s"] or 0,
                                    "outcome": s["outcome"], "title": s["title"]})
    order = sorted(lanes, key=lambda key: (max(x["at"] for x in lanes[key]), names[key]), reverse=True)  # never by count
    lane_out = [{"who": names[key], "key": key, "sessions": sorted(lanes[key], key=lambda x: x["at"])} for key in order[:LANE_PEOPLE]]
    if len(order) > LANE_PEOPLE:
        lane_out.append({"who": None, "key": None,
                         "sessions": sorted((x for key in order[LANE_PEOPLE:] for x in lanes[key]), key=lambda x: x["at"])})

    cited = {i for sec in ((loads(kb["kb_json"], {}) or {}).get("sections") or [] if kb else []) if isinstance(sec, dict)
             for it in sec.get("items") or [] if isinstance(it, dict) for i in it.get("sources") or [] if isinstance(i, int)}
    shown = {k["id"] for k in active} | cited
    return {
        "viewer": {"key": viewer, "new": viewer not in last},
        "since": news,
        "kb_behind": sum(1 for k in active if k["id"] > ((kb or {}).get("knowledge_max_id") or 0)) if kb else len(active),
        "learned_by": {str(i): learned[i] for i in shown if learned.get(i)},
        "cases": cases,
        "people": crew,
        "topics": board,
        "fresh": {str(k["id"]): fresh(k) for k in active if k["id"] in shown},
        "decisions": [{**brief(k), "body": k["body"], "at": decided(k), "status": k["status"],
                       "reason": k["superseded_reason"], "replaced_at": k["superseded_at"],
                       "by": brief(by_id[k["superseded_by"]]) if k["superseded_by"] in by_id else None,
                       "session": {"id": k["session_id"], "title": (sessions.get(k["session_id"]) or {}).get("title")}}
                      for k in sorted((k for k in lessons if k["kind"] == "decision"), key=lambda k: (decided(k), k["id"]))[-DECISIONS:]],
        "mix": work_mix(sessions, from_),
        "start": start,
        "lanes": {"from": from_, "weeks": LANE_WEEKS, "people": lane_out},
        "replaced": [{**brief(k), "reason": k["superseded_reason"], "at": k["superseded_at"],
                      "by": brief(by_id[k["superseded_by"]]) if k["superseded_by"] in by_id else None}
                     for k in sorted((k for k in lessons if k["status"] == "superseded"
                                      and k["superseded_reason"] in ("outdated", "contradicted")),
                                     key=lambda k: k["superseded_at"] or "", reverse=True)[:REPLACED_SHOWN]],
    }


def topic_board(sessions: dict, *, prs: bool = True, team: bool = True) -> list[dict]:
    """Each topic (a session tag) as the team stands on it, the most recently worked on first: its latest outcomes, the
    pull requests its sessions made (`prs`: only for those shown them), its newest open question, the people who worked
    on it by how recently (never how much), whether it looks stuck and why, and, where only one person has worked on it
    (`team`: on a hub with more than one), who is closest: the person most at home in the topics it shares sessions with.
    The stuck rule is a heuristic, stated with its reason so a reader can judge it; nothing here sets a colour."""
    now = utcnow()
    by_topic = defaultdict(list)
    for s in sessions.values():
        for tag in s["topics"]:
            by_topic[tag].append(s)
    rows = []
    for tag, ss in by_topic.items():
        ss.sort(key=lambda s: s["started_at"] or "", reverse=True)
        people = {}
        for s in ss:
            people.setdefault(s["key"], {"who": s["who"], "key": s["key"], "last": s["started_at"]})
        ask = next(({"text": a, "session_id": s["id"], "at": s["started_at"]} for s in ss for a in s["asks"]), None)
        ended = [s["outcome"] for s in ss if s["outcome"]]
        streak = next((i for i, o in enumerate(ended) if o not in STUCK_ENDS), len(ended))
        stuck = {}
        if ended and (ended[0] in STALLED or streak >= 2):
            stuck.update(outcome=ended[0], streak=streak)
        if ask and ask["session_id"] == ss[0]["id"] and (parse_ts(ask["at"]) or now) < now - ASK_WAIT:
            stuck["ask_days"] = (now - parse_ts(ask["at"])).days
        successor = None
        if team and len(people) == 1 and len(ss) >= SOLO_MIN:
            (only,) = people
            near = Counter()
            via = {}
            for co in {t for s in ss for t in s["topics"] if t != tag}:
                for s in by_topic[co]:
                    if s["key"] != only:
                        near[s["key"]] += 1
                        via.setdefault(s["key"], Counter())[co] += 1
            if near:
                key = max(near, key=lambda k: (near[k], max(s["started_at"] or "" for s in sessions.values() if s["key"] == k)))
                successor = {"who": next(s["who"] for s in sessions.values() if s["key"] == key), "key": key,
                             "via": via[key].most_common(1)[0][0]}
        rows.append({
            "topic": tag, "last": ss[0]["started_at"],
            "outcomes": [{"id": s["id"], "title": s["title"], "outcome": s["outcome"], "at": s["started_at"]}
                         for s in reversed(ss[:TOPIC_DOTS])],
            "prs": len({u for s in ss for u in _pr_urls(s["prs_json"])}) if prs else None,
            "ask": ask, "people": list(people.values()), "stuck": stuck or None,
            "solo": team and len(people) == 1 and len(ss) >= SOLO_MIN, "successor": successor,
        })
    rows.sort(key=lambda r: r["last"] or "", reverse=True)
    return rows[:TOPIC_ROWS]


def work_mix(sessions: dict, since: str) -> list[dict]:
    """The project's sessions week by week since `since`, by kind of work (MIX, from each one's first work type), how
    many ended unfinished (partial, blocked or abandoned), and rework: fix sessions on a topic that had a feature session
    in the REWORK days before. Counts for the whole project, never per person."""
    built = defaultdict(list)  # topic -> when feature sessions on it started
    for s in sessions.values():
        if "feature" in _tags(s["work_types_json"]):
            for tag in s["topics"]:
                built[tag].append(parse_ts(s["started_at"]))
    weeks = {}
    for s in sessions.values():
        if (s["started_at"] or "") < since:
            continue
        wk = week_of(s["started_at"])
        if not wk:
            continue
        row = weeks.setdefault(wk, {"week": wk, "build": 0, "fix": 0, "upkeep": 0, "explore": 0, "other": 0,
                                    "unfinished": 0, "rework": 0, "sessions": 0})
        kinds = _tags(s["work_types_json"])
        kind = MIX.get(kinds[0], "other") if kinds else "other"
        row[kind] += 1
        row["sessions"] += 1
        row["unfinished"] += s["outcome"] in STUCK_ENDS
        at = parse_ts(s["started_at"])
        if kind == "fix" and at and any(b and at - REWORK <= b < at for tag in s["topics"] for b in built.get(tag, ())):
            row["rework"] += 1
    return sorted(weeks.values(), key=lambda r: r["week"])


def _asks(s: dict) -> list[str]:
    """What an analyzed session left open that waits on a person (progress.ASK), each once."""
    if s.get("analysis_status") != "done":
        return []
    out = []
    for x in loads(s.get("open_threads_json"), []) or []:
        text = str(x).strip()
        if text and ASK.search(text) and text not in out:
            out.append(text)
    return out


def _tags(raw) -> list[str]:
    """A session's tags (or work types) as topics: trimmed, lower case, each once."""
    out = []
    for x in loads(raw, []) or []:
        tag = str(x).strip().lower()
        if tag and tag not in out:
            out.append(tag)
    return out


def _pr_urls(raw) -> list[str]:
    out = []
    for x in loads(raw, []) or []:
        url = x.get("url") if isinstance(x, dict) else x
        if isinstance(url, str) and url:
            out.append(url)
    return out
