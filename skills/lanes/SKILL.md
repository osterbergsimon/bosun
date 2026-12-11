---
name: lanes
description: Show what bosun is running - projects, coordinators, lanes, PRs and ready work. For the owner to type as /lanes.
argument-hint: "[project]"
disable-model-invocation: true
---

# /lanes

Show the owner where things stand. This only reads: never start, message, merge or close anything from here.

1. `bosun status` for each project: ready count, coordinator, lanes and their PRs.
2. `bosun lane list` (add `--project <project>` when the arguments name one) for the addresses and which
   lane opened which.

Answer with what needs the owner first, then the rest, one line per lane: lane id, issue, role, phase and
status, PR and checks.

- Needs the owner: a lane that is `blocked`, `exited` or `unknown`, a `reported` lane waiting on a
  decision, a coordinator that is `exited` or `unknown`, a project with ready work and no coordinator.
- A lane's report is at `.bosun/lanes/<lane>/report.md` in its worktree; open it only when the owner asks
  about that lane.
- Say `unknown` when `bosun` says it. Do not guess a state, and show only the project the arguments name.
