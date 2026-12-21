"""`interlatch export --all`: the archive as one .zip with a manifest, a JSON file per session and lessons.jsonl."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile

import pytest

from conftest import SECRET, SID
from interlatch.interfaces.exports.archive import SCHEMA, VERSION, ArchiveError, Filters, write_archive

OTHER = "99999999-8888-7777-6666-555555555555"


def _second_session(conn, *, project="other-app", path="/Users/test/Projects/other-app", agent="codex",
                    started="2026-11-01T09:00:00Z"):
    """A copy of the fixture session in another project, by another agent, on a later date."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(sessions)")]
    changed = {"id": OTHER, "project_name": project, "project_path": path, "agent": agent, "started_at": started}
    select = ", ".join("?" if c in changed else c for c in cols)
    conn.execute(f"INSERT INTO sessions ({', '.join(cols)}) SELECT {select} FROM sessions WHERE id = ?",
                 [changed[c] for c in cols if c in changed] + [SID])
    conn.commit()


def _lesson(conn, title, *, session=SID, project="demo-app", path="/Users/test/Projects/demo-app", agent="claude",
            status="active", source="analysis", confirmed=None, body="Use the raw body."):
    cur = conn.execute(
        "INSERT INTO knowledge (session_id, project_path, project_name, kind, title, body, scope, source, agent, status, "
        "stage, confirmed_json, created_at, updated_at, fingerprint) VALUES (?, ?, ?, 'gotcha', ?, ?, 'project', ?, ?, ?, "
        "'established', ?, '2026-11-02T00:00:00Z', '2026-11-02T00:00:00Z', ?)",
        (session, path, project, title, body, source, agent, status, json.dumps(confirmed or []), title))
    conn.commit()
    return cur.lastrowid


def _read(path):
    z = zipfile.ZipFile(path)
    names = z.namelist()
    manifest = json.loads(z.read("interlatch-archive/manifest.json"))
    lessons = [json.loads(line) for line in z.read("interlatch-archive/lessons.jsonl").decode().splitlines()]
    return z, names, manifest, lessons


def test_whole_archive_with_manifest_sessions_and_lessons(synced, tmp_path):
    conn, cfg = synced["conn"], synced["cfg"]
    _second_session(conn)
    kept = _lesson(conn, "Stripe needs the raw body", confirmed=[OTHER], body=f"key {SECRET} must not leak")
    _lesson(conn, "Old idea", status="superseded")
    _lesson(conn, "A teammate's lesson", source="team")

    dest = tmp_path / "all.zip"
    manifest = write_archive(conn, cfg, Filters(), dest)
    z, names, on_disk, lessons = _read(dest)

    assert on_disk == manifest
    assert manifest["schema"] == SCHEMA and manifest["version"] == VERSION and manifest["interlatch_version"]
    total = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    assert manifest["counts"]["sessions"] == total == len(manifest["sessions"])
    entry = next(s for s in manifest["sessions"] if s["id"] == SID)
    session = json.loads(z.read(f"interlatch-archive/{entry['file']}"))
    assert session["chronicle_export"] == 1 and session["session"]["id"] == SID and session["events"]
    assert SECRET not in z.read(f"interlatch-archive/{entry['file']}").decode()

    # only active lessons of this computer's own: superseded ones and teammates' stay out
    titles = [x["title"] for x in lessons]
    assert "Stripe needs the raw body" in titles and "Old idea" not in titles and "A teammate's lesson" not in titles
    lesson = next(x for x in lessons if x["id"] == kept)
    assert lesson["id"] == kept and lesson["source_session"] == SID and lesson["confirmed_by"] == [OTHER]
    assert lesson["kind"] == "gotcha" and lesson["stage"] == "established" and lesson["agent"] == "claude"
    assert SECRET not in json.dumps(lesson)
    active_own = conn.execute("SELECT COUNT(*) FROM knowledge WHERE status = 'active' AND source != 'team'").fetchone()[0]
    assert manifest["counts"]["lessons"] == len(lessons) == active_own and manifest["counts"]["raw_transcripts"] == 0
    assert not any("/raw/" in n for n in names)
    assert not list(tmp_path.glob(".*.partial"))


def test_filters_by_project_agent_and_date(synced, tmp_path):
    conn, cfg = synced["conn"], synced["cfg"]
    _second_session(conn)
    _lesson(conn, "demo lesson")
    _lesson(conn, "other lesson", session=OTHER, project="other-app", path="/Users/test/Projects/other-app",
            agent="codex")

    m = write_archive(conn, cfg, Filters(project="other-app"), tmp_path / "p.zip")
    assert [s["id"] for s in m["sessions"]] == [OTHER] and m["counts"]["lessons"] == 1

    m = write_archive(conn, cfg, Filters(agent="codex"), tmp_path / "a.zip")
    assert [s["id"] for s in m["sessions"]] == [OTHER]
    assert [x["title"] for x in _read(tmp_path / "a.zip")[3]] == ["other lesson"]

    m = write_archive(conn, cfg, Filters(since="2026-10-15T00:00:00Z"), tmp_path / "d.zip")
    assert [s["id"] for s in m["sessions"]] == [OTHER]  # the fixture session started in September
    assert m["filters"]["since"] == "2026-10-15T00:00:00Z"


