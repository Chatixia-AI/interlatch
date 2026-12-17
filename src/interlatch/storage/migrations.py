"""Bringing an archive up to the current schema: every statement in SCHEMA is idempotent, so an upgrade re-runs
it, adds the columns an older archive lacks, and then runs the data changes an upgrade needs — each one a named
step, recorded in the migrations table once it has run, so no step is skipped or repeated whatever the version
number says."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from .schema import SCHEMA, SCHEMA_VERSION


@dataclass(frozen=True)
class UpgradeStep:
    """One data change an upgrade makes, under its own name. legacy_gate is the user_version test the step was
    gated on before steps had names: an archive with no record of the step counts as having it once its version
    is past the gate — the old code ran it on the way up, or the archive was made by a release that never held
    the data the step changes. A step with no gate is never counted that way: unrecorded means not run."""

    name: str
    run: Callable[[sqlite3.Connection], object]
    legacy_gate: Callable[[int], bool] | None = None

    def seeded(self, current: int) -> bool:
        """The step's effect is already in an archive at this version, though nothing recorded it (see above)."""
        return self.legacy_gate is not None and not self.legacy_gate(current)


def _recorded_steps(conn: sqlite3.Connection) -> set[str]:
    """The upgrade steps this archive has a record of. An archive made before steps were recorded by name has
    no migrations table yet: that reads as no records."""
    try:
        rows = conn.execute("SELECT name FROM migrations").fetchall()
    except sqlite3.OperationalError:
        return set()
    return {row[0] for row in rows}


def _record_step(conn: sqlite3.Connection, step: UpgradeStep) -> None:
    conn.execute("INSERT INTO migrations(name, schema_version) VALUES (?, ?)", (step.name, SCHEMA_VERSION))


