"""Export a project's trusted lessons as an instruction file other agents and tools read: AGENTS.md or an Agent Skill.

Which lessons: active ones (not superseded or dismissed) that earned trust, meaning stage established or canonical,
or that you pinned. To-dos are left out. "global" exports the lessons the analysis marked useful beyond one project,
from every project. Sessions in excluded projects never contribute, and every text is redacted.

- AGENTS.md: one line per lesson (what an agent reads at the start of every session), the most trusted first, capped
  so the file stays short.
- Skill: <out>/<name>/SKILL.md with the frontmatter Agent Skills need (name, description), every lesson with its
  body, grouped by kind. An agent loads it only when the description says it applies.

The file is Interlatch's: it starts with a marker line, and an export overwrites a file only when that marker is
there. Hand-written AGENTS.md and SKILL.md files are refused, never merged into. (Interlatch's own block inside
your CLAUDE.md or AGENTS.md is a different thing: `interlatch suggest` manages it, line by line.)

`--push context-hub` also sends the file to LangSmith's Context Hub as a skill or agent repo, through the user's own
`langsmith` CLI (`langsmith hub push`, its login or LANGSMITH_API_KEY). It pushes a temporary folder holding only that
file, so nothing else next to it goes. Each push is a new commit of the repo; nothing is pushed without the flag.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from ...core.config import Config
from ...core.redact import redact
from ...core.util import local_str, one_line, utcnow_iso
from ...knowledge.instructions import first_sentence
from ...knowledge.ladder import STAGE_RANK, TRUSTED, confirmations
from ...knowledge.synthesize import GLOBAL
from ...projects.labels import project_labels

FORMATS = ("agents", "skill")
MARKER = "<!-- Written by `interlatch export --lessons`; an export overwrites this file. -->"
AGENTS_LIMIT = 40  # lines in an AGENTS.md: it is read at the start of every session
SKILL_LIMIT = 300
BODY_CHARS = 1200  # of each lesson's body in a skill
LINE_CHARS = 300
SKILL_NAME_CHARS = 64  # Agent Skills: lowercase letters, digits and hyphens, at most 64
DESCRIPTION_CHARS = 1024
# The order sections appear in: what prevents a mistake first
KIND_ORDER = ("gotcha", "fix", "command", "preference", "decision", "pattern", "fact", "learning", "reference")
KIND_HEADING = {"gotcha": "Gotchas", "fix": "Fixes", "command": "Commands", "preference": "Preferences",
                "decision": "Decisions", "pattern": "Patterns", "fact": "Facts", "learning": "Learnings",
                "reference": "References"}
LEFT_OUT_KINDS = ("todo",)


class LessonExportError(ValueError):
    pass


def select_lessons(conn: sqlite3.Connection, cfg: Config, project: str, *, limit: int) -> list[dict]:
    """The trusted lessons of `project` (a project path, or GLOBAL), most trusted first."""
    marks = ",".join("?" * len(TRUSTED))
    left_out = ",".join("?" * len(LEFT_OUT_KINDS))
    where = "scope = 'global'" if project == GLOBAL else "project_path = ?"
    params = [] if project == GLOBAL else [project]
    rows = conn.execute(
        f"SELECT id, project_path, kind, title, body, stage, pinned, confirmed_json, session_id, updated_at, created_at "
        f"FROM knowledge WHERE status = 'active' AND (stage IN ({marks}) OR pinned = 1) "
        f"AND kind NOT IN ({left_out}) AND {where}",
        [*TRUSTED, *LEFT_OUT_KINDS, *params]).fetchall()
    items = [dict(r) for r in rows if not cfg.is_excluded(r["project_path"])]
    items.sort(key=lambda k: k["updated_at"] or k["created_at"] or "", reverse=True)  # newest first among equals
    items.sort(key=lambda k: (-int(bool(k["pinned"])), -STAGE_RANK.get(k["stage"], 0), -len(confirmations(k))))
    return items[:limit]


def resolve_project(conn: sqlite3.Connection, ref: str | None, cwd: str) -> str | None:
    """A project path from what the user typed: "global", a path, a project's name or label; or, with nothing typed,
    the recorded project that holds `cwd` (the deepest one). None when nothing matches."""
    if ref and ref.lower() in ("global", GLOBAL):
        return GLOBAL
    paths = [r[0] for r in conn.execute("SELECT DISTINCT project_path FROM knowledge WHERE project_path IS NOT NULL")]
    if not ref:
        cwd = cwd.rstrip("/")
        held = [p for p in paths if cwd == p.rstrip("/") or cwd.startswith(p.rstrip("/") + "/")]
        return max(held, key=len, default=None)
    expanded = str(Path(ref).expanduser()).rstrip("/")
    for p in paths:
        if p.rstrip("/") == expanded:
            return p
    labels = project_labels(conn)
    low = ref.lower()
    named = [p for p in paths if (labels.get(p) or "").lower() == low or p.rstrip("/").lower().endswith("/" + low)]
    return named[0] if len(named) == 1 else None


def project_name(conn: sqlite3.Connection, project: str) -> str:
    if project == GLOBAL:
        return "Global"
    return project_labels(conn).get(project) or project.rstrip("/").rsplit("/", 1)[-1] or project


def skill_name(name: str) -> str:
    """"agents-chronicle lessons" → "agents-chronicle-lessons": what Agent Skills accept as a name."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    base = (slug or "project")[:SKILL_NAME_CHARS - len("-lessons")].rstrip("-")
    return f"{base}-lessons"


