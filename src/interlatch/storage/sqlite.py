"""Connections to the SQLite archive (a writable one is brought up to the current schema first), and the two query
helpers every feature uses."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .fts import words_text
from .migrations import init_schema


def connect(db_path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if readonly and db_path.exists():
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30, check_same_thread=False)
    else:
        conn = sqlite3.connect(db_path, timeout=60, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 60000")
    if not readonly:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        init_schema(conn)
        index_pending_words(conn)
    return conn


def index_pending_words(conn: sqlite3.Connection) -> int:
    """Bring the word index (events_words_fts) up to date with events, from the changes its triggers noted in
    events_words_pending: Interlatch's own writes (ingestion calls this before it commits), and those of an older
    Interlatch or a plain sqlite3 session, which have no words_text. Each event goes out with the text it was indexed
    with (the oldest 'remove' noted for it) and back in as it is now. The number of events brought up to date; 0 on an
    archive without the word index, or on a read-only connection, which leaves the queue to the next writable one."""
    try:
        if conn.execute("SELECT 1 FROM main.events_words_pending LIMIT 1").fetchone() is None:
            return 0
    except sqlite3.OperationalError:  # an archive from before schema 26
        return 0
    began = not conn.in_transaction
    try:
        if began:
            conn.execute("BEGIN IMMEDIATE")  # no other writer between reading the queue and emptying it
        queued = conn.execute("SELECT n, event_id, op, old_text FROM main.events_words_pending ORDER BY n").fetchall()
        first: dict[int, tuple] = {}
        for _, event_id, op, old_text in queued:
            first.setdefault(event_id, (op, old_text))
        conn.executemany("INSERT INTO main.events_words_fts(events_words_fts, rowid, text) VALUES ('delete', ?, ?)",
                         [(i, words_text(old)) for i, (op, old) in first.items() if op == "remove"])
        ids = list(first)
        for k in range(0, len(ids), 500):
            chunk = ids[k:k + 500]
            rows = conn.execute(f"SELECT id, text FROM main.events WHERE searchable = 1 AND id IN ({','.join('?' * len(chunk))})",
                                chunk).fetchall()
            conn.executemany("INSERT INTO main.events_words_fts(rowid, text) VALUES (?, ?)",
                             [(r[0], words_text(r[1])) for r in rows])
        if queued:
            conn.execute("DELETE FROM main.events_words_pending WHERE n <= ?", (queued[-1][0],))
        if began:
            conn.commit()
        return len(first)
    except sqlite3.OperationalError:  # read-only (or busy past the timeout): the next writable connection catches up
        if began and conn.in_transaction:
            conn.rollback()
        return 0


def rows(conn: sqlite3.Connection, sql: str, params=()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def one(conn: sqlite3.Connection, sql: str, params=()) -> dict | None:
    r = conn.execute(sql, params).fetchone()
    return dict(r) if r else None
