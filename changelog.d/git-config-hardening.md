- **A repository's own config can't run programs:** Interlatch reads a project folder's git state (branch, last
  commit, what isn't committed) without letting that repository's `.git/config` name programs for git to execute —
  a crafted repository could otherwise run code when its project page was opened. Every git call now goes through
  one hardened helper that overrides the program-naming settings (signature checking, hooks, fsmonitor, pager,
  ssh and credential helpers, the `ext::` transport).
