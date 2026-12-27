# `bosun status --json`

What UIs read: the Herdr sidebar (`adapters/herdr/mods/bosun-sidebar`) and any later one. It is a
snapshot of every project bosun knows on this machine, built from the state directory, the tracker and
the orchestrator. Agents never parse it; they use the other `bosun` verbs.

## Contract

- Exit 0 and one JSON object on stdout. Any other exit means "no snapshot": a UI shows its live data only
  and says so, it never guesses.
- Stable: fields are only ever **added**. Removing or changing the meaning of a field bumps `version`.
  A reader ignores fields it does not know.
- Every key listed below is always present; "or null" means the value can be `null`, never missing.
- Fast: it reads local files and the tracker's ready list; it does not wait on GitHub for more than a few
  seconds (stale PR data is better than a slow sidebar). `pr.checks` may lag.

## Shape

```text
{
  version: 1,
  generated_at: number,            // epoch seconds
  machine_lanes: Usage,            // every active lane but the coordinators, reviewers included, across all
                                   // projects. cap: the machine-wide lane cap (`max_lanes`, or the active
                                   // machine profile's lower `lanes_max_machine`); null when there is none
  projects: [Project]              // sorted by name
}

Project {
  name: string,                    // the project key, as in ~/.local/state/bosun/<name>/
  repo: string,                    // absolute path of the main checkout
  ready_count: number,             // workable ready issues: unclaimed, unblocked, not an epic or decision
                                   // (= the full length of `ready` before the cap)
  ready: [Ready],                  // the first 25 of them, by priority (0 first) then id
  queue: { ready: [Queued], in_progress: [Queued], waiting: [Queued] },
                                   // the owner's queue (architecture.md, "The owner's queue"), uncapped, each
                                   // part in the order to work it. waiting: queued and open, but blocked or
                                   // deferred. All empty: nothing queued, a tracker without a queue, or one
                                   // that could not be read (a warning on stderr). A queued item may also
                                   // be in `ready`; unlike there, epics and decisions are listed, lane_work false
  ratchet: { on: bool, phase: string or null, until: string or null } or null,
                                   // null: never set up for this project. until: ISO 8601, the cap.
                                   // phase: the cycle's phase ("idle", "scout", "build", "review", "merge"),
                                   // or "draining" once the period drains (off, or its end passed) and the
                                   // cycle is idle. on stays true until `bosun ratchet drained`.
  capacity: { builders: Usage, reviewers: Usage, tiers: { [tier: string]: Usage } },
                                   // lanes working or awaiting review, counted always: builders (builder,
                                   // frontend-builder, team-lead, debugger, scout) and reviewers (reviewer, design-reviewer) apart; the
                                   // coordinator counts toward neither. cap comes from the lane-cap gate,
                                   // with the active machine profile's lane limits applied.
                                   // tiers: one entry per tier the gate's per_tier caps (cap never null),
                                   // counting the builders on that tier or on its model; {} when none
  coordinator: { lane_id: string, address: string or null, status: Status, model: string or null, pending: number or null } or null,
                                   // model: as on a Lane (the model that runs it; null for one recorded before)
                                   // pending: as on a Lane
                                   // null: no coordinator running or recorded
  lanes: [Lane],                   // every lane not yet closed, in the order they were opened
  parked: [Lane]                   // lanes closed with outcome "kept" (builder, frontend-builder,
                                   // team-lead, debugger, scout) whose PR is
                                   // still open or draft, in the order they were opened. phase "closed",
                                   // status "exited", address as recorded, report null, pr never null. A
                                   // lane leaves the list when its PR merges or closes, or the lane is
                                   // closed again as merged or abandoned. Not counted in `capacity`. Only lanes closed after
                                   // the outcome was recorded on the lane record can be parked (older records have none).
                                   // A lane whose branch is gone, or that never had a PR, is not listed. A PR opened
                                   // after the lane closed can take up to ten minutes to appear ("no PR" is cached that long).
}

Usage {
  used: number,
  cap: number or null              // null: no lane-cap gate applies to this project, or its caps are wrong
  profile: string or null          // the active machine profile, when it sets this cap (lower than the config's)
}

Ready {
  id: string,                      // tracker id
  title: string,
  priority: number,                // 0 (highest) .. 4
  type: string                     // "task", "bug", "feature", ...; "" when the tracker does not say
}

Queued {                           // a Ready entry plus:
  id: string, title: string, priority: number, type: string,
  on_done: "merge" | "stop-and-ask", // the owner's instruction; "stop-and-ask" when none is set or known
  lane_work: bool                  // false: an epic or decision, which no lane works and the ratchet ignores
}

Lane {                            // also the shape of a `parked` entry
  lane_id: string,
  issue: string,                   // tracker id, e.g. "bosun-hka.3"
  issue_title: string or null,
  role: "builder" | "frontend-builder" | "team-lead" | "reviewer" | "design-reviewer" | "debugger" | "scout",
  tier: "swift" | "standard" | "deep" | "top" | "team",
  model: string or null,           // the model that ran the lane, the same display value as the bosun.model
                                   // label: the model part on the project's default harness (the harness of
                                   // its standard tier), else harness:model; null for a lane recorded before
                                   // the model was kept (a UI shows its tier instead)
  branch: string or null,          // null until the workspace exists, and for lanes with no branch (review, scout)
  pr: { number: number, state: PrState, checks: Checks, url: string or null } or null,
                                   // url: the PR's web address, as gh gives it (null: gh did not say)
  phase: "requested" | "started" | "reported" | "merged" | "closed" | "failed",
                                   // `bosun lane send` puts "reported" back to "started"
  address: string or null,         // the orchestrator's handle (opaque; on Herdr a terminal like "t7")
  machine: string or null,         // the machine the lane runs on, as the orchestrator names it
                                   // (`bosun lane open --machine`); null: this machine
  parent: string or null,          // lane_id of the lane that opened it: the coordinator's lane_id, also for
                                   // its reviewers (shown under the lane they review, see below).
                                   // null: opened by the owner.
  status: Status,                  // the orchestrator's view of the lane's agent
  report_path: string or null,     // absolute path of the lane's report.md in its workspace (the file may not
                                   // exist yet; its brief.md is next to it). null: no workspace, or one on
                                   // another machine (its report is read there by `lane wait`; see
                                   // `report`). Also set on `parked` entries
  doc: { name: "report" | "brief", path: string } or null,
                                   // what a UI shows for the lane: its report.md when that is a plain file
                                   // (not a symlink, pipe or hard link, and no symlinked folder between the
                                   // workspace and it) written after the last `bosun lane send` and after the
                                   // lane last claimed a message from its inbox, else its
                                   // brief.md under the same rule, else null. Checked when status runs, not
                                   // when the file is read
  pending: number or null,         // messages in the lane's inbox that its reader has not claimed yet. null:
                                   // the lane is typed to (no inbox), has no workspace, is on another machine,
                                   // is closed, or the folder cannot be listed. A missing folder counts as 0
  unseen: number or null,          // claimed messages that the agent of a lane whose reader queues has not got
                                   // yet (docs/architecture.md, "A reader that queues"): while it is above 0
                                   // no report is the answer (`report` null, `doc` the brief) and `bosun
                                   // status` says "inbox: <n> not seen (reports held back)". null: the reader
                                   // does not queue, or as for `pending`
  report: Report or null           // what the lane's report says; for a lane on another machine, the report
                                   // `bosun lane wait` last read there at the lane's turn end (status itself
                                   // never reaches that machine). null: no report with a `## Result` (or none
                                   // read yet there), `bosun lane send` or an inbox claim since it was written, or the
                                   // agent was seen waiting after it and works again (answered by hand;
                                   // the stored phase "reported" goes back to "started", so `lane list` says
                                   // so too). "Waiting" includes a permission prompt (status "blocked"): a
                                   // report is hidden when the owner approves one mid-turn, until the agent
                                   // stops working again; the phase then goes back to "reported". `status` writes the lane record for
                                   // this (times.idle), under the same lock as `lane send` and `lane wait`
}

