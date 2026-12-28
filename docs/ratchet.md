# Running the ratchet while you are away

The **ratchet** keeps improving one project without you: it picks a small improvement, builds and
reviews it, and merges it into an `away/<date>` branch. Nothing reaches your integration branch until
you read the summary and say yes. This guide covers setting it up for weeks away, what you will see,
and what to do when you come back. The rules are in [architecture.md](architecture.md#the-ratchet).

## What it does and never does

It runs cycles on one `away/<YYYY-MM-DD>` branch cut from the integration branch. A cycle scouts for
one improvement, builds it in a lane, has a fresh reviewer check the exact commit, and merges it into
the away branch with the project's own local checks. Between cycles it merges the integration branch
into the away branch. CI on the Git host gates an item only as the project's `away_ci` says (default `none`:
not required); the summary PR's CI always gates landing.

It never:

- starts without your typed `/ratchet on`, or runs from "goodnight" or "I'm away";
- merges the away branch into the integration branch. Only you land it, with your typed yes for the
  summary PR;
- drops either side of a sync conflict or hides a red check;
- puts its work ahead of yours: your queued work and open lanes go first, at most one ratchet builder
  runs at a time, and it takes a free lane slot.
  Work that waits on you does not hold it: a queued item whose lane has reported, or that carries the
  `waiting` label, holds nothing and is listed in the summary PR under "Held back for the owner". A queue it
  cannot read warns (once a period) instead of holding the period, and the summary PR says under "Held
  back for the owner" that it could not be read;
- waits for you. Each point that would wait has a default: a lane's question is answered from its brief,
  the issue's decisions or your standing yes, else its item is parked with the question for the summary
  (`--ask`); a lane stuck at a prompt or login is closed kept and its item parked; a lane that exited is
  restarted once, then parked; a lane a gate defers keeps its cycle and item, is opened again at the next
  tick and is parked once the cycle's deadline passes; a blocked sync does not stop cycles, and a wrap-up
  it refuses is run again at the next tick (you get the notice); and scouts that come up empty never wrap
  the period up: a fresh scout runs once a sync takes in new commits, the integration branch moves, or
  after 24 hours.

Each cycle's scout is asked to dig, from a brief built from `skills/bosun-ratchet/scout.md`: to use the
project as a user would and look for gaps users hit, missing tests, docs that say what the code does not
do, rough edges and how similar tools do it, and to rank first the improvements independent of what the
period already merged and of open lanes. When it finds nothing, a second, exploratory scout one tier up
looks wider. Only what fits one lane, is inside the focus and adds no new feature is built; bigger ideas
are filed (deferred) and listed in the summary. An ordinary pass's other ready candidates are kept as a
shortlist: the next cycle builds the top one that still holds without a scout, and scouts again when the list is empty,
a sync took in commits, or after 3 items. Every item still gets a fresh reviewer, the scans and the away-merge checks.

Its title, PRs and branches are public before you land them: the secret and private-name scans run on
every push a ratchet lane makes, at an away merge and on the wrap-up summary (see "Scans refuse items"
below for what each covers and what none does).

## Before you leave

- **A registered project.** `bosun project list` lists it; if not, register it as
  [INSTALL.md](../INSTALL.md) says.
