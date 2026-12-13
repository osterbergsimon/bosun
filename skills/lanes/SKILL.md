---
name: lanes
description: Show what bosun is running - projects, coordinators, lanes, PRs and ready work. For the owner to type as /lanes.
argument-hint: "[project]"
disable-model-invocation: true
---

# /lanes

Show the owner where things stand. This only reads: never start, message, merge or close anything from here.

1. `bosun status --json`: every project's ready count, queue, coordinator, lanes and parked PRs, each lane with
   its address, parent, PR, checks and report (shape: `docs/status-json.md`, two folders above this skill's
   real folder).
2. Show only the project the arguments name, else all of them.

Answer with what needs the owner first, then the rest, one line per lane: lane id, issue, role, phase and
status, PR and checks. Then each project's `queue`, one line per item: id, ready, in progress or waiting, and
`on_done`.

- Needs the owner: a lane whose `status` is `blocked`, `exited` or `unknown`, one whose `report.status` is
  `blocked`, `failed` or `needs-tier`, another `reported` lane waiting on a decision, a parked PR (the
  `parked` list), a coordinator that is `exited` or `unknown`, a project with ready work and no coordinator.
- Open a lane's report (`report_path`) only when the owner asks about that lane.
- Say `unknown` when `bosun` says it. Do not guess a state.