Report {                           // the `## Result` values of the report, as written (templates/report.md)
  status: string or null,          // "done", "blocked", "failed" or "needs-tier"
  verdict: string or null,         // reviewers: "approve" or "block"
  counts: string or null,          // reviewers: "blocker <n> · major <n> · minor <n> · nit <n>"
  summary: string or null
}

Status  = "working" | "blocked" | "done" | "idle" | "exited" | "unknown"
PrState = "open" | "draft" | "merged" | "closed"
Checks  = "pending" | "passing" | "failing" | "none"
```

The coordinator is not repeated in `lanes`. Nesting is by `parent`: a lane whose `parent` is the
coordinator's `lane_id` (or null) sits under the coordinator; a lane whose `parent` is another lane's
`lane_id` (a reviewer of a builder) sits under that lane. One exception, in what is shown only: a `reviewer`
or `design-reviewer` whose `parent` is the coordinator sits under the listed `builder` or `debugger` lane with
the same `issue` (the last one, if there are several), when there is one. A `parent` that matches no listed
lane (the coordinator was stopped and its record cleared) counts as the coordinator's. `parent` itself does not change.

Live status beats `status` here: a UI that can see the orchestrator directly (Herdr's `agents()` and
`terminals()`, matched by `address` or by the `bosun.lane` label) uses that, and reads `status` only for
lanes it cannot see.

## Example

```json
{
  "version": 1,
  "generated_at": 1797000000.0,
  "machine_lanes": { "used": 2, "cap": null, "profile": null },
  "projects": [
    {
      "name": "bosun",
      "repo": "/home/me/code/bosun",
      "ready_count": 4,
      "ready": [
        { "id": "bosun-hka.8", "title": "Show the ready issues in the sidebar", "priority": 1, "type": "feature" }
      ],
      "ratchet": null,
      "capacity": { "builders": { "used": 1, "cap": 3, "profile": null },
                    "reviewers": { "used": 1, "cap": 2, "profile": null },
                    "tiers": { "top": { "used": 0, "cap": 1, "profile": null } } },
      "coordinator": { "lane_id": "bosun-coord", "address": "t3", "status": "idle", "model": "claude:opus", "pending": null },
      "parked": [],
      "lanes": [
        {
          "lane_id": "hka-3",
          "issue": "bosun-hka.3",
          "issue_title": "Herdr sidebar: nested projects > coordinators > lanes > reviewers",
          "role": "builder",
          "tier": "standard",
          "model": "deepseek-v4.1-flash",
          "branch": "hka-3-sidebar",
          "pr": { "number": 9, "state": "open", "checks": "pending", "url": "https://github.com/example/bosun/pull/9" },
          "phase": "reported",
          "address": "t7",
          "report_path": "/home/me/.local/share/bosun/worktrees/bosun/hka-3/.bosun/lanes/hka-3/report.md",
          "doc": { "name": "report", "path": "/home/me/.local/share/bosun/worktrees/bosun/hka-3/.bosun/lanes/hka-3/report.md" },
          "parent": "bosun-coord",
          "status": "done",
          "pending": null,
          "report": { "status": "done", "verdict": null, "counts": null, "summary": "PR open, checks pass" }
        },
        {
          "lane_id": "hka-3-r1",
          "issue": "bosun-hka.3",
          "issue_title": "Herdr sidebar: nested projects > coordinators > lanes > reviewers",
          "role": "reviewer",
          "tier": "deep",
          "model": "claude:opus",
          "branch": "hka-3-sidebar",
          "pr": { "number": 9, "state": "open", "checks": "pending", "url": "https://github.com/example/bosun/pull/9" },
          "phase": "started",
          "address": "t9",
          "report_path": "/home/me/.local/share/bosun/worktrees/bosun/hka-3-r1/.bosun/lanes/hka-3-r1/report.md",
          "doc": { "name": "brief", "path": "/home/me/.local/share/bosun/worktrees/bosun/hka-3-r1/.bosun/lanes/hka-3-r1/brief.md" },
          "parent": "bosun-coord",
          "status": "working",
          "pending": 0,
          "report": null
        }
      ]
    }
  ]
}
```

A larger example, with a ratchet on and a blocked lane, is
`adapters/herdr/mods/bosun-sidebar/fixture.json`.