- **Checks in `.bosun/project.toml`.** The project must name `checks = ["<command>", ...]`, committed to
  the integration branch. An away merge and a sync are gated on them; with none, every merge and sync
  is refused. `checks_timeout` sets seconds per check (default 1800).
  A project may also name a lighter `away_checks = ["<command>", ...]` (same form; empty is refused).
  An item's away merge and `drop` then run it instead of `checks`; every sync (between cycles and at
  `drained`) and the summary PR's CI still run the full `checks`. Unset, `checks` gates everything.
  Each merge and sync prints a second line naming what gated it: `checks: `<command>` pass 12s, ...; log
  <path>` (a merge or drop adds `; profile away_checks` or `; profile checks`; also `checks` in `--json`,
  each result carrying `profile` and `seconds` (how long it ran), the merge's entry in the ratchet state and cycle event, and the
  summary PR's item line, `checks (`away_checks`): ...`).
  `bosun ratchet checks <lane> --head <sha>` (the coordinator, at review) runs those same checks itself on
  the head squashed onto the away tip, in a clean worktree, and records the run on the cycle: its tree, the
  away tip, the profile, the list, the timeout and the results (log `<lane>.review.log`). The reviewer reads
  that log for what it covers, and still runs the checks it does not cover (the full `checks`, AGENTS.md's).
  That reading is safe only because the away merge reruns those checks itself while `reuse_checks` is off, so a
  forged log cannot get anything merged; turning `reuse_checks` on removes that basis (bosun-dfk).
  The away merge always runs its own checks unless the project sets `reuse_checks = true`. Then it skips its
  run only when the recorded run passed on exactly its tree and away tip, with the very list, profile and
  timeout that gate it now, and prints `checks: reused from <time>; ...` (each result marked `reused`); any
  difference runs the checks. Reuse is off by default for two reasons: the record is plain JSON in bosun's state
  folder, so turning it on trusts everyone who can write that folder (a lane could write a fake pass); and it
  matches the tree, not the commit, so it suits only checks that depend on files alone (not on the commit's
  message or history).
  A sync, a drop and the summary PR's CI always run their own.
  `away_ci = "none" | "delta" | "full"` (default `none`) says what CI on an item's PR must show before its
  away merge, on top of the checks above, which still gate every merge. `none`: CI is shown only. `full`:
  every check on the PR head is green (skipped and neutral count). `delta`: a red check passes only when gh
  reads the same check (same workflow and name, or same status context) red on the away branch's tip too (the
  last item merged, or the commit the period was cut from). Only failed or timed-out (a status: failure or
  error) counts as red there; a tip it cannot read, or a check cancelled, stale, pending or green there,
  counts as green, so delta never passes a red it cannot prove was already there. Under `full` and `delta`,
  pending CI, a PR with no CI at all or with only skipped or neutral checks (CI that skips drafts, before the
  real runs register), and a check the away tip runs that the PR lacks (a slow workflow not yet
  started, a renamed or deleted job) refuse the merge (`nothing merged`; the coordinator merges again later, a
  builder still does not wait for CI). A rerun whose squash commit is already pushed at the tip skips this
  gate: it passed it before the push. With `branches-ignore: ['away/**']` (below) item PRs get no CI, so set
  `none`. CI is hard to fix from the ratchet, so `full` can park items for a red the item did not cause;
  `delta` is for a project whose CI is sometimes red.
- **`bosun ratchet on` checks these for you.** It only checks and prints; it changes nothing. It refuses
  (exit 1, no state written) without `--until` (a new period needs an end, even if that is `none`), when the project names no
  `checks` or when Claude Code has not trusted the checkout (`bosun doctor` shows the same `UNTRUSTED`
  line). It warns, and still starts, when no
  `bosun ratchet tick` ran on this machine in the last 30 minutes (each tick writes a heartbeat time,
  `ratchet-tick.heartbeat` in the state folder, even with every ratchet off) or when `gh auth status`
  fails, or when the first word of a check or an away check is not found on PATH (`bosun doctor` names those too).
  `on --continue` does not repeat the checks.
- **A repo that can take per-worktree hooks.** The first ratchet lane turns on
  `extensions.worktreeConfig` in the repo's shared git config and leaves it on (it changes nothing for
  your other checkouts); this is how its push scan is set for its worktree only. A repo whose shared
  config sets `core.bare = true` (a bare repo with worktrees) or `core.worktree` cannot run ratchet
  lanes: the lane open is refused. It needs git 2.31 or newer. Ratchet lanes run on the coordinator's
  machine only, never on another machine.
