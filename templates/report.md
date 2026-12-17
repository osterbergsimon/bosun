# Lane report

Every lane ends with one report in this shape: builder, debugger, reviewer, design reviewer and scout
alike. `bosun` reads it by its headings, and the coordinator reads it to decide what happens next.

## Rules

- Write it to the path your brief names under "Report", then end your turn. That is how you stop, for any
  reason: done, blocked on a question, failed, or needing a higher tier.
- One report per stop. A later round, or your work after an answer, writes a new report at the same path,
  replacing the old one.
- Keep all six `## ` headings below, spelled exactly as here, in this order. Add no other `## ` heading.
- Under an empty heading write `none`, alone on its line. Never drop the heading.
- One entry per item: one bullet, or under Findings one `### ` block. `bosun` counts entries, so never put
  two items in one entry.
- Facts only. Every number, check and state comes from a command you ran in this lane, or says
  `unverified`.
- Never quote a secret, a token or private data. Name the file and line instead.

## The headings

### `## Result`

First `key: value` lines, one per line, in any order. Then at most three lines of plain prose.

| Key | Value | Who |
|---|---|---|
| `status` | `done`, `blocked` (waiting on an answer), `failed` or `needs-tier` | every lane |
| `lane` | the lane id from your brief | every lane |
| `issue` | the issue id | every lane |
| `summary` | one line: what is true now | every lane |
| `branch` | the branch you pushed, or `none` | every lane |
| `pr` | the PR number, or `none` | every lane |
| `head` | the full sha of the last commit you pushed, or `none` | every lane |
| `base` | `<base branch> @ <full sha>` you last merged in, or `none` | every lane |
| `tier` | the tier the work needs, and why, in one line | `needs-tier` only |
| `verdict` | `approve` or `block` | reviewers |
| `reviewed` | the full sha you reviewed | reviewers |
| `counts` | `blocker <n> · major <n> · minor <n> · nit <n>` | reviewers |
| `cause` | what was wrong, `file:line`, and why it failed | debugger |
| `fix` | what you changed | debugger |

A reviewer's `verdict` is `block` when there is any `blocker` or `major` finding, otherwise `approve`.

### `## Verification`

One bullet per check you ran: `- <command> -> exit <n>: <what it showed>`. Then two bullets:

- `exercised: <what you ran for real: the CLI, the page, the endpoint>`
- `read only: <what you could only read, and why>`

A bug fix adds `- before: <command> -> <the failure>` and `- after: <same command> -> <the pass>`.

A simplification pass adds `- simplification: <lines before> -> <lines after>: <what it removed>`.

### `## Findings`

A reviewer or design reviewer writes one block per finding, numbered in the order found (`B1`, `M1`,
`m1`, `n1` for blocker, major, minor and nit):

```
### <ID> [blocker|major|minor|nit] <title>
<file>:<line> <what is wrong> -> <what to do instead>
Proof: <the command and its output, the input that breaks it, or the screenshot>
```

The coordinator sends each `blocker` and `major` block to the fix round word for word, so each block must
stand on its own.

Every other role writes one bullet per problem it noticed and did not fix, each work-around it used, and
each part of the work it did not check. A scout writes its ranked shortlist here, one bullet per item.

### `## Questions for the owner`

One bullet per question only the owner can answer. Each stands on its own: what it is, why it came up,
the options with what each leads to, and your recommendation. A lane with `status: blocked` puts its
question here.

### `## Issues filed`

One bullet per issue you filed: `- <id>: <title> (fixed here | follow-up)`.

### `## Notes`

One bullet each, with these prefixes where they apply:

- `deviation: <what you did that the brief did not say, and why>`
- `agents-md: <a line the next agent would need that AGENTS.md lacks>` (never commit it yourself)
- `denied: <an action a rule refused, and why you needed it>` (one per denial; never route around it)
- `outside: <what you made outside the worktree: a process and its pid, a port, a folder; how to remove it>`
- anything else the coordinator should know

## Fill-in

```markdown
## Result
status: done
lane: <lane>
issue: <issue>
summary: <one line>
branch: <branch>
pr: <n>
head: <full sha>
base: <base> @ <full sha>

## Verification
- <command> -> exit 0: <what it showed>
- exercised: <what>
- read only: <what>

## Findings
none

## Questions for the owner
none

## Issues filed
none

## Notes
none
```
