# Ratchet port: review of lane-control's ratchet

This is the review that issue bosun-7qc.1 asks for, before bosun-7qc.2 ports the ratchet. It is based on a read of
lane-control `core/improve.py` (2307 lines), `core/scripts/away-merge`, `queued-merge`, `away-watchdog`, `lane-improve`,
the `ratchet` verb in `core/frontdoor.py`, `docs/away-improve.md`, the `away-improve` skill and its briefs, and
`core/reliability.md`. Nothing in lane-control was changed. Names in lane-control are `improve`/`away`/`lane-improve`;
the owner renamed the feature "ratchet" on 2026-11-26 and the old names still work there.

The short verdict: keep the state machine, the merge rules and the fail-closed habits. Drop the five files, the Orca
address plumbing, the outbox, the nudge machinery and the deny-rule installer. The watchdog becomes one timer command.

## 1. The state machine as it really runs

There are two machines. The **period** is owner-wide and says whether the ratchet is allowed to run. The **cycle**
is per project and says where one scout, build, review, merge round stands.

### 1.1 The period

States: off, on, draining, and per project "wrapped". "Off" is simply no usable file. Every reader treats a missing,
malformed or ended file as off and prints one stderr line saying why. Time transitions are not written by anyone: "the
end time has passed" is computed on every read (`load()` returns None, `ended_state()` returns the file), and the first
`off`, `drained` or `status` turns it into the drain file (`_to_drain`). Nothing needs a daemon to notice an end time.