- **A coordinator on a box that stays up.** bosun, its state, the coordinator and the lanes run on a
  machine that stays on, not on a machine that sleeps or shuts down. That box needs a model endpoint
  the agent program can reach and a Git host where `git` and `gh` are signed in. See
  [how-it-works.md](how-it-works.md#a-standalone-box).
- **CI that costs less (optional, yours to change).** With `away_ci = "none"` only the summary PR's CI gates
  anything, but a workflow that runs on every `pull_request` also runs on each item PR into `away/*` and on
  every push to the summary PR. Two settings in your workflow stop that; no agent edits `.github/workflows`:

  ```yaml
  on:
    pull_request:
      branches-ignore: ['away/**']   # item PRs; the summary PR (base: main) still runs
  concurrency:
    group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}
    cancel-in-progress: true         # a newer push replaces the run it supersedes
  ```

  Trade-off: a failure only CI can catch (another OS or matrix entry) shows at the summary PR, not per item; you fix it
  with `drop`. It also refuses every item merge under `away_ci = "full"` or `"delta"`.
- **A repo that allows merge commits.** `land` lands the summary PR with one; a repo that allows only
  squash or rebase merges refuses it at the very end of a period.

## Turn it on

In your agent, in the project, type `/ratchet on` (or `/ratchet on <project>`). The skill shows all
four caps and asks you to confirm them before running `bosun ratchet on`. Nothing starts until you do.

| Cap | What it does | Left out |
|---|---|---|
| `--until <end>` | no new item after this: a duration from now (`12h`, `3d`, `2w`; also `m`), `HH:MM` (the next such local time), ISO 8601 such as `2027-01-05T09:00`, or `none` for no end (runs until `ratchet off`) | required for a new period; `--continue` keeps the running end |
| `--max-items <n>` | at most `n` merges; 1 or more, or `none` for no cap | no cap for a new period; `--continue` keeps the running cap |
| `--focus <text>` | what the scout should prefer | none |
| `--deny-paths <globs>` | comma-separated globs no item may touch | none |

For a three-week run, give `--until 3w` (or a date and time after your return); for one with no end, `--until none`, and choose `--max-items` if
you want a ceiling on what you must review. Deny paths are your guard on files no unattended item
should change; consider at least your CI configuration (for example `.github/workflows`),
`.bosun/project.toml`, check scripts, release configuration and secrets. A glob uses fnmatch: `*` also
crosses `/`, a folder name denies everything under it, and a leading `./` or `/`, a trailing `/` and a
`**/` segment are also matched as if omitted.

`on` pushes `away/<date>` to origin and opens the draft summary PR into the integration branch, then
records the period. Check it with `bosun ratchet status --project <project>` (without `--project` it
shows the project whose checkout you are in, or every registered project when run outside one); one
line shows the phase, branch, PR, items, end and cycle.

Caps can change while it runs with `bosun ratchet on --project <project> --continue` plus only the caps
to change; what is left out stays. `--until none` and `--max-items none` remove the end and the cap; a duration or
a count sets them again. Raising `--max-items` after a period reached its cap resumes it. With no end,
status says `until off`, and only `ratchet off` (or the cap) stops new cycles.

## Install the tick timer

The tick is the watchdog: every 15 minutes it restarts a project's coordinator when it is gone, nudges
one that is idle with work pending or past its cycle deadline, and posts owner notices on the summary
PR. Each project's tick has its own 120-second time limit: a hung orchestrator or `gh` call fails only
that project (exit 1 and a `ratchet.tick` `timeout` event) and the other projects are still ticked. A
coordinator start is allowed to finish recording before a pending timeout fires, and the service keeps a
finite 1h `TimeoutStartSec` backstop: if a hang the per-project limit cannot end stops the whole tick,
systemd kills its cgroup (reaping orphaned grandchildren too) and the next timer run tries again. Past
three coordinator starts in a rolling six-hour window it
stops starting the coordinator and
posts one `coordinator keeps dying` notice instead; a start that holds for a full window resets the
count. With no ratchet cycle step or close for 12 hours while the period is on, it posts one
`no progress since <time>; N nudges sent` notice per stall. On the first tick at or after your morning
hour (default 08:00 local, `--digest-hour HH:MM` on `bosun ratchet tick`) it posts one fixed-wording daily
digest comment per project per day on the summary PR.

**On a box**, `box timer` makes the units with the box's own paths, for a container, Quadlet or `native`
box: `./box timer --install` (`--native` there), then enable it as the
[box guide](../adapters/orca/box/README.md#the-ratchets-tick-timer) shows. The steps below are for a
machine that is not a box.

Install its systemd user units once per machine, from your bosun checkout:

```sh
mkdir -p ~/.config/systemd/user
cp -f contrib/systemd/bosun-ratchet-tick.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now bosun-ratchet-tick.timer
```

On a machine you do not stay logged in to, let the user's services run without a login:

```sh
sudo loginctl enable-linger -- <user>
```

The service runs `~/.local/bin/bosun ratchet tick`, where `bosun install` links the CLI, with a
login-like `PATH` so it can find the orchestrator's and agent program's commands. If bosun lives
elsewhere or your `PATH` differs, override them:

```sh
systemctl --user edit bosun-ratchet-tick.service
```

In the override, clear and replace `ExecStart`, and set the `PATH`; add `--digest-hour HH:MM` there to
move the daily digest hour from its 08:00 local default:

```ini
[Service]
ExecStart=
ExecStart=<path to bosun> ratchet tick --digest-hour 07:30
Environment=PATH=<login-like PATH with your programs>
```

Check the timer is scheduled and the service has run:

```sh
systemctl --user list-timers
systemctl --user start bosun-ratchet-tick.service
journalctl --user -u bosun-ratchet-tick -n 50
```

`list-timers` shows `bosun-ratchet-tick.timer` and its next run. `journalctl` shows what each tick
printed: for each active project (nothing for a project whose ratchet is off) a `<project>:` status
line, plus any lines from the commands it ran, such as the coordinator start line. A tick that only
nudges a coordinator prints just `sent to <coordinator id>` (the coordinator's lane id, such as
`<project>-coord`) and no `<project>:` line.

## While you are away

**The draft summary PR** (`away: <date> (<project>)`) is the live record. Its body has a fixed intro,
the coordinator's summary (filled at wrap-up), and a merged-items list (`items <n>/<max>`, one line per
merge with PR, title, squash commit sha and issue, and `shares files with #<pr>` when an earlier item of
the period changed a file it changes). At wrap-up the same region ends with "Held back for the owner": the
queued items that waited on you. Every away merge and sync refreshes the generated regions;
do not edit inside the `<!-- bosun:... -->` markers, because a hand-edited region is left alone and
warns. It stays a draft until wrap-up makes it ready.

**A merge that dies halfway is safe to run again.** If `bosun lane merge` dies after it pushed the
item but before it recorded it (a reboot, a kill), run it again: it finds its own squash commit at the
away tip, checks it and records that one, so the item is counted once. If its scan or a check now fails,
the refusal says `<sha12> is already on <branch> but not recorded; run the merge again or take it out of
<branch>`, not `nothing merged`: the commit is on origin, uncounted. If something was pushed onto the away
branch after it, the rerun names the item's squash commit below that commit and refuses. The summary PR
is refreshed only after the merge is recorded, and that refresh is best effort: if it fails (the ratchet
was switched off or its state became unreadable meanwhile) the merge warns and still closes the item PR
and the lane. If the merge died after its record but before that closing, run it again: it finds the
merge already recorded for this lane and head, and closes what was left open (`is already merged into
<branch> ... closed what was left open`), even after the period was wrapped up meanwhile (`is already on
<branch> ... (the ratchet is off)`), and it does not warn about a lane branch it already deleted. A head that changes nothing on the away branch is refused.

**A lane whose agent exited** without a report (a reboot, a crash; `bosun ratchet tick` names it as
`lane <id> exited without a report`) is started once more by the coordinator with `bosun lane restart
<lane>`: a fresh agent on the same worktree, branch and brief, told to continue from its branch and its
last report. The old, exited terminal is stopped. A restart already under way for the lane refuses a
second one, so one lane never gets two agents; a first message the new agent did not get is warned about
(resend it with `bosun lane send`). If it exits again without a report, the item is parked.

**No agent waits at a permission prompt.** The coordinator, when started while the period is on or
draining (or with an unreadable `ratchet.json`), and every ratchet lane run with the setting that refuses
instead of prompting (for Claude Code, `permissions.denyInsteadOfPrompting`), with lane policy on or off.
A command that would ask is refused, and the agent works around it or reports it. Your ordinary lanes keep
your permission mode. The coordinator you typed `/ratchet on` into was started without it: the first tick
that finds it idle (its turn over, so nothing is cut off) or blocked (stuck at a prompt, so only that step
is lost) stops it and starts it again with the setting, and the new coordinator picks the period up from
`bosun ratchet status`. It is left alone while it works, and stopped only when the tick may start a new one
at once (no start backoff, no crash-loop pause); if the stop fails, nothing is started and the next tick
tries again. On
opencode there is no such setting; bosun warns, its own permission config decides, and the tick does not
restart for it. What Claude Code shows at a usage limit or an expired login is not yet checked
live; either may still stop an agent, and then the tick reports the coordinator `blocked`.

**Owner-notice comments** are posted on the summary PR once per new state that stops the ratchet or
needs you. Each starts `bosun ratchet notice:`:

| Notice | What it means |
|---|---|
| `sync blocked (conflict)` or `sync blocked (red)` | the integration branch could not be merged into the away branch; cycles go on without it, and a later clean sync clears the block |
| `coordinator blocked` | the coordinator is at a prompt; the tick could not start or reach it |
| `coordinator unknown` | the coordinator's status is unknown (listed without one, or an attached session bosun cannot see); the tick could not start or reach it |
| `coordinator start failed` | the tick could not start or message the coordinator |
| `coordinator keeps dying` | the coordinator was started three times in the last six hours and kept dying; the tick stopped starting it |
| `orchestrator unreachable` | the orchestrator could not be asked; nothing was started or sent |
| `coordinator running again` | a coordinator failure cleared |
| `wrap-up stalled: draining` or `wrap-up stalled: at its cap` | the period is draining or at its cap with an idle cycle, and the coordinator has not wrapped it up for two ticks |
| `no progress since <time>; N nudges sent` | the period is on and no cycle step or close has happened for 12 hours; one notice per stall, covering a working coordinator past its deadline and one nudged but stuck |
| `period wrapped up` | `drained` ran and the summary PR is ready for you |
| `both scout passes empty` | the coordinator found no item in either scout pass; the period stays on and the next cycle scouts again once a sync takes in new commits, the integration branch moves, or after 24 hours |
| `item parked with a question for the owner` | an item was parked because it needs your answer; the notice names its issue id |

The last two come from the coordinator, not the tick: it records them with `bosun ratchet cycle
--phase idle --scouts-empty` and `bosun ratchet cycle --close parked ... --ask <issue>`, and the notice
is posted at once. Every notice is fixed wording filled from bosun's own fields (state, phase, item
counts, PR, issue id, time), never from agent-written text; read the issue for the question itself.
The same state recorded again posts nothing more.

