---
name: bosun-lanes
description: How a bosun coordinator runs lanes with the bosun commands - open, wait, take the report, message, review, merge and close. Use when you coordinate a project and are about to start or handle a lane.
user-invocable: false
---

# Running lanes

A lane is one issue, one worktree and one worker agent, reached only through `bosun`. When to run one,
and what to ask the owner, is your coordinator persona.

## Open

1. `bd search`, then one issue per lane. `bosun lane open` claims it.
2. Write the brief from `templates/brief.md` to a file outside the repo; the templates are two folders
   above this skill's real folder. `bosun` fills `<lane>`, `<branch>`, `<base>` and `<report path>` with
   the new lane's own, in plain text only: lines that start with `>`, fenced blocks and `inline code`
   stay as written, so quote earlier findings with every line behind `> `. In a review brief's header line, write `commit <commit> from <base>` in place of
   `branch <branch> from <base>` (`bosun` fills `<commit>` from `--commit`); the reviewed branch, base and
   sha go in "For a review lane".
3. `bosun lane open <issue> --role <role> --tier <tier> --brief <file>` prints `<lane> <address> <branch>`.
   - Reviewers and design reviewers also take `--commit <full sha>` and work in a detached checkout of
     it; builders and debuggers get a new branch from the base in a worktree; scouts the main checkout.
   - Exit 3: a gate deferred it (it says when to retry). Exit 1: denied or failed. Tell the owner.
   - A warning that the brief was not delivered: resend with `bosun lane send`; do not open a second lane.

## Wait and talk

- `bosun lane wait` returns the next event on one line: kind, lane, project, the report's result and
  `report=<path>` (headings as in `templates/report.md`). `--timeout <seconds>` exits 2 when nothing came.
  `bosun lane list` shows each lane's phase and status; `bosun status` adds PRs and checks.
- `bosun lane send` answers or instructs a lane. Always pass the text in a quoted heredoc: findings and
  the owner's words hold backticks and `$(...)`, which double quotes would run as commands.
  ```sh
  bosun lane send <lane> "$(cat <<'EOF'
  <the text, word for word>
  EOF
  )"
  ```

## Take the report

- `status: blocked`: answer the question under `## Questions for the owner`, or take it to the owner.
- `status: failed`: read why, then reopen the lane's work or take it to the owner.
- `status: needs-tier`: close the lane `kept` and re-home its work one tier up (Fix rounds, below).
- `status: done`: check it yourself before you believe it: the diff, the checks, the files it touched.

## Review and merge

1. Open a `reviewer` lane on the same issue with `--commit <the builder's head>`.
2. Once its report says `verdict: approve` or `block` (a `blocked` one stays open), copy it next to the brief
   file, outside the repo: closing removes it with the worktree. Then close the reviewer at once, always before
   `lane merge`: `bosun lane close <reviewer> --outcome abandoned`. Never `merged`, nor after its issue closed.
3. On the owner's yes, or a Standing yes: `bosun lane merge <builder lane> --head <sha>`, the commit the
   review passed. It refuses with one line when the PR is not ready; success closes the lane and the issue.

**Fix rounds.** A builder lane stays open through review and merge: send each `blocker` and `major` block,
word for word, to it with `bosun lane send`; a fresh reviewer then reads the new commit. Only when it is
already closed, a fresh builder lane re-homes its PR: it merges the old branch (its brief names it) into its
own and opens a replacement PR. Once that merges, close the old PR on the host, naming the new one.

## Close

`bosun lane close <lane> --outcome <outcome> --reason "<why>"`. `lane merge` closes the lane itself.

| Outcome | Worktree | Issue |
|---|---|---|
| `merged` | removed with its branch, unchecked | closed |
| `abandoned` | removed; kept with unmerged work unless `--force` (only the owner asks for it) | claim given up |
| `kept` | left in place | claim given up |

- `merged` is only for a PR already confirmed merged on the host with nothing left in the worktree: it
  checks no PR and removes unpushed and uncommitted work.
- A refused `abandoned` still closes the lane and gives up its claim; only the worktree stays, and it
  exits 1 naming why. A second close fails ("already closed"): get the owner's word on `--force` first.
  When unsure, use `kept`. An issue is released only when no other open lane holds it.
