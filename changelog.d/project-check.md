- **Sessions filed in the wrong project:** a session is filed by the folder it started in, so work begun in one
  folder that edited another project, a folder inside a repository, or a git worktree ended up under the wrong
  project. Interlatch now finds these from what each session edited and proposes moves on the **Projects** page
  (and `interlatch projects check`); nothing moves until you apply one, and undo puts it back
  ([CLI](docs/cli.md)). Web chats are no longer suggested for a temporary folder or your home folder.
