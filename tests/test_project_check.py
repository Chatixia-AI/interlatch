"""The project check (projects/check.py): sessions filed under the wrong project, proposed from evidence, moved only
when you apply a move, kept when a transcript is read again, and put back by undo."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import CWD, SID, _line
from interlatch.core import paths
from interlatch.core.machine import local_machine_id
from interlatch.core.paths import scratch_folder
from interlatch.ingestion.service import sync
from interlatch.projects import check
from interlatch.projects.chat_links import Linker, link_pending
from interlatch.projects.routing import resolver
from interlatch.storage.sqlite import connect


@pytest.fixture()
def world(env, tmp_path, monkeypatch):
    """Real folders (the check reads .git), none of them a temporary folder for this test."""
    monkeypatch.setattr(paths, "TEMP_ROOTS", [])
    root = tmp_path / "Projects"
    for repo in ("app", "watchme", "homesim"):
        (root / repo / ".git").mkdir(parents=True)
    (root / "app" / "src").mkdir()
    (root / "notes").mkdir()
    conn = connect(env["cfg"].db_path)
    yield {"cfg": env["cfg"], "conn": conn, "root": root, "me": local_machine_id(env["cfg"])}
    conn.close()


def add(w, sid, folder, edits=None, title=""):
    """A session of this computer that ran in `folder` and edited {file: times}."""
    path = str(folder)
    w["conn"].execute("INSERT INTO sessions(id, source, agent, project_path, project_name, title, machine_id, started_at) "
                      "VALUES (?, 'transcript', 'claude', ?, ?, ?, ?, '2026-11-01T00:00:00Z')",
                      (sid, path, Path(path).name, title, w["me"]))
    for f, n in (edits or {}).items():
        w["conn"].execute("INSERT INTO session_files(session_id, path, edits) VALUES (?, ?, ?)", (sid, str(f), n))
    w["conn"].commit()


def moves(w) -> dict[str, dict]:
    return {m["key"]: m for m in check.scan(w["cfg"], w["conn"])}


def project_of(conn, sid):
    return conn.execute("SELECT project_path FROM sessions WHERE id = ?", (sid,)).fetchone()[0]


def test_a_folder_inside_a_repository_is_the_repositorys_project(world):
    r = world["root"]
    add(world, "s-app", r / "app")
    add(world, "s-src", r / "app" / "src")
    got = moves(world)
    assert got[f"folder:{r / 'app' / 'src'}"]["to_path"] == str(r / "app")
    assert got[f"folder:{r / 'app' / 'src'}"]["reason"] == "subfolder"
    assert f"folder:{r / 'app'}" not in got  # a repository's own folder stays


def test_a_worktree_is_its_main_repositorys_project(world):
    r = world["root"]
    wt = r / "app-feature"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {r / 'app' / '.git' / 'worktrees' / 'app-feature'}\n")
    add(world, "s-wt", wt)
    got = moves(world)[f"folder:{wt}"]
    assert (got["to_path"], got["reason"]) == (str(r / "app"), "worktree")


def test_a_session_whose_edits_landed_in_another_project_is_proposed_there(world):
    r = world["root"]
    add(world, "s-wm", r / "watchme")
    add(world, "s-hs", r / "homesim", {r / "watchme" / f"f{i}.py": 1 for i in range(5)}, title="Tapo PTZ")
    add(world, "s-few", r / "homesim", {r / "watchme" / f"g{i}.py": 1 for i in range(4)})  # its own project: 5 needed
    add(world, "s-mixed", r / "homesim", {r / "watchme" / "a.py": 3, r / "homesim" / "b.py": 3})
    add(world, "s-home", r / "homesim", {r / "homesim" / "c.py": 9})
    got = moves(world)
    m = got["session:s-hs"]
    assert (m["from_path"], m["to_path"], m["reason"]) == (str(r / "homesim"), str(r / "watchme"), "edits")
    assert m["evidence"]["edits"] == 5 and m["evidence"]["total"] == 5 and m["evidence"]["title"] == "Tapo PTZ"
    assert not {"session:s-few", "session:s-mixed", "session:s-home"} & set(got)


def test_a_session_started_in_a_parent_folder_needs_less(world):
    r = world["root"]
    add(world, "s-wm", r / "watchme")
    add(world, "s-parent", r, {r / "watchme" / "a.py": 2, r / "watchme" / "b.py": 1})  # Projects holds every project
    add(world, "s-notes", r, {r / "notes" / "todo.md": 9})  # notes is no project: no session ran there
    got = moves(world)
    assert got["session:s-parent"]["to_path"] == str(r / "watchme")
    assert "session:s-notes" not in got


def test_no_move_into_a_parent_folder_or_a_temporary_one(world, monkeypatch, tmp_path):
    r = world["root"]
    scratch = tmp_path / "scratchpad"
    scratch.mkdir()
    monkeypatch.setattr(paths, "TEMP_ROOTS", [str(scratch)])
    add(world, "s-parent", r)
    add(world, "s-app", r / "app")
    add(world, "s-scratch", scratch, {r / "app" / "x.py": 3})  # what a scratchpad session edited is its project
    add(world, "s-up", r / "app", {r / "README.md": 9, scratch / "t.py": 9})  # a parent folder, a scratchpad: neither
    got = moves(world)
    assert got["session:s-scratch"]["to_path"] == str(r / "app")
    assert "session:s-up" not in got
    assert not [k for k in got if k.startswith("folder:")]


def test_edits_in_a_subfolder_count_for_its_repository(world):
    r = world["root"]
    add(world, "s-app", r / "app")
    add(world, "s-src", r / "app" / "src", {r / "app" / "main.py": 9})  # the folder move covers it
    add(world, "s-wm", r / "watchme", {r / "app" / "src" / "x.py": 9})
    got = moves(world)
    assert "session:s-src" not in got
    assert got["session:s-wm"]["to_path"] == str(r / "app")


def test_refresh_keeps_your_answers_and_lets_unsupported_moves_go_stale(world):
    r, conn, cfg = world["root"], world["conn"], world["cfg"]
    add(world, "s-wm", r / "watchme")
    add(world, "s-a", r / "homesim", {r / "watchme" / f"a{i}.py": 1 for i in range(5)})
    add(world, "s-b", r / "homesim", {r / "watchme" / f"b{i}.py": 1 for i in range(5)})
    assert check.refresh(cfg, conn) == {"new": 2, "updated": 0, "stale": 0}
    a, b = (check.list_moves(conn)[i]["id"] for i in (0, 1))
    assert check.dismiss(conn, a) == {"ok": True}
    conn.execute("DELETE FROM session_files WHERE session_id = 's-b'")  # the evidence is gone
    conn.commit()
    assert check.refresh(cfg, conn) == {"new": 0, "updated": 0, "stale": 1}
    assert {m["id"]: m["status"] for m in check.list_moves(conn, None)} == {a: "dismissed", b: "stale"}
    assert check.refresh(cfg, conn)["new"] == 0  # a dismissed move never comes back
    assert check.dismiss(conn, a)["ok"] is False


def test_apply_and_undo_a_session_move(world):
    r, conn, cfg = world["root"], world["conn"], world["cfg"]
    add(world, "s-wm", r / "watchme")
    add(world, "s-hs", r / "homesim", {r / "watchme" / f"f{i}.py": 1 for i in range(5)})
    conn.execute("INSERT INTO knowledge(session_id, project_path, project_name, kind, title, fingerprint) "
                 "VALUES ('s-hs', ?, 'homesim', 'fix', 'PTZ homing', 'fp1')", (str(r / "homesim"),))
    for p in ("homesim", "watchme"):
        conn.execute("INSERT INTO project_kb(project_path, project_name, knowledge_max_id) VALUES (?, ?, 7)", (str(r / p), p))
    conn.commit()
    check.refresh(cfg, conn)
    mid = check.list_moves(conn)[0]["id"]
    assert check.apply(cfg, conn, mid) == {"ok": True, "moved": 1}
    s = conn.execute("SELECT project_path, project_name, machine_path FROM sessions WHERE id = 's-hs'").fetchone()
    assert tuple(s) == (str(r / "watchme"), "watchme", str(r / "homesim"))  # where it ran is kept
    assert conn.execute("SELECT project_path FROM knowledge WHERE fingerprint = 'fp1'").fetchone()[0] == str(r / "watchme")
    assert {k for (k,) in conn.execute("SELECT knowledge_max_id FROM project_kb")} == {0}  # both rebuilt
    assert check.refresh(cfg, conn)["new"] == 0 and check.get(conn, mid)["status"] == "applied"
    assert check.apply(cfg, conn, mid)["ok"] is False
    assert check.undo(cfg, conn, mid) == {"ok": True, "moved": 1}
    s = conn.execute("SELECT project_path, machine_path FROM sessions WHERE id = 's-hs'").fetchone()
    assert tuple(s) == (str(r / "homesim"), None)
    assert conn.execute("SELECT project_path FROM knowledge WHERE fingerprint = 'fp1'").fetchone()[0] == str(r / "homesim")
    assert check.get(conn, mid)["status"] == "new"


def test_a_folder_move_files_its_sessions_and_the_ones_to_come(world):
    r, conn, cfg = world["root"], world["conn"], world["cfg"]
    add(world, "s-app", r / "app")
    add(world, "s-src", r / "app" / "src")
    add(world, "s-deep", r / "app" / "src" / "lib")
    check.refresh(cfg, conn)
    mid = check.list_moves(conn)[0]["id"]
    assert check.apply(cfg, conn, mid) == {"ok": True, "moved": 2}
    assert {project_of(conn, s) for s in ("s-src", "s-deep")} == {str(r / "app")}
    # a session that starts there later is filed under the repository as it is recorded
    assert resolver(cfg, conn, fresh=True).resolve(world["me"], str(r / "app" / "src" / "new")) == str(r / "app")
    assert check.undo(cfg, conn, mid) == {"ok": True, "moved": 2}
    assert (project_of(conn, "s-src"), project_of(conn, "s-deep")) == (str(r / "app" / "src"), str(r / "app" / "src" / "lib"))


def test_a_folder_move_leaves_a_session_you_moved_yourself(world):
    r, conn, cfg = world["root"], world["conn"], world["cfg"]
    add(world, "s-wm", r / "watchme")
    add(world, "s-app", r / "app")
    add(world, "s-src", r / "app" / "src", {r / "watchme" / f"f{i}.py": 1 for i in range(5)})
    check.refresh(cfg, conn)
    by_key = {m["key"]: m["id"] for m in check.list_moves(conn)}
    check.apply(cfg, conn, by_key["session:s-src"])
    check.apply(cfg, conn, by_key[f"folder:{r / 'app' / 'src'}"])
    assert project_of(conn, "s-src") == str(r / "watchme")


def test_an_applied_move_is_kept_when_the_transcript_is_read_again(synced):
    conn, cfg, env = synced["conn"], synced["cfg"], synced
    assert project_of(conn, SID) == CWD
    conn.execute("INSERT INTO project_moves(key, kind, session_id, from_path, to_path, reason, status) "
                 "VALUES (?, 'session', ?, ?, '/Users/test/Projects/other', 'edits', 'new')", (f"session:{SID}", SID, CWD))
    conn.commit()
    mid = conn.execute("SELECT id FROM project_moves").fetchone()[0]
    assert check.apply(cfg, conn, mid)["moved"] == 1
    with open(env["main"], "a") as fh:
        fh.write(_line(type="user", uuid="u-more", timestamp="2026-09-20T11:00:00.000Z", origin={"kind": "human"},
                       message={"role": "user", "content": "one more thing"}) + "\n")
    assert sync(cfg, conn).sessions_updated == 1
    s = conn.execute("SELECT project_path, project_name, machine_path FROM sessions WHERE id = ?", (SID,)).fetchone()
    assert tuple(s) == ("/Users/test/Projects/other", "other", CWD)
    check.undo(cfg, conn, mid)
    assert project_of(conn, SID) == CWD


@pytest.mark.parametrize("path, want", [
    ("/tmp/x", True), ("/private/tmp/claude-501/abc/scratchpad/smoke", True), ("/", True),
    ("relative/folder", False), ("/srv/projects/app", False),
])
def test_scratch_folders(path, want, monkeypatch):
    monkeypatch.setattr(paths, "TEMP_ROOTS", ["/tmp", "/private/tmp"])
    assert scratch_folder(path) is want


def test_home_and_the_folders_above_it_are_scratch(monkeypatch):
    monkeypatch.setattr(paths, "TEMP_ROOTS", [])  # the tests' home folder is itself a temporary one
    home = str(Path.home())
    assert scratch_folder(home) and scratch_folder(str(Path(home).parent))
    assert not scratch_folder(str(Path(home) / "Projects" / "app"))


def test_no_chat_is_linked_to_a_scratch_folder_and_old_links_are_checked_again(env, monkeypatch, tmp_path):
    scratch = tmp_path / "scratchpad" / "smoke"
    monkeypatch.setattr(paths, "TEMP_ROOTS", [str(tmp_path / "scratchpad")])
    conn = connect(env["cfg"].db_path)
    conn.execute("INSERT INTO sessions(id, source, agent, project_path, project_name, started_at) "
                 "VALUES ('s-smoke', 'transcript', 'claude', ?, 'smoke', '2026-10-01')", (str(scratch),))
    conn.execute("INSERT INTO sessions(id, source, agent, project_path, project_name, title, files_sig, link_project, "
                 "link_state, link_by, link_sig, started_at) VALUES ('c1', 'claude-ai-export', 'claude-ai', 'claude.ai', "
                 "'claude.ai', 'Laptop smoke damage', 'v1', ?, 'suggested', 'rules', 'v1', '2026-10-02')", (str(scratch),))
    conn.execute("INSERT INTO events(session_id, seq, kind, text) VALUES ('c1', 1, 'prompt', 'my laptop let out smoke')")
    conn.commit()
    assert str(scratch) not in Linker(conn).projects
    link_pending(conn)
    assert tuple(conn.execute("SELECT link_project, link_by, link_sig FROM sessions WHERE id = 'c1'").fetchone()) == (None, None, "v1")
    conn.close()
