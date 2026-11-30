"""The project check: sessions filed under the wrong project, found from evidence, proposed and never moved alone.

A coding session is filed once, as it is recorded, by the folder it ran in. That goes wrong in three ways:

- a folder inside a repository (`app/src`) became a project of its own, apart from the repository's ("subfolder");
- a git worktree's folder became a project apart from its repository ("worktree");
- work started in one folder and edited another project: started in homesim-vr and edited watchme, or started in a
  parent folder such as ~/Projects ("edits").

refresh() (every background work pass, and `interlatch projects check`) proposes moves from that evidence alone, no
model: a folder move files every session in the folder under its repository, also the ones still to come; a session
move files one session under the project most of its edits landed in. Nothing moves until you apply one. Applying
moves the session's knowledge along and has both projects' knowledge bases rebuilt; undo puts it back. An applied move
is kept when a transcript is read again (ingestion.persistence asks moved_to()); a dismissed one never comes back.
"""

from __future__ import annotations

import os
import sqlite3
from collections import Counter
from functools import lru_cache
from pathlib import Path

from ..core.config import Config
from ..core.i18n import tr
from ..core.machine import local_machine_id
from ..core.paths import is_abs_path, project_name_for, scratch_folder
from ..core.util import dumps, loads, utcnow_iso
from .routing import under
from .systems import CHAT_SOURCES

STATUSES = ("new", "applied", "dismissed", "stale")
# a session move needs this many edited files' worth of edits, and this share of them in the other project
MIN_EDITS, MIN_SHARE = 3, 0.6
# filed under a project of its own already: surer evidence before saying it belongs elsewhere
MIN_EDITS_OWN, MIN_SHARE_OWN = 5, 0.75


# ---------------------------------------------------------------- git, read from the folders (no git process)
@lru_cache(maxsize=8192)
def _git_dir(folder: str) -> tuple[str, str | None] | None:
    """(the folder holding `.git` at or above `folder`, the main repository's folder when it is a worktree), or None."""
    d = folder
    while d and is_abs_path(d):
        g = os.path.join(d, ".git")
        if os.path.isdir(g):
            return d, None
        if os.path.isfile(g):
            try:
                text = Path(g).read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return d, None
            # a worktree's .git file: "gitdir: <main>/.git/worktrees/<name>"
            gitdir = text[len("gitdir:"):].strip() if text.startswith("gitdir:") else ""
            marker = "/.git/worktrees/"
            main = gitdir.replace("\\", "/").split(marker)[0] if marker in gitdir.replace("\\", "/") else None
            return d, main
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent
    return None


def repo_target(folder: str) -> tuple[str, str] | None:
    """(the project `folder` belongs to by git, why) when that is not `folder` itself: its repository's top folder
    ("subfolder") or, for a worktree, its main repository ("worktree")."""
    found = _git_dir(folder)
    if not found:
        return None
    top, main = found
    if main and main != top and os.path.isdir(main) and not scratch_folder(main):
        return main, "worktree"
    if top != folder and not scratch_folder(top):
        return top, "subfolder"
    return None


# ---------------------------------------------------------------- the scan
def _local_sessions(conn: sqlite3.Connection, me: str) -> list[sqlite3.Row]:
    marks = ",".join("?" * len(CHAT_SOURCES))
    return conn.execute(
        f"SELECT id, project_path, COALESCE(machine_path, project_path) recorded, project_dir, "
        f"COALESCE(llm_title, ai_title, title) title, started_at FROM sessions "
        f"WHERE source NOT IN ({marks}) AND source != 'history' AND project_path IS NOT NULL AND project_path != '' "
        f"AND (machine_id IS NULL OR machine_id = ?)", (*CHAT_SOURCES, me)).fetchall()


