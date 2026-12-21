"""`interlatch export --lessons`: a project's trusted lessons as AGENTS.md or an Agent Skill."""

import json
import re
from pathlib import Path

import pytest

from interlatch.interfaces.exports import lessons as lx
from interlatch.knowledge.synthesize import GLOBAL

from friction_fixture import ago, make_archive

SECRET = "sk-ant-api03-SECRETSECRETSECRETSECRETSECRET"


@pytest.fixture()
def archive(tmp_path, monkeypatch):
    yield from make_archive(tmp_path, monkeypatch)


def _lesson(conn, project, title, body="", *, kind="gotcha", stage="established", status="active", pinned=0,
            scope="project", sessions=("s1", "s2"), updated=2):
    conn.execute(
        "INSERT INTO knowledge(session_id, project_path, project_name, kind, title, body, scope, confidence, source, "
        "fingerprint, status, pinned, created_at, updated_at, stage, confirmed_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'high', 'analysis', ?, ?, ?, ?, ?, ?, ?)",
        (sessions[0], project, Path(project).name, kind, title, body, scope, f"fp-{project}-{title}", status, pinned,
         ago(updated), ago(updated), stage, json.dumps(list(sessions))))


def test_only_trusted_active_lessons_go_most_trusted_first(archive):
    a, conn, cfg = archive["a"], archive["conn"], archive["cfg"]
    p = a.project("app")
    _lesson(conn, p, "Established one", stage="established")
    _lesson(conn, p, "Canonical one", stage="canonical", sessions=("s1", "s2", "s3"))
    _lesson(conn, p, "Pinned provisional", stage="provisional", pinned=1)
    _lesson(conn, p, "Provisional one", stage="provisional")
    _lesson(conn, p, "Superseded one", stage="canonical", status="superseded")
    _lesson(conn, p, "Dismissed one", stage="established", status="dismissed")
    _lesson(conn, p, "A todo", kind="todo", stage="canonical")
    _lesson(conn, a.project("other"), "Other project's", stage="canonical")
    titles = [k["title"] for k in lx.select_lessons(conn, cfg, p, limit=50)]
    assert titles == ["Pinned provisional", "Canonical one", "Established one"]
    assert [k["title"] for k in lx.select_lessons(conn, cfg, p, limit=2)] == titles[:2]


def test_global_takes_global_scope_lessons_from_every_project_but_excluded_ones(archive):
    a, conn, cfg = archive["a"], archive["conn"], archive["cfg"]
    _lesson(conn, a.project("app"), "Quote globs in zsh", scope="global")
    _lesson(conn, a.project("app"), "App-only rule")
    _lesson(conn, a.project("secret-client"), "Client rule", scope="global")
    cfg.exclude_projects = ["*/secret-client"]
    assert [k["title"] for k in lx.select_lessons(conn, cfg, GLOBAL, limit=50)] == ["Quote globs in zsh"]


def test_agents_md_is_one_redacted_line_per_lesson_grouped_by_kind(archive, tmp_path):
    a, conn, cfg = archive["a"], archive["conn"], archive["cfg"]
    p = a.project("app")
    _lesson(conn, p, "Run the suite with xdist", f"Use pytest -n auto with key {SECRET} set. Then wait.",
            kind="command")
    _lesson(conn, p, "Staging is shared", "Never migrate staging. It is shared with QA.", kind="gotcha")
    res = lx.export_lessons(conn, cfg, p, "agents", tmp_path / "out")
    text = (tmp_path / "out" / "AGENTS.md").read_text()
    assert res["written"] and res["lessons"] == 2 and text == res["text"]
    assert text.startswith(lx.MARKER + "\n")
    assert SECRET not in text
    assert text.index("## Gotchas") < text.index("## Commands")  # what prevents a mistake first
    assert "- **Staging is shared**: Never migrate staging." in text
    assert "It is shared with QA" not in text  # one sentence per line
    assert lx.export_lessons(conn, cfg, p, "agents", tmp_path / "out")["written"] is False  # unchanged


def test_skill_has_valid_frontmatter_and_full_bodies(archive, tmp_path):
    a, conn, cfg = archive["a"], archive["conn"], archive["cfg"]
    p = a.project("My App: v2")
    _lesson(conn, p, "Staging is shared", f'Never migrate staging. It is shared with QA: ask "first". Key {SECRET}.')
    res = lx.export_lessons(conn, cfg, p, "skill", tmp_path / "skills")
    path = tmp_path / "skills" / "my-app-v2-lessons" / "SKILL.md"
    assert res["path"] == path
    text = path.read_text()
    front = text.split("---\n")[1]
    name = re.search(r"^name: (.+)$", front, re.M).group(1)
    desc = re.search(r"^description: (.+)$", front, re.M).group(1)
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) and len(name) <= 64
    assert desc.startswith('"') and desc.endswith('"') and len(json.loads(desc)) <= 1024  # quoted: it holds ': '
    assert "It is shared with QA" in text and "_established, seen in 2 sessions_" in text
    assert SECRET not in text


def test_skill_name_is_always_valid():
    assert lx.skill_name("agents-chronicle") == "agents-chronicle-lessons"
    assert lx.skill_name("日本語 project!!") == "project-lessons"
    assert lx.skill_name("") == "project-lessons"
    long = lx.skill_name("x" * 200)
    assert len(long) <= 64 and long.endswith("-lessons")