def _text(s: str | None) -> str:
    return redact(re.sub(r"\s+", " ", s or "").strip())


def _line(k: dict) -> str:
    title = _text(k["title"]).rstrip(".")
    sentence = _text(first_sentence(k.get("body")))
    return one_line(f"**{title}**" + (f": {sentence}" if sentence and sentence.rstrip(".") != title else ""), LINE_CHARS)


def _by_kind(items: list[dict]) -> list[tuple[str, list[dict]]]:
    groups: dict[str, list[dict]] = {}
    for k in items:
        groups.setdefault(k["kind"], []).append(k)
    order = [kind for kind in KIND_ORDER if kind in groups] + sorted(set(groups) - set(KIND_ORDER))
    return [(kind, groups[kind]) for kind in order]


def _heading(kind: str) -> str:
    return KIND_HEADING.get(kind, kind.capitalize())


def agents_md(name: str, items: list[dict]) -> str:
    """AGENTS.md: a short intro and one line per lesson, grouped by kind."""
    out = [MARKER, "", f"# {name}: lessons from past sessions", "",
           f"What earlier coding-agent sessions on {'your projects' if name == 'Global' else name} learned and confirmed, "
           f"exported by Interlatch on {local_str(utcnow_iso(), '%Y-%m-%d')}. Follow these unless the user says "
           "otherwise; if one turns out to be wrong, say so.", ""]
    for kind, group in _by_kind(items):
        out += [f"## {_heading(kind)}", ""] + [f"- {_line(k)}" for k in group] + [""]
    return "\n".join(out).rstrip() + "\n"


def skill_md(name: str, items: list[dict]) -> tuple[str, str]:
    """(skill name, SKILL.md): frontmatter, then every lesson with its body, grouped by kind."""
    slug = skill_name(name)
    kinds = ", ".join(_heading(kind).lower() for kind, _ in _by_kind(items))
    where = "any project" if name == "Global" else f"the {name} project"
    description = one_line(
        f"Lessons learned and confirmed in past coding-agent sessions on {where} ({kinds}). Use when working on "
        f"{where}, before changing how it is built, tested, run or deployed, or when something there fails in a way "
        "that may have happened before.", DESCRIPTION_CHARS)
    out = ["---", f"name: {slug}", f"description: {_yaml(description)}", "---", "", MARKER, "",
           f"# {name}: lessons from past sessions", "",
           f"Exported by Interlatch on {local_str(utcnow_iso(), '%Y-%m-%d')} from the lessons that recurred across "
           "sessions or that the user pinned. Each is marked with how much evidence it has. Follow them unless the "
           "user says otherwise; if one turns out to be wrong, say so.", ""]
    for kind, group in _by_kind(items):
        out += [f"## {_heading(kind)}", ""]
        for k in group:
            out.append(f"### {one_line(_text(k['title']), 200)}")
            out.append(f"_{_evidence(k)}_")
            body = redact((k.get("body") or "").strip())
            if body:
                out += ["", body if len(body) <= BODY_CHARS else body[:BODY_CHARS].rstrip() + " …"]
            out.append("")
    return slug, "\n".join(out).rstrip() + "\n"