def init_schema(conn: sqlite3.Connection) -> None:
    """Create or upgrade the schema. Every statement is idempotent, so additive migrations just re-run it; the
    data changes are the named steps of UPGRADE_STEPS, each run once and recorded — never gated on the version
    number, which only marks the tables an archive has: two branches can claim the same number with different
    steps, and the number alone cannot say which ones an archive has had."""
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    recorded = _recorded_steps(conn)
    pending = [step for step in UPGRADE_STEPS if step.name not in recorded and not step.seeded(current)]
    if current >= SCHEMA_VERSION and not pending:
        return
    statements = list(_statements(SCHEMA))
    tables = [st for st in statements if st.upper().startswith("CREATE TABLE")]
    # tables first, then columns an older database lacks, then indexes/triggers that may reference them
    for st in tables:
        conn.execute(st)
    _add_missing_columns(conn)
    for st in statements:
        if st not in tables:
            conn.execute(st)
    for step in UPGRADE_STEPS:
        if step.name in recorded:
            continue
        if not step.seeded(current):
            step.run(conn)
        _record_step(conn, step)
    if current < SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def _statements(script: str):
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                yield buf.strip()
            buf = ""


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    """CREATE TABLE IF NOT EXISTS never alters an existing table: add any column SCHEMA declares that the DB lacks."""
    ref = sqlite3.connect(":memory:")
    try:
        ref.executescript(SCHEMA)
        tables = [r[0] for r in ref.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE '%fts%' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for _cid, name, ctype, notnull, default, _pk in ref.execute(f"PRAGMA table_info({table})"):
                if name in have:
                    continue
                decl = f"{name} {ctype}".strip()
                if default is not None:
                    decl += f" DEFAULT {default}" + (" NOT NULL" if notnull else "")
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {decl}")
    finally:
        ref.close()


def _derive_maturity_stages(conn: sqlite3.Connection) -> None:
    """Schema 8 gave knowledge a maturity stage: derive it for the items an older archive has, from the evidence they
    already carry. The ladder's own rules do it, so this is the one place storage calls up into a feature."""
    from ..knowledge.ladder import refresh_all

    refresh_all(conn)


# What a hub keeps of a session another computer shared as knowledge (source 'remote'): never that computer's raw
# analysis, the person's mood or friction notes. Hubs before schema 20 kept what computers sent of them.
_REMOTE_CLEARED = ("analysis_json", "sentiment", "friction_json", "analysis_reason")
_SESSION_TEXT = ("llm_title", "title", "summary", "goal", "outcome_note")
_SESSION_JSON = ("work_types_json", "tags_json", "highlights_json", "open_threads_json", "friction_json")


def scrub_analyses(conn: sqlite3.Connection) -> dict:
    """Schema 20: sessions shared with this computer as a hub (source 'remote') lose the raw analysis, mood and
    friction notes their computers used to send, and every session's title, analysis text and friction notes, and the
    shared sessions' lessons, are redacted again (titles and friction notes used to be stored as the model wrote them).
    Rows already clean are left alone, so a copy in Postgres (mirror.py) writes again only the rows that changed.
    Returns how many rows changed, by table."""
    from ..core.redact import redact, redact_json

    cleared = conn.execute(f"UPDATE sessions SET {', '.join(f'{c} = NULL' for c in _REMOTE_CLEARED)} "
                           f"WHERE source = 'remote' AND ({' OR '.join(f'{c} IS NOT NULL' for c in _REMOTE_CLEARED)})"
                           ).rowcount
    sessions = set()
    cols = _SESSION_TEXT + tuple(c for c in _SESSION_JSON if c not in _SESSION_TEXT)
    for r in conn.execute(f"SELECT id, {', '.join(cols)} FROM sessions WHERE llm_title IS NOT NULL "
                          "OR friction_json IS NOT NULL OR source = 'remote'").fetchall():
        new = {c: redact(r[c]) if isinstance(r[c], str) else r[c] for c in _SESSION_TEXT}
        new.update({c: redact_json(r[c]) for c in _SESSION_JSON})
        changed = {c: v for c, v in new.items() if v != r[c]}
        if changed:
            conn.execute(f"UPDATE sessions SET {', '.join(f'{c} = ?' for c in changed)} WHERE id = ?",
                         [*changed.values(), r["id"]])
            sessions.add(r["id"])
    lessons = 0
    for r in conn.execute("SELECT id, title, body, evidence, tags_json, case_json FROM knowledge WHERE session_id IN "
                          "(SELECT id FROM sessions WHERE source = 'remote')").fetchall():
        new = {c: redact(r[c]) if isinstance(r[c], str) else r[c] for c in ("title", "body", "evidence")}
        new.update({c: redact_json(r[c]) for c in ("tags_json", "case_json")})
        changed = {c: v for c, v in new.items() if v != r[c]}
        if changed:
            conn.execute(f"UPDATE knowledge SET {', '.join(f'{c} = ?' for c in changed)} WHERE id = ?",
                         [*changed.values(), r["id"]])
            lessons += 1
    return {"sessions_cleared": cleared, "sessions_redacted": len(sessions), "lessons_redacted": lessons}


def index_event_words(conn: sqlite3.Connection) -> None:
    """Schema 26: put the transcripts an archive already has into the word index (events_words_fts); later changes
    go in from events_words_pending (storage/sqlite.index_pending_words)."""
    from .fts import words_text

    conn.execute("DELETE FROM main.events_words_pending")
    conn.execute("INSERT INTO main.events_words_fts(events_words_fts) VALUES ('delete-all')")
    cur = conn.execute("SELECT id, text FROM main.events WHERE searchable = 1")
    while batch := cur.fetchmany(2000):
        conn.executemany("INSERT INTO main.events_words_fts(rowid, text) VALUES (?, ?)",
                         [(i, words_text(t)) for i, t in batch])


# The data changes an upgrade makes, in the order they were introduced. A new one goes here, under its own
# name and with no legacy_gate — never gate a step on SCHEMA_VERSION: the number is only a marker of the
# tables an archive has, and two steps may share it.
UPGRADE_STEPS = (
    UpgradeStep("derive-maturity-stages", _derive_maturity_stages, legacy_gate=lambda v: v < 8),
    UpgradeStep("scrub-remote-analyses", scrub_analyses, legacy_gate=lambda v: 0 < v < 20),
    UpgradeStep("index-event-words", index_event_words),
)
