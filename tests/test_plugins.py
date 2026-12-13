"""Interlatch's Claude Code and Codex plugins: their files, the launcher, and how a plugin and `interlatch install` never both run."""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from interlatch.runtime import hooks, plugin

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "claude-code"
LAUNCHER = PLUGIN / "bin" / "interlatch-plugin"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """A sandboxed HOME with ~/.claude and an Interlatch home; never the real ones."""
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("INTERLATCH_HOME", str(tmp_path / "ihome"))
    monkeypatch.delenv(plugin.ENV, raising=False)
    for name in ("INTERLATCH_INTERNAL", "CHRONICLE_INTERNAL"):
        monkeypatch.delenv(name, raising=False)
    return h


def _settings(home: Path, data: dict) -> Path:
    path = home / ".claude" / "settings.json"
    path.write_text(json.dumps(data))
    return path


INSTALL_HOOKS = {"SessionEnd": [{"hooks": [{"type": "command", "command": "/x/interlatch hook session-end"}]}],
                 "SessionStart": [{"hooks": [{"type": "command", "command": "/x/interlatch hook session-start"}]}]}


# ------------------------------------------------------------------ the plugin's files
def test_marketplace_points_at_the_plugin_and_names_match():
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    entry = market["plugins"][0]
    assert entry["source"].startswith("./") and (ROOT / entry["source"]) == PLUGIN
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    assert entry["name"] == manifest["name"] == plugin.PLUGIN_NAME


def test_hooks_and_mcp_run_the_launcher_which_is_executable():
    hooks_json = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]
    commands = {event: groups[0]["hooks"][0]["command"] for event, groups in hooks_json.items()}
    assert commands == {
        "SessionStart": 'sh "${CLAUDE_PLUGIN_ROOT}/bin/interlatch-plugin" hook session-start',
        "SessionEnd": 'sh "${CLAUDE_PLUGIN_ROOT}/bin/interlatch-plugin" hook session-end',
    }
    mcp = json.loads((PLUGIN / ".mcp.json").read_text())["mcpServers"]["interlatch"]
    assert mcp == {"command": "sh", "args": ["${CLAUDE_PLUGIN_ROOT}/bin/interlatch-plugin", "mcp"]}
    assert LAUNCHER.stat().st_mode & stat.S_IXUSR


