"""The whole archive (or part of it) as one .zip in a documented format: `interlatch export --all`.

The zip holds `manifest.json` (what the file is, what was chosen, counts), one JSON file per session in the same
format as a single session's JSON export, and `lessons.jsonl` with the lessons and the sessions they came from. With
`raw`, each session's original transcript too. Everything but the original transcripts is redacted, as in every other
export. Sessions in excluded projects never go, and neither do lessons teammates shared through a hub: those are
theirs. The format is described in docs/export.md; a change that breaks a reader bumps VERSION.

The zip is written to a temporary file next to the destination and renamed at the end, one session at a time, so a big
archive never sits in memory and a failed export leaves no half-written file.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import sqlite3
import zipfile
from dataclasses import dataclass
from pathlib import Path

from ... import __version__
from ...core.agents import AGENTS
from ...core.config import Config
from ...core.redact import redact
from ...core.util import loads, utcnow_iso
from .sessions import RAW_SOURCES, file_stem, session_json

SCHEMA = "interlatch-archive"
VERSION = 1
FOLDER = "interlatch-archive"


class ArchiveError(ValueError):
    pass


@dataclass(frozen=True)
class Filters:
    project: str | None = None  # a project's name or folder
    since: str | None = None  # ISO UTC timestamp: sessions that started then or later, lessons made or changed then
    agent: str | None = None
    raw: bool = False

    def as_dict(self) -> dict:
        return {"project": self.project, "since": self.since, "agent": self.agent, "raw": self.raw}


def check_filters(conn: sqlite3.Connection, f: Filters) -> None:
    """Raise ArchiveError naming the problem when a filter can't match anything it was meant to."""
    if f.agent and f.agent not in AGENTS:
        raise ArchiveError(f"unknown agent {f.agent!r}; one of: {', '.join(AGENTS)}")
    if f.project and not conn.execute("SELECT 1 FROM sessions WHERE project_path = ? OR project_name = ? LIMIT 1",
                                      (f.project, f.project)).fetchone():
        raise ArchiveError(f"no project named {f.project!r} in the archive (see `interlatch projects`)")


def _session_ids(conn: sqlite3.Connection, cfg: Config, f: Filters) -> list[str]:
    where, params = ["1=1"], []
    if f.project:
        where.append("(project_path = ? OR project_name = ?)")
        params += [f.project, f.project]
    if f.since:
        where.append("started_at >= ?")
        params.append(f.since)
    if f.agent:
        where.append("agent = ?")
        params.append(f.agent)
    rows = conn.execute(f"SELECT id, project_path FROM sessions WHERE {' AND '.join(where)} "
                        "ORDER BY started_at, id", params).fetchall()
    return [r["id"] for r in rows if not cfg.is_excluded(r["project_path"])]


def lesson_record(row: sqlite3.Row) -> dict:
    """One lesson as `lessons.jsonl` has it, every text redacted."""
    text = lambda v: redact(v) if isinstance(v, str) else v  # noqa: E731
    confirmed = [str(x) for x in (loads(row["confirmed_json"], []) or []) if x]
    return {
        "id": row["id"],
        "kind": row["kind"],
        "title": text(row["title"]),
        "body": text(row["body"]),
        "evidence": text(row["evidence"]),
        "tags": loads(row["tags_json"], []) or [],
        "scope": row["scope"],
        "stage": row["stage"],
        "stage_reason": text(row["stage_reason"]),
        "confidence": row["confidence"],
        "pinned": bool(row["pinned"]),
        "project_name": row["project_name"],
        "project_path": row["project_path"],
        "agent": row["agent"],
        "origin": row["source"],
        "source_session": row["session_id"],
        "confirmed_by": confirmed,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _lessons(conn: sqlite3.Connection, cfg: Config, f: Filters):
    where, params = ["status = 'active'", "source != 'team'"], []
    if f.project:
        where.append("(project_path = ? OR project_name = ?)")
        params += [f.project, f.project]
    if f.since:
        where.append("COALESCE(updated_at, created_at) >= ?")
        params.append(f.since)
    if f.agent:
        where.append("agent = ?")
        params.append(f.agent)
    for row in conn.execute(f"SELECT * FROM knowledge WHERE {' AND '.join(where)} ORDER BY id", params):
        if not cfg.is_excluded(row["project_path"]):
            yield lesson_record(row)


def _write_original(z: zipfile.ZipFile, conn: sqlite3.Connection, sid: str, stem: str) -> bool:
    """Copy a session's archived transcript into the zip, decompressed and streamed; False when it has none."""
    row = conn.execute("SELECT source, archive_path FROM sessions WHERE id = ?", (sid,)).fetchone()
    if not (row and row["source"] in RAW_SOURCES and row["archive_path"]):
        return False
    path = Path(row["archive_path"])
    if not path.is_file():
        return False
    name = path.name[:-3] if path.name.endswith(".gz") else path.name
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rb") as src, z.open(f"{FOLDER}/raw/{stem}{Path(name).suffix or '.jsonl'}", "w",
                                            force_zip64=True) as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
    return True


def _stem(s: dict) -> str:
    """A session's file name in the zip: the readable stem, with the whole id. Sessions an agent starts in the same
    minute can share the short id (Codex's are time-ordered), and two such sessions often share a title too."""
    return file_stem(s)[:-8] + s["id"]


def default_name() -> str:
    return f"interlatch-archive-{utcnow_iso()[:10]}.zip"


def write_archive(conn: sqlite3.Connection, cfg: Config, f: Filters, dest: Path) -> dict:
    """Write the archive to `dest` (which must not exist yet) and return its manifest."""
    if dest.exists():
        raise ArchiveError(f"{dest} already exists; remove it or choose another --out")
    if not dest.parent.is_dir():
        raise ArchiveError(f"folder {dest.parent} does not exist")
    check_filters(conn, f)
    ids = _session_ids(conn, cfg, f)
    tmp = dest.with_name(f".{dest.name}.partial")
    counts = {"sessions": 0, "lessons": 0, "raw_transcripts": 0}
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
            index = []
            for sid in ids:
                s = conn.execute("SELECT id, title, started_at, agent, project_name FROM sessions WHERE id = ?",
                                 (sid,)).fetchone()
                stem = _stem(dict(s))
                data = json.dumps(session_json(conn, sid), ensure_ascii=False, indent=1, default=str)
                z.writestr(f"{FOLDER}/sessions/{stem}.json", data)
                counts["sessions"] += 1
                raw = f.raw and _write_original(z, conn, sid, stem)
                counts["raw_transcripts"] += bool(raw)
                index.append({"id": sid, "file": f"sessions/{stem}.json", "raw": bool(raw), "agent": s["agent"],
                              "project_name": s["project_name"], "started_at": s["started_at"],
                              "title": redact(s["title"] or "")})
            with z.open(f"{FOLDER}/lessons.jsonl", "w", force_zip64=True) as out:
                for lesson in _lessons(conn, cfg, f):
                    out.write((json.dumps(lesson, ensure_ascii=False, default=str) + "\n").encode())
                    counts["lessons"] += 1
            manifest = {
                "schema": SCHEMA,
                "version": VERSION,
                "session_format": "chronicle_export 1",
                "created_at": utcnow_iso(),
                "interlatch_version": __version__,
                "filters": f.as_dict(),
                "counts": counts,
                "sessions": index,
            }
            z.writestr(f"{FOLDER}/manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))
        if dest.exists():  # appeared while we wrote: never replace it
            raise ArchiveError(f"{dest} already exists; remove it or choose another --out")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return manifest
