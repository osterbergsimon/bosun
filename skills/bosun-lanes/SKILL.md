---
name: bosun-lanes
description: How a bosun coordinator runs lanes with the bosun commands - open, wait, take the report, message, review, merge and close. Use when you coordinate a project and are about to start or handle a lane.
user-invocable: false
---

# Running lanes

A lane is one issue, one branch, one worktree, one PR and one worker agent. This is how to drive them; when
to, and what to ask the owner, is your coordinator persona. Lanes are reached only through `bosun`.

## Open

1. `bd search`, then one issue per lane. `bosun lane open` claims it.
2. Write the brief from `templates/brief.md` to a file outside the repo. The templates are in bosun's own
   checkout, two folders above this skill's real folder. Keep `<lane>`, `<branch>`, `<base>` and
   `<report path>` as written: `bosun` fills them in.
3. `bosun lane open <issue> --role <role> --tier <tier> --brief <file>` prints `<lane> <address> <branch>`.
   - Exit 3: a gate deferred it (it says when to retry). Exit 1: denied or failed. Tell the owner.
   - A warning that the brief was not delivered: resend with `bosun lane send`; do not open a second lane.

The workspace depends on the role: builders and debuggers get a branch worktree, reviewers a detached
checkout of the commit under review, scouts none. Until `bosun lane open --help` offers a way to name that
commit, every lane starts a new branch from the base, so a review brief names the exact commit to read.

## Wait and talk

- `bosun lane wait` returns the next event on one line: kind, lane, project, then the report's result.
  `--timeout <seconds>` exits 2 when nothing came. Handle it, then wait again while lanes run.
- `bosun lane send <lane> "<text>"` answers or instructs a lane.
- `bosun lane list` shows each lane's phase and status; `bosun status` adds PRs and checks.

## Take the report

The `report=<path>` of a `lane.reported` event has the headings of `templates/report.md`.

- `status: blocked`: answer the question under `## Questions for the owner`, or take it to the owner.
- `status: needs-tier`: close the lane (`kept` if it pushed work) and reopen one tier up.
- `status: done`: check it yourself before you believe it: the diff, the checks, the files it touched.

## Review and merge

1. Open a `reviewer` lane on the same issue; its brief names the branch, base and full commit sha.
2. Its report says `verdict: approve` or `block`. Send each `blocker` and `major` block, word for word, to
   the builder lane while it is open. A fresh reviewer then reads the new commit.
3. On the owner's yes, or a Standing yes: `bosun lane merge <lane> --head <sha>`, the builder's lane and the
   commit the review passed. It refuses with one line when the PR is not ready; success closes the lane and
   the issue.

## Close

`bosun lane close <lane> --outcome <outcome> --reason "<why>"`

| Outcome | Worktree | Issue |
|---|---|---|
| `merged` | removed | closed |
| `abandoned` | removed (refused with unmerged work unless `--force`, which only the owner can ask for) | released |
| `kept` | left in place | released |

Closing any lane releases or closes its issue, a reviewer's too. After closing a reviewer, claim the issue
again (`bd update <issue> --claim`) if its builder lane is still open.