| Transition | Trigger | What happens |
|---|---|---|
| off to on | owner runs `ratchet on` (or the machine coordinator, on the owner's word). Never an agent, never `lane-away on`, night, or a relayed request. | Refused without a terminal unless `--yes`. Refused while a drain is unfinished. Per project: one away branch ever (a second is refused, `--continue` adopts the existing one); cut `away/<date>` from the integration branch plus one empty commit `away: start <date>`; open the draft summary PR; write the state; start an empty period record; install deny rules in the coordinator's checkout. |
| on to on | owner runs `on --continue` | Changes end, limits, focus, caps, deny paths or maintenance, or adds a project. What is not given again stays. A project that wrapped up at a cap resumes only when named again with the cap raised. A lost period record is remade (counts reset to 0, wrap-ups forgotten, deny rules back). |
| on to draining | owner runs `off`, or the end time passes | No new cycle starts. The running lane's PR still merges. Deny rules stay. The drain file lists the projects still to wrap up (`pending`). |
| on to wrapped (one project) | a cap is reached (computed on read), the lane finishes and merges, the coordinator runs `drained <project>` | The project is added to `wrapped` in the period record, its deny rules come out, nothing more merges for it. The mode stays on for the others. `drained` while on is refused unless a cap is reached. |
| draining to closed | each coordinator wraps up: last `away-merge`, `pr --summary-file`, message to the owner, `drained <project>` | Each `drained` removes that project from `pending` and its deny rules. The last one deletes the drain file. A new `on` is allowed only now. |

Who triggers what: the owner (or machine coordinator on the owner's word) does `on`, `off`, `--continue`, and may force
`drained --all`. The project coordinator does `cycle`, `pr`, `rest` and `drained`. `away-merge` writes the period
record. The clock (end time, `--max-hours`) and the budget feed (`--stop-at`) move the machine without a writer.

### 1.2 The cycle

Phases, from `PHASES`: queued, scout, build, review, merge, idle. The coordinator records each step with
`ratchet cycle <project> --phase ...` before it starts the lane, and again with the lane's id once it has one. The
record is how a restarted coordinator resumes without starting a second lane (field report B4).

```
idle --scout--> scout --pick one--> build --PR opened--> review (round 1..2) --"Review: passed <head>"--> merge --away-merge--> idle
                                      ^                        |
                                      +---- findings, round 2 -+      not clean after round 2 --> parked (--close parked) --> idle
queued: a mark for an owner-queued lane's own PR; it merges through queued-merge and never counts as ratchet work
```

- A new scout, a new queued lane, or a build that does not follow its own build/review/merge rounds is a **new lane**:
  `lane_started` is now and `deadline` is now plus `budget_min` (default 240). A build round after a review keeps its
  deadline. A second reviewer is a `worker`: watched as live, never a new lane.
- `idle` clears deadline, lane, dispatch and workers. `address` (the coordinator's own terminal) is kept.
- A new scout is refused (exit 1) once the period drains, once the project wrapped, or once any cap is reached.
- `away-merge` closes the cycle itself as `merged`. A parked item is closed by the coordinator with `--close parked
  --findings-file` (findings required, at most 4000 chars). Both append one ledger line.
- Scout lane: deep tier, read-only, returns 3 to 5 ranked candidates. Direction order: issues labelled `ratchet`
  (an owner-only label), then `--focus` (a preference, 300 chars), then its own pick, always inside the binding
  `--limits`. Build lane: a normal lane cut from the away branch, PR into it, the entry in the PR body. Reviewer on a
  different model, at most two rounds. The coordinator alone writes the comment `Review: passed <head sha>`.

### 1.3 The watchdog (outside view)

`away-watchdog` runs every 15 minutes from an Orca automation. A precheck writes due items to an outbox and spends no
tokens; only when something is due does an agent run `--send`. It never merges, edits a lane, or starts or stops a
worker. Messages: NUDGE (nothing live and nothing merged or recorded for 45 minutes, not in the merge phase),
DEADLINE (lane past its budget, live or not), ESCALATE (120 minutes quiet, to the machine coordinator), RELAY (what
could not be delivered), SUMMARY (daily, from the ledger). Repeats double the wait, 45, 90, 180, never beyond the lane's
budget. Backoff is written before the send, so a crash never double-sends. It keeps quiet for a paused or resting
project and at the budget's stop step. After a cap, `off` or the end time it still watches a lane that is out.

## 2. State files and fields

All of these sit beside `~/.config/lane-control/improve.json` unless noted. Writes are atomic (temp file plus rename).
Read-modify-write of the period and cycle files holds one `flock` on `improve.lock`, re-entrant within a process.

| File | Fields | Written by |
|---|---|---|
| `improve.json` (period) | `started`, `end` (ISO or `until-back`), `limits`, `focus`, `deny_paths[]`, `projects` (list or `all`), `unmetered`, `branches{project:away/date}`, `integration{project:branch}`, `prs{project:n}`, `stop_at`, `max_items`, `max_hours`, `max_hours_off`, `maintenance[]` | only `on`, `--continue`, and `pr` (records a PR number) |
| `improve-drain.json` | the same fields plus `ended`, `pending[]` | `off`, `drained` |
| `improve-period.json` | `period` (= the period's `started`), `merges{project:[{pr,item,sha,at,kind?,taken_in?,target?,take_in?}]}`, `wrapped[]` | `away-merge` (merge), `drained` (wrapped), `on` (fresh) |
| `improve-cycle.json` | `period`, `projects{project:{phase,item,pr,round,dispatch,workers[],worktree,address,lane_started,deadline,budget_min,queued,queued_pr,updated,last_outcome}}` | `ratchet cycle`, `away-merge` |
| `improve-ledger.jsonl` | one line per closed cycle: `at,period,project,outcome(merged or parked),item,pr,sha,metric,rounds,findings,lane_minutes,queued?` | `close_cycle` |
| `improve-rest.json` | `{project: time}`; quiets nudges for 12 hours | `rest` |
| `improve.lock` | flock only | |
| `~/.cache/lane-control/watchdog/` | outbox, per project-and-kind backoff, summary stamp, `last` | watchdog |
| coordinator checkout `.claude/settings.local.json` | deny rules for `gh pr merge` and pushes to the integration branch (OpenCode: a guard plugin) | `on` installs, `drained` removes |

Every file is keyed to the period's `started`: a file of another period is "no record of this one". That is how a new
period counts from zero without deleting anything.

## 3. Invariants and where each came from

The reliability log (`core/reliability.md`) has no entry titled for the ratchet. The ratchet's invariants come from
field reports (B1, B4, B5, B6, F3, F6), lane-control issue ids in code comments, and a few general log entries. The
mapping below is as exact as the sources allow.

1. **Only the owner turns it on.** `on` is the one writer; agents never infer it. Source: log 36 (a peer-relayed owner
   approval is never approval) and the ceiling incident in log 49.
2. **Fail closed on lost records.** A cap with a missing or unreadable period record refuses every merge until `on
   --continue` remakes it; it is never read as "zero merges". Source: the design spec, `hard_stop`. Readers of the mode
   file go the other way and fail to off, because the mode costs money.
3. **A cap is counted, the merge made and recorded under one lock.** Two coordinators cannot both take the last slot.
   Source: lc-jpg. `--max-items` is counted from `away-merge`'s own record, never from PR text.
4. **After a failed merge no follow-up runs.** Nothing is recorded, the cycle is not closed, the summary PR is not
   refreshed. A merge GitHub made while `gh` reported failure is still counted (one look-up). Source: log 15.
5. **Merge pinned to the reviewed head.** `--match-head-commit`; the head is re-read after the diff and after the gate
   hooks; a changed body, base, deny path, branch or maintenance kind under the lock refuses ("changed").
6. **The review comment is the only review proof**, by the gh login running the script, naming the exact head; a PR
   body edited after it needs a new review. Log 4 (verify claims mechanically) is the general form.
7. **One away branch per project, ever**, and ratchet work reaches the integration branch only by the owner merging
   the draft summary PR (or an opted-in maintenance item).
8. **A lane is alive only if the orchestrator says so.** A terminal that exists, a port that answers, or a worker the
   orchestrator cannot speak for is not proof. Source: logs 38 and 48.
9. **The watchdog fails loudly.** An address it cannot resolve, a refused send, a crash or an exceeded round time is an
   UNADDRESSED line, never a quiet pass. Source: log 44, field reports B1, F3, F6. Backoff is written before send.
10. **An idle coordinator with pending work is stuck**; something outside must wake it, and the recorded cycle plus
    deadline is what lets it do so. Source: log 29 (night manager), field report B1.
11. **Never two workers on one worktree** during recovery. Source: B4, the skill's section 1a.
12. **The summary PR body is generated and never overwritten over a human edit**, and is written by REST `PATCH`
    because `gh pr edit` fails on organisations with classic Projects. Source: field report B6.
13. **Published text is scanned**: the entry, the item title and the summary go through the same secret and private-name
    scans as the diff. A public repo gets the name check.
14. **Deny rules are a backstop, not a wall.** `away-merge`, `queued-merge`, the persona rule and branch protection are
    the real guards. Source: the design spec's threat model.

## 4. Merge rules

**Branches.** `away/<YYYY-MM-DD>` is the integration head plus one empty `away: start <date>` commit (empty so the draft
PR can open at `on`). Each item is a merge commit titled `away: <item>` (never squashed) whose body is `Pull request
#<n>` plus the item's log entry. Reverting one is `git revert -m 1 <sha>`. There is no log file on the branch.

**`away-merge --project P --pr N --item "<title>" [--local-suite-ok LOG] [--metric "a -> b"]`.** One refusal line per
failed check, nothing merged unless all pass: improve (mode on, or draining; names the branch), base (exactly the
recorded away branch), open, review (comment for the current head), entry (seven headings filled: What, Why, Builds on,
Existing work checked, How to try it, How to drop it, Tests; fence-aware parser), ci (all green, or a local suite log
whose last line passes), secrets (gitleaks or a built-in scan of added lines), names (public repos only: this host and
user, other private projects, the private names file; a hit says kind, file and line, never the name), caps (not
wrapped, max-items not reached, period record readable), deny (every old and new path in the diff headers against
`deny_paths`, because `gh`'s file list stops at 100 and drops rename sources), gate (the owner's gate hooks at that
head). Then it takes the lock, re-reads everything, marks a draft ready, merges pinned, records the merge, closes the
cycle into the ledger, refreshes the summary PR, and runs after-merge hooks (these only warn).

**Maintenance mode** (off by default, `on --maintenance [docs,tests]`). `away-merge --maintenance` merges into the
integration branch with no human review, as `maintenance: <item>`. Allowed: docs (an extension allowlist under `docs/`,
root README and CHANGELOG) and, if named, new test files. Never: agent instructions, CI and tooling files, symlinks,
submodules, executables, other binaries. Extra checks: files read from GitHub's compare at the head sha, the head is not
an away branch or a fork, the integration branch's protection requires no review the coordinator cannot give, and the
away branch holds every earlier maintenance merge. Only while the mode is on and below every cap. Afterwards the away
branch takes the integration branch in by a merge commit, never a rebase and never forced; on conflict it stops with
exit 3 and the next maintenance merge waits. It counts toward `--max-items`.

**`queued-merge --project P --pr N`.** The route for owner-queued work while the ratchet is on, because the deny rules
refuse every `gh pr merge` by command text and cannot tell queued from ratchet work. It refuses unless the base is the
integration branch (or a configured lane base, never `away/*`), the head is not `away/*`, `refs/pull/N/head` matches,
the PR is not the summary PR or in the cycle record or ledger (unless marked queued), the body has no away entry, no
commit, patch-id or file version of an away branch is in the head, CI is green and the review comment names the head.
It re-reads before merging and re-reads the base after (exit 4 if it moved).

**Draft summary PR.** Opened at `on` (or by `away-merge` after the first merge if `gh` could not), titled `away: <date>
(<project>)`. The body has generated regions: the coordinator's summary (`away-summary` markers, at most 8000 chars,
scanned), the merged-items list read from git (first-parent merges, each with its revert command), and each item's
entry from its merge message, shortened to fit 60000 chars. Markers carry a digest; a refresh that finds a human edit
leaves the body alone and warns. Every `away-merge` refreshes it under the lock. It stays a draft: no agent merges,
readies or closes it. Owner notes go in comments.

## 5. Caps and stop conditions

| Flag | Meaning | Hard or soft |
|---|---|---|
| `--until HH:MM`, `--hours N`, `--until-back` (default) | the period's end. Ending moves the whole period to draining. `until-back` has no end; only `off` ends it. | soft: the running lane still lands |
| `--max-items N` | no new cycle after N merges through `away-merge` (own record, per project) | **hard**: the Nth merge is the last, a further one is refused |
| `--max-hours H` | no new cycle after H wall-clock hours since `started`. Unlike `--hours` it is per project and does not end the period. `--unmetered` with no end gets 12 unless `none`. | soft |
| `--stop-at P` | no new cycle once `budget-state` weekly use is at or above P percent (any metered budget). Refused with `--unmetered`, or at or above the ceiling. | soft; the budget steps are the backstop |
| `--limits`, `--deny-paths` | binding text for agents; globs enforced on the diff | limits are procedural, deny paths enforced |
| `rest <project>` | nothing within the limits is left; quiets nudges 12 hours | not a stop |

A reached cap ends that project's cycles like the end time does: the running lane finishes and merges, the coordinator
writes the summary, runs `pr --summary-file`, messages the owner, then `drained <project>`; the mode stays on for
others. A wrap-up is final for the period, unless `on --continue --project P --max-items <more>` resumes it. `off`
drains only projects not yet wrapped. A project at the budget's stop step gets nothing; from no-new-work only wrap-up
work continues.

## 6. Orca-specific versus agnostic, mapped to bosun

Orca-specific (stays out of the core; the adapter, or nothing, replaces it):

- Addresses: `$ORCA_TERMINAL_HANDLE`, `term_`/`run:`/`dispatch:` ids, `ctx_` dispatch ids, `--address`, the
  `ADDRESS` regex. In bosun a lane id is the key and `Orchestrator.send(handle, text)` resolves it.
- Liveness from `orchestration worker-show` and `worker-list` (and its paging). In bosun: `Orchestrator.list()` and
  `next_event()`, with a lane counted live only on an affirmative status (invariant 8).
- The outbox and the `--send` agent run exist only because an Orca precheck has no terminal identity to send from.
  A bosun process is its own sender.
- Night manager nudges, the machine coordinator, `machine.conf`, `lane-away`, `lane-room`, `lane-heavy`,
  `budget-state`, `native-orca-lanes`, automations. Budget and room become Gates and a Hook later, not ratchet code.

Agnostic (the real ratchet, goes into core):

| lane-control | bosun |
|---|---|
| `lane-control ratchet on/off/status` | `bosun ratchet on\|off\|status` |
| `ratchet cycle <p> --phase ...` | `bosun ratchet cycle <p> [--phase ...]` |
| `ratchet drained <p>`, `pr`, `rest` | `bosun ratchet drained <p>`; `pr` folds into `drained` and `cycle`; `rest` becomes a flag on `cycle --phase idle` |
| `away-merge`, `queued-merge` | one `bosun merge` (the merge gate in scope.md) with a ratchet profile chosen by the lane record |
| `away-watchdog` | `bosun ratchet tick` from a systemd user timer every 15 minutes |
| ledger | `ratchet.*` events in `events.jsonl` (kinds already in architecture.md) |
| deny rules in `settings.local.json` | out of the MVP; branch protection plus `bosun merge` refusing by lane record |
| `gh` calls | a small GitHub helper inside `bosun merge`; no new port until a second forge is wanted |
| scout/build briefs, skill | `skills/bosun-ratchet` and `templates/` rewritten short, naming only `bosun` |

## 7. Proposed `ratchet.json`

One file per project at `~/.local/state/bosun/<project>/ratchet.json`, as architecture.md already says. Per project, not
owner-wide: that removes `projects`, `branches{}`, `integration{}`, `prs{}`, `pending` and the per-project dict nesting
of the cycle and period files. `bosun ratchet on` with no `--project` loops over the registered projects and copies the
owner's settings into each. Absent file means off. All times are ISO 8601 with offset.

```json
{
  "v": 1,
  "phase": "on",
  "period": {"started": "2026-12-11T22:00:00+01:00", "end": null, "ended": null},
  "owner": {"limits": "", "focus": "", "deny_paths": [], "maintenance": []},
  "caps": {"max_items": 10, "max_hours": 12, "stop_at": null, "unmetered": false},
  "git": {"branch": "away/2026-12-11", "integration": "main", "pr": 41, "start_sha": "abc123"},
  "merges": [{"pr": 7, "item": "faster status", "sha": "def456", "at": "...", "kind": "away", "take_in": null}],
  "rest_until": null,
  "cycle": {
    "phase": "build", "item": "faster status", "direction": "focus", "pr": 8, "round": 0,
    "lane": "lane-bsn-12", "reviewers": [], "worktree": "/path/to/worktree",
    "lane_started": "...", "budget_min": 240, "deadline": "...", "queued": false, "queued_pr": null,
    "updated": "...", "last_outcome": null
  },
  "tick": {"last": "...", "sent": {"nudge": {"count": 2, "next_at": "..."}, "deadline": null}}
}
```

- `phase` is `on`, `draining` or `wrapped`. `off` is the absence of the file after `drained` (history lives in
  events). `period.ended` is set by `off`, or by the first reader (and `tick`) that sees `end` passed: the same lazy
  rule as today. The drain `pending` list becomes each project's own `phase`; `wrapped` is a phase, not a list.
- `end: null` means until back (today's `until-back`). One value fewer to validate.
- `merges` is the `--max-items` record. Keeping it in the file, not deriving it from events, preserves "own record,
  never PR text" and fail-closed behaviour. The ledger line becomes an event `ratchet.cycle` with the same fields
  (`outcome`, `item`, `pr`, `sha`, `metric`, `rounds`, `findings`, `lane_minutes`) appended to `events.jsonl`.
- `cycle` is one object, since one project has one cycle. `lane` is a bosun lane id; `address` is gone.
- The lock replaces `improve.lock`: `flock` on the project's state directory (open it `O_RDONLY`), held for every
  read-modify-write and for the whole of `bosun merge`'s count, merge, record step.
- `v` lets a reader refuse a newer layout. Unreadable, malformed or wrong-version means off for starting things and
  refusal for merging (invariant 2): one rule, written once.
- The "keyed to `started`" trick is no longer needed: each period rewrites the file and old merges stay in events. That
  removes the other-period branch in `_read_period` and `improve-period.json` entirely.

## 8. Keep, simplify, drop

**Keep**
- The two machines (period, cycle) and the lazy time transitions. Cheap and correct.
- The phase record with a deadline, written before the lane starts. It makes resume and the watchdog possible.
- Fail-closed period record, merges under one lock, pinned merge, re-read under the lock.
- Review comment bound to the head sha; the seven-heading entry; secret and private-name scans on published text.
- One away branch per project, empty start commit, draft summary PR with generated regions and the "never overwrite a
  human edit" rule; REST `PATCH` with `gh pr edit` as fallback.
- `--max-items` hard, `--max-hours`, `--until/--hours/--until-back`, per-project wrap-up, drain on `off`.
- The scout, pick, build, review (two rounds), merge flow and the `ratchet` label priority.

**Simplify**
- Five files and a lock become `ratchet.json` plus `events.jsonl` (section 7).
- `away-merge` and `queued-merge` become one `bosun merge`; the profile follows from the lane record (`kind: ratchet`
  merges only into `git.branch`; ordinary lanes merge into the integration branch and are refused if their head carries
  away commits, by `rev-list` only). The patch-id and blob-version checks go: they exist because queued work could not
  be identified except by inspecting PRs (lane-control's own lc-u7xx is still open on them).
- The watchdog: one `ratchet tick`, no outbox, no precheck/send split, no machine-coordinator escalation (it emits an
  event and exits non-zero; a Hook can notify). Keep the 45/90/180 backoff and the deadline check.
- `status --json`: keep one line per project, fields from section 7, so the sidebar can read it.
- `--stop-at`: keep the flag, but read the weekly percentage through a budget extension (Gate plus Hook). With no
  extension the flag is refused, as `--unmetered` plus `--stop-at` is today.
- Deny paths: keep, checked on the diff including rename sources. Drop the masking of private names in refusal lines
  until the names scan itself is ported.

**Drop**
- `improve-rest.json`, nudges, night-manager coupling, `IMPROVE_IDLE_MIN`. A lost wake is handled by `tick`.
- Orca addresses, `--worker` dispatch ids, ADDRESS regexes, `ORCA_TERMINAL_HANDLE` capture.
- Deny-rule installation into `.claude/settings.local.json` and the OpenCode guard plugin: a command-text backstop that
  cannot tell queued from ratchet work and that lane-control itself calls "not a wall".
- `max_hours_off` and the `--unmetered` default of 12 hours: `caps.max_hours` defaults to 12 only when there is no end
  and no budget extension is loaded. One rule, no flag memory.
- Machine coordinator persona, daily SUMMARY message, `lane-away`. Out of scope per scope.md.
- Legacy migration for `AWAY-LOG.md` branches.
- Defer, not drop: maintenance merges (a large amount of policy in `maintenance.py` and the take-in step). Port last,
  and only if the owner wants docs merged to main without human review.

## 9. Minimum viable port, in order

1. `ratchet.json` model and atomic read/write with the directory lock, `v` check and the fail-closed reader. Unit tests
   with `headless` and temp dirs. New types in `model.py`: `RatchetState`, `Cycle`.
2. `bosun ratchet on|off|status|drained` with cap parsing (`--until/--hours/--until-back/--max-items/--max-hours`), the
   lazy end-time rule, the one-branch rule, branch cut plus empty start commit, the draft summary PR (open only), and
   events `ratchet.on`, `ratchet.off`, `ratchet.drained`.
3. `bosun ratchet cycle` (phases, deadline, new-lane rule, close merged or parked) and the new-scout refusal at a cap
   or during a drain.
4. `bosun merge` ratchet profile: improve, base, open, review comment, entry, ci, deny, caps, pinned merge under the
   lock, record merge, close cycle, `ratchet.cycle` event. Built-in secret scan; the names scan can follow.
5. Summary PR refresh with the generated regions and edit detection; `drained` runs the wrap-up check.
6. `bosun ratchet tick` plus a systemd user timer: lazy end transition, deadline and idle detection through
   `Orchestrator.list()`, backoff, `bosun lane send` messages, non-zero exit on failure.
7. Skill `bosun-ratchet` and the scout and build brief templates, rewritten short and orchestrator-free.
8. Later, each its own issue: `--stop-at` through a budget extension, maintenance merges, a deny-rule backstop, a
   stronger queued-lane head check than `rev-list`.

Open questions for the owner: a per-project state file (proposed) or one owner-wide file; whether `tick` may send
messages to a coordinator or only emit events; whether unattended maintenance merges are wanted at all.
