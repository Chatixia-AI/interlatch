- **Session start shows what waits on you:** the knowledge digest a new Claude Code session gets now starts with what
  the last analyzed sessions in the project left waiting on you, such as a pull request to merge, and it is the last
  thing cut when space is short. Its closing line tells the agent to call `resume` before saying what is latest or
  pending. In `resume`, the "Not shown here" count of these reads "user to-dos".