**Daily digest comment.** On the first tick at or after your morning hour (default 08:00 local;
`--digest-hour HH:MM` on `bosun ratchet tick`), the tick posts one `bosun ratchet digest:` comment per
project per day on the summary PR. It covers the last 24 hours from bosun's own fields: items merged and
parked, syncs, nudges and starts sent, the seconds the checks of those merges and syncs took, the cycle phase, and the next deadline. It is fixed wording only,
never agent-written text, and at most one is recorded per day before posting; a failed post stays pending
and is retried later that day without a second digest. After an outage only the newest unposted digest
posts, not one per missed day. A missing digest means the tick or `gh` is not
working.

A failed comment stays pending and is retried on a later tick.

**Scans refuse pushes and items.** Each scan looks for secrets, home paths, private IPs, tokens, key
blocks and (unless the Git host says the repository is private or internal) this machine's user name,
host name and other registered project names, and a hit names the kind and location (file and line,
or commit and line), never the value.

- *Every push a ratchet lane makes* is scanned on this machine before it leaves: a hook bosun sets for
  that lane's worktree only checks each commit not yet pushed, its added lines and paths and its
  message, since a push publishes every commit and not only the end result. A hit fails the push, and
  nothing reaches the Git host; the lane fixes it by rewriting its unpushed commits (a new commit that
  removes the text would still push the old one). Your project's own hooks still run in the lane, and
  your other checkouts keep their hooks. A lane can still skip git hooks with `--no-verify`, which is
  why the away merge scans again.