def test_excluded_projects_never_go(synced, tmp_path):
    conn, cfg = synced["conn"], synced["cfg"]
    _second_session(conn)
    _lesson(conn, "secret project lesson", session=OTHER, project="other-app", path="/Users/test/Projects/other-app")
    cfg.exclude_projects = ["/Users/test/Projects/other-*"]

    m = write_archive(conn, cfg, Filters(), tmp_path / "x.zip")
    assert OTHER not in [s["id"] for s in m["sessions"]] and m["counts"]["sessions"] >= 1
    assert "secret project lesson" not in [x["title"] for x in _read(tmp_path / "x.zip")[3]]


def test_sessions_that_share_a_short_id_and_title_get_their_own_files(synced, tmp_path):
    """Codex ids are time-ordered: two sessions started in the same minute share the first 8 characters."""
    conn, cfg = synced["conn"], synced["cfg"]
    twin = SID[:8] + "-0000-7000-8000-000000000000"
    cols = [r[1] for r in conn.execute("PRAGMA table_info(sessions)")]
    conn.execute(f"INSERT INTO sessions ({', '.join(cols)}) SELECT {', '.join('?' if c == 'id' else c for c in cols)} "
                 "FROM sessions WHERE id = ?", [twin, SID])
    conn.commit()
    m = write_archive(conn, cfg, Filters(raw=True), tmp_path / "t.zip")
    z = zipfile.ZipFile(tmp_path / "t.zip")
    names = z.namelist()
    assert len(names) == len(set(names))
    files = {s["id"]: s["file"] for s in m["sessions"]}
    assert files[SID] != files[twin] and SID in files[SID] and twin in files[twin]
    assert json.loads(z.read(f"interlatch-archive/{files[twin]}"))["session"]["id"] == twin


def test_raw_adds_the_original_transcripts(synced, tmp_path):
    conn, cfg = synced["conn"], synced["cfg"]
    m = write_archive(conn, cfg, Filters(raw=True), tmp_path / "r.zip")
    z, names, _, _ = _read(tmp_path / "r.zip")
    raws = [n for n in names if n.startswith("interlatch-archive/raw/")]
    assert m["counts"]["raw_transcripts"] == len(raws) >= 1
    assert next(s for s in m["sessions"] if s["id"] == SID)["raw"] is True
    assert z.read(next(n for n in raws if SID[:8] in n)).startswith(b"{")  # decompressed, the agent's own JSONL


def test_bad_filters_and_existing_files_are_refused(synced, tmp_path):
    conn, cfg = synced["conn"], synced["cfg"]
    with pytest.raises(ArchiveError, match="unknown agent 'gpt'"):
        write_archive(conn, cfg, Filters(agent="gpt"), tmp_path / "a.zip")
    with pytest.raises(ArchiveError, match="no project named 'nope'"):
        write_archive(conn, cfg, Filters(project="nope"), tmp_path / "b.zip")
    with pytest.raises(ArchiveError, match="does not exist"):
        write_archive(conn, cfg, Filters(), tmp_path / "missing" / "c.zip")
    out = tmp_path / "out"
    out.mkdir()
    taken = out / "taken.zip"
    taken.write_bytes(b"keep me")
    with pytest.raises(ArchiveError, match="already exists"):
        write_archive(conn, cfg, Filters(), taken)
    assert taken.read_bytes() == b"keep me"
    assert sorted(p.name for p in out.iterdir()) == ["taken.zip"]  # nothing half-written left beside it


def _cli(*args):
    return subprocess.run([sys.executable, "-m", "interlatch", "export", *args], capture_output=True, text=True,
                          env={**os.environ})


def test_from_the_command_line(synced, tmp_path):
    r = _cli("--all", "--out", str(tmp_path))
    assert r.returncode == 0, r.stderr
    [written] = tmp_path.glob("interlatch-archive-*.zip")
    assert "sessions" in r.stdout and json.loads(zipfile.ZipFile(written).read("interlatch-archive/manifest.json"))

    again = _cli("--all", "--out", str(written))
    assert again.returncode == 2 and "already exists" in again.stderr

    bad = _cli("--all", "--since", "last tuesday", "--out", str(tmp_path / "x.zip"))
    assert bad.returncode == 2 and "is not a date" in bad.stderr
    mixed = _cli("--all", SID[:8])
    assert mixed.returncode == 2 and "takes no session ids" in mixed.stderr
    lonely = _cli("--raw", SID[:8])
    assert lonely.returncode == 2 and "only work with --all" in lonely.stderr
    # -p/--project is shared with --lessons: it must reach the lessons export, not the --all-only check
    lessons = _cli("--lessons", "agents", "-p", "no-such-project", "--dry-run")
    assert lessons.returncode == 2 and "no recorded project" in lessons.stderr and "--all" not in lessons.stderr
    both = _cli("--lessons", "agents", "--all")
    assert both.returncode == 2 and "separate exports" in both.stderr
    assert not (tmp_path / "x.zip").exists()