def scan(cfg: Config, conn: sqlite3.Connection) -> list[dict]:
    """Every move the evidence supports right now, as {key, kind, session_id, folder, from_path, to_path, reason,
    evidence}. Reads the archive and the folders' .git; writes nothing."""
    _git_dir.cache_clear()  # folders change between runs
    me = local_machine_id(cfg)
    rows = _local_sessions(conn, me)
    projects = {r["project_path"] for r in rows if is_abs_path(r["project_path"])}
    out: list[dict] = []

    # folders: a folder inside a repository, or a worktree, is that repository's project
    moved: dict[str, str] = {}
    counts = Counter(r["project_path"] for r in rows)
    for p in sorted(projects):
        if scratch_folder(p):
            continue
        hit = repo_target(p)
        if hit:
            moved[p] = hit[0]
            out.append({"key": f"folder:{p}", "kind": "folder", "session_id": None, "folder": p, "from_path": p,
                        "to_path": hit[0], "reason": hit[1], "evidence": {"sessions": counts[p]}})

    def canon(p: str) -> str:
        return moved.get(p, p)

    # the projects edits can land in: no temporary or home folder, and no folder that holds other projects
    targets = {canon(p) for p in projects}
    containers = {p for p in targets if any(q != p and under(q, p) and canon(q) != p for q in projects)}
    real = {p for p in targets if p not in containers and not scratch_folder(p)}

    @lru_cache(maxsize=16384)
    def owner_of_dir(d: str) -> str | None:
        best = max((p for p in real if under(d, p)), key=len, default=None)
        if best:
            return best
        found = _git_dir(d)
        if found and found[1]:  # a worktree's file: its main repository's project
            main = canon(found[1])
            return main if main in real else None
        return None

    for r in rows:
        cur = r["project_path"]
        if not is_abs_path(cur):
            continue
        edits: Counter = Counter()
        files: dict[str, list[str]] = {}
        for path, n in conn.execute("SELECT path, edits + writes FROM session_files WHERE session_id = ? "
                                    "AND edits + writes > 0", (r["id"],)):
            if not is_abs_path(path):
                continue
            o = owner_of_dir(os.path.dirname(path))
            if o:
                edits[o] += n
                files.setdefault(o, []).append(path)
        total = sum(edits.values())
        if not total:
            continue
        top, n = edits.most_common(1)[0]
        if top == canon(cur):
            continue
        own = canon(cur) in real
        need, share = (MIN_EDITS_OWN, MIN_SHARE_OWN) if own else (MIN_EDITS, MIN_SHARE)
        if n < need or n / total < share:
            continue
        sample = sorted(files[top], key=len)[:3]
        out.append({"key": f"session:{r['id']}", "kind": "session", "session_id": r["id"], "folder": None,
                    "from_path": cur, "to_path": top, "reason": "edits",
                    "evidence": {"edits": n, "total": total, "files": [os.path.relpath(f, top) for f in sample],
                                 "title": r["title"], "started_at": r["started_at"]}})
    return out


# ---------------------------------------------------------------- the queue
def _row(r) -> dict:
    d = dict(r)
    d["evidence"] = loads(d.pop("evidence_json", None), {}) or {}
    return d


def get(conn: sqlite3.Connection, mid: int) -> dict | None:
    r = conn.execute("SELECT * FROM project_moves WHERE id = ?", (int(mid),)).fetchone()
    return _row(r) if r else None


def list_moves(conn: sqlite3.Connection, status: str | None = "new") -> list[dict]:
    sql, params = "SELECT * FROM project_moves", []
    if status:
        sql += " WHERE status = ?"
        params.append(status)
    return [_row(r) for r in conn.execute(sql + " ORDER BY kind, to_path, id", params)]


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    out = {s: 0 for s in STATUSES}
    for status, n in conn.execute("SELECT status, COUNT(*) FROM project_moves GROUP BY status"):
        out[status] = n
    return out


def refresh(cfg: Config, conn: sqlite3.Connection) -> dict[str, int]:
    """Upsert every move the evidence supports; one it no longer supports goes stale. Applied and dismissed stay."""
    found = scan(cfg, conn)
    now = utcnow_iso()
    existing = {r["key"]: dict(r) for r in conn.execute("SELECT * FROM project_moves")}
    report = {"new": 0, "updated": 0, "stale": 0}
    for p in found:
        old = existing.get(p["key"])
        ev = dumps(p["evidence"])
        if old is None:
            conn.execute("INSERT INTO project_moves(key, kind, session_id, folder, from_path, to_path, reason, "
                         "evidence_json, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?, 'new', ?, ?)",
                         (p["key"], p["kind"], p["session_id"], p["folder"], p["from_path"], p["to_path"], p["reason"],
                          ev, now, now))
            report["new"] += 1
        elif old["status"] in ("new", "stale") and (
                old["status"], old["from_path"], old["to_path"], old["reason"], old["evidence_json"]) != (
                "new", p["from_path"], p["to_path"], p["reason"], ev):
            conn.execute("UPDATE project_moves SET status = 'new', from_path = ?, to_path = ?, reason = ?, "
                         "evidence_json = ?, updated_at = ? WHERE id = ?",
                         (p["from_path"], p["to_path"], p["reason"], ev, now, old["id"]))
            report["new" if old["status"] == "stale" else "updated"] += 1
    keys = {p["key"] for p in found}
    for key, old in existing.items():
        if key not in keys and old["status"] == "new":
            conn.execute("UPDATE project_moves SET status = 'stale', updated_at = ? WHERE id = ?", (now, old["id"]))
            report["stale"] += 1
    conn.commit()
    return report