- *The PR's title and body are not scanned before they are published.* The lane writes them with its
  own `gh pr create` after the push, outside git, so a private value written there is public until it
  is edited out. The away merge scans the body later; the PR title is never scanned.
- *The away merge*, before an item's checks run, scans what it would publish: the lines and paths it
  adds against the away branch tip, the messages of the commits it carries, the item's title and its
  PR body. A hit refuses the merge. The coordinator fixes what the refusal names in a fix round or
  parks the item; a merge refusal after both review rounds are used parks it. Once parked, it is not
  retried in this period and is listed in the summary with why.
- *`drained`* scans the coordinator's summary the same way before it changes anything.

A scan is not a proof: review the items that change tests or checks first.

## Stop it

Type `/ratchet off` (or `/ratchet off <project>`) in your agent. It drains: no new cycle starts, and
the running item still lands. Reaching `--until` does the same on the next command or tick, and at
`--max-items` no new cycle starts. The coordinator then wraps up: syncs, writes the summary into the
PR body, makes the PR ready, posts the wrap-up notice and removes the state. The same command is
`bosun ratchet off --project <project>`.

## When you come back

1. **Read the summary PR.** It lists each merged item with its PR, squash commit sha and issue, the items that
   change tests or checks (read those first), what was parked or skipped and why, and any asks and
   filed ideas with their ids.
