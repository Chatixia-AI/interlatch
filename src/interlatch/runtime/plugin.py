"""The Claude Code and Codex plugins (plugins/claude-code, plugins/codex): a second way to install, beside
`interlatch install`.

The Claude Code plugin brings the SessionStart and SessionEnd hooks and the MCP server; its launcher (bin/interlatch-plugin) runs
the `interlatch` command with INTERLATCH_PLUGIN=claude-code set, installing the command with uv first when it is
missing. Both ways must never be active at once: Claude Code runs a plugin's hooks beside the ones in settings.json
(each session would be recorded twice, and its context injected twice) and starts both MCP servers. So:

- `interlatch install` and `interlatch connect claude` leave Claude Code's hooks and MCP server to the plugin when it
  is enabled, and remove the ones they wrote earlier.
- The plugin's hooks do nothing while settings.json still has Interlatch's hooks (those record this session), and the
  plugin's SessionStart hands the old hooks and MCP entry to `interlatch plugin adopt`, which removes them (backing
  settings.json up first), so from the next session on only the plugin's run.

A plugin-only setup records sessions and answers MCP recall, but analyzes nothing until `interlatch install` has run:
the analysis engine costs money or plan usage, and only install asks which one to use.

The Codex plugin brings only the MCP server (Codex keeps plugins with lifecycle hooks out of its directory and asks
the user to trust each hook). When Codex starts it, it records Codex (`[sources] codex_dirs`) and runs a sync in the
background, which picks up the sessions since the last one; `interlatch install` then adds the 15-minute sync.
`interlatch install` and `interlatch connect codex` leave Codex's MCP server to the plugin when it is enabled, as for
Claude Code.
"""

from __future__ import annotations

import json
import os

from ..core.config import Config

ENV = "INTERLATCH_PLUGIN"  # set by the plugin's launcher: which plugin ran this command
CLAUDE_CODE = "claude-code"
CODEX = "codex"
PLUGIN_NAME = "interlatch"  # the "name" in both plugins' plugin.json


def via_plugin() -> str | None:
    """The plugin that ran this command ("claude-code" or "codex"), else None."""
    return os.environ.get(ENV) or None


def claude_plugin_enabled(cfg: Config) -> bool:
    """Interlatch's Claude Code plugin is enabled in the user's settings.json (`"interlatch@<marketplace>": true`)."""
    from .install import settings_path

    try:
        enabled = json.loads(settings_path(cfg).read_text()).get("enabledPlugins") or {}
    except (OSError, ValueError, AttributeError):
        return False
    if not isinstance(enabled, dict):
        return False
    return any(value is True and str(key).split("@", 1)[0] == PLUGIN_NAME for key, value in enabled.items())


def codex_plugin_enabled() -> bool:
    """Interlatch's Codex plugin is enabled in ~/.codex/config.toml (`[plugins."interlatch@<marketplace>"]
    enabled = true`)."""
    import tomllib

    from ..sources.discovery import codex_home

    try:
        plugins = tomllib.loads((codex_home() / "config.toml").read_text()).get("plugins") or {}
    except (OSError, tomllib.TOMLDecodeError):
        return False
    if not isinstance(plugins, dict):
        return False
    return any(str(key).split("@", 1)[0] == PLUGIN_NAME and isinstance(value, dict) and value.get("enabled") is True
               for key, value in plugins.items())


def legacy_setup(cfg: Config) -> dict[str, bool]:
    """What `interlatch install` wrote into Claude Code that the plugin now brings itself."""
    from .install import hooks_installed, mcp_registered

    return {"hooks": bool(hooks_installed(cfg)), "mcp": mcp_registered()}


def adopt(cfg: Config) -> list[str]:
    """Remove what `interlatch install` wrote that an enabled plugin now brings: Claude Code's hooks and MCP entry,
    Codex's MCP entry."""
    from .install import uninstall_hooks, uninstall_mcp

    actions = []
    if claude_plugin_enabled(cfg):
        found = legacy_setup(cfg)
        if found["hooks"]:
            actions += uninstall_hooks(cfg)
        if found["mcp"]:
            actions += uninstall_mcp(cfg)
    if codex_plugin_enabled():
        actions += remove_codex_mcp(cfg)
    return actions


def remove_codex_mcp(cfg: Config) -> list[str]:
    """Remove the MCP entry `interlatch install` registered in Codex (the Codex plugin brings its own)."""
    from ..core.i18n import tr
    from ..core.process import run_program
    from .connectors import MCP_NAMES, _codex_servers
    from ..sources.discovery import codex_home

    binary = cfg.codex_bin()
    servers = _codex_servers(codex_home())
    actions = []
    for name in [n for n in MCP_NAMES if n in servers] if binary else []:
        proc = run_program([binary, "mcp", "remove", name], timeout=60)
        actions.append(tr("removed MCP server 'interlatch' from Codex") if proc.returncode == 0
                       else tr("MCP removal failed: {error}", error=(proc.stderr or proc.stdout).strip()[:200]))
    return actions


def on_mcp_start(cfg: Config) -> None:
    """Codex started the plugin's MCP server: record Codex, hand over an MCP entry install wrote, and sync in the
    background (a plugin-only Codex setup has no other trigger). Never raises: the server must start regardless."""
    if via_plugin() != CODEX:
        return
    try:
        from ..core.config import set_config_value
        from ..core.process import self_command
        from ..sources.discovery import codex_home
        from .connectors import _tilde, codex_mcp_registered
        from .hooks import spawn_detached

        if not cfg.codex_dirs:  # installing Interlatch's Codex plugin is asking Interlatch to record Codex
            set_config_value(cfg, "sources", "codex_dirs", f'["{_tilde(codex_home())}"]')
        log = cfg.home / "logs" / "hooks.log"
        if codex_mcp_registered() and codex_plugin_enabled():
            spawn_detached([*self_command(), "plugin", "adopt", "--quiet"], log)
        spawn_detached([*self_command(), "sync", "--quiet"], log)
    except Exception:  # pragma: no cover - defensive
        import logging

        logging.getLogger("interlatch").exception("plugin: starting the Codex MCP server's background work failed")