def _evidence(k: dict) -> str:
    n = len(confirmations(k))
    parts = ["pinned by the user" if k.get("pinned") else k["stage"]]
    if n > 1:
        parts.append(f"seen in {n} sessions")
    return ", ".join(parts)


def _yaml(text: str) -> str:
    """A one-line YAML scalar, quoted (a description may hold ': ' or start with a character YAML treats specially)."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def target_path(fmt: str, out: Path, name: str) -> Path:
    """Where an export goes: <out>/AGENTS.md, or <out>/<skill name>/SKILL.md (out may name the file itself)."""
    if fmt == "agents":
        return out if out.suffix.lower() == ".md" else out / "AGENTS.md"
    return out if out.name == "SKILL.md" else out / skill_name(name) / "SKILL.md"


def export_lessons(conn: sqlite3.Connection, cfg: Config, project: str, fmt: str, out: Path, *,
                   limit: int | None = None, dry_run: bool = False) -> dict:
    """Write the export and say what was written: {path, lessons, text, written}. Raises LessonExportError when there
    is nothing to export or the target is a file Interlatch didn't write."""
    if fmt not in FORMATS:
        raise LessonExportError(f"unknown format {fmt!r}: use one of {', '.join(FORMATS)}")
    if project != GLOBAL and cfg.is_excluded(project):
        raise LessonExportError(f"{project} is excluded ([sources] exclude_projects): nothing of it is exported")
    name = project_name(conn, project)
    items = select_lessons(conn, cfg, project, limit=limit or (AGENTS_LIMIT if fmt == "agents" else SKILL_LIMIT))
    if not items:
        raise LessonExportError(f"no trusted lessons for {name} yet: a lesson is exported once it recurs in two "
                                "sessions (established) or you pin it")
    text = agents_md(name, items) if fmt == "agents" else skill_md(name, items)[1]
    path = target_path(fmt, out, name)
    blocked = path.exists() and MARKER not in path.read_text(errors="replace")
    if blocked and not dry_run:
        raise LessonExportError(f"{path} exists and Interlatch didn't write it; choose another --out "
                                "(an export only overwrites its own files)")
    written = False
    if not dry_run and (not path.exists() or path.read_text(errors="replace") != text):
        from ...knowledge.instructions import write_atomic

        write_atomic(path, text, cfg=cfg)
        written = True
    return {"path": path, "lessons": len(items), "text": text, "written": written, "name": name, "blocked": blocked}


# ---------------------------------------------------------------- LangSmith Context Hub
PUSH_TARGETS = ("context-hub",)
LANGSMITH_INSTALL = "uv tool install langchain-langsmith-cli"  # the official CLI's PyPI name (not `langsmith-cli`)
PUSH_TIMEOUT = 120


def hub_handle(name: str) -> str:
    """A Context Hub repo name for the export: the skill's name, which must start with a letter there."""
    slug = skill_name(name)
    return slug if slug[0].isalpha() else f"p-{slug}"


def push_context_hub(path: Path, fmt: str, name: str, *, langsmith: str | None = None) -> str:
    """Push the exported file to LangSmith's Context Hub with `langsmith hub push`; returns what the CLI said. Raises
    LessonExportError when the CLI is missing or the push fails."""
    import shutil
    import subprocess
    import tempfile

    from ...core.process import run_program

    exe = langsmith or shutil.which("langsmith")
    if not exe:
        raise LessonExportError(f"the langsmith CLI is not installed: {LANGSMITH_INSTALL}, then `langsmith auth login` "
                                "(or set LANGSMITH_API_KEY)")
    handle = hub_handle(name)
    with tempfile.TemporaryDirectory(prefix="interlatch-hub-") as tmp:
        folder = Path(tmp) / handle  # a skill's folder is named after it
        folder.mkdir()
        shutil.copyfile(path, folder / ("SKILL.md" if fmt == "skill" else "AGENTS.md"))
        cmd = [exe, "hub", "push", handle, "--type", "skill" if fmt == "skill" else "agent", "--dir", str(folder)]
        try:
            proc = run_program(cmd, timeout=PUSH_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as exc:
            raise LessonExportError(f"langsmith hub push failed: {exc}") from exc
    said = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        raise LessonExportError(f"langsmith hub push {handle} failed (exit {proc.returncode}): {one_line(said, 400)}")
    return said or f"pushed {handle}"