2. **Drop an item you do not want.** Each item is one squash commit on the away branch (its own PR was
   closed with a note naming that commit). Have the coordinator run `bosun ratchet drop <pr>` (or the sha on
   its summary line, at least 7 digits): it reverts that commit in a clean worktree, runs the project's
   checks there, pushes the revert to the away branch, marks the item `dropped` in the summary PR (the item
   count frees its slot) and reopens its issue. It works while the period runs, and after the wrap-up
   until the summary PR lands; then it also prints the summary PR line with its new head, CI and
   mergeability. A
   revert that conflicts is refused, naming the later items that share its files, and changes nothing; a
   red check pushes nothing. A clean drop still warns when later items share its files (`check they still
   stand`). Running it again never reverts twice: an item already dropped, or whose revert is already on the
   branch (one you pushed by hand with `git revert <sha>` counts too), is recorded, not reverted again. The PR
   head moves, so wait for CI on the new head before saying yes.
3. **Say yes to that PR.** When ready, the coordinator gives you the summary PR line with its head
   sha, CI and mergeability. Reply with your typed yes for that PR; a standing yes never covers it.
   Only then does the coordinator run `bosun ratchet land --pr <n> --head <sha>`, pinned to the head
   you saw. It needs the PR open, not a draft, at that sha, every check green (at least one succeeded: no
   checks yet, or only skipped or neutral ones, is refused, as by `lane merge`; the project's `ci = false`
   does not apply here), mergeable and not `BEHIND` (see the `lane merge` row in `docs/architecture.md`: only where branch protection requires up-to-date branches); it merges with a merge commit and keeps the branch (a repo set to delete merged
   branches deletes it). One period per day: a second `on` that day is refused until the landed
   `away/<date>` is deleted on origin. No agent closes the PR.

## Troubleshooting

**The tick exits 1.** `bosun ratchet tick --project <project>` runs one project by hand; it prints a
`<project>:` status line (nothing if its ratchet is off) and any lines from commands it runs; a tick
that only nudges the coordinator prints just `sent to <coordinator id>`. Exit
0 means it acted or had nothing to do; exit 1 means it could not act for at least one project:
unreadable `ratchet.json`, the orchestrator unreachable, a coordinator blocked or unknown with work
pending, a gone coordinator waiting out its start backoff, the crash-loop breaker stopping a start, a
failed start, send or notice post, or a project's tick timing out. Common lines:

