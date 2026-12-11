"""The one way Interlatch runs git: read-only, and a repository's own config can't make it run anything.

Interlatch runs git in folders it didn't create — a project folder may be an extracted archive of someone
else's repository, `.git/` and all. Plain `git log` in such a folder is not a read: `.git/config` can name
programs git then executes (log.showSignature + gpg.program runs the "gpg" program for any commit carrying a
gpgsig header; fsmonitor, hooks, a pager, an external diff, an ssh or credential helper and the ext:: transport
are the same shape). So every git call goes through run_git, which overrides every program-naming key on the
command line — command-line config beats the repository's — and drops environment variables that could point
git at a different repository or inject config of their own."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

# `-c` overrides, in one place so no call site can forget one. Empty values clear a setting git would
# otherwise take from the repository (credential.helper, diff.external, core.askPass); `false` names a
# program that does nothing and fails, for keys where empty means "use the default".
CONFIG_OVERRIDES = (
    "core.fsmonitor=false",  # no fsmonitor daemon/query program
    "core.hooksPath=/dev/null",  # no hooks from the repository
    "core.pager=cat",  # never page (output is captured anyway; this is belt and braces)
    "core.sshCommand=false",
    "core.gitProxy=false",
    "core.askPass=",
    "core.editor=false",
    "core.alternateRefsCommand=false",
    "credential.helper=",
    "diff.external=",
    "log.showSignature=false",  # the verified vector: don't verify signatures on log at all…
    "gpg.program=false",  # …and if anything asks, the program is `false`, not the repository's
    "gpg.openpgp.program=false",
    "gpg.ssh.program=false",
    "gpg.x509.program=false",
    "protocol.ext.allow=never",  # ext:: transport runs an arbitrary command
    "gc.auto=0",  # a read must not turn into housekeeping in someone else's repository
    "maintenance.auto=false",
)

# Inherited variables that would redirect git away from the folder it was asked about, or inject config
# past the overrides above (GIT_CONFIG_COUNT/KEY/VALUE and friends). Interlatch may itself be launched
# from a git hook or an agent session where these are set.
_DROP_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
             "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES",
             "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")


def git_argv(cwd: str | Path, *args: str, git: str = "git") -> list[str]:
    """The hardened argv for `git -C cwd args…`: every override, then the subcommand."""
    return [git, "--no-pager", *(part for override in CONFIG_OVERRIDES for part in ("-c", override)),
            "-C", str(cwd), *args]


def git_env() -> dict[str, str]:
    """The environment git runs with: the caller's, minus redirectors, plus the no-prompt/no-lock settings
    a read-only call wants. System config is skipped (a repository archive can't carry it, but a machine
    may have program-naming keys there); the user's own global config still applies under the overrides."""
    env = {k: v for k, v in os.environ.items()
           if k not in _DROP_ENV and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0",
               GIT_PAGER="cat", PAGER="cat")
    return env


def run_git(cwd: str | Path, *args: str, timeout: float = 5, input: str | None = None,
            git: str = "git") -> subprocess.CompletedProcess:
    """Run git read-only in `cwd` with the hardening above; output captured as text. Raises OSError without
    git and subprocess.TimeoutExpired after `timeout`, like subprocess.run — callers decide what a failure
    means (usually: not a repository, or nothing to show)."""
    return subprocess.run(git_argv(cwd, *args, git=git), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, env=git_env(),
                          stdin=subprocess.DEVNULL if input is None else None, input=input)
