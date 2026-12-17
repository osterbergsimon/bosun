---
name: bosun-lanes
description: How a bosun coordinator runs lanes with the bosun commands - open, wait, take the report, message, review, merge and close. Use when you coordinate a project and are about to start or handle a lane.
user-invocable: false
---

# Running lanes

A lane is one issue and one worker agent, reached only through `bosun`: a builder or debugger on a new
branch in a worktree, a reviewer in a detached checkout, a scout in the main checkout. When to run one, and
what to ask the owner, is your coordinator persona. A ratchet item's lanes also follow `bosun-ratchet`.
A `team-lead` lane runs a team in one lane: one issue with 2+ independent parts in disjoint files, too big for one
context (core + adapter + docs; a refactor split by module), or after a `deep` builder's `needs-tier` on such an issue,
where the project maps the `team` tier (`none` by default). Never for small fixes, reviewers, scouts, ratchet lanes or
parts sharing files. One lane against the cap; several sessions of usage; judge it by its report, not an idle lead.

## Open

1. `bd search`, then one issue per lane. `bosun lane open` claims it.
2. Write the brief from `templates/brief.md` to a file outside the repo; `templates/` and `docs/` are two
   folders above this skill's real folder. How to fill and quote it is at the top of that template. For an
   area that has bitten before, `bosun lessons search <words>...` first and put in only the notes that apply
   (`bosun lessons read <id>`: one in full; `--project <name>`: another project's, when useful).
3. `bosun lane open <issue> --role <role> --tier <tier> --brief <file>` prints `<lane> <address> <branch>`
   (a reviewer: the commit's sha in place of the branch; a scout: `-`). A model the owner names wins over the tier's, for that lane only.
   - Exit 3: a gate deferred it (it says when to retry). Exit 1: denied or failed. Tell the owner.
   - Brief not delivered (a warning): resend with `bosun lane send`; do not open a second lane.

## Wait and talk

- `bosun lane wait` returns the next event on one line: kind, lane, project, the report's result and
  `report=<path>`. `--timeout <seconds>` exits 2 when nothing came.
- `bosun lane send` answers or instructs a lane, and asks where it stands after an event with no `report=`.
  Always pass the text in a quoted heredoc: in double quotes, backticks and `$(...)` in it would run as commands.
  ```sh
  bosun lane send <lane> "$(cat <<'EOF'
  <the text, word for word>
  EOF
  )"
  ```

## Take the report

- `status: done`: check it yourself before you believe it. `blocked`: answer with `bosun lane send`. Your
  persona (Taking a report; Decide or ask) says who answers, which lanes to park and replace after
  `needs-tier` or `failed`, and when to ask the owner; Closing and parking covers the old PR.
  A `denied:` note: only the owner widens a policy; ask with the exact `[roles.<role>.policy]` line that
  would (`bosun policy show <role>`).

## Review and merge

1. Review as your persona says (which reviewers, what tier), each opened with `--commit <the builder's
   head, full sha>`. Fix rounds: your persona, Review (at most two rounds); `templates/brief.md`, For a review lane.
2. Once a reviewer's report says `verdict: approve` or `block` (a `blocked` one stays open), copy it next to
   the brief file, outside the repo: closing removes it with the worktree. Then close the reviewer at once,
   always before `lane merge`: `bosun lane close <reviewer> --outcome abandoned`, never `merged`.
3. On the owner's yes, or a Standing yes, lesson first (Close): `bosun lane merge <builder lane> --head <sha>`,
   the commit the review passed (base moved since the lane's checks: persona, Merging, first). It refuses with
   one line when the PR is not ready; success closes the lane and the issue.
   - Printed `merged`, exit 1: tell the owner the error; issue open: rerun `bosun lane close <lane> --outcome merged`.

## Close

`bosun lane close <lane> --outcome <outcome> --reason "<why>"`. `lane merge` closes the lane itself.
Before a close or a merge (the report goes with the worktree): if it holds something a later lane of this
project would need, and a search finds no note saying it, record it: `bosun lessons add --title '<title>'`,
the note on stdin in a quoted heredoc, in three short parts: when it applies (the cue), the lesson, and the
evidence (lane, PR or finding). Lanes never write lessons. A tool or lane-behaviour lesson goes to the shared store (`--shared`), written without project names, paths or hosts; a lesson about this project goes to its own. If "lessons are off", skip every lesson step.

| Outcome | Branch worktree | Issue |
|---|---|---|
| `merged` | removed with its branch, unchecked | closed |
| `abandoned` | removed; kept with unmerged work unless `--force` (only the owner asks for it) | claim given up |
| `kept` | left in place | claim given up |

- A review checkout or a scout differs: `docs/architecture.md`, Workspace by role.
- `merged` is only for a PR already confirmed merged on the host with nothing left in the worktree: it
  checks no PR and removes unpushed and uncommitted work.
- A refused `abandoned` still closes the lane and gives up its claim; only the worktree stays, and it
  exits 1 naming why. A second close fails ("already closed"): get the owner's word on `--force` first.
  When unsure, use `kept`. An issue is released only when no other open lane holds it.