# ------------------------------------------------------------------ the launcher
def _fake(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def _run_launcher(tmp_path, args, *, path_dirs, stdin=""):
    env = {"PATH": os.pathsep.join([*map(str, path_dirs), "/usr/bin", "/bin"]), "HOME": str(tmp_path / "lhome"),
           "INTERLATCH_HOME": str(tmp_path / "lhome" / ".interlatch")}
    return subprocess.run(["sh", str(LAUNCHER), *args], input=stdin, capture_output=True, text=True, env=env,
                          timeout=20)


@pytest.mark.skipif(not shutil.which("sh"), reason="needs a POSIX shell")
def test_launcher_runs_the_installed_command_with_the_plugin_marked(tmp_path):
    bin_dir = tmp_path / "bin"
    _fake(bin_dir, "interlatch", 'echo "args=$* plugin=$INTERLATCH_PLUGIN"\n')
    out = _run_launcher(tmp_path, ["hook", "session-end"], path_dirs=[bin_dir])
    assert out.returncode == 0 and out.stdout.strip() == "args=hook session-end plugin=claude-code"


@pytest.mark.skipif(not shutil.which("sh"), reason="needs a POSIX shell")
def test_launcher_without_the_command_installs_it_with_uv_and_runs_it_through_uv(tmp_path):
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "uv-calls"
    _fake(bin_dir, "uv", f'echo "$*" >> "{calls}"\n')
    out = _run_launcher(tmp_path, ["hook", "session-start"], path_dirs=[bin_dir])
    assert out.returncode == 0
    for _ in range(50):  # the install runs in the background
        if calls.exists() and len(calls.read_text().splitlines()) == 2:
            break
        import time
        time.sleep(0.05)
    lines = sorted(calls.read_text().splitlines())
    assert lines == ["tool install interlatch", "tool run --from interlatch interlatch hook session-start"]
    calls.unlink()
    out = _run_launcher(tmp_path, ["mcp"], path_dirs=[bin_dir])  # only SessionStart installs
    assert calls.read_text().splitlines() == ["tool run --from interlatch interlatch mcp"]


@pytest.mark.skipif(not shutil.which("sh"), reason="needs a POSIX shell")
def test_launcher_without_uv_tells_the_session_and_never_fails_a_hook(tmp_path):
    out = _run_launcher(tmp_path, ["hook", "session-start"], path_dirs=[], stdin="{}")
    assert out.returncode == 0 and "uv tool install interlatch" in out.stdout
    end = _run_launcher(tmp_path, ["hook", "session-end"], path_dirs=[], stdin="{}")
    assert end.returncode == 0 and end.stdout == ""
    mcp = _run_launcher(tmp_path, ["mcp"], path_dirs=[])
    assert mcp.returncode == 1 and "uv tool install interlatch" in mcp.stderr


# ------------------------------------------------------------------ plugin or install, never both
def test_plugin_enabled_reads_enabled_plugins(home):
    from interlatch.core.config import load_config

    cfg = load_config()
    assert not plugin.claude_plugin_enabled(cfg)
    _settings(home, {"enabledPlugins": {"interlatch@interlatch": True}})
    assert plugin.claude_plugin_enabled(cfg)
    _settings(home, {"enabledPlugins": {"interlatch@interlatch": False, "other@interlatch": True}})
    assert not plugin.claude_plugin_enabled(cfg)
    (home / ".claude" / "settings.json").write_text("{not json")
    assert not plugin.claude_plugin_enabled(cfg)


def test_plugin_hooks_defer_to_installs_hooks_and_hand_them_over(home, monkeypatch):
    _settings(home, {"hooks": INSTALL_HOOKS, "enabledPlugins": {"interlatch@interlatch": True}})
    monkeypatch.setenv(plugin.ENV, "claude-code")
    spawned = []
    monkeypatch.setattr(hooks, "spawn_detached", lambda args, log: spawned.append(args))
    monkeypatch.setattr(hooks, "_read_payload", lambda: {"transcript_path": "/x.jsonl"})
    assert hooks.hook_main("session-end") == 0
    assert spawned == []  # install's SessionEnd hook records this session
    assert hooks.hook_main("session-start") == 0
    assert len(spawned) == 1 and spawned[0][-3:] == ["plugin", "adopt", "--quiet"]


def test_install_hooks_alone_are_untouched_by_the_check(home, monkeypatch):
    _settings(home, {"hooks": INSTALL_HOOKS})
    spawned = []
    monkeypatch.setattr(hooks, "spawn_detached", lambda args, log: spawned.append(args))
    monkeypatch.setattr(hooks, "_read_payload", lambda: {"transcript_path": "/x.jsonl"})
    hooks.hook_main("session-end")  # run by install's hook: no plugin in the environment
    assert len(spawned) == 1 and "ingest-session" in spawned[0] and "--work" in spawned[0]


def test_plugin_alone_records_and_its_first_session_imports_the_past(home, monkeypatch):
    from interlatch.core.config import load_config
    from interlatch.storage.sqlite import connect

    monkeypatch.setenv(plugin.ENV, "claude-code")
    spawned = []
    monkeypatch.setattr(hooks, "spawn_detached", lambda args, log: spawned.append(args))
    monkeypatch.setattr(hooks, "_read_payload", lambda: {"transcript_path": "/x.jsonl", "cwd": "/w"})
    hooks.hook_main("session-start")
    assert spawned[-1][-2:] == ["sync", "--quiet"]  # no archive yet
    connect(load_config().db_path).close()
    spawned.clear()
    hooks.hook_main("session-start")
    assert spawned == []  # an archive exists, and [inject] session_start is off
    hooks.hook_main("session-end")
    assert "ingest-session" in spawned[0]


def test_ingest_from_the_plugin_analyzes_only_after_install(home, monkeypatch):
    from interlatch.core.config import load_config
    from interlatch.interfaces.cli.main import main
    from interlatch.runtime.install import mark_installed
    from interlatch.storage.sqlite import connect

    workers = []
    monkeypatch.setattr("interlatch.application.workflows.run_worker", lambda *a, **k: workers.append(1))
    monkeypatch.setenv(plugin.ENV, "claude-code")
    assert main(["ingest-session", "--work"]) == 0
    assert workers == []  # nobody chose an analysis engine yet
    conn = connect(load_config().db_path)
    mark_installed(conn)
    conn.close()
    assert main(["ingest-session", "--work"]) == 0
    assert workers == [1]
    monkeypatch.delenv(plugin.ENV)
    workers.clear()


def test_connect_claude_leaves_hooks_and_mcp_to_the_plugin(home, monkeypatch):
    from interlatch.core.config import load_config
    from interlatch.runtime import connectors

    path = _settings(home, {"hooks": INSTALL_HOOKS, "enabledPlugins": {"interlatch@interlatch": True}})
    monkeypatch.setattr("interlatch.runtime.install.install_mcp", lambda *a, **k: pytest.fail("registered MCP"))
    monkeypatch.setattr("interlatch.runtime.install.uninstall_mcp", lambda cfg: [])
    actions = connectors.connect_claude(load_config(), "/x/interlatch")
    settings = json.loads(path.read_text())
    assert "hooks" not in settings and settings["enabledPlugins"] == {"interlatch@interlatch": True}
    assert any("removed 2 hook" in a for a in actions)


def test_plugin_adopt_command(home, monkeypatch, capsys):
    from interlatch.interfaces.cli.main import main

    monkeypatch.setattr("interlatch.runtime.install.uninstall_mcp", lambda cfg: [])
    path = _settings(home, {"hooks": INSTALL_HOOKS})
    assert main(["plugin", "adopt", "--quiet"]) == 1  # not enabled: install's hooks are all there is
    assert "hooks" in json.loads(path.read_text())
    _settings(home, {"hooks": INSTALL_HOOKS, "enabledPlugins": {"interlatch@interlatch": True}})
    assert main(["plugin", "adopt"]) == 0
    assert "hooks" not in json.loads(path.read_text())
    assert main(["plugin"]) == 0 and "Claude Code plugin: enabled" in capsys.readouterr().out


# ------------------------------------------------------------------ the Codex plugin
CODEX_PLUGIN = ROOT / "plugins" / "codex"


def test_both_plugins_carry_the_same_launcher():
    assert (CODEX_PLUGIN / "bin" / "interlatch-plugin").read_bytes() == LAUNCHER.read_bytes()
    assert (CODEX_PLUGIN / "bin" / "interlatch-plugin").stat().st_mode & stat.S_IXUSR


def test_codex_marketplace_and_mcp_server():
    market = json.loads((ROOT / ".agents" / "plugins" / "marketplace.json").read_text())
    entry = market["plugins"][0]
    assert market["name"] == "interlatch" and (ROOT / entry["source"]["path"]) == CODEX_PLUGIN
    manifest = json.loads((CODEX_PLUGIN / ".codex-plugin" / "plugin.json").read_text())
    assert entry["name"] == manifest["name"] == plugin.PLUGIN_NAME
    for key in ("skills", "mcpServers"):
        assert manifest[key].startswith("./") and (CODEX_PLUGIN / manifest[key]).exists()
    # Codex expands no variables in a plugin's .mcp.json: the launcher is found from cwd, which it joins to the root
    server = json.loads((CODEX_PLUGIN / ".mcp.json").read_text())["mcpServers"]["interlatch"]
    assert server["cwd"] == "." and server["args"] == ["./bin/interlatch-plugin", "mcp"]
    assert server["env"] == {"INTERLATCH_PLUGIN": plugin.CODEX}
    assert not (CODEX_PLUGIN / "hooks").exists()  # Codex keeps plugins with lifecycle hooks out of its directory


def _codex_config(home: Path, text: str) -> Path:
    path = home / ".codex" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


ENABLED = '[plugins."interlatch@interlatch"]\nenabled = true\n'
INSTALL_MCP = '[mcp_servers.interlatch]\ncommand = "/x/interlatch"\nargs = ["mcp"]\n'


def test_codex_plugin_enabled_reads_config_toml(home, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert not plugin.codex_plugin_enabled()
    _codex_config(home, ENABLED)
    assert plugin.codex_plugin_enabled()
    _codex_config(home, '[plugins."interlatch@interlatch"]\nenabled = false\n[plugins."other@x"]\nenabled = true\n')
    assert not plugin.codex_plugin_enabled()
    _codex_config(home, "not = [toml")
    assert not plugin.codex_plugin_enabled()


def test_connect_codex_leaves_the_mcp_server_to_the_plugin(home, monkeypatch):
    from interlatch.core.config import load_config
    from interlatch.runtime import connectors

    monkeypatch.delenv("CODEX_HOME", raising=False)
    _codex_config(home, ENABLED + INSTALL_MCP)
    ran = []
    monkeypatch.setattr(connectors, "run_program", lambda cmd, **k: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    monkeypatch.setattr("interlatch.core.process.run_program",
                        lambda cmd, **k: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    cfg = load_config()
    monkeypatch.setattr(type(cfg), "codex_bin", lambda self: "/bin/codex")
    connectors.connect_codex(cfg, "/x/interlatch")
    assert ["/bin/codex", "mcp", "remove", "interlatch"] in ran
    assert not any(cmd[1:3] == ["mcp", "add"] for cmd in ran)
    assert load_config().codex_dirs  # still records Codex


def test_codex_mcp_start_records_codex_and_syncs(home, monkeypatch):
    from interlatch.core.config import load_config

    monkeypatch.delenv("CODEX_HOME", raising=False)
    spawned = []
    monkeypatch.setattr(hooks, "spawn_detached", lambda args, log: spawned.append(args))
    cfg = load_config()
    plugin.on_mcp_start(cfg)  # not run by the plugin: nothing happens
    assert spawned == [] and not load_config().codex_dirs
    monkeypatch.setenv(plugin.ENV, plugin.CODEX)
    plugin.on_mcp_start(cfg)
    assert load_config().codex_dirs == [home / ".codex"]
    assert [a[-2:] for a in spawned] == [["sync", "--quiet"]]
    _codex_config(home, ENABLED + INSTALL_MCP)  # install's entry too: hand it over
    spawned.clear()
    plugin.on_mcp_start(load_config())
    assert [a[a.index("interlatch") + 1:] for a in spawned] == [["plugin", "adopt", "--quiet"], ["sync", "--quiet"]]


def test_codex_plugin_server_asks_for_the_project(home, monkeypatch):
    from interlatch.core.config import load_config
    from interlatch.interfaces import mcp
    from interlatch.storage.sqlite import connect

    connect(load_config().db_path).close()
    monkeypatch.setenv(plugin.ENV, plugin.CODEX)
    tools = mcp.Tools(load_config())
    assert tools.owner is None  # no named profiles: nothing to scope
    assert tools.resume() == mcp.NEED_PROJECT_TEXT and tools.project_knowledge() == mcp.NEED_PROJECT_TEXT
    assert "No knowledge recorded yet" in tools.project_knowledge("/w/app")
    assert mcp.instructions().endswith(mcp.FOLDER_UNKNOWN_INSTRUCTIONS)
    monkeypatch.delenv(plugin.ENV)
    assert mcp.instructions() == mcp.INSTRUCTIONS