- `<project>: <why>; starting it` — it restarted a gone coordinator; `<why>` is `no coordinator is
  recorded`, `coordinator <id> at <address> is not listed` or `coordinator <id> at <address> has
  exited`;
- `<project>: coordinator idle, pending: ...; the next nudge at <time> at the earliest (backoff)` —
  it is waiting out the backoff (45, then 90, then 180 minutes while the cause stays); on a tick that
  actually sends a nudge, it prints only `sent to <coordinator id>`;
- `<project>: coordinator working; nothing to do` — the coordinator is working, or is idle with
  nothing pending (`coordinator idle; nothing to do`);
- `<project>: <why>; not started again before <time> (backoff after a start that did not hold)` — the
  coordinator is gone but its restart is in backoff;
- `<project>: <why>; coordinator keeps dying (3 starts in 6h); not started again until the window
  passes` — three starts happened in the rolling six-hour window, so the tick stopped starting it;
- `<project>: <why>; nothing started, nothing sent` — the orchestrator could not be asked; `<why>` is
  `the orchestrator could not be asked (<reason>)`;
- `<project>: <why>, with work pending: ...` — the coordinator is blocked (waiting at a prompt) or
  of unknown status (listed without one, or an attached session bosun cannot see); the tick started
  nothing and sent nothing;
- `<project>: ratchet.json is unreadable (...); the tick does nothing` — see the next item;
- `<project>: the tick timed out after 120s` — that project's tick ran past its own time limit and was
  stopped; the projects after it still ran, and the next tick tries it again;
- `<project>: could not start the coordinator: <error>` — a restart failed.

The notice labels in the table above (`orchestrator unreachable`, `coordinator blocked`,
`coordinator unknown`) are owner-notice comments, not tick output.

**`bosun ratchet status` says `unreadable`.** `bosun ratchet status --project <project>` prints
`<project>: unreadable: ...` and exits 1 when
`~/.local/state/bosun/<project>/ratchet.json` is not valid JSON or holds a JSON value of the wrong
shape (including a falsy one: `null`, `false`, `[]`, `""`, `{}` or `0`). Only a missing file means off. Then nothing starts, the tick does nothing and exits 1,
`on` refuses to overwrite it, and `land` refuses. It holds the record of what was merged: inspect and
fix or restore the file rather than deleting it.

**A sync is blocked.** `bosun ratchet status` shows `sync conflict: cycles go on unsynced` or
`sync red: cycles go on unsynced`; the summary PR gets a sync-blocked notice on the next tick, not immediately
when `sync` records the block. A block does not stop the period: new cycles start and build on the away
branch as it is, and `cycle` refuses with "run `bosun ratchet sync` first" once main has moved past the blocked commit, and the coordinator tries `bosun ratchet sync` again before each one (a later main may merge
cleanly, a red check may be fixed upstream); a sync that lands, or finds the away branch already has the
integration branch, clears the block. Nothing was pushed and neither side was dropped. A conflict stops before
checks run; a red check logs to `~/.local/state/bosun/<project>/checks/sync.log`. Settle it, whenever you like, in the away
branch yourself: merge the integration branch into it, resolve the conflict or fix the red check, and
push. Then run `bosun ratchet sync --project <project>` (or let the coordinator run it); when the away
branch already has the integration branch it clears the block. While the period is draining,
`bosun ratchet drained` performs the same sync and still refuses on conflict or red.

**Both scout passes came up empty.** The coordinator records it with `bosun ratchet cycle --phase idle
--scouts-empty`; the period stays on and is never drained or turned off for it. The record holds the next
scout back only until a sync takes in new commits of the integration branch, the integration branch moves
past what the away branch last met (the tick reads its tip on origin while the record holds), or 24
hours pass; then the tick says to start the next cycle, a fresh scout. A new `--focus` also drops it. Recording it again once it stopped
counting posts a new notice.
