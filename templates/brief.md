# Brief template

The coordinator fills this in for every lane, saves it outside the repo and opens the lane with
`bosun lane open <issue> --role <role> --tier <tier> --brief <file>`; a review lane (`reviewer`,
`design-reviewer`) also takes `--commit <sha>`. The lane reads it first. It is also the contract the
coordinator checks the lane's work against.

- Fill every `<...>`. Delete a line that does not apply; never leave a heading empty.
- Keep the header line's `branch <branch> from <base>` as written: for a review lane `bosun` fills it as
  `commit <sha> from <base>`, and for a scout as `no branch, base <base>`.
- `bosun` fills the `<...>` it knows (`<report path>`, `<lane>`, `<branch>`, `<base>`, `<commit>`) only
  in plain text. It leaves lines that start with `>`, fenced code blocks and `inline code` as written, so
  put each line of anything you quote (earlier findings, a path, a command) behind `> ` or in code. A
  line right after a `>` line stays quoted too, and an inline code span may wrap across lines.
  Write a placeholder you want filled bare: one inside backticks stays literal.
- When config gives the role skills or tools, `bosun` adds a line naming them after `Report to:`.
  Don't name skills or tools in a brief yourself.
- Quote the owner wherever they decided something, with the date, so the lane neither asks again nor
  widens it.
- The brief narrows the lane's persona; it never widens it. No brief lets a lane merge, close an issue
  or cross a stop point the persona keeps.

```markdown
# Brief: <issue> <task in a few words>

Lane <lane> · role <role> · tier <tier> · issue <issue> · branch <branch> from <base>
Report to: <report path>

You own <what>, in this lane's worktree only. Your persona says how your role works; this brief says
what this lane is for.

## Read first

- AGENTS.md, all of it, and `bd show <issue>`.
- <files, docs, specs or decision records, by path>
- Lessons for this area: <short notes that apply; delete this line when none do>

## Goal

<What done looks like, observable, in one or two sentences.>

## Decided

- <A decision for this task.> The owner, <date>: "<their words>".
- <A choice the coordinator made, and why.>
- <An assumption made because asking would not change this brief.>

## Boundary

Change only <files, modules or areas>. Write only inside this worktree. <Shared files you may touch,
and how.> Anything else is a question for the coordinator, not a change. What you notice outside it goes
under Findings in your report.

## Stop points

Push to <branch> once these pass: <the targeted tests, by command, inside the test limit this brief gives for local runs; CI runs the full suite once, so name
no local full run unless CI skips it>. <The lane is done only when CI passes. A ratchet brief says
"done when the checks pass locally and the ready PR is open; do not wait for CI".>

Stop and report before any of these: a force-push, a merge, a version bump or release, a message to a
person, a change to CI or infrastructure, a new dependency, deleting data. Also stop after two failed
attempts at the same check, and when the work needs a higher tier than <tier>.
<Task-specific stop points, including a choice the owner still has to make.>

## For a review lane

<Delete this section for any other role.>
- Review commit <full sha> on <reviewed branch> against <base>. You are not given the lane's
  report, on purpose.
- <A design review: the full path of the builder's before shots.>
- <A later round: the commit reviewed last, <sha>, and its findings, quoted whole, every line behind `> `. Check each is fixed,
  then review only what changed since and what it touches.>

## Report

When you stop, for any reason, write your report to <report path> in the shape of the report template
(`report-template.md`, next to this brief): the headings `## Result`, `## Verification`, `## Findings`,
`## Questions for the owner`, `## Issues filed` and `## Notes`, every one present. Then end your turn.

- Before you report, stop every process you started, unless the coordinator needs it running; list any
  you leave under Notes as `outside:`.
- A question is a report with `status: blocked` and the question under `## Questions for the owner`. The
  answer comes back to you as a message; then carry on and report again.
- Waiting on CI is not a question: keep watching it, unless your brief says not to wait for CI.
- Send no progress messages.
```