# ---------------------------------------------------------------- moving
def moved_to(conn: sqlite3.Connection, session_id: str) -> str | None:
    """The project an applied session move files this session under, for ingestion to keep."""
    r = conn.execute("SELECT to_path FROM project_moves WHERE session_id = ? AND kind = 'session' AND status = 'applied'",
                     (session_id,)).fetchone()
    return r[0] if r else None


def folder_moves(conn: sqlite3.Connection) -> dict[str, str]:
    """{folder: project} of the applied folder moves: routing files this computer's sessions there by it."""
    try:
        return {f: to for f, to in conn.execute(
            "SELECT folder, to_path FROM project_moves WHERE kind = 'folder' AND status = 'applied'")}
    except sqlite3.OperationalError:  # an archive opened before the table existed
        return {}


def _file(conn: sqlite3.Connection, sid: str, new: str) -> tuple[str, str] | None:
    """File one session under `new`, its knowledge along; returns (old, new) when it moved."""
    r = conn.execute("SELECT project_path, COALESCE(machine_path, project_path) recorded, project_dir FROM sessions "
                     "WHERE id = ?", (sid,)).fetchone()
    if r is None or r["project_path"] == new:
        return None
    name = project_name_for(new, r["project_dir"])
    conn.execute("UPDATE sessions SET project_path = ?, project_name = ?, machine_path = ? WHERE id = ?",
                 (new, name, r["recorded"] if r["recorded"] != new else None, sid))
    conn.execute("UPDATE knowledge SET project_path = ?, project_name = ? WHERE session_id = ? AND project_path IS ?",
                 (new, name, sid, r["project_path"]))
    return r["project_path"], new


def _rebuild(conn: sqlite3.Connection, paths) -> None:
    """Both projects' knowledge bases are made again at the next synthesis."""
    conn.executemany("UPDATE project_kb SET knowledge_max_id = 0 WHERE project_path = ?", [(p,) for p in paths if p])


def _refile_folder(cfg: Config, conn: sqlite3.Connection, folder: str) -> int:
    from ..sharing.projects import refile
    from .routing import resolver

    resolver(cfg, conn, fresh=True)
    return refile(cfg, conn, local_machine_id(cfg), [folder])


def apply(cfg: Config, conn: sqlite3.Connection, mid: int) -> dict:
    """Move the session (or every session in the folder) and remember it. Returns {ok, moved}."""
    m = get(conn, mid)
    if m is None:
        return {"ok": False, "error": tr("no such move")}
    if m["status"] not in ("new", "stale"):
        return {"ok": False, "error": tr("only a proposed move can be applied")}
    now = utcnow_iso()
    conn.execute("UPDATE project_moves SET status = 'applied', applied_at = ?, updated_at = ? WHERE id = ?", (now, now, mid))
    if m["kind"] == "folder":
        conn.commit()
        moved = _refile_folder(cfg, conn, m["folder"])
    else:
        done = _file(conn, m["session_id"], m["to_path"])
        if done:
            _rebuild(conn, done)
        conn.commit()
        moved = 1 if done else 0
    return {"ok": True, "moved": moved}


def undo(cfg: Config, conn: sqlite3.Connection, mid: int) -> dict:
    """Put an applied move back: the sessions are filed by their own folders again, and the move is proposed again."""
    m = get(conn, mid)
    if m is None:
        return {"ok": False, "error": tr("no such move")}
    if m["status"] != "applied":
        return {"ok": False, "error": tr("only an applied move can be undone")}
    conn.execute("UPDATE project_moves SET status = 'new', applied_at = NULL, updated_at = ? WHERE id = ?",
                 (utcnow_iso(), mid))
    if m["kind"] == "folder":
        conn.commit()
        return {"ok": True, "moved": _refile_folder(cfg, conn, m["folder"])}
    from .routing import resolver

    r = conn.execute("SELECT COALESCE(machine_path, project_path) recorded, machine_id FROM sessions WHERE id = ?",
                     (m["session_id"],)).fetchone()
    done = None
    if r is not None:
        home = resolver(cfg, conn, fresh=True).resolve(r["machine_id"] or local_machine_id(cfg), r["recorded"])
        done = _file(conn, m["session_id"], home or r["recorded"])
        if done:
            _rebuild(conn, done)
    conn.commit()
    return {"ok": True, "moved": 1 if done else 0}


def dismiss(conn: sqlite3.Connection, mid: int) -> dict:
    """Not a move you want: it is never proposed again."""
    cur = conn.execute("UPDATE project_moves SET status = 'dismissed', updated_at = ? WHERE id = ? AND status IN ('new', 'stale')",
                       (utcnow_iso(), mid))
    conn.commit()
    if cur.rowcount != 1:
        return {"ok": False, "error": tr("only a proposed move can be dismissed")}
    return {"ok": True}