def test_never_overwrites_a_file_interlatch_did_not_write(archive, tmp_path):
    a, conn, cfg = archive["a"], archive["conn"], archive["cfg"]
    p = a.project("app")
    _lesson(conn, p, "Staging is shared")
    mine = tmp_path / "AGENTS.md"
    mine.write_text("# My own rules\n")
    with pytest.raises(lx.LessonExportError, match="didn't write it"):
        lx.export_lessons(conn, cfg, p, "agents", tmp_path)
    assert mine.read_text() == "# My own rules\n"
    preview = lx.export_lessons(conn, cfg, p, "agents", tmp_path, dry_run=True)  # a preview still shows the text
    assert preview["blocked"] and not preview["written"] and mine.read_text() == "# My own rules\n"


def test_nothing_trusted_or_an_excluded_project_is_an_error(archive, tmp_path):
    a, conn, cfg = archive["a"], archive["conn"], archive["cfg"]
    p = a.project("app")
    _lesson(conn, p, "Only provisional", stage="provisional")
    with pytest.raises(lx.LessonExportError, match="no trusted lessons"):
        lx.export_lessons(conn, cfg, p, "skill", tmp_path)
    cfg.exclude_projects = ["*/app"]
    with pytest.raises(lx.LessonExportError, match="excluded"):
        lx.export_lessons(conn, cfg, p, "skill", tmp_path)
    assert not any(tmp_path.rglob("SKILL.md"))


def test_resolve_project_from_cwd_name_path_or_global(archive):
    a, conn = archive["a"], archive["conn"]
    p = a.project("app")
    _lesson(conn, p, "x")
    assert lx.resolve_project(conn, None, p + "/src/deep") == p
    assert lx.resolve_project(conn, None, "/elsewhere") is None
    assert lx.resolve_project(conn, "app", "/") == p
    assert lx.resolve_project(conn, p + "/", "/") == p
    assert lx.resolve_project(conn, "global", "/") == GLOBAL
    assert lx.resolve_project(conn, "nope", "/") is None


def test_cli_writes_the_skill(archive, tmp_path, capsys):
    from interlatch.interfaces.cli.main import main

    a, conn = archive["a"], archive["conn"]
    p = a.project("app")
    _lesson(conn, p, "Staging is shared", "Never migrate staging.")
    conn.commit()
    assert main(["export", "--lessons", "skill", "-p", "app", "--out", str(tmp_path / "s")]) == 0
    assert (tmp_path / "s" / "app-lessons" / "SKILL.md").exists()
    assert "1 lessons of app" in capsys.readouterr().out
    assert main(["export", "abc", "--lessons", "agents"]) == 2


def _fake_langsmith(tmp_path, exit_code=0):
    """A `langsmith` that records its argv and the folder it was asked to push."""
    log = tmp_path / "langsmith.log"
    exe = tmp_path / "bin" / "langsmith"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text(f'#!/bin/sh\necho "$@" > "{log}"\nfor a in "$@"; do last="$a"; done\n'
                   f'ls -A "$last" >> "{log}"\necho "Pushed commit abc123"\nexit {exit_code}\n')
    exe.chmod(0o755)
    return exe, log


def test_push_sends_only_the_exported_file_to_context_hub(archive, tmp_path):
    a, conn, cfg = archive["a"], archive["conn"], archive["cfg"]
    p = a.project("app")
    _lesson(conn, p, "Staging is shared")
    out = tmp_path / "skills"
    (out / "app-lessons").mkdir(parents=True)
    (out / "app-lessons" / "secret.env").write_text("TOKEN=x")  # next to the skill: must never go
    res = lx.export_lessons(conn, cfg, p, "skill", out)
    exe, log = _fake_langsmith(tmp_path)
    assert lx.push_context_hub(res["path"], "skill", res["name"], langsmith=str(exe)) == "Pushed commit abc123"
    argv, *listed = log.read_text().splitlines()
    assert argv.startswith("hub push app-lessons --type skill --dir ")
    assert listed == ["SKILL.md"]
    res = lx.export_lessons(conn, cfg, p, "agents", tmp_path / "a")
    lx.push_context_hub(res["path"], "agents", res["name"], langsmith=str(exe))
    argv, *listed = log.read_text().splitlines()
    assert " --type agent " in argv and listed == ["AGENTS.md"]


def test_push_failures_and_a_missing_cli_are_errors(archive, tmp_path, monkeypatch):
    a, conn, cfg = archive["a"], archive["conn"], archive["cfg"]
    p = a.project("app")
    _lesson(conn, p, "Staging is shared")
    res = lx.export_lessons(conn, cfg, p, "skill", tmp_path)
    exe, _ = _fake_langsmith(tmp_path, exit_code=3)
    with pytest.raises(lx.LessonExportError, match="exit 3"):
        lx.push_context_hub(res["path"], "skill", res["name"], langsmith=str(exe))
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(lx.LessonExportError, match="langchain-langsmith-cli"):
        lx.push_context_hub(res["path"], "skill", res["name"])


def test_hub_handle_starts_with_a_letter():
    assert lx.hub_handle("app") == "app-lessons"
    assert lx.hub_handle("2026 plans") == "p-2026-plans-lessons"
