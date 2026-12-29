# Architecture

bosun runs software projects with coding agents. A **coordinator** (one per project) takes issues from
the tracker, writes a brief for each one and opens a **lane**: one issue, one branch, one worktree, one PR,
run by a worker agent on a **tier**. Reviewer lanes check the work and the coordinator merges it. While the
owner is away, the **ratchet** keeps improving the product on an `away/<date>` branch.

This file is the contract. If code and this file disagree, one of them is a bug. The principles behind it
are in [tenets.md](tenets.md).

## The one rule

**Agents speak only `bosun`.** Personas, skills, briefs and reports never name an orchestrator (Herdr,
Orca), a harness's flags or an extension (sandbox, budget). A coordinator opens a lane with
`bosun lane open`, waits with `bosun lane wait` and messages a lane with `bosun lane send`. Which program
starts the terminal, wraps it in a sandbox or counts the budget is decided by configuration, behind the CLI.

Why: [tenets.md](tenets.md#the-core).

## Layers

```
            owner ─── skills (/coordinator, /lanes, /ratchet) ─── personas
                                   │
                               bosun CLI          ← the only thing agents call
                                   │
   ┌──────────────────────── core (src/bosun) ────────────────────────┐
   │ model · lane pipeline · ratchet state machine · merge gate · config │
   └───┬────────┬─────────┬──────────┬────────┬────────┬─────────┬─────┘
     Tracker  Gates  Workspace  Harness  Wrappers  Orchestrator  Hooks   ← ports (interfaces)
     beads    cap,   git        claude   (sandbox  herdr         ledger
              clean  worktree   opencode  later)   orca (partial)        (+ Lessons, per project)
```

The **core** is Python 3.11+ with the standard library only. **Ports** are `typing.Protocol` classes in
`src/bosun/ports.py`. Everything below the line is an implementation of a port: shipped built-ins, the
adapters in `adapters/<orchestrator>/`, or extensions in `extensions/<name>/` and in other repos.

## The lane pipeline

Opening a lane is one pipeline. Each step is one port, so an extension adds behaviour by joining a step,
never by patching the core.

```
bosun lane open <issue> --role builder --tier standard
  1. Tracker.get(issue)                      → Issue
  2. LaneRequest(project, issue, role, tier, parent, brief, workspace, commit, machine, base)
  3. Gates: each Gate.check(request)         → allow | defer(reason, retry_after) | deny(reason)
  4. request.machine set: placement check and the programs there → refuse (denied) | go on
     Workspace.create(request)               → Workspace(path, branch, base, machine, mode, commit)
  5. Harness.launch(request, persona, task, workspace) → LaunchSpec(argv, env, cwd, files, labels)
  6. Wrappers, in order: w.wrap(spec, request, workspace) → LaunchSpec
  7. placement check (spec.machine)          → refuse (denied) | go on
     Orchestrator.spawn(spec)                → LaneHandle(address, machine)
  8. state written (phase `started`) · Tracker.claim(issue, lane) · Hooks.on_event(lane.started). The record comes first so a close of another lane on the issue sees this lane as open; a failed claim marks it `failed`.
```

**Restart.** `restart_lane` (`bosun lane restart`) runs steps 5-7 again for a lane whose agent exited (a
reboot, a crash), on the workspace its record holds: no gate, no new workspace, no new claim. The harness
gets the request without its brief, and a task that opens with the brief's first message (`Read <brief> and
do what it says.`) and asks the agent to continue from its branch and from `.bosun/lanes/<lane>/report.md`,
if there is one, so the line reaches every harness. The record keeps its request (the caller, when known,
as its new `parent`) and gets the new handle, phase `started`, `delivery` and `seen_marker` again, and
`times.started`, `times.restarted` and `times.sent` = now. It refuses (`denied`) a lane closed, failed or
merged, and one the orchestrator lists at its handle's address (with its `bosun.lane` label, when listed)
as anything but `exited`, or cannot list; a lane not listed has exited. Before it launches it claims the
lane: under the record's lock it sets `times.restarting` = now, refusing (`denied`, "already being
restarted") when the record's handle is no longer the one it checked, the lane has ended, or another
restart's claim is younger than `RESTART_CLAIM` (600 s; an older one was left by a crashed restart). The
new record is written only while the claim is still its own and the lane has not ended; otherwise it stops
the agent it just started and fails. So two overlapping restarts never leave two agents on one worktree. A
failed start unwinds what it made (the claim too) and leaves the record as it was. It skips
`Wrapper.teardown`, which goes by lane id, when another restart holds the claim now or has started the lane's
agent with it; a lane closed meanwhile is torn down. The wrappers a restart prepares are the lane's recorded
`wrappers`, not the ones configured now, and the record keeps that list for the lane's whole life. Once the new record is
written, an old agent listed as `exited` is stopped through `Orchestrator.stop` (a failure is a warning),
so its terminal does not pile up, and a first message the orchestrator reports undelivered is warned
about as in `open_lane`. Nothing in it is adapter-specific: it uses only the Orchestrator port.

**Workspace by role.** The persona's `workspace:` frontmatter sets `request.workspace`, and the provider
makes that kind of workspace. Every one of them is still a child lane of the coordinator.

| Mode | Roles | Workspace | On close (merged or abandoned) |
|---|---|---|---|
| `branch` | builder, frontend-builder, team-lead, debugger | a new worktree on a new branch from `origin/<base>` | removed with its branch; without `--force`, refused while dirty or with commits not on `origin/<base>`. A branch already deleted (e.g. by the PR merge) counts as gone, but a non-force remove still refuses unless the worktree's work is elsewhere: clean with every commit on a remote (the remotes are fetched with `--prune` first, so a stale remote-tracking ref never counts, and an unreachable remote refuses), or, if the ref went from under it, an index equal to `origin/<base>` |
| `commit` | reviewer, design-reviewer | a detached worktree at `--commit <sha>` (fetched from origin), no branch | removed, untracked files (such as build output) included, unless it is on a branch, has tracked changes, holds commits not on any remote (checked as for `branch`; a checkout still at its commit needs no remote), is not under the worktree root, or is the main checkout: then it stays and the close says why. `--force` does not override these. |
| `none` | scout | the main checkout itself (`created` false); the lane stays read-only | nothing is removed |

A provider that returns a different `mode` than the request asked for fails the open at step 4, so a
provider that does not know the modes never gives a reviewer a branch. Likewise for `request.base` (set
only for a ratchet lane, `lane open --ratchet`: the away branch): a provider that cut the branch from
another base fails the open. The pipeline places no
`spec.files` in a `none` workspace (the main checkout). The git-worktree provider refuses to remove the
main checkout in every mode.

A lane asked for on another machine (`request.machine`) is checked at step 4 before anything is created
(see "Lanes on another machine"); a refusal emits `lane.denied` and returns `denied` with nothing to undo.
A provider whose workspace is not on the machine the request names fails the open at step 4, as for the
mode. (A provider that picks another machine for a request that names none is checked only at step 7,
after it made the workspace there.) A refused placement at step 7 unwinds the same way, emits `lane.denied`
with the reason and returns `denied`, before the orchestrator is called at all.

A failure at step N unwinds steps N-1 to 4 in reverse: `Wrapper.teardown`, then `Workspace.remove` (only
for a workspace this run created and only when it has no commits). The tracker is never claimed for a lane
that did not start: a failure after the claim gives it up the way a non-merged close does (below).

Once a terminal exists, nothing may lose it. An orchestrator whose spawn sends the first message as a
separate step returns the handle even when that send fails, and reports the failure through its optional
`undelivered(handle) → str?`. The pipeline records the lane and puts the failure in the result's `errors`.
`bosun coordinator start` records the coordinator before it asks.

Closing a lane runs the reverse: `Orchestrator.stop` → `Wrapper.teardown` (reverse order, of the wrappers the
lane was opened with, as its record names them; a record from before that list: the ones configured now) →
`Workspace.remove` (only when merged or abandoned, never for mode `none`) → the tracker step and the lane's
phase `closed` → `Hooks.on_event(lane.closed)`. A merged close closes the issue, then writes the phase: until
the issue is closed the lane's `merged` phase keeps another lane's close from releasing it. If the tracker close
fails, the lane stays `merged` (still holding the issue), no `lane.closed` is emitted, and the close can be
rerun; an issue already closed counts as a successful tracker close. Any other close
writes the phase first, so of two lanes closing together the later sees the earlier as closed and releases the
issue; if that close is interrupted (Ctrl-C) before the unclaim ends, the phase is put back and the close can
be rerun. A close killed outright between the two writes leaves the lane `closed` and the claim in place; fix
it in the tracker by hand.

A merged close closes the issue, except a review checkout's (mode `commit`): a reviewer's close, whatever its outcome, never closes it. Any other close leaves an already closed issue alone, and releases an
open one only when no other open lane of the project holds it, so closing a reviewer leaves its builder's claim. While another lane holds the issue, the core
calls the tracker's optional `drop_claim(id, lane)`, which removes only the closing lane's mark; a tracker
without it keeps the claim unchanged. If the issue cannot be read then, the mark is still dropped and the error
reported. The core reads the other lanes before the issue: a merged close closes the issue before it records its
lane closed, so a close that finds no other holder also finds an issue a merge closed. The tracker offers no lock,
so one window is left: a lane whose record is written after another close read the lanes can have its fresh
claim released by that close (see `bosun-o7o`).

An open writes the lane record before it claims. If the claim fails, the open gives it up the way a non-merged
close does when other lanes held the issue as the open began (they may have closed meanwhile, each leaving the
claim to this lane); with no other lane, a failed claim leaves the issue alone, since it may be someone else's.

## Data passed between steps

These are frozen dataclasses in `src/bosun/model.py`. Ports take and return them, never raw dicts.

| Type | Fields (abridged) |
|---|---|
| `Issue` | `id`, `title`, `body`, `labels`, `status` |
| `LaneRequest` | `project`, `issue`, `role`, `tier`, `parent` (the coordinator's lane handle), `brief` (path), `lane_id`, `workspace` (`branch`, `commit` or `none`), `commit` (the sha under review; set exactly when `workspace` is `commit`), `machine` (the machine to open the lane on, as the orchestrator names it; None means this computer), `model` (the `harness:model` the owner named for this lane, which wins over the tier's; None means the tier's mapping), `policy` (the frozen `Policy` of the lane's role, see "Lane policy") |
| `Workspace` | `path`, `branch` (`""` unless mode `branch`), `base`, `machine` (None means this computer), `created` (by this run?), `mode` (as the request's `workspace`), `commit` (mode `commit`: the full sha checked out) |
| `LaunchSpec` | `argv`, `env`, `cwd`, `files` (path relative to the workspace -> content; the pipeline writes them just before spawn and refuses absolute paths and `..`), `labels`, `name`, `machine`, `template` (set by the pipeline when the orchestrator has `persona_templates`), `task`, `parent` (copied from the request, so every orchestrator gets the starter the same way) |
| `LaneHandle` | `lane_id`, `address` (orchestrator-specific, opaque to the core), `machine` |
| `CommandResult` | `returncode` (127: the program was not found there), `stdout`, `stderr`: what `Orchestrator.run_command` gives |
| `Event` | `kind`, `lane_id`, `at`, `data`; kinds listed below |
| `Verdict` | `allow` · `defer(reason, retry_after)` · `deny(reason)` |
| `Lesson` | `title`, `body`, `tags`, `id` (the store's own, one printable line; `""` before it is stored) |

**The `bosun.prompt_flag` label** (`PROMPT_FLAG` in `bosun.ports`) is an instruction in `LaunchSpec.labels`, not
a label to show. A harness sets it, to the flag that takes a first message in argv, when its program never
reports that it is ready. An orchestrator may ignore it and send the task as for any launch. One that cannot
see such a program ready honours it: it appends `<flag> <message>` to `argv`, after whatever a wrapper put in
front, sends nothing afterwards and does not set it as a terminal label. The message is the task; with
`persona_templates` it starts with the persona given to `install_persona`, since the harness was given none, and
the program is started from `argv`, not from the template. With neither, nothing is appended.

`LaunchSpec` is plain data on purpose. A wrapper changes a spec by returning a new one, for example
`argv = ["srt", "--policy", p, "--", *argv]`, extra `env`, or a different `machine`. It never starts
anything itself.

## Ports

Every port has an `API` version (an int). An extension declares the versions it implements; the core
refuses to load one it does not speak. Every port method may raise `bosun.errors.PortError(reason)`. The
core turns that into a clean CLI error and an event, never a traceback for the agent.

| Port | Methods | Built-in | Later / extensions |
|---|---|---|---|
| **Tracker** | `ready()`, `get(id)`, `claim(id, lane)`, `release(id)`, `close(id, reason)`, `comment(id, text)`; optional `drop_claim(id, lane)`, `queue() → Queue`, `check()` (a cheap read; PortError with the first error line when the tracker cannot be read: `doctor` and `coordinator start` use it), `backup_problem() → str?` (why its issues are not backed up off this machine; `doctor` warns) | `beads` (bd CLI) | — |
| **Gate** | `check(request) → Verdict` | `clean-checkout`, `lane-cap` | `budget` (`extensions/budget/`), `machine-room` (`extensions/machine-room/`); working hours |
| **Workspace** | `create(request) → Workspace`, `remove(ws, force=False)`, `list()`; optional `requires() → [program]` (needed on the machine a lane is placed on) | `git-worktree`; for a request that names a machine, the remote worktree (below) | remote box, container volume |
| **Harness** | `launch(request, persona, task, workspace) → LaunchSpec`, `resume(handle) → LaunchSpec?`, `tiers()`; optional `default_tiers() → {tier: "harness:model"\|"none"}`, `requires() → [program]`, `skill_dirs() → [Path]`, `trust_problem(repo) → str?`, `unattended() → Harness` (a copy whose agents refuse instead of stopping at a permission prompt, policy on or off; the ratchet's coordinator and lanes run on it, see "The ratchet", No prompts), `simplifier() → str` (doctor: whether builder lanes get a code-simplifier agent for the pre-PR pass; claude adds one line naming it to those lanes' appended system prompt when Claude Code's code-simplifier plugin is enabled in the owner's settings; opencode ships its own, see "The built-in harnesses"), `inbox(request, workspace) → bool` (its program reads the lane's inbox; see "Messages to a lane"), `inbox_queues = True` (a class attribute: its reader queues and writes seen markers; see "Delivered time and report freshness") | `claude`, `opencode` | codex, pi |
| **Wrapper** | `prepare(request, ws)`, `wrap(spec, request, ws) → LaunchSpec`, `teardown(lane)` | — | `lane-scope` (`extensions/lane-scope/`); **sandbox** (srt, bubblewrap, container), nix shell, env injection |
| **Orchestrator** | `capabilities()`, `spawn(spec) → LaneHandle`, `send(handle, text)`, `next_event(timeout) → Event?`, `list() → [LaneStatus]`, `stop(handle)`, `install_persona(role, tier, text, argv) → template name?`; optional `repo_problem(repo) → str?` (why the orchestrator does not know the project's repo, with the command that adds it, None when it does; PortError when it cannot ask: `doctor` errors), `requires() → [program]` (a class staticmethod: the default when none is configured), `never_default = True` (a class attribute: never that default), `check_environment(environment) → (shown, warning?)` (a class staticmethod: what `doctor` shows for the `environment` setting, and why it cannot be driven), `workspaces() → [name]` (a class staticmethod: the Workspace providers it can run lanes in, preferred first; the first is used when no `workspace` is configured, and `doctor` warns when the configured one is not among them; none declared: any, and `git-worktree` by default), `read_file(machine, path) → str?` (a file on another machine, an absolute path or one from the home folder there; None when absent; PortError when the machine cannot be reached or the file read, after a timeout at most), `machines() → [name]` and `machine_status(machine) → (shown, warning?)` (what `doctor` lists and asks: the machines it can place lanes on, and the version a machine runs with a warning for a gap; PortError when it does not answer), `run_command(machine, argv, timeout=60) → CommandResult` (argv, no shell, in the home folder there with a login shell's PATH; the adapter may cap the timeout; PortError when it cannot be run, does not finish in time or gives cut output), `write_file(machine, path, text)` (absolute or from the home folder; makes folders; PortError when it cannot; must not block indefinitely: time out and raise PortError) | `herdr` (`hc`); `orca` (`orca-server` on a box, `orca-ide` on a desktop; `next_event` polls) | `tmux`, `headless` (tests) |
| **Hook** | `on_event(event)` (must not raise; failures are logged) | `ledger` | notifications, metrics |
| **Lessons** (API 2) | `search(query, limit=5) → [Lesson]` (a body may be an excerpt), `read(id) → Lesson?` (None: no such note), `record(lesson) → id` (PortError when the title is taken; never replaces a note); optional `check()` (a cheap, time-bounded probe; PortError with the first error line when the store does not run here: `doctor` errors) | none (off) | `basic-memory` (`extensions/basic-memory/`) |

**The core is agent-agnostic.** A lane's tier picks its harness: the tier's `harness:model` names a
registered Harness, which gets the whole tier table and launches its own tiers; `none` means no lane on
that tier (the open fails before anything is created). The owner may name a model for one lane
(`--model harness:model`, on `lane open` and `coordinator start`): the core passes it through on the
request and builds that harness, and the harness uses it in place of its tier lookup, so it wins over
the tier for that lane only. The string stays opaque to the core. The core names no agent program or
model (a test enforces it for `src/bosun` outside `builtin/`): tier defaults come from the default
harness's `default_tiers()`, the programs `bosun doctor` checks from `requires()`, and the skill folders
`bosun install` fills from `skill_dirs()`. The optional methods are found with getattr, so a harness
without them still works (no default tiers, nothing to check, no skill folder of its own).

**The built-in harnesses.** `claude` runs `claude --model <model>` and passes the persona as an appended
system prompt. It reads its lane's inbox (`inbox()` is true for a lane in a worktree, not for the
coordinator or a lane in the main checkout, where no `spec.files` are placed, nor on this machine without
`python3`; on another machine `python3` is not checked, and without it each hook errors and messages are
typed after `send_timeout`): `spec.files` puts a stdlib hook script, `claude_inbox_hook.py`, in the lane
folder, and `--settings` hooks run it (they add to the owner's hooks). `PostToolUse` and `UserPromptSubmit`
claim every waiting message and hand it over as `additionalContext`, so the agent sees it at its next step
or turn. Hook input with `agent_id` is another agent's (a subagent's, inside the agent's turn, or an
agent-team teammate's, outside it): it hands nothing over (it would reach that agent), never arms or
replaces the waiter, and rewrites `inbox/.busy` only while it is there, never creating it: a subagent keeps
its caller's turn busy, and teammates at work after the lead's Stop leave the idle lead free to be woken.
After a lead turn that ended without Stop (Esc), teammates at work keep `.busy` fresh, so messages are typed
after `send_timeout` until they stop (hook input cannot tell a teammate from a subagent). The lead's Stop arms the waiter even while
teammates still run (`background_tasks`): the lead is idle, and holding off would get the message typed.
A teammate's report reaches the lead as a `UserPromptSubmit` (`<agent-message ...>`, no `agent_id`), a lead
turn like any other. `Stop`, with
`asyncRewake`, starts a waiter that wakes an idle session when a message arrives (exit 2, the message on
stderr); the newest Stop's waiter takes over from an older one (`inbox/.waiter`, `inbox/.waiter.lock`), so
one waits, with a full wait from the latest turn's end. It claims nothing while a turn runs (`inbox/.busy`,
written by `PreToolUse`, `PostToolUse` and `UserPromptSubmit`, removed by Stop, stale after 90 s, or 900 s
after a `PreToolUse`, for a turn that ended without Stop). A message whose hand-over cannot be written goes
back into the inbox; a file that is not a bosun message stays there, so bosun takes it back and types it.

`claude-team` (a subclass of `claude`) runs a Claude Code agent team: the lane's agent is the team lead and
its teammates work in the lane's worktree. It launches exactly as `claude` does (inbox included), plus three
keys in the one `--settings` JSON, which it passes even where there is no inbox:
`env.CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS = "1"` (`--settings` outranks a user-level `"0"`; the env var
alone does not), `teammateMode = "in-process"` (the documented settings key, not the CLI flag; split panes
would start a terminal server of their own that `lane close` does not stop) and, for a model
`<lead>+<teammates>` (`claude-team:opus+sonnet`), `env.CLAUDE_CODE_SUBAGENT_MODEL = <teammates>`;
`--model` is the lead's. A model of just `<lead>` leaves the teammates' model to Claude Code. Any other
model is refused. Teammates share the lane's worktree, so only the lead writes git state: every team lane
also gets a teammate guard, `claude_team_guard.py`, a stdlib `PreToolUse` hook (matcher `*`) placed in the
lane folder like the inbox hook (in the main checkout, run from bosun's own copy; a remote lane without a
worktree is refused, and so is a lane here without `python3`). For input with `agent_id` (a teammate's) it
denies git writes (any git subcommand not known to read: commit, push, branch creation, checkout and switch,
stash, rebase, reset, worktree add, add, merge and aliases among them), `gh` writes (any verb but view, list, diff, checks, status or download, so issues too) and write calls to
`gh api`, an `Agent` call with `isolation`, the worktree tools, and writes into a `.git` folder, with a
reason that hands the step to the lead. It reads every part of a shell command (chains, pipes, subshells,
`$(...)`, backticks, `sh -c`, `eval`, wrappers such as `env`, `xargs`, `time`, `setsid` or `strace`, each
`find -exec`, the shell string of `watch` or `parallel` (or its commands after `:::`), or `-c` to `flock`,
`script`, `su` or `sg`) and denies one it cannot split, a word split by `$IFS`, a shell that reads its script
from stdin, a shell whose syntax it does not read (`fish`, `csh`, `pwsh`) unless it runs a script file, git or
gh whose subcommand comes from `xargs` or `parallel` input, and a program named by a variable or `$(...)`;
what a script file does is not seen. The lead's calls (no `agent_id`) pass untouched. It is optional and off: its `default_tiers()` are `claude`'s plus `team = "none"`, so a
project gets a team only by mapping a tier (normally `team`) to `claude-team:...`. `claude` never turns
teams on, so its helper agents stay subagents.

A `claude-team` coordinator, whose start places no files, runs its teammate guard (and any policy hook) from bosun's own copy, and is refused on a machine without a worktree; a coordinator's policy is off unless the machine config sets `policy = true` (whether coordinators should get one is the owner's open question).

Both claude harnesses turn a lane's policy (see "Lane policy") into `permissions` in the same `--settings`
JSON (docs/research/claude-permissions.md); with policy off the request carries the empty `Policy()` and
the launch is unchanged. `write` becomes allow `Edit(<glob>)` plus `blockWritesOutsideWorkingDirectories`
(file tools only), with `additionalDirectories` for write roots outside the workspace (`{tmp}`; `/tmp` on
another machine); `read_deny` becomes deny `Read` and `Edit` (`//abs`, `~/x`; a Read deny also stops `cat`
and the like in commands Claude Code parses); `bash_allow`/`bash_deny` become `Bash(<glob>)`, with
the net command denies coming only from the core's policy (so an owner's `-curl *` holds); `web = "none"`
denies `WebFetch` and `WebSearch`; a domain list in `web` is refused at launch (a PortError), because rules
could only allow the listed domains, never deny the rest. Each `web_deny` host denies `WebFetch(domain:x)`
and `WebFetch(domain:*.x)`; an entry is a host name, `*.host` or a URL (`http(s)://` optional), read by
the hook's own `entry()` for both, and any other entry (a host part that is not a host name: `*`, a port, a stray `)`) is refused at launch.
`denyInsteadOfPrompting` is always on; with policy off it is the only permission key, and only for the copy
`unattended()` gives (the ratchet's agents). bosun sets no `ask` and no mode: the owner's mode decides the rest,
and a team lane is never put in dontAsk (its teammates would hang). A non-empty `web_deny` also adds the
domain deny hook, `domain_deny_hook.py` (stdlib, `PreToolUse`, matcher `Bash|WebFetch`, the list on its
argv), which denies a command or URL naming a listed domain or a subdomain and also takes URL entries.
It is placed in the lane folder like the inbox hook, with a deny `Edit(<that path>)` so the file tools
cannot change it though the folder is in the write scope (a Bash command still can: honest agents only);
where no files are placed (the main checkout, the coordinator) it runs from bosun's own copy, and a remote
lane without a worktree is refused, as is a lane here without `python3`. It fails open on bad hook input
and when `python3` is missing where the lane runs (exit 127, a non-blocking hook error; not checked on
another machine), and fails closed when its script is missing (`python3` exits 2, so every Bash and
WebFetch call is refused); the file tools still work then, so the lane can write its report and stop. A write scope that leaves out part of the workspace (a readonly
role's `{lane}`) is not expressible as rules, so a lane role's (never the coordinator's) adds the write scope
hook: `claude_inbox_hook.py scope <lane> <glob>...` (`PreToolUse`, matcher `Edit|Write|NotebookEdit`, the
scope with its tokens filled in on argv), placed or run from bosun's own copy like the domain deny hook, and
with the same deny `Edit(<placed path>)`. It denies a path (resolved: `..` and symlinks followed) outside
every glob with a reason and appends `<time> <tool> <path>` to `{lane}/denied.log`; it fails open on bad
input, and Bash is not bound by it (honest agents only). `opencode` runs the full TUI: interactive, with
a server of its own so the agent's commands run in the lane's terminal. bosun passes no `--auto`, but
opencode's own permission config applies, and **its default runs shell commands without asking**: a lane or
coordinator on an `opencode` tier acts unprompted unless the user's or project's opencode config sets
permissions. The model comes only from the tier table (no default tiers); a model not in
`<provider>/<model>` form fails the open. It has no system prompt flag, so a persona leads the first
message.

**The model.** The full TUI has no `--model` flag (OpenCode 2.2.1), so the lane terminal runs
`python3 opencode_launcher.py --model <provider>/<model> -- opencode --standalone --session ses_bosun_<random> ...`.
The launcher (stdlib; the harness requires `python3` as well as `opencode`) is placed in the lane folder by `spec.files`; in the main checkout (the coordinator, a
lane without a worktree) no file is placed and the installed one runs. It takes the `OPENCODE_CONFIG_CONTENT`
it inherited, if any, which OpenCode ranks above the global and project config files, sets `model` and the
model of the `build` agent and, when that document defines it, of its `default_agent`, keeps every other key,
leaves non-ASCII text unescaped (`{file:...}` references are read from the document's text), and starts
opencode with it. An agent written under the old `agent` or `mode` key is changed there, since a new `agents`
entry would replace the whole old one. A document that is not strict JSON, or not an object, starts nothing.
The document never goes on a command line, into `spec.env` or into a message; bosun sets no `OPENCODE_CONFIG`
and writes no config file.

The TUI sends the first message as soon as its server lists any model, on the model used last when the lane's
is not listed yet. A provider that comes with the user's OpenCode account (`opencode-go`) is fetched over the
network at each start and is listed about a second after the first models (measured on 2.6.7). So the launcher
starts the private server that `--standalone` stands for itself (`opencode serve --stdio`: a random password in
`OPENCODE_PASSWORD`, and it ends when the launcher's end of its stdin closes), waits until `/api/model` lists
the lane's model and then opens the TUI on it with `--server <url>` in place of `--standalone`. When the server
does not start, or does not offer the model within a minute, no TUI is opened and no message sent: the launcher
says why in the terminal (program status `error`) and exits 3. A wait of more than a few seconds is said there
too. Two effects of `--server`: the TUI treats its server as possibly remote, which changes how it opens and
attaches media files, and it keeps its tab state per server address, so each lane leaves a small
`tabs-<hash>.json` in OpenCode's state folder (`latest/tui/`). bosun does not delete OpenCode's files.
The server runs in a session of its own, so ^C and ^\ in the terminal reach the TUI, which decides, and not the
server or what it starts (MCP servers, language servers, shell commands). When the TUI ends or the launcher is
stopped, the launcher ends the server's whole process group: SIGTERM, then SIGKILL after five seconds. ^C or ^\
while the launcher still waits for the model ends it and the server, as SIGTERM and SIGHUP do (exit 128 + the
signal). With `OPENCODE_PRINT_LOGS` set to `1` or `true` the server's log goes to the terminal, as with
`--standalone`; otherwise it is discarded.

OpenCode has been seen to start a session on another model (its upstream issues
69769, 66110, 58216 and 28827), so the launcher then reads the session with `opencode session export` until its
first answer, and on another model stops opencode, says so in the terminal (program status `error`) and exits
3. This comes after the first message was sent. A `default_agent` with a model of its own in the user's or
project's config files is such a case: the lane stops instead of running on it. A later change of model in the
interface is not watched. After about five minutes without an answer it stops looking; if no model was ever
seen (`export` failed or answered differently), it writes `model-unverified` in the lane folder and says so
when OpenCode exits (in the main checkout, only the latter).

The full TUI reports working, idle and blocked through OpenCode's program status (OSC 7501) and its
TUI plugin host, which Herdr's and Orca's status plugins hook, so an opencode lane's state reaches both
orchestrators (unlike `opencode mini`, which has no TUI plugin host and reports no status). The harness still
labels its launch `bosun.prompt_flag=--prompt`, and the Herdr and Orca adapters pass persona and task in argv
after that flag instead of waiting then sending: the full TUI submits them as the session opens. For a lane on
this machine its report raises `lane.reported`; the report of an opencode lane on another machine is not
picked up by `lane wait`, which reads it only after the orchestrator reports a turn end. Skills reach it
through `~/.agents/skills`. A lane in a worktree on this machine has an
inbox (below); the coordinator and a lane on another machine are typed to. Every launch's argv carries
`--session ses_bosun_<random>` (so an orchestrator with persona templates keeps one per launch). For the inbox
`spec.files` places `.opencode/plugins/bosun-inbox-<lane>.js`, hidden from git by a line in the repo's
`info/exclude`; where git would still show it, there is no inbox and no plugin file. The plugin acts only in the program that reports events for
that session (a session with no message yet reports none, so a message sent to it is typed), claims each message at once (during a turn too, so a long turn does not get it typed) and admits
it with delivery `queue`, so the agent sees it as its next user turn when the current one ends; "taken" here
means queued in OpenCode, not yet seen by the agent. It does so under a message id made from the file's name, so
a retried handover is admitted once. The harness has `inbox_queues`: when OpenCode hands a message to the agent
(its `session.inbox.delivered` event for that id, also when the message started an idle session's turn at
once) the plugin writes the seen marker, `delivered/.<name>.seen`; when the message leaves OpenCode's queue
without reaching the agent (its `session.inbox.cancelled` event: the owner removed it) it writes
`delivered/.<name>.cancelled` instead. It listens for these as long as it is loaded, and closes the
subscription when it is unloaded, so a message admitted before a reload is still marked; one handed over while
no plugin was loaded never is. Once admitted it writes `delivered/.<name>.handed` beside the file. A claimed
file without it (nor a seen or cancelled marker) is tried again, holding back none of the others; after five
refusals the agent is given the file's path instead of its text. After a restart or plugin reload nothing is claimed until the session next runs a
turn: until then a new message is typed after `send_timeout`, and a claimed one waits.

**The code-simplifier subagent.** For a builder, frontend-builder or team-lead lane in a worktree on this
machine, `spec.files` also places `.opencode/agents/bosun-code-simplifier.md` (bosun's
`opencode_simplifier.md`: `mode: subagent`, no model, so it runs on the lane's; Apache-2.0, see
`THIRD_PARTY_NOTICES.md`), hidden through `info/exclude` like the inbox plugin, and the first message ends with
one line telling the lane to run its pre-PR simplification pass with it. Where git would still show the file,
there is neither file nor line. Remote and main-checkout lanes get neither. `bosun doctor` shows it as
`bundled`.

**Messages to a lane.** Each lane, and the coordinator (`<repo>/.bosun/lanes/<project>-coord/`), has an
inbox folder, `<workspace>/.bosun/lanes/<lane>/inbox/`, gitignored like the rest of the lane folder. A
harness whose program reads it says so with the optional `inbox(request, workspace) → bool`; the pipeline
then makes `inbox/delivered/` before spawn and records the lane's `delivery` as `inbox` (else, and for a
lane recorded before the field, `terminal`; a folder that cannot be made leaves it `terminal`).
`bosun lane send` and `bosun coordinator send` to an `inbox` lane write one file, `<epoch-ns>-<pid>.md`,
as a hidden temp file renamed into place, so a reader never sees half of one (on another machine:
`write_file` of the temp file, then `mv` with `run_command`). Its first line is fixed,
`bosun: message from <sender> to <lane|coordinator> <id>`, the sender being the coordinator or lane that
called (`$BOSUN_LANE`, else the orchestrator's `caller_address()`), `the program NAME` for a send with
`--from NAME` from outside them (`bosun-budget --tell` does this), or `the owner`; a blank line and the text
follow. Only the first line is bosun's: a line of the text that starts like a header, after any whitespace and `>` marks, is quoted (`> `). A reader **claims** a message by renaming it into `inbox/delivered/` before it reads it, then hands
it to its agent; hidden files are not messages. bosun waits for the file to leave the inbox, up to
`send_timeout` seconds (machine config, default 30; `--timeout` per send, a finite number from 0 to 3600;
printed on stderr as it waits). The timeout bounds the wait for the reader, not the commands on another
machine around it (the move in and the take-back, 15 s each, and each look, the adapter's read timeout).
If it has not left by then, bosun takes it back (unlink here; there, a rename to a hidden `.<name>.back`,
so a call that fails after it ran is told apart by looking at both names) and types the text with
`Orchestrator.send`, as for a `terminal` lane. Whoever moves the file first owns it, so a message is never
given twice: bosun types only when it knows the file is not in the inbox and cannot reach it. A move
into the inbox that fails is judged by its temp file, not the inbox path (the reader may already have
claimed the file): temp gone, the move ran and bosun waits as for any message; temp there, bosun first
renames it to a hidden `.<name>.dead`, which a late move cannot pick up, and types only once that is
seen. When it cannot know (a look failed) or cannot take the file back or set it aside, it
types nothing, says so and exits 1 without recording the send. Otherwise the command prints which route it
took. A `terminal` lane is typed to, as
always. Only bosun writes to an inbox; lanes message each other only through `bosun lane send`.
`--wait S` (on `lane send` and `coordinator send`; `--timeout S` is the same, and only one may be given) is
that timeout: the send returns as soon as the message is claimed, else types it at the timeout.

**Delivered time and report freshness.** `lane send` to an `inbox` lane records `times.delivered`. A claimed
message was delivered when the reader renamed it: the newest ctime of the message files in
`inbox/delivered/` (the rename sets it; their mtime stays the time of writing; hidden files a reader keeps
there do not count). A typed message was delivered when it was typed: the time just before typing. A report
answers the last message only when it is newer than the latest of the last send, the recorded delivery and,
for a lane here, that ctime, so a message claimed after `lane send` had ended counts too, and a report
written while a message waited in the inbox is not taken for its answer.

**A reader that queues.** A reader may claim a message at once but give it to its agent only when a turn
starts, after the current one ends; that turn's report is newer than the claim and is not the answer. Such a
harness says so with the optional class attribute `inbox_queues = True`, and the pipeline records it on the
lane (`seen_marker`; a lane recorded before the field has none). Its reader writes empty hidden markers beside
a claimed message in `inbox/delivered/`, each once: `.<name>.handed` when it queued the message with its
program (its mtime is the message's place in the queue), `.<name>.seen` when the agent got it, and
`.<name>.cancelled` when it left the queue without reaching the agent (no answer is owed). The program gives
the agent its queue in order, so for such a lane here the claimed messages are ordered by their `.handed`
mtime, one not queued yet last (a message refused and retried is queued behind later ones). Every message
after the last seen or cancelled one is **unseen**; while there is one no report is the answer (`status`
shows none and counts them as `unseen`, printing `inbox: <n> not seen (reports held back)`; `lane wait`
takes none; an orchestrator turn end still comes, without `report`). Otherwise the last seen or cancelled
message counts from its marker's mtime instead of the claim's ctime. A message before it whose marker was
never written (the reader stopped as the agent got it) holds nothing back; a last one whose marker is never
written holds back every report, with `unseen` saying so, until a later message is seen. A reader that hands
a message to its agent when it claims it writes no marker: its claim is the seen time. Not covered: a
queueing reader on another machine (no built-in reader queues there).

For a lane on another machine the time a report was read says nothing about when it was written. So
`lane send` looks at the report there when the message is delivered (before typing it, or once it is
claimed, comparing the report's mtime with the claimed message's ctime by `find -newermc`, both that
machine's times) and records one written earlier as already seen: `lane wait` takes only a different one.
Not covered there: a message claimed after `lane send` had ended, and a report that cannot be read or
compared, which `lane send` warns about.

The messages not yet claimed are the `pending` count in `bosun status`.

### Orchestrator capabilities

`capabilities()` returns a set of flags. The core and the skills degrade when one is missing, and never
branch on the orchestrator's name.

| Flag | Meaning | Without it |
|---|---|---|
| `parent_child` | the orchestrator knows which lane a coordinator started and reports children's events to it | the core records parents itself; it does not poll terminal states: each adapter without push events polls in its own `next_event` |
| `labels` | key/value labels on terminals, visible to UIs | state lives only in `~/.local/state/bosun` |
| `persona_templates` | personas can be installed as reusable templates (hc templates) | the persona is prepended to the first message |
| `remote` | `spec.machine` can name another machine: the starter starts a lane there | a non-local spec is refused |
| `remote_report` | a lane on another machine reaches the starter (the coordinator) that opened it, on the starter's machine | a non-local spec with a parent is refused |
| `ui` | there is a UI adapter (sidebar) for this orchestrator | CLI only |

### Lanes on another machine

A lane runs on another machine when its final `spec.machine` (set by the workspace, the harness or a
wrapper) is not None. `bosun lane open --machine <name>` asks for that: it sets `request.machine`, and the
lane's workspace, brief and terminal are all made there. The project's **home** is the machine that runs `bosun lane open`, where its
coordinator and state live; it names itself with `machine` in its machine config. Before spawn the pipeline
refuses the placement, with a reason naming what is missing, unless all of these hold:

1. the orchestrator has `remote`;
2. it has `remote_report`, when the lane has a parent to report to;
3. the home has a name (`machine = "hub"`);
4. the orchestrator has `read_file`, and the target's bosun config, read from `~/.config/bosun/config.toml`
   there, is valid and lists the home in `accept_lanes_from`.

The opt-in is per remote home and off by default: no file, no key or an empty list accepts no one. When in
doubt (the file cannot be read or parsed) the placement is refused. The opt-in says what the owner of the
target machine allows; it is not access control. Reaching the machine at all (ssh trust, the orchestrator's
machine links) is the orchestrator's setup, documented by its adapter. A lane on this machine
(`spec.machine` None) needs neither the flags nor the opt-in. A machine name is the orchestrator's name
for that machine; it is never compared with the home's own `machine`.

**A lane opened with `--machine`.** At step 4, before anything is created there:

1. the four conditions above, for `request.machine` and the request's parent;
2. the orchestrator has `run_command`, and these are on that machine's PATH (asked with one
   `sh -c 'command -v …'`): `bosun`, the workspace provider's optional `requires()` (the remote worktree:
   `git`) and the harness's optional `requires()` (the agent program, e.g. `claude`). Missing ones are
   named in the refusal.

Then the CLI routes the workspace to the built-in **remote worktree** provider, which runs every command
there through `run_command` (origin is the only state the two machines share):

- **Clone.** `~/.local/share/bosun/clones/<project>` on the target: reused when its `origin` is the URL
  the home's main checkout has for `origin`, refused when it is a clone of something else, otherwise made
  (`git init`, `remote add`, `fetch` in a folder of the lane's own, then renamed into place, so two opens
  at once never touch each other's half-made clone; if another open put one in place first, it is used). A fetch that runs past the orchestrator's limit (Herdr: 600 s)
  refuses the lane, saying to clone it there once by hand; later lanes reuse that clone.
- **Worktree.** `~/.local/share/bosun/worktrees/<project>/<lane>` on a new branch from `origin/<base>`,
  named as on the home. Only `branch` lanes (builder, frontend-builder, team-lead, debugger); a review or scout lane is refused there.
- **Brief and files.** The brief, the report template beside it and `.bosun/lanes/.gitignore` are written
  with `write_file` (if that fails, the worktree just made is removed again before the open fails), as are
  `spec.files` (same path rules as on the home).
- **Report.** The lane writes its report on the target, at the absolute path its brief names. `wait`
  also polls it there (below), for a harness that reports no turn end; when the orchestrator gives the lane's turn end (`lane.reported`), `wait` reads
  it once with `read_file(machine, <absolute path>)`, within the adapter's timeout, and gives the turn end
  with `report` = `<machine>:<path>`:
  - a text that differs from the last one taken (compared by sha256, not by mtime: the two machines'
    clocks need not agree) is taken: phase `reported`, `times.reported` = when it was read here, and
    its `## Result` lines in `data.result` and in the lane record (`remote_report`), where `status` and
    `lane list` read it: they never reach the target.
  - the text already taken, with no `lane send` since: the turn end is dropped, as for a local report.
    After a `lane send` it answers an earlier message: the turn end is given without `report`.
  - no file there (`read_file` None), a PortError (unreachable, timed out, cut) or no `read_file`: the
    turn end is given with `report` and a `reason` (`no report at …`, `report unreadable: …`); nothing is
    taken.
  - Before the read the lane record notes it as pending (`times.pending`); a read that gets the text or
    finds no file clears it. A failed read, or a `wait` killed while it reads, leaves it pending: later
    `wait`s retry it (outside the lock) until it succeeds, with no new turn end needed, and give
    `lane.reported` (`source` `report`) for a new report, or for no file there with its `reason`; a
    retry that fails again gives nothing. A failed read notes when (`times.failed`), and no retry of that
    lane starts within 30 s of it, so an unreachable machine costs one read per 30 s, not one per wait
    slice. A `lane send` after it ends the retries.
  - The text is the lane's output: a lone surrogate in it (a JSON escape, say) becomes U+FFFD right after
    the read, so the digest, `result`, the event log and stdout all see valid UTF-8.
  - A read may run up to the adapter's read timeout (Herdr: 35 s). A `wait`'s first scan retries every
    pending lane due one; later scans start no retry once its deadline has passed. So `wait --timeout S`
    can return up to one read timeout per lane due a retry later than S (one per turn end it reads).
  - **Polling.** A harness that reports no turn end never gets a `lane.reported` from the orchestrator, so
    `wait` reads each open lane's report on the target itself, the first scan and then every 15 s (an
    interval kept by the `wait`, not on the lane record) and gives `lane.reported` (`source` `report`) for a text
    that differs from the last one taken, by the same rules as above. A poll that finds no file gives nothing.
    A failed poll, or a lane whose orchestrator cannot be built, notes `times.failed` like any failed read, so
    `times.failed` can be set with no `times.pending` (cleared by the next good read), and holds that lane back
    for 30 s. A failed read also ends the reads on that machine for the scan, and lanes that failed lately are
    read last, so a machine that hangs costs one read timeout per scan, not one per lane, and a lane that always
    fails starves none. The first scan of a `wait` (even `--timeout 0`) does read, outside the deadline. It costs one `read_file` per
    remote lane per 15 s while a `wait` runs. Digest only, no mtime: a report no `wait` took that predates the
    last `lane send` is given as news, and a report written in two steps (draft, final) is given twice.
  Known gap: a report rewritten word for word after a `lane send` counts as the old one.
  `report_path` and `doc` stay null (the file is not on this machine); `report` in `status` is the one
  taken, until a `lane send`.
- **Start.** The harness sets `spec.machine` from the workspace (the pipeline sets it when a harness
  leaves it out); a lane whose final `spec.machine` differs from its workspace's machine fails the open.
- **Close.** `Workspace.remove` there follows the `branch` rules of the table above: without `--force` a
  worktree with uncommitted changes, or a branch with commits not on the clone's `origin/<base>`, is
  refused (the lane closes, its workspace stays, and the close says why); a worktree whose branch is gone
  must be clean with every commit on a remote (fetched with `--prune` first). `lane merge` removes it as
  for a local lane. An unreachable machine fails the remove the same way.
- **Shown.** `lane list` prints `on <machine>`; `lane list --json` and `status --json` carry `machine`.

## Extensions

An extension is a Python package exposing `register(registry)`:

```python
# extensions/sandbox-srt/bosun_srt/__init__.py
API = {"Wrapper": 1}

def register(registry):
    registry.add_wrapper("sandbox-srt", SrtWrapper)
```

Configuration names which ones are on and in what order. The machine file sets defaults; a project's file
can add to it or turn things off, but a project can never remove a gate that the machine file marks
`required`. For a required `lane-cap` a project's `[gate.lane-cap]` may only tighten: `max`, `reviewers`
and each `per_tier` cap at most the machine's value (or the gate's default, 3 and 2), every tier the
machine caps still capped; anything looser, or not a whole number, is a `ConfigError` naming the option.
The active machine profile may tighten some of a gate's limits too (see "Lane limits in a profile").

```toml
# ~/.config/bosun/config.toml
orchestrator = "herdr"                # default when unset: the first (alphabetical) adapter whose `requires()` programs are on PATH (see below); set it when several are
harness = "claude"                    # the default harness: its default_tiers() fill a project's unset tiers
tracker = "beads"                     # default
workspace = "git-worktree"            # default when unset: the orchestrator's first `workspaces()`, else git-worktree
environment = ""                      # which server the orchestrator drives, in its adapter's words; unset: the adapter's default
gates = ["clean-checkout", "lane-cap"]
wrappers = []                         # e.g. ["sandbox-srt"]
hooks = ["ledger"]
shared_lessons = "basic-memory:lessons"  # one shared store, beside each project's own (see "Lessons"); unset: none
machine = "box1"                      # this machine's name, as the machines it places lanes on know it; unset by default
accept_lanes_from = ["hub"]           # remote homes whose coordinators may place lanes here; default [] (none)
# [tiers] table: tiers this machine runs differently, e.g. deep = "claude:opus" when it has no opencode;
#   they win over every project's own `tiers` (the committed project.toml stays as it is); they apply to lanes
#   opened from this machine, wherever those run: a `--machine` box's own [tiers] is never read
send_timeout = 30                     # seconds an inbox lane has to take a `lane send` before it is typed (0-3600)
max_lanes = 40                        # machine-wide lane cap across every registered project; unset: off
policy = false                        # lanes carry their role's policy only when true (claude harnesses read it)

[roles.frontend-builder]              # what a lane role's brief tells it to use; default: nothing
skills = ["frontend-design", "modern-web-guidance", "ui-ux-pro-max"]
tools = ["playwright"]

[roles.design-reviewer]
skills = ["ui-ux-pro-max"]
tools = ["playwright"]

[extensions]
sandbox-srt = { module = "bosun_srt", path = "~/code/bosun/extensions/sandbox-srt" }

[gate.lane-cap]
max = 3                               # builder, frontend-builder, team-lead, debugger and scout lanes
reviewers = 2                         # reviewer and design-reviewer lanes, counted apart from max
per_tier = { top = 1, deep = 3 }      # optional cap per tier on the lanes max counts; default: none
required = true
```

```toml
# <repo>/.bosun/project.toml
key = "BSN"
orchestrator = "orca"                 # this project's own; unset: the machine's (see "Per-project orchestrator")
workspace = "orca-worktree"           # unset: the machine's, or the project orchestrator's first `workspaces()`
environment = "local"                 # unset: the machine's (see "Environment")
tiers = { swift = "none", standard = "claude:sonnet", deep = "opencode:demo/big", top = "claude:opus" }
wrappers = ["+sandbox-srt"]           # + adds to the machine's list, - removes (not for required ones)
lessons = "basic-memory:orchard-lessons"  # this project's own lessons store; unset: off (see "Lessons")
checks = ["python3 -m unittest discover -s tests"]  # the local checks an away merge needs (see "The ratchet")
away_checks = ["python3 -m unittest discover -s tests -p 'test_a*.py'"]  # optional, lighter: item merges and drop use it, syncs keep `checks`
checks_timeout = 1800                 # seconds per check
reuse_checks = false                  # default; true: an away merge may take a matching `bosun ratchet checks` pass (see "The ratchet")
away_ci = "none"                      # default; "delta": item-PR CI adds no red, "full": all green (see "The ratchet")
merge = "squash"                      # default; "merge": `lane merge` makes a merge commit (see "The CLI"); anything else is refused
ci = true                             # default; false: the project's PRs run no CI, so `lane merge` takes a PR with no checks (see "The CLI")

[roles.frontend-builder]
skills = ["-ui-ux-pro-max"]           # all +/-: edits the machine's list; plain names replace it
tools = []                            # this project's UI is not a web page: no browser
```

**Per-tier lane cap.** `per_tier` in `[gate.lane-cap]` caps how many of a project's lanes run on one
tier at a time, e.g. `{ top = 1, deep = 3 }`; unset, and for a tier it does not name, only `max` applies.
It counts what `max` counts (lanes working or awaiting review, never the coordinator) under that tier: a
lane is under tier T when its tier is T or the model it runs (its `--model`, else its tier's mapping) is
the one T maps to, so `--tier standard --model claude:opus` counts, and is capped, as `deep` when
`deep = "claude:opus"`, and two tiers mapping to one model share that model's count. The match is on the
exact `harness:model` text, with no normalisation: another spelling of the same model (another harness
for it, say) is not counted. The cap follows the tier mappings as configured, so a project file that
remaps its tiers changes what is capped: bosun cannot force a model, so the cap is a guard against
accidents, not a lock. Keeping models within the caps is a rule for agents (`personas/coordinator.md`), not
something bosun enforces. When the machine marks `lane-cap` required, its own `[gate.lane-cap]` numbers must be whole
numbers of 0 or more (a `ConfigError` otherwise). Review lanes neither count toward it nor are deferred
by it, so a tier full of builders awaiting
review never blocks their review. `bosun lane open` defers a lane whose tier is at its cap like the
total cap (retry 300 s, exit 3); the reason names the tier, its active lanes and its cap. Keys are tier
names and values whole numbers of 0 or more; anything else is a `ConfigError`. It merges like the
gate's other options: a project's `per_tier` replaces the machine's whole table (when the gate is
`required`, only with one at least as tight). `bosun status` shows each capped tier's lanes in use and
its cap (`capacity.tiers` in `--json`, a `tier caps: deep 1/1` line in its text).

**Machine-wide lane cap.** `max_lanes` in the machine config sets one optional cap on active lanes
across every registered project (`projects.toml`), sized for the box. It is machine-only and off unless
set (a positive integer); it is enforced independently of the project's gates, so removing `lane-cap`
does not disable it, and `max_lanes` or `projects` cannot be set as `[gate.lane-cap]` options. Every
active lane working or awaiting review counts in the total for a non-review open, including reviewers;
the coordinator is not a lane and does not count. Review lanes (`reviewer`, `design-reviewer`) are
never deferred by the machine cap, so reported builder work can always drain and be reviewed; they
still have their per-project `reviewers` cap. `bosun lane open` checks the machine cap after the
configured gates and defers when the active total is already at it, with the same retry time (300 s)
and exit 3 as the per-project cap; its reason names the total, projects and machine cap. The active machine
profile's `lanes_max_machine` lowers it, or sets one where `max_lanes` is unset (see "Lane limits in a
profile"). `bosun status --json` has the lanes in use and the cap as `machine_lanes`.

**Per-project orchestrator.** A project may set `orchestrator` and `workspace` in its own file, so one
machine runs one project on one orchestrator and another on a second at once; the machine's values are
the default. A project that names an orchestrator other than the machine's (as the machine resolves it,
the PATH default when its file sets none) but no `workspace` gets that
orchestrator's first `workspaces()` (else `git-worktree`), never the machine's `workspace`, which goes with the
machine's orchestrator. Extensions stay machine-wide, so every orchestrator a project names is registered
from the machine file. A lane record keeps the request's `policy` (a record from before it reads as the empty policy), and the orchestrator and workspace provider it was opened with
(`orchestrator`, `workspace_provider`), and `lane send`, `wait`, `close`, `merge`, `list` and `status`
use those, so changing a project's setting never strands an open lane: new lanes get the new one. A record
from before these fields means the machine's. It keeps the names of the wrappers it was opened with
(`wrappers`, in order) too: `lane close`, `merge` and `restart` tear down and prepare those, so a wrapper
taken out of the config since is still torn down, and one added since is left alone. A recorded wrapper that
is no longer registered (its extension is gone) is left out with a warning naming it and the lane, and the
close goes on. A record without the list (from before it) uses the config's wrappers. The coordinator record keeps its orchestrator the same way
(`coordinator start`, `send`, `stop`). An event names a lane only by id: `wait` takes one only for a lane
on the orchestrator that gave it. A project never mixes its coordinator's orchestrator with its open
lanes': an adapter remembers what it saw between `lane wait` processes only for a caller in a terminal of
its own kind, so a coordinator's wait would miss some events (a terminal that exited, a turn that ended
without a report) of a lane on another orchestrator. So `lane open` refuses while the project's coordinator
record names another orchestrator than the project's current one (restart the coordinator, or set the
project back), and `coordinator start` refuses while open lanes of the project run on another (finish and
close them, or set the project back). Lanes opened with no coordinator recorded are not checked.

**Environment.** `environment` is a name the core only passes on: to the adapter's orchestrator and
workspace provider, whose constructors may take it. What it means is the adapter's (`orca`: the
`--environment` of every call; `adapters/orca/README.md`); an adapter that takes none ignores it. A project's
wins over the machine's, and, like `workspace`, the machine's is not used by a project on another
orchestrator. The lane and coordinator records keep the one they were opened with, "" when unset, and every
later command on them uses the record's, never the current setting. `lane wait` and `status` ask each
orchestrator and environment pair in use. `lane wait` warns once about one that fails and goes on with the
others. When every one fails, a `ConfigError` or `ApiMismatch` fails the wait at once; a `PortError` is retried
each slice, and the wait fails with the first error only after 60 s of it (any answer resets the count).
`--timeout` still ends it as a timeout.

**Roles.** `[roles.<role>]` names the `skills` and `tools` a lane role is told to use; only config names
them, never a persona, skill or template (the one rule). Any lane role may have one; the `coordinator` gets
no brief, so it takes no skills or tools (only a `policy` table, see "Lane policy"). A project's
`[roles.<role>]` sets the machine's per key: a list of plain names replaces the machine's, a list whose
every entry is `+name` or `-name` edits it (mixing is an error, as is `-name` for a name not there). The
machine file takes plain names only. Replacing is the common case (a project's UI stack differs from the
machine's default); edits keep the machine's list and change one entry. A role left with neither skills nor
tools is dropped from the role kit. Skills are folder names in a skill folder (below); tools are free words
(an MCP server, a program) the core passes on unread.

**Lane policy.** A frozen `Policy` in `src/bosun/model.py` rides on `LaneRequest.policy`; `lane open` and
`coordinator start` build it from the built-in role defaults in `src/bosun/policy_defaults.toml`, layered
with the machine's and then the project's `[roles.<role>.policy]`. Policy is off until the machine config
sets `policy = true` (the `Config.policy` field, default false); while it is off, `lane open` and
`coordinator start` put the empty `Policy()` on the request. The `claude` and `claude-team` harnesses read
it (see "Ports", the claude harnesses); `opencode` does not yet. The policy reaches a harness only on the request, and the
harness passes it on argv or env at launch, never through a file the agent can write. The fields are:

| Field | Meaning |
|---|---|
| `write` | Path globs the agent's file tools may change. Tokens: `{workspace}` (the lane's workspace), `{lane}` (`.bosun/lanes/<id>`) and `{tmp}`. |
| `read_deny` | Path globs never read. |
| `web` | `"*"`, a list of allowed domains, or `"none"`; it covers web fetch and web search. The claude harnesses refuse a domain list (not enforced yet). |
| `web_deny` | Domains or URLs never fetched/searched, for example `example.com` or `*.example.org`; a host name, `*.host` or an `http(s)` URL. |
| `bash_allow`, `bash_deny` | Command globs in the subset both harnesses share. `*` goes anywhere, and a trailing ` *` also matches the bare command (`git status *`). |
| `net_commands` | On or off. Off adds `curl *`, `wget *`, `nc *`, `ssh *` and `scp *` to `bash_deny`. |

Path rules stay fields so a harness can turn each (`write`, `read_deny`) into its own file-tool rules and
bash patterns, as it does for `web`/`web_deny` and network commands naming those domains. Unlisted actions
keep whatever the harness and the owner's mode decide. bosun never sets `ask`, because an unattended lane
would hang on it. Denies are a union across layers and always beat allows; a rule in both `bash_allow` and
`bash_deny` stays denied. A plain list in `write`, `bash_allow`, or a domain `web` list replaces the lower
layer's list; a list whose entries are all `+x` or `-x` edits it (mixing is an error, as is `-x` for an
entry not there). A plain list in `read_deny`, `web_deny` or `bash_deny` unions with the lower layers;
`+x` adds and `-x` removes, so a built-in deny can be removed only by a machine or project `-x`.
`web = "*"` or `"none"` replaces the lower value; a domain list edits by `+x`/`-x` only when the lower value
is a domain list. `net_commands` is a plain boolean and overrides the lower value. Unlike skills and tools,
a machine file's policy table may also use `+x`/`-x` edits against the built-in defaults. The coordinator
has a `[roles.coordinator.policy]` slot too; its row accepts no `skills` or `tools`. Only the owner widens a
role's policy, through config.

The built-in defaults are honest-agent guards, not a sandbox (patterns miss interpreters, absolute paths and
shell wrappers). Every role gets `web = "*"`, an empty `web_deny`, `read_deny` for `~/.ssh/**`, `~/.gnupg/**`,
`~/.aws/**`, `~/.config/gh/**` and the harnesses' login files (`~/.claude/.credentials.json`, `~/.claude.json`,
`~/.local/share/opencode/auth.json`), and `bash_deny` for `git push --force *`, `git push -f *`,
`git push * main`, `sudo *`, `rm -rf /*` and `rm -rf ~*`. Every role except the coordinator also denies
`gh pr merge *`; the coordinator's defaults let it merge a PR. Builders (builder, frontend-builder, debugger
and team-lead, whose teammates run under its rules) get `write = [{workspace}, {tmp}]` and leave
`net_commands` on. Readonly roles turn `net_commands` off. The reviewer, design-reviewer and scout get `write = [{lane}]`; the
coordinator gets `write = [{workspace}/.bosun/**, {tmp}]`:

| Role | Extra `bash_deny` |
|---|---|
| `reviewer` | `git commit *`, `git push *`, `gh pr create *`, `gh pr comment *`, `gh pr review *`, `bd create *`, `gh pr view *--comments*` |
| `design-reviewer` | `git commit *`, `git push *`, `gh pr create *`, `gh pr comment *`, `gh pr review *`, `bd create *`, `gh pr view *--comments*` |
| `scout` | the same as `design-reviewer` without `gh pr view *--comments*`, plus `bd update *` |
| `coordinator` | `git commit *`, `git push *`; it keeps `bosun *`, `bd *`, `gh pr merge` and `gh pr view`/`diff`/`checks` |

Reviewers deny `gh pr view *--comments*` (viewing a PR with its comments) but not `gh api`. The design
reviewer keeps its browser tools and local network: these rules do not bind browser tools or a local server
it starts. A widening line is a project or machine policy edit, for example:
```toml
[roles.reviewer.policy]
bash_deny = ["-gh pr view *--comments*"]  # remove a built-in deny
# web_deny = ["example.com", "*.example.org"]  # also deny domains/URLs, or edit with +x/-x
# bash_allow = ["+npm publish *"]        # add an allow to the role's list
```

With no machine file at all, bosun uses the first installed orchestrator adapter that declares `requires()`
with all its programs on PATH and does not set `never_default` (Herdr declares `hc`, the Orca adapter
`orca-server` or `orca-ide`; where both are there Herdr is first by name; with none
to pick bosun stops with a hint; the core names none), `harness = "claude"` (the built-in default harness), `gates = ["clean-checkout", "lane-cap"]`
and `hooks = ["ledger"]`. A machine file that does not set `gates` or `hooks` gets the default for that
key (a `[gate.<name>]` table alone does not set `gates`); an explicit `gates = []` or `hooks = []` turns
them off, and `bosun doctor` marks each `(default)` or `(set)`. With no `workspace` configured, with or without a machine file, it is the
first the orchestrator's `workspaces()` names (Orca: `orca-worktree`), else `git-worktree`. A project's tiers are every tier `none`, then the default harness's
`default_tiers()`, then the project's own `tiers`, then the machine file's `[tiers]` table (checked as a
project's is; it wins over every project's, so a machine without a harness a project names puts those tiers
elsewhere without editing the committed `project.toml`. The table applies to lanes opened from this machine, wherever they run (`lane open --machine`): the tier mapping is resolved where `lane open` runs, so a remote machine's own `[tiers]` is never read, and a box without a harness a tier names needs the opening machine's table to say so. `bosun doctor` prints per project `tiers:` with each
tier's mapping and `(machine)`, `(project)` or `(default)`); each tier may name a different harness (above, `deep`
runs on the `opencode` harness). A default harness that is not registered, or whose `default_tiers()` is invalid, fails the commands that need
tier defaults (`lane open`, `coordinator start`, `project init`); `status`, `install`, `lane close`, `coordinator stop`
warn and go on with no defaults, and `doctor` reports it.
The CLI builds each port from its registered factory, passing whichever of these keyword arguments the
factory names: `repo` (the main checkout), `project`, `store` (the `StateStore`), `tiers`, `base` (the
default branch) and `root` (the worktree root), plus a gate's `[gate.<name>]` options, and for the
Lessons store `target` (what its setting gives after the colon). A gate option may not take the name of a
value the CLI passes (`tiers`, `repo`, `project`, `store` and the rest): it is a `ConfigError`, so a
project's file cannot tell a gate the machine requires what to see.

### The machine profiles

`machine.toml`, beside the machine config (`$BOSUN_MACHINE_TOML` names another file, for tests), holds this
machine's limits as named profiles. It is machine-only: never read from a project.

```toml
[profiles.gaming]
when_file = "~/.local/state/demo/gaming"    # holds while this file exists
slots = { lanes = 1, ci = 0 }               # heavy's slots per pool
slot_mem = "8G"                             # heavy's memory per slot
lanes_max = 1                               # lowers lane-cap's max, each project's cap
lanes_max_machine = 2                       # lowers max_lanes, the cap across all projects
lanes_per_tier = { deep = 1, top = 0 }      # lowers lane-cap's per_tier, for the tiers named
room_floor_gib = 12                         # raises machine-room's floor

[profiles.night]
hours = "22-07"                             # local time
slots = { lanes = 3, ci = 2 }

[profiles.day]                              # no condition: always holds
slots = { lanes = 2, ci = 1 }
slot_mem = "12G"
```

The rules, which `src/bosun/machine.py` and `contrib/heavy/heavy` each follow:

- The active profile is the first, in file order, whose conditions all hold: list `gaming` first to make it win.
  A profile with no condition always holds. No file, or no profile that holds: the readers' built-in defaults.
- `when_file` holds while that file exists: an absolute path, or one under `~`.
- `hours = "A-B"` holds from hour A (inclusive) to hour B (exclusive), local time, whole hours 0 to 23, A ≠ B;
  it wraps midnight when B < A.
- Why it holds reads `when_file <path as written> exists`, `hours A-B` (both, joined by `, `), or
  `no condition`; with none active, `no profile holds` or `no machine.toml`.
- A profile's keys are `when_file`, `hours`, `slots` (a table of pool name to a whole number, 0 or more),
  `slot_mem` (a whole number with `M`, `G` or `T`), `lanes_max` and `lanes_max_machine` (whole numbers, 0 or more), `lanes_per_tier`
  (a table of tier name to a whole number, 0 or more) and `room_floor_gib` (a number above 0); all are
  optional, and the only top-level key is `profiles`. Names of profiles
  and pools use letters, digits, `-` and `_`. A malformed file, an unknown key or a wrong value is an error
  naming the file and the key, also in a profile after the active one.
- What a profile leaves out keeps the reader's own value: heavy's defaults (`heavy`'s README), the gates'
  configured limits.
- heavy checks the four lane keys and does not use them; bosun does the same with `slots` and `slot_mem`.

**Lane limits in a profile.** At each `lane open`, the `lane-cap` and `machine-room` gates and the machine-wide
cap read the active profile. The configuration is the ceiling and a profile only tightens it: the lower cap
and the higher floor win, whether or not a gate is `required`.

| Key | Tightens |
|---|---|
| `lanes_max` | `max` of `[gate.lane-cap]`, a project's own included: each project's cap; `reviewers` stays |
| `lanes_max_machine` | `max_lanes`, the cap across every registered project; sets one where `max_lanes` is unset |
| `lanes_per_tier` | `per_tier` of `[gate.lane-cap]`, tier by tier: caps a tier that has none, and a tier it does not name keeps its cap |
| `room_floor_gib` | `floor_gib` of `machine-room.toml` |

A profile's value that is no tighter than the configured one has no effect. A deferral by the profile's limit
names it: `profile gaming: 1 lane at most (1 active in orchard)`, or `profile gaming: 1 lane at most on this
machine (1 active across 2 projects)`. A wrong `machine.toml` fails `lane open` too, except for a review lane
when `machine-room` is off. A limit of `lane-cap` or `machine-room` has no effect without that gate in
`gates`; `lanes_max_machine` needs no gate.
`bosun status` shows the caps with the profile's applied and names the profile at each cap it sets
(`machine lanes: 1/1 (profile gaming)`, `lane cap: 1/1 (profile gaming)`, `tier caps: deep 0/1 (profile gaming)`;
`profile` in `--json`). When they are wrong, the caps are null, with a warning.

`tests/fixtures/machine_profiles.json` is the table of cases both readers are tested against. `bosun doctor`
prints the active profile and why (`machine profile: day (no condition) from <path>`), or `machine profile: none
(no machine.toml at <path>)`; a wrong file is a `machine profile error`, and doctor fails. A line under it shows
the active profile's lane limits, when it sets any (`lane limits: lanes_max 1, room_floor_gib 12`). Then comes a
note, not an error, for each limit in any profile, active or not, that is no tighter than the machine config's:
`note: profiles.night.lanes_max 9 has no effect on the configured 2`. A project's own caps are not looked at. A
gate takes part through an optional `configured()`: its configured limits by profile key
(`{"lanes_max": 2, "lanes_per_tier.deep": 1}`). When any profile sets a lane limit, a gate with wrong settings is
a `gate <name> error`, and doctor fails. heavy reads the file again at each try for a slot, so a condition file
that appears or an hour that turns applies at once.

The machine's own side only creates and removes condition files: a game launcher touches
`~/.local/state/demo/gaming` and removes it on exit, an away script does the same with `away`. "Use the machine
fully when it is idle" means more heavy slots: an `idle` profile, listed first, whose `when_file` an idle
watcher creates and removes. It cannot raise a lane cap: set those in the config as high as an idle machine takes, and lower them in the
other profiles.

```toml
[profiles.idle]
when_file = "~/.local/state/demo/idle"
slots = { lanes = 4, ci = 3 }
slot_mem = "16G"
```

### Lessons

Each project has its own lessons store: notes its coordinator wrote about what lanes taught it, read back
before a later brief where they help. The machine config may also name one **shared** store, beside each
project's own, for a lesson about a tool or how lanes behave (written without project names, paths or
hosts). Lanes never write them, and nothing searches or records them on its own (no fill at `lane open`,
no record at `lane close`).

- **Setting.** `lessons = "<store>:<where>"` in the project's `.bosun/project.toml`: the Lessons
  implementation registered as `<store>` gets `<where>` as `target`, plus `project` and `repo`. Only the
  project file sets it: the machine file may leave `lessons` empty and is refused a value, so two
  projects never share a store through it; `bosun doctor` reports an error when two registered projects
  name the same store. The machine file may name one shared store with `shared_lessons =
  "<store>:<where>"` (only the machine file sets it; the project file is refused a value), which `search`
  reads beside the project's own. No path is hard-coded anywhere: a store is named by backend and name,
  and the backend resolves where it lives. Unset: the project's own store is off; a command that needs it
  (`read` or `add` without `--shared`, and every `bosun lessons` command when no shared store is set)
  says so on stderr and exits 1. With a shared store set, `search`, `read --shared` and `add --shared`
  still work. A `shared_lessons` value needs both a store and a target (`"<store>:<where>"`) after
  trimming surrounding whitespace (an empty or whitespace-only store or target is refused), or the
  config is refused. `bosun doctor` shows each project's setting (or `off`) and the shared store (or
  `off`), and errors when a setting names no registered store.
- **Addressed by store.** `search` reaches the store of the project it runs in (or of `--project`) and,
  when a shared store is set, that store too; each hit is then marked with its store (`own` or `shared`),
  and without a shared store the output is unmarked as before. `read` reaches the project's own store (or
  of `--project`), or the shared store with `--shared`. `add` has no `--project`: it writes to the store
  of the project it runs in, or the shared store with `--shared`.
- **add** refuses, writing nothing, when the caller is a lane: `$BOSUN_LANE` names anything but the
  project's coordinator, the current folder is in an open lane's workspace on this machine (a lane
  without a worktree works in the main checkout, as the coordinator does), or the orchestrator's
  `caller_address()` is an open lane's; the lanes of every registered project count, and `$BOSUN_LANE`
  naming another project's coordinator counts as a lane. This catches a lane writing by mistake, not one
  working around it (a lane that leaves its worktree and hides its terminal is not caught). It refuses a title or body holding private data, naming each kind
  and where, never the value (`src/bosun/lessons.py`): a path under a home folder (`/home/<name>`,
  also after `file://`, `/var/home/<name>`, `/Users/<name>`, `/root`, `~/<folder>` or `$HOME/<folder>`; a dot folder such as `~/.config` passes), a
  private IP address (10/8, 172.16/12, 192.168/16, 100.64/10, 169.254/16, fc00::/7, fe80::/10; loopback
  and the documentation ranges pass), a token (known prefixes, a JWT, an Authorization scheme, a
  secret-named key or flag with a value, a password in a URL's `user:<password>@`) or a private key block. A scan is no proof.
  `add --shared` also refuses, naming each kind, a note that names a registered project (a word equal to
  one of this machine's project names), an absolute path (a POSIX path of two or more segments such as
  `/etc/hosts`, a single-segment path under a common root (`/tmp`, `/home`, `/etc`, `/var`, `/opt`,
  `/srv`, `/mnt`, `/root`, `/Users`), a `file:` URL, a path after a colon, a Windows drive path or a UNC
  path (`\\server\share` or `//server/share/file`); a URL with a host such as `https://host/path`, a
  slash command like `/compact` and a closing tag like `</p>` pass), or a host (any dotted name whose top
  label is alphabetic, so every TLD and ccTLD is covered, unless that top label is a known file extension
  such as `README.md`, `test.py`, `app.ts` or `config.env`; `sh`, `pl`, `zip` and `rs` are treated as file
  extensions too, so a host on such a TLD passes; `localhost` is caught, while other single-label host
  names pass as ordinary words): a shared lesson must read the same on every machine. A scan is no proof.
- **basic-memory** (`extensions/basic-memory/`, loaded through `[extensions]`): `target` is a Basic Memory
  project; notes go in its `lessons/` folder and a lesson's id is its permalink there. It runs the pinned
  `uvx basic-memory@1.0.0 tool <verb> --project=<target> --json` with a 900 s timeout and
  `BASIC_MEMORY_MCP_PROJECT` set to the target; search and read reach only that folder.

**Exec extensions** (planned; an issue tracks it): a built-in bridge loads any executable that answers a
port's methods as JSON on stdin/stdout (`<cmd> wrap < request.json`). That way a sandbox or a gate can be
written in any language without touching Python.

### The `budget` gate

`extensions/budget/` (`bosun_budget`) registers one Gate, `budget`, off unless the machine config loads it
and names it in `gates` ([its README](../extensions/budget/README.md) has the formats and the setup). It
reads two files, never writes either, and takes no `[gate.budget]` options:

- the settings, `budget.toml` beside the machine config (or `$BOSUN_BUDGET_CONFIG`), outside every repo:
  a weekly `ceiling`, per-project ceilings, two margins, the feed path, the harnesses it holds and a dated
  override;
- the usage feed, JSON lines of `{ts, session, weekly, session_reset, weekly_reset}` that a status line
  command writes. The whole feed is read at each check; a line that cannot be a sample is skipped, and so is
  one whose `weekly_reset` is more than 8 days after now or whose `session_reset` or `ts` is more than 6
  hours after now, so a bad line cannot hold the reading for longer than that. The
  reading is the highest figures among the samples of the newest `weekly_reset` and, of those, of the newest
  `session_reset` (each with the resets up to 10 minutes before it), so idle sessions and sessions from
  before a reset cannot distort it.

It takes the lane's harness from `request.model`, else from the tier table in its factory's `tiers`; a
harness it does not list is allowed. At `ceiling - margin_new` it defers every role but `reviewer` and
`design-reviewer`, at `ceiling - margin_stop` every role (`retry_after` 300 s); with no settings or no
reading it denies. Like every gate it runs at `lane open` only: it stops no running lane. The extension
also ships a program, `bosun-budget` (`--project P`, `--steps`), outside the `bosun` CLI, that prints the
reading, the ceiling and the step on one line in lane-control's `budget-state` format, for the owner's checks
that parse it: `main weekly=<w> window=<s> ceiling=<c> step=<n> <name> window_step=0` (step 0 `none`, 2
`no-new-work`, 4 `stop`), `main unknown (the usage feed gave no reading)` on stdout with exit 0 when the feed
gives none, `--steps` as `main ceiling=<c> margins=<new>/<stop> no-new-work=<n> stop=<n>`; with no usable
settings it prints a reason on stderr, nothing on stdout, and exits 2.

`bosun-budget --tell [--dry-run]` covers the running lanes. For each project at its stop step it sends one
fixed message to every open lane with a terminal on a listed harness (`bosun lane send`: push, report
`blocked`, stop; not to a lane in phase `reported` or `merged` or one whose agent has exited) and one to its coordinator (`bosun coordinator send`: handover, open no lanes, wait; not one whose agent has exited). It
uses only `bosun` commands to list and send (with `--from bosun-budget`), and stops nothing itself. The personas
follow a message whose inbox header names `the program bosun-budget` or that opens `Automatic message from
bosun-budget:` (a typed one has no header), but only for its harmless step: a lane pushes, reports and stops,
the coordinator writes its handover and waits; neither form proves the sender (`personas/builder.md`). Each is told once per usage window,
remembered in `<state root>/budget-tell.json` by the reading's two reset times (10 minutes of jitter) and
the terminal's address. `extensions/budget/systemd/` has a user service and 5-minute timer for it, which
nothing installs.

### The `machine-room` gate

`extensions/machine-room/` (`bosun_machine_room`) registers one Gate, `machine-room`, off unless the machine
config loads it and names it in `gates` ([its README](../extensions/machine-room/README.md)). It defers
every role, reviewers included, while `MemAvailable` in `/proc/meminfo` is under a floor (`retry_after`
300 s); the reason names both figures. Memory only: no load or CPU sampling. The floor is 6 GiB, or
`floor_gib` in `machine-room.toml` beside the machine config, raised by the active machine profile's
`room_floor_gib` where that is higher (see "The machine profiles"), never a project file: it takes no
`[gate.machine-room]` options. With no readable `MemAvailable` or a wrong settings file its check raises
`ConfigError`, so `lane open` fails with the reason while other commands keep working. It reads the machine
`bosun` runs on, also for a lane placed with `--machine`.

### The `lane-scope` wrapper

`extensions/lane-scope/` (`bosun_lane_scope`) registers one Wrapper, `lane-scope`, off unless the machine
config loads it and names it in `wrappers` ([its README](../extensions/lane-scope/README.md)). It puts
`systemd-run --user --scope` in front of `argv`, so the agent and all it starts run in the slice
`bosun-<project>-<lane>.slice` (each `-` within a name as `:`), and closing the lane ends what the terminal's
end leaves behind. An agent the orchestrator brings back by itself (after a reboot or a kill) has no scope
until the lane is started again through bosun. It caps nothing.

- `prepare` stops the lane's slice, so a restart uses the same names again, and starts a scope for `true`
  to see that one can start here. `wrap` changes `argv` only (no env, so persona templates still work).
  systemd-run becomes the program, so the pid is the agent's.
- `teardown` stops the slice: at a close, and when an open or a restart fails. A slice that is gone is
  fine; one that does not stop is a PortError, or a warning when no user manager can be reached.
- Where no scope can start (no systemd user manager), or for a lane on another machine, the launch is
  unchanged with one warning; the open never fails for it.
- It goes last in `wrappers`, so it is outermost: the user manager is reached from outside a sandbox, and at
  close the lane's processes end before the sandbox's own teardown.

### Sandboxing as the worked example

Sandboxing is the reason the Wrapper port exists. A sandbox extension:

1. `prepare`: writes its policy for this lane (allowed paths: the workspace, the tool caches; network
   allowlist), possibly pre-creates a container.
2. `wrap`: returns the spec with `argv` prefixed by the sandbox launcher, the policy path in `files` and
   any env it needs. If it needs the lane on another machine, it sets `spec.machine` (the Orchestrator
   must then have `remote`).
3. `teardown`: removes the policy and container.

No persona, skill or core change is needed to turn it on. The coordinator only sees that `bosun lane open`
took a little longer.

## Personas and skills

- `personas/<role>.md`: frontmatter (`role`, `default_tier`, `readonly`, `workspace`, `reviews`) and a
  short body. The
  roles are `coordinator`, `builder`, `frontend-builder` (a builder for a change to what a user sees:
  before/after shots, fixture data, contrast and keyboard by hand, its gallery entries, `DESIGN.md`),
  `team-lead` (a builder that splits one lane's issue across up to three teammates in its worktree),
  `reviewer`, `design-reviewer`, `debugger` and `scout`.
  `team` is an opt-in tier for team lanes, off the swift→standard→deep→top escalation ladder and
  `none` in every default: a project turns it on by mapping `team` to a harness and model in its own
  `tiers` table (`team = "<harness>:<model>"`). `team-lead` defaults to it.
  `Orchestrator.install_persona` turns each (role, tier) into whatever the orchestrator uses, with the
  command set from the tier table. A persona template is named by its content, shared only by identical
  launches (same command and persona), and unused ones are pruned. Where an adapter keeps them and how it
  names them is in its README (for Herdr, `adapters/herdr/README.md`).
  The keys: `default_tier` is the tier used when `--tier` is not given; `readonly: true` means the role
  never changes the project's tracked files (it still runs checks, and the coordinator still merges
  through `bosun lane merge`); `workspace` is `branch`, `commit` or `none` (see "Workspace by role"; every
  lane role has it, the coordinator, which is not a lane, does not); `reviews` names what the role
  reviews, or `none`; `extends` (optional) names a role whose body leads this one's, so shared rules are
  written once (`frontend-builder` and `team-lead` extend `builder`; one level, no chains).
- `skills/`: agent skills, installed by `bosun install` into `~/.agents/skills` and each harness's
  `skill_dirs()` (the `claude` harness: `~/.claude/skills`).
  - User-invocable: `/coordinator <project>` (start or resume the project's coordinator), `/lanes`
    (status), `/ratchet on|off|status` (confirms the caps, then calls `bosun ratchet`).
  - Agent-facing: `bosun-lanes` (how a coordinator runs lanes) and `bosun-ratchet` (one ratchet cycle).
- `templates/brief.md` and `templates/report.md`: the brief has Goal, Decided (the owner's words, quoted),
  Boundary, Stop points and Report. The report has fixed headings, so the CLI can parse it: `## Result`
  (`key: value` lines, `status` first among them), `## Verification`, `## Findings` (reviewers'
  `### <ID> [blocker|major|minor|nit]` blocks), `## Questions for the owner`, `## Issues filed` and
  `## Notes`. A lane writes it to the path its brief names and ends its turn; a question is a report
  with `status: blocked`. `lane open` copies the report template beside the lane's brief as
  `report-template.md`, so a lane in any repo can read it. `tests/test_doctrine.py` holds the heading list
  and the one rule's word check.

## State

| Where | What |
|---|---|
| tracker (beads) | issues: the queue, what each lane is for |
| `~/.config/bosun/projects.toml` | the machine's projects: `[projects]` `name = "/path/to/main/checkout"`. Written by `bosun project init`; `bosun status` lists exactly these. |
| `<repo>/.bosun/project.toml` | the project's key (lane id prefix) and tier table; committed |
| `<workspace>/.bosun/lanes/<lane>/` | the lane's `brief.md` (copied in by `bosun lane open`, report path filled in), `report-template.md` (a copy of `templates/report.md`), `report.md` (written by the lane) and, for an `inbox` lane, `inbox/` (messages; `inbox/delivered/` once its reader took them). Gitignored: `.bosun/lanes/` in the repo's `.gitignore`, and the folder ignores itself. |
| `~/.local/state/bosun/<project>/lanes/<lane>.json` | one file per lane: request (its `model` is the `harness:model` that ran it: the tier's mapping or the `--model` override; null in a record from before), workspace, handle, phase, delivery (`inbox` or `terminal`), seen_marker (its reader queues), orchestrator and workspace_provider (the registry names it was opened with; `""` in a record from before them: the machine's), environment (as it was opened with; `""`: the adapter's default), wrappers (the registry names of the wrappers it was opened with, in order, which its close and restart use; null in a record from before it: the config's), times (`sent`, `delivered`, `restarted` (the last `lane restart`), `restarting` (a `lane restart` under way, see "Restart"), ...), report_digest (the `## Result` last taken, see "Wait"). Written atomically. |
| `~/.local/state/bosun/<project>/coordinator.json` | the running coordinator: lane id, address, tier, model (the `harness:model` that ran it: the tier's mapping or the `--model` override; null in one recorded before), delivery, orchestrator (the one it was started on; absent: the machine's), environment (absent or `""`: the adapter's default), unattended (true: started on the harness's `unattended()` copy; false: started without it, outside a period; null: the harness has none; absent in one recorded before, read as false), attached (true: `coordinator attach` recorded a session bosun did not spawn; absent otherwise). Not a lane, so the lane cap does not count it. |
| `~/.local/state/bosun/<project>/issues.json` | issue id → title, recorded at `lane open`, for `bosun status` |
| `~/.local/state/bosun/pr-cache.json` | `gh pr list` results per repo and branch, reused for 60 s |
| `~/.local/state/bosun/<project>/ratchet.json` | ratchet state (one file, not five) |
| `~/.local/state/bosun/ratchet-tick.heartbeat` | the time of the last `bosun ratchet tick` on this machine (one ISO 8601 line), written by every tick even with every ratchet off; `ratchet on` warns when it is older than 30 min or missing |
| `~/.local/state/bosun/events.jsonl` | every event, appended; the sidebar and hooks read it |
| orchestrator labels | `bosun.project`, `bosun.role`, `bosun.lane`, `bosun.issue`, `bosun.tier`, `bosun.model`, `bosun.parent` (UI only; never the source of truth). `bosun.model` is the model the lane or coordinator runs, set by the core from the tier's mapping or the `--model` override: the model part alone (e.g. `deepseek-v4-pro`, without the harness or provider) when its harness is the project's default (the harness of its `standard` tier), else `harness:model` (e.g. `claude:opus`). Lanes from before the label have none; UIs show their tier instead |

## The CLI

`bin/bosun` finds its checkout through its own realpath (so the symlink `bosun install` makes works), puts
`src/` and `adapters/*` on `sys.path` and runs `bosun.cli.main`. Every port error, configuration error or
usage problem is one line on stderr and exit 1, never a traceback (`BOSUN_DEBUG=1` shows it).

`src/bosun/cli/` is one module per area (`lane`, `wait`, `status`, `coordinator`, `doctor`, `project`, `lessons`,
`ratchet`, `tick`, `brief`), each with its own `register` for the subcommands it owns and `core` for what they share
(`project_ctx(args)` is the project, repo and state store most commands start with). `bosun.cli` re-exports the names
tests and the rest of bosun use.

| Command | Does |
|---|---|
| `bosun install [--bin-dir ~/.local/bin]` | symlinks `bin/bosun` there, and each `skills/<name>` into the `skill_dirs()` of the harnesses in use (those the registered projects' tiers name; with no project, the default tiers') and `~/.agents/skills` (idempotent; a project that starts using another harness needs `bosun install` again). It checks every target first and changes nothing when one is refused: a file or folder that is not a symlink, a link that bosun did not make (a skill link not pointing at `<a bosun checkout>/skills/<name>`, or a `bin/bosun` link not pointing at `<a bosun checkout>/bin/bosun`, a dangling one from a moved checkout included), or a skills folder that cannot be made |
| `bosun doctor` | prints the configuration, each project's `orchestrator: <name>   workspace: <name>` (`(the project's own)` when it differs from the machine's, then an error for a name not registered and the workspace warning as for the machine's), the harnesses in use (as for `install`) and which of git, bd, gh, the programs every orchestrator in use (the machine's and the projects' own) `require()` and the programs those harnesses `require()` are missing, and names a tier's harness that is not registered; for each project, `UNTRUSTED: <owner action>` when the harness reports that agents there would stop at a folder-trust prompt (`docs/research/folder-trust.md`); the skill folders (as for `install`), the bosun skills not installed in one of them, and per role (`[roles]`, then each project whose roles differ, as `[<project>] <role>`) its skills and tools, the skills found in no skill folder by folder name, and the skills a harness in use cannot see: each harness is checked against its own `skill_dirs()` (one without any: `~/.agents/skills`). A project's table also counts the same folders below its repo (e.g. `<repo>/.claude/skills`). Tools are listed, not checked. Missing skills never fail it: a harness may load skills from places bosun cannot see (a plugin). Per project, `lessons: <setting>` or `lessons: off`, an error when no Lessons store has that name (naming the machine config file and `extensions/basic-memory/README.md`), and an error with the first error line of the store's `check()` when the store does not run. Per project too: `tracker error: cannot read it: <first error line>` (the tracker's `check()`; exit 1), a warning from the tracker's `backup_problem()` (beads: no Dolt remote), `orchestrator error: <why>` when the orchestrator's `repo_problem(repo)` says it does not know the repo (exit 1), and a warning each for no `origin` remote, `origin/HEAD` unset, `.bosun/project.toml` not on `origin/<base>`; once, a warning when `gh` is installed but `gh auth status` fails (`lane merge` needs it). `bosun coordinator start` warns about an unreadable tracker before it spawns. It also shows the shared store (`shared lessons: <setting>` or `off`) and errors when it names no registered store. For an orchestrator with `machines()`, `machines to place lanes on: <names>` and one line per machine: what it runs, that it accepts lanes from this machine (`accept_lanes_from`) and has `bosun`, `git` and the harnesses' programs on its PATH there, or a `warning:` saying which is not so or that it does not answer (each machine gets 120 s at most; a warning never fails doctor). It also shows the active machine profile, why and its lane limits, or that there is no `machine.toml`, and notes each profile's limits that have no effect (see "The machine profiles"). Exit 1 if something needed is missing, a project is untrusted, its lessons setting is wrong or `machine.toml` is wrong |
| `bosun project init [<repo>] --key KEY [--name N] [--tiers tier=harness:model,...] [--check CMD]... [--force]` | writes `.bosun/project.toml` (tiers the `--tiers` do not set come from the default harness's `default_tiers()`; for `claude`: `standard=claude:sonnet`, `deep`/`top=claude:opus`, `swift=none`, and `team=none` unless the project sets it; a remapped tier changes what a per-tier lane cap caps, see "Per-tier lane cap"); each `--check` is a command line written to `checks` in the order given (none: no `checks` line), and one the config loader would refuse is refused before the file is written; adds `.bosun/lanes/` to `.gitignore`, registers the repo. The key is also the tracker's issue prefix, lowercased (`ORC` gives `orc-12`): a tracker that offers `issue_prefix` / `set_issue_prefix` (beads does) has its prefix checked, and a database holding no issues takes it; one with issues and another prefix is not renamed, init warns and names `bd rename-prefix <key>-`. `bosun doctor` prints the same warning per project. Commit both files before opening lanes. |
| `bosun project list [--json]` | the registered projects |
| `bosun coordinator start <project> [--tier T] [--model HARNESS:MODEL]` | spawns the coordinator persona in the main checkout (labels `bosun.project`, `bosun.role=coordinator`, `bosun.lane=<project>-coord`); refuses while one is live. `--model` runs it on that harness and model instead of the tier's mapping (the tier is still recorded); a harness not registered, or a model the harness rejects, is refused before it starts. While the project's ratchet is on, draining or unreadable it starts on the harness's `unattended()` copy, so it refuses instead of stopping at a permission prompt (see "The ratchet", No prompts). Records the coordinator as soon as the terminal exists; if its first message was not delivered, it warns (exit 0) and says how to resend. Then the project's open lanes whose parent is gone become its children (see Parent) |
| `bosun coordinator attach <project> [--tier T] [--json]` | makes the session it runs in the project's coordinator, for one resumed in a new terminal (a crash, a reboot) or a session the owner chose to adopt: the record (made when there is none, with `--tier` or the persona's) points at the calling terminal (the orchestrator's `caller_address()`), with delivery `terminal`, `attached` true, and `unattended` false (null for a harness without `unattended()`): bosun did not launch it, so it vouches for no inbox hook and no no-prompt setting. So turning the ratchet on later closes this session and starts the ratchet's own (the tick's No prompts restart: once it is idle or blocked, as for a spawned one; when the orchestrator does not list it, at the first tick due to start one, whatever it is doing, since bosun cannot see its turn): the ratchet needs a coordinator that refuses prompts; attach again after the period. An attached coordinator whose terminal the orchestrator does not list (one bosun did not spawn) counts as unknown, never gone: `coordinator start`, another `attach` and the tick never start or move a coordinator beside it; `coordinator stop` first, which forgets its tier and model, so their refusal names `stop`, then `attach` or `start` with `--tier` again. Then the open lanes whose parent is gone become its children (see Parent). Emits `coordinator.started` with `attached: true`, `previous` (the old address or null) and `adopted` (lane ids). Prints `<lane> <address>`, then `lanes now reporting to <lane>: <ids>` when it adopted any, and, with none recorded before, the coordinator persona's path to follow. Refused, exit 1, nothing written: from a lane, with no caller terminal (a plain shell), while the recorded coordinator's terminal is listed as anything but exited (or is an attached one not listed), when the orchestrator cannot list, while the ratchet is on, draining or unreadable (its coordinator is the one bosun starts unattended), and when the record names another orchestrator than the project's. Never implied: no other command takes a caller for the coordinator |
| `bosun coordinator send <project> <text> [--wait S \| --timeout S] [--from NAME]` | a message to the project's coordinator, by its delivery (see "Messages to a lane"); `--from` as for `lane send` |
| `bosun coordinator stop <project>` | stops it and forgets it |
| `bosun lane open <issue> --role R [--tier T] [--model HARNESS:MODEL] [--commit SHA] [--machine NAME] [--ratchet] [--brief FILE] [--project P] [--lane ID] [--json]` | the lane pipeline. `--model` runs the lane on that harness and model instead of the tier's mapping, for that lane only; the tier is still given and recorded, and the lane record, `lane.started` and the ledger show the harness and model actually used. A harness that is not registered, or a model the harness rejects, is refused before anything is claimed or spawned. On a `none` tier the override still runs (the tier is only recorded). `--machine` opens it on another machine that opted in (see "Lanes on another machine"). `--ratchet` (a role on a new branch only; refused while the ratchet is off or unreadable) cuts the branch from the period's away branch (`request.base`), so `lane merge` takes it into that branch (see "The ratchet"); it runs on this machine only (refused with `--machine`), on the harness's `unattended()` copy (it refuses instead of stopping at a permission prompt), and every push from its worktree is scanned first (see "The ratchet", Push scan). It is also refused, before anything is claimed, when the issue has an open lane or the tracker says it is not `open` (claimed, or closed): the owner's work first. `--commit` is required for a `commit` role (reviewer, design-reviewer) and refused for the others. Prints `<lane> <address> <branch>`, with the commit's full sha in place of the branch for a review checkout and `-` for a lane without a worktree; exit 3 when a gate defers, 1 when denied or failed. |
| `bosun lane restart <lane> [--project P] [--json]` | a fresh agent for a lane whose agent exited (a reboot, a crash): steps 5-7 of the pipeline again on the lane's own workspace, branch and brief, through the same ports, with its first message asking it to continue from its branch and its last report, if there is one. The claim, workspace and record stay; the record gets the new handle, phase `started` and `times.restarted`, and `times.sent` is set too, so a report from before answers nothing. Its caller, when bosun knows it (the coordinator), becomes the lane's starter. A ratchet lane (one with `request.base`) runs on the harness's `unattended()` copy again. Emits `lane.started` with `restarted=true`. The old terminal, listed as exited, is stopped; a first message not delivered is a warning, as for `lane open`. Refused, exit 1, for a lane closed, failed or merged, while another restart of it is under way, and while the orchestrator lists its agent as anything but exited, or cannot be asked; a lane it no longer lists (after a reboot) has exited. A restart that finds another one restarted the lane meanwhile stops its own agent and exits 1. Prints `<lane> <address> <branch>` as `lane open` does |
| `bosun lane wait [--timeout S] [--project P] [--json]` | the next lane event, one line (`<kind> <lane> <project> key=value...`); exit 2 on timeout |
| `bosun lane send <lane> <text> [--wait S \| --timeout S] [--from NAME] [--project P]` | a message to a lane, or to the coordinator by its lane id (`<project>-coord`). `--from NAME` (lower-case letters, digits, `-`; up to 40) is for a program sending on its own: where the inbox header would name `the owner` it names `the program NAME`, so nothing automatic carries the owner's word; a calling lane or coordinator keeps its own name. The message is written to its inbox for an `inbox` lane, typed if not taken within the timeout (`--wait S` is the same as `--timeout S`), else typed (see "Messages to a lane"). Prints `sent to <lane>`, `… through its inbox (<file>)` or `… by typing: <why>`; a message neither typed nor known taken is a warning and exit 1, and is not recorded as sent |
| `bosun lane list [--project P] [--json]` | open lanes, each project's coordinator first (`role` `coordinator`, `issue` and `branch` null); `machine` names the machine a lane runs on, null for this one; `--json` rows carry `pending` and `unseen` as in `status --json` |
| `bosun lane close <lane> --outcome merged\|abandoned\|kept [--force] [--reason R]` | the close pipeline (the outcome is kept on the lane record; a `kept` lane whose PR is open is listed under `parked` in `status --json`); prints `<lane> closed (...)` once the lane's record is closed, `<lane> not closed (...)` when it is not (a merged close whose tracker close failed), and exits 1 when any step failed (each failure is printed); a terminal the orchestrator no longer has counts as stopped (the Orca adapter reads a stale handle as gone only when spawn recorded its pane and a whole `terminal list` shows nothing of it) |
| `bosun lane merge <lane> --head <sha> [--project P] [--reason R] [--json]` | the merge gate: refuses a lane with no branch (a reviewer's or scout's detached or absent checkout; merge the builder's lane), finds the lane's PR (`gh pr view <branch>`) and refuses, one line and exit 1, unless it is open, not a draft, still at `<sha>` (the reviewed commit), every check success/skipped/neutral, at least one check succeeded (`PR #<n> has no successful check yet; wait for CI and run merge again`: CI that skips its jobs on drafts leaves only skipped checks on the head until the runs started by "ready for review" register, and those prove nothing; a PR with no checks at all is refused the same way unless the project sets `ci = false` in `.bosun/project.toml`, which says its PRs run no CI; it lets only an empty rollup through, never one of only skipped or neutral checks; any value but `true` or `false` is a config error naming the key), mergeable, and not `BEHIND` its base (that last test holds only when the repository's branch protection requires branches to be up to date before merging, the only case where GitHub reports `BEHIND`; without that rule a PR missing the base's latest commits is mergeable and is merged, so the coordinator has the builder merge the base in when it moved since the checks ran, and CI on the merged head is the gate). Then merges pinned to `<sha>` (`--match-head-commit`, no `--admin`) as the project's `merge` says (`squash`, the default: `gh pr merge --squash`; `merge`: `--merge`, a merge commit; any other value is a config error naming the key; no per-lane flag) and deletes the branch; if gh fails its error is printed and the lane stays open. It also refuses a PR into an `away/*` branch, and a head that carries any commit of an away branch on origin (`rev-list`, against `origin/<base>`; one it cannot read refuses): ratchet work reaches the base only through the owner's summary PR. On success: `lane.merged`, then the close pipeline (`--outcome merged`; the gate's own success, not git ancestry, marks the lane merged, and `bosun status` reads the PR's state from gh, so a squash and a merge commit close alike), then a fast-forward pull of the main checkout when it is clean and on the base branch. Prints `merged <lane> PR #<n> <sha7>`. A ratchet lane (cut from an `away/*` branch) takes the away merge instead (see "The ratchet", Away merge: one squash commit, the item PR closed with a note) and prints `merged <lane> PR #<n> <sha7> into <away branch> as <squash7> (items <n>/<max>; checks passed; <CI as read>)`, then, when no new cycle may start (cap reached or draining), `<project>: no new cycle (<why>); wrap up with \`bosun ratchet drained\`` |
| `bosun status [--json]` | every project; `--json` is `docs/status-json.md` |
| `bosun lessons search <words>... [--limit N] [--project P]` | the lessons that match (default 5 from each store), from the project's own store and, when the machine config names one, the shared store; each hit is marked with its store (`own` or `shared`) when a shared store is set and shown as `<id>  <title>` with an indented first line; `no lessons in <project> match: …` when none. See "Lessons" |
| `bosun lessons read <id> [--project P] [--shared]` | one lesson in full, `# <title>`, a blank line and its body, from the project's own store (`--project P`: another project's) or the shared store (`--shared`); exit 1 when there is no such lesson |
| `bosun lessons add --title T [<body>] [--shared]` | records a new lesson in the store of the project it runs in (`--shared`: the shared store; no `--project`: other stores are read only) (body from stdin when left out) and prints its id; refused from a lane, for private data, for a shared note naming a registered project, an absolute path or a host, and for a taken title |
| `bosun ratchet on --until <duration|HH:MM|ISO|none> [--max-items <N|none>] [--focus TEXT] [--deny-paths GLOBS] [--continue] [--project P]` | starts a period (see "The ratchet"): pushes `away/<date>` to origin, cut from `origin/<integration>` plus one empty commit `away: start <date>`, without touching the main checkout, opens the draft summary PR into the integration branch (if gh fails: a warning, and the next sync, away merge or `drained` opens it), writes `ratchet.json`. Warns, and still starts, when no `bosun ratchet tick` ran on this machine in 30 min (each tick writes `ratchet-tick.heartbeat` in the state root) or `gh auth status` fails. Refused from a lane, without `--until` for a new period (`none` is a choice, a duration like `3d` or `2w` too), when the project names no `checks`, when the checkout is untrusted (no state written), while a period runs (`--continue` changes what it is given, sets or removes the end (`--until none`) or the cap (`--max-items none`), keeps the rest, and repeats none of these checks), when origin already has that branch, and over an unreadable `ratchet.json` |
| `bosun ratchet off [--project P]` | drains: no new cycle; the running one still lands. Already draining or off: says so, exit 0 |
| `bosun ratchet cycle [--phase P] [--item T] [--lane ID] [--pr N] [--budget-min M] [--blocked] [--scouts-empty] [--close merged\|parked] [--sha S] [--findings F] [--ask ISSUE] [--project P]` | records the cycle's next step, or closes it (`merged` at the merge phase with the item's squash commit as `--sha`; `parked` with `--findings`, at most 4000 characters). `--scouts-empty` (with `--phase idle`) records that both scout passes came up empty; `--ask ISSUE` (with `--close parked`) records that the parked item asks the owner, naming its bosun issue id (letters, digits, `.`, `_` or `-` only). Each records only its kind and bosun id under the ratchet lock, queues one fixed-wording owner notice, and posts it on the summary PR through the tick's pending path (a repeated state queues nothing, a `--scouts-empty` once it stopped counting is a new state; a failed post warns, exits 1 and stays pending for a tick). No flags: prints the cycle as JSON |
| `bosun ratchet checks <lane> --head <sha> [--project P]` | runs the checks that gate `<lane>`'s away merge (`away_checks` or `checks`, as the merge picks) on `<sha>` squashed onto the away tip on origin, in a clean detached worktree, as the away merge would (see "The ratchet", Away merge), and records the run on the cycle as `checked` {lane, head, tree, tip, profile, checks, timeout, failed, results, at}, replacing any earlier one; the cycle's next idle clears it. Output goes to `<state>/<project>/checks/<lane>.review.log`. Refused from a lane, while the ratchet is off, unless the cycle is at `review` or `merge` with `<lane>` as its build lane, when the project names no checks, and when the head is not on the lane's branch on origin, flattens integration commits or does not merge cleanly. Prints `<lane>: checks passed on <sha7> squashed onto <away branch> at <tip7>; recorded` and the `checks:` line; red: the same with `failed`, the failure and exit 1 (recorded too) |
| `bosun ratchet sync [--project P]` | takes the integration branch into the away branch, between cycles (see "The ratchet", Sync). Refused from a lane, while draining and while a cycle runs. Prints `synced <integration> <sha7> (<n> commit(s)) into <away branch> as <merge7> (checks passed; not counted: …)`, or that there is nothing to sync; exit 1 with one line when refused |
| `bosun ratchet drained [--summary-file F] [--project P]` | the wrap-up: closes the period once draining (or on at a cap) and the cycle is idle, leaving the summary PR ready to land. Opens the draft summary PR if it is missing (a `pr create` that fails or gives no url looks the branch's open PR up first, in `on` too) and records it; takes the integration branch into the away branch exactly as `sync` does (checked, compare-and-swap push; a conflict or red check records `blocked`, pushes nothing and leaves the period draining, never dropping either side); writes the body through the generated regions (`gh api --method PATCH` first, `gh pr edit` fallback: the summary, then the merged items); marks it ready (`gh pr ready`); records and posts one wrap-up owner notice comment on the PR; removes `ratchet.json`. A failed edit or ready leaves the period draining with its PR known; run it again. A failed notice post leaves the period draining with its PR ready and the notice recorded for the tick to retry. Prints the sync line when it merged, then `<project>: drained; <n> item(s); PR #<n> (<away branch> into <integration>) ready for the owner at <head sha>; <CI as read>; <mergeability>`, for the coordinator to give the owner |
| `bosun ratchet drop <item> [--project P]` | reverts one item on the away branch (see "The ratchet", Drop); `<item>` is its PR number (`41` or `#41`) or at least 7 hex digits of its squash commit's sha. During a period (on or draining, any cycle phase) and after `drained` until the summary PR lands. Refused from a lane, with no period and no wrap-up recorded, after the wrap-up when the summary PR is not open (or gh cannot read it), for an item not in the period, without `checks`, and when the squash commit is not on the away branch. A revert that conflicts is refused naming the later items that share its files (`reverting #<n> ... conflicts with later items that share its files: #<pr>, ...; nothing changed`); a red check pushes nothing. Prints `<project>: dropped #<n> '<item>' (<sha7>) from <away branch>: reverted as <revert7> (checks passed; items <n>/<max>)` (`already on origin; recorded, checks not run again` when the revert was found on the branch), `<project>: reopened <issue>` when it reopened one, `<project>: #<n> is already dropped from <branch> (reverted as <sha7>)` on a rerun, and, after the wrap-up, the summary PR line as `drained` prints it (head, CI, mergeability). Warns `later items share its files: #<pr>, ...; check they still stand` when they do |
| `bosun ratchet push-scan --project P` | run by a ratchet lane's pre-push hook, not by hand: reads git's pre-push input on stdin, in the lane's worktree, and exits 1, nothing pushed, when what the push would publish holds a hit (see "The ratchet", Push scan); prints the scan's refusal lines and how to fix them. Deletions push nothing and pass |
| `bosun ratchet land --pr <n> --head <sha> [--project P]` | lands the summary PR, and is run only on the owner's typed yes for that PR (a standing yes never covers it). Refused from a lane, while the period is on or draining or `ratchet.json` is unreadable, unless the PR is from an `away/*` branch of this repository into the integration branch and is the PR of the project's last `ratchet.drained` for that branch, and the lane merge gate's rules hold: open, not a draft, at `<sha>`, every check success/skipped/neutral, at least one check succeeded (`PR #<n> has no successful check yet; wait for CI and run land again`; the same code as `lane merge`, but `ci = false` does not apply: CI gates the summary PR, so a PR with no checks is refused too), mergeable and not `BEHIND` (as there, only where branch protection requires up-to-date branches). Then `gh pr merge --merge` (a merge commit, not a squash: each item is already its own reviewed squash commit on the away branch) pinned with `--match-head-commit`, no `--admin`, the branch kept. If gh fails its error is printed and nothing else changes. Then the main checkout is fast-forwarded when clean and on the base, as `lane merge` does. Prints `landed PR #<n> <sha7> (<away branch>) into <integration> with a merge commit` |
| `bosun ratchet tick [--project P] [--digest-hour HH:MM]` | the watchdog a systemd user timer runs every 15 minutes (see "The ratchet", Tick): for each project whose ratchet is on or draining, restarts a gone coordinator (and an idle or blocked one recorded without `unattended`, see "The ratchet", No prompts), nudges an idle one with work pending or past the cycle's deadline under backoff, and comments on the summary PR once per new owner-notice state (retrying a failed post, or the wrap-up notice `drained` left pending). On the first tick at or after `--digest-hour` local time (default `08:00`) it also posts one fixed-wording daily digest comment per project per day (at most once a day, recorded before posting). Each project's tick has its own time limit (120 s, `TICK_PROJECT_TIMEOUT` in `src/bosun/ratchet.py`): past it that project fails with a warning and a timeout `ratchet.tick` event, and the projects after it are still ticked. Refused from a lane. Prints one line per project; exit 1 when it could not act for any |
| `bosun ratchet status [--project P] [--json]` | one line per project (the one here, else every registered one): `off`, `unreadable: …` (exit 1) or the state; `--json` is a list of `{project, phase, …ratchet.json}` |

- **Project:** `--project`, else the registered project whose main checkout holds the current directory
  (a lane's worktree counts as its project's).
- **Lane id:** the issue id without its tracker prefix (`bosun-hka.3` → `hka-3`), but whole when what
  follows the prefix is all digits (`bosun-556` → `bosun-556`, `BSN-3` → `bsn-3`), or `<key>-<issue>` when
  the id has no prefix. A taken id gets `-r1`, `-r2`… for a review role and `-2`, `-3`… otherwise.
- **Tier:** `--tier`, else the persona's `default_tier`.
- **Parent:** the lane calling the CLI: `$BOSUN_LANE` (a lane id) when set, else the orchestrator's
  optional `caller_address()` (Herdr: `$HC_TERMINAL_ID`, Orca: `$ORCA_TERMINAL_HANDLE`) matched against the
  project's coordinator and open lanes. Neither matches: the owner opened it, parent null; with a
  coordinator recorded, `lane open` warns, after the open, that the caller is not it and names `coordinator attach`. The
  coordinator is known by its terminal only, so a coordinator session resumed in another terminal is not
  it until `coordinator attach` moves the record there. A parent is gone when it is null or is neither the
  coordinator's address nor an open lane's of the project (the coordinator's previous terminal);
  `coordinator start` and `coordinator attach` make the coordinator the parent of every open lane on its
  orchestrator with a gone parent, in the lane record (an orchestrator's own parent, as Herdr's
  `--parent`, stays as spawned). A lane opened by another open lane keeps it. A lane whose open started
  before an attach looked gets the coordinator at the end of its open, when its caller is it by then, and prints `lane <id> reports to <coordinator> (attached meanwhile)` instead of the warning.
- **Folder trust:** the harness's optional `trust_problem(repo) → str?` says whether an agent started in
  the main checkout (and so in any worktree of it) would stop at a folder-trust prompt. The `claude`
  harness reads Claude Code's own config for that, read-only. bosun never accepts trust itself:
  `doctor` fails on it, and `lane open` and `coordinator start` warn before they spawn.
- **Brief and report:** the brief (`--brief`, or a minimal one) is copied to
  `<workspace>/.bosun/lanes/<lane>/brief.md` with `<report path>`, `<lane>`, `<branch>`, `<commit>` and
  `<base>` filled in (`none` when there is no branch or commit; the header phrase
  `branch <branch> from <base>` reads `commit <sha> from <base>` for a review lane and
  `no branch, base <base>` for a lane without a worktree) in plain text only: lines starting with `>`
  (and text lines right after one, until a blank line, list item, heading or fence), fenced code blocks
  and inline code spans (which may wrap, but not across list items) are left as written, so a brief can
  quote findings. When config gives the lane's role skills or tools (`[roles.<role>]`, the project's
  merged over the machine's), one line follows the filled `Report to: <report path>` line (or ends the
  brief when there is none): `Use these skills: a, b; tools: c.` (`Use these skills: a, b.` or
  `Use these tools: c.` when only one is set); with neither, nothing is added. For a lane without a worktree the workspace is the main checkout, whose
  `.bosun/lanes/` is ignored too; the report path is `<workspace>/.bosun/lanes/<lane>/report.md`. The
  lane's request carries the brief as that relative path, which the agent reads from its working directory.
- **Wait:** scans every open lane's `report.md` on this machine (a lane on another machine: see "Lanes on
  another machine", Report); one newer than the last seen sets the phase to `reported`
  and gives `lane.reported` with the parsed `## Result` lines in `data.result`. A local report is
  identified by what `lane.reported` carries, its parsed `## Result` lines: the record keeps their sha256
  (`report_digest`; the file's bytes when it has no result), and a newer file whose result is unchanged
  and that answers no message since the last taken report is not delivered again, however its prose
  outside `## Result` is rewritten or its mtime moves (opening another lane on the issue does neither);
  its mtime still becomes the record's `times.reported`, so later scans pass over it and status counts it
  as the report taken.
  A report whose `## Result` changed (a corrected head, say), or one written after a `lane send` (newer
  than it), is new and is delivered. Between scans it takes
  `Orchestrator.next_event` for this project's open lanes; events of a coordinator are dropped. When the
  waited projects use several orchestrators (their settings and the ones their open lanes were opened
  with, see "Per-project orchestrator"), each is asked in turn for an equal share of the 2 s slice, the
  one after the last that gave an event first, with no order across orchestrators beyond that. An
  adapter keeps what changed until it is asked within one `wait`; across `wait` processes only for a
  caller of its own kind (see "Per-project orchestrator", why a project never mixes them). One that fails
  (cannot be built, or its `next_event` raises) is warned about once and the others are still asked; the
  wait fails only when all of them fail. With one, it is as before. A
  `lane.reported` from the orchestrator (a turn ended) is dropped when the lane's report is current
  (newer than the last `lane send`) and already taken, so one report wakes `wait` once, also when two
  waits overlap: taking a report is a check and a write of the lane record under one lock
  (`StateStore.update_lane`, `flock` on POSIX), as is `lane send` recording `times.sent`, so neither
  loses the other's change. A state root on a mount without `flock` (ENOLCK, EOPNOTSUPP, ENOSYS) goes on unlocked, last writer wins. If a `lane send` lands while `wait` takes an orchestrator turn end, the turn end is still given, without `report` or `result`. Here and below, "the last `lane send`" means the last send or, when later, the last claim from the lane's inbox, or for a reader that queues the time its agent saw it (see "Delivered time and report freshness"). Known gap: "current" is only the report file's mtime against that time.
  A lane that writes the report for its earlier work after a `lane send`, and handles the message in a
  later turn, has that report counted as current, and a later silent stop of that lane is dropped (`wait`
  blocks until its timeout). A turn that ends
  with no current report still gives it, without `report` or `result`. A report counts as taken only
  after it was read; one that cannot be read is announced with an empty result. Each event it returns is
  appended to `events.jsonl`.
- **Status:** PRs come from `gh pr list --head <branch> --state all`, at most ~8 s per run, cached 60 s;
  a `gh` failure gives the cached value or null, never an error. `lane send` records its time in the lane
  record (`times.sent`); status reads each open lane's `report.md` and drops one that is not newer than it (or than the lane's last inbox claim). It also writes the lane record (`times.idle`, and `reported` back to `started` once the agent works again), only through the locked `update_lane`. A broken tracker gives `ready_count` 0 and an empty `ready`
  and a warning on stderr.

## The owner's queue

What the owner lines up before leaving. A queued item is a tracker issue the owner marked; bosun keeps no store
of its own and has no queue command.

- **Port:** optional `Tracker.queue() → Queue`: `ready` (in the order to work them), `in_progress` and `waiting`
  (queued and open, but blocked or deferred). A tracker without it has an empty queue.
- **Per item:** `Issue.metadata` (read only) carries `on_done`: `merge` or `stop-and-ask`. `merge` is the owner's
  yes to merge that item once the usual review and checks pass, and is set only on their word; a missing or unknown
  value is `stop-and-ask`.
- **Not lane work:** a queued epic or decision is shown, marked so, and holds nothing; the coordinator tells the
  owner.
- **Parked for the owner:** the coordinator removes the label and notes why on the issue, so it is not worked again.
- **Order:** priority, then dependencies. "Not before" and "after X" are the tracker's own deferral and dependency,
  not keys of bosun's.
- **beads:** the label `queued`; `bd update <id> --add-label queued --set-metadata on_done=merge`, `bd defer <id>
  --until <absolute time>`, `bd dep add <id> <X>`. `queue()` reads `bd ready --label queued` and the unclosed
  `bd list --label queued`. bd keeps a deferred issue `deferred` after its time has passed, so `queue()` counts
  such an item, with no open blocker and no deferred parent, as ready, and `claim` lifts the passed deferral
  (`bd undefer`) when bd refuses it for that status (an issue with another assignee is refused for that first, and
  left alone). A deferral without a time lasts until undeferred.
- **Who works it:** the coordinator, in order, under its usual rules. `status` shows it
  ([status-json.md](status-json.md)); the ratchet waits for it (below).

## The ratchet

Unattended improvement while the owner is away, per project, on its own `away/<YYYY-MM-DD>` branch that
only the owner lands (through the summary PR, which the coordinator lands on their typed yes for it).
Review of lane-control's ratchet and the plan: `docs/research/ratchet-port.md`. The state machine is `src/bosun/ratchet.py` (no git, no GitHub); the
commands are `bosun ratchet` (see The CLI).

- **Period:** `on` (cycles may start) → `draining` (`off`, or the first read after `--until` passed: the
  lazy end rule, written by whichever command reads it first; `bosun status` shows it without writing)
  → off (`drained`, which removes the file). Only the owner, or the coordinator on the owner's word,
  starts it; every write is refused from a lane, and a lane's `status` or `cycle` (no flags) shows the
  lazy end without writing it. A period at a cap (`--max-items` merges recorded, not counting dropped ones) stays
  `on` but starts nothing new and may be `drained` without `off`; `on --continue --max-items` with a
  higher cap, or `--max-items none` (no cap), resumes it.
- **Cycle:** `idle → scout → build → review → merge → idle`, plus `idle → build` (an owner-picked item, or the top of the scout's
  shortlist, see `scout.md`), `review → build` (a fix round; at most two review rounds, then park) and any phase →
  `idle` (the lane was dropped). A scout, or a build not after its own review, is a new lane: refused while
  draining or at a cap, and (checked by `cycle` on origin before it writes) while the away
  branch lacks commits of the integration branch: run `sync` first, unless a sync block is recorded for the integration head as it is now (that sync was just tried and failed:
  the cycle builds on the unsynced away branch); once main has moved past the blocked commit, `sync` is tried again first. A scout's pick (scout → build) is
  not held back: it builds on the away branch as it is, and the sync runs before the next cycle. It gets `lane_started` now and
  `deadline` now plus `--budget-min` (default 240). A fix round keeps both. `lane` is the scout's or builder's lane id; `reviewer` the current reviewer's.
- **`ratchet.json`** (`~/.local/state/bosun/<project>/ratchet.json`), written atomically under an
  exclusive `flock` on `.ratchet.json.lock` beside it (`StateStore.update_ratchet`), so two bosun
  processes never lose each other's change:
  `{v: 1, phase: "on"|"draining", period: {started, end (null: until off), ended}, caps: {max_items},
  owner: {focus, deny_paths}, git: {branch, integration, pr, start_sha, met},
  merges: [{pr, item, sha, issue?, checks?, paths?, at, dropped?: {revert, at, checks?}}],
  parks: [{item, pr, at}], queue_unreadable?: {at},
  syncs: [{from, sha, at}], blocked: null or {outcome: conflict|red, reason, from, at},
  reports: [{kind: "scouts-empty", at} or {kind: "parked-ask", issue}], cycle: {phase, item, lane,
  reviewer, pr, round, lane_started, budget_min, deadline, updated, last_outcome, blocked_item?: {item, lane, fix}},
  tick?: {last, sent: {start|nudge|deadline|blocked|unknown|unreachable: null or {count, next_at, about}},
  starts: [<ISO 8601 start time>], actions: [{kind, at}]},
  owner?: {sync, coord, wrap: {count, announced}, stall, pending: [{kind, text}], drained: null or {text},
  digest}}`.
  `stall` is the last cycle progress time already announced as stalled, or empty; it resets when that time changes.
  `dropped` marks a merge that `drop` reverted (`revert` is the revert commit's sha): it stays listed and no
  longer counts toward `--max-items`.
  `parks` holds one entry per parked close in the last 24 hours (older ones are dropped at the next parked
  close, as the digest reads no more) with the item title, PR (or null) and time, never findings; a file from
  before it reads as an empty list. `queue_unreadable` is the first time this period the owner's queue could
  not be read (then the ratchet held nothing and warned, once); the summary lists it under "Held back for the
  owner". `tick.actions` keeps the tick actions
  recorded in the last 24 hours (pruned as the tick writes), for the daily digest. `digest` is the local day
  (`YYYY-MM-DD`) a daily digest was last recorded for, or empty.
  `reports` holds only the coordinator-only state kind and, for a parked item, its bosun issue id: never
  agent-written text. A file from before it reads as an empty list. A `scouts-empty` report holds the next scout
  back only until a sync took in commits after its `at`, the integration branch's tip on origin differs from the
  sha the away branch last met (the recorded block's `from`, else `git.met`: set at `on` to the start commit's
  parent and moved by every sync, merged or already current; none in an older file; the tick fetches the tip
  only while the report holds, and an unreadable tip or `met` leaves the hold to time), or 24 hours; it never
  drains or wraps up the period (an entry without `at`, from an older file, holds nothing).
  Times are ISO 8601 with offset. A file that is not JSON, has another `v` or another shape is unreadable: it starts
  nothing, `status` says so, and `on` never overwrites it (it holds the record of what was merged).
- **Events** (`lane_id` null; `data.project` always): `ratchet.on` {branch, pr, end, max_items,
  continued}; `ratchet.off` {branch, reason: `off`|`end`}; `ratchet.cycle` for each step {phase, item,
  lane, reviewer, pr, round, deadline} and for each close {outcome: `merged`|`parked`, item, pr, rounds,
  lane, lane_minutes, sha or findings} (the ledger), and for each drop {outcome: `dropped`, branch, pr, item, sha,
  revert, issue, at} (no lane: the ledger skips it); `ratchet.drained` {branch, integration, pr, merged (not
  counting dropped items), items, started, max_items, merges (the period's merges as recorded: the record `drop`
  reads once `ratchet.json` is gone)}; `ratchet.sync` {outcome: `merged`|`current`|`conflict`|`red`, branch, integration, from, sha
  or reason}; `current` only when a sync clears a block (one with nothing to take in otherwise records
  nothing); `ratchet.tick` {action: `start`|`nudge`|`deadline`|`blocked`|`unknown`|`unreachable`, ok, reason,
  pending, count} for each action of the tick.
- **Priority.** The owner's work and open lanes come first. `ratchet cycle` refuses to start a new cycle while
  an item of the owner's queue (not an epic or decision) is ready or has an open lane. An item whose lane has
  reported, or that has the `waiting` label, waits on the owner and holds nothing (`drained` lists it in the
  summary PR); a queue that cannot be read warns and holds nothing. A running cycle's own steps are not held back, nor its returns after a recorded block: `cycle --phase
  idle --blocked` keeps the item and its lane in the cycle (`blocked_item`), and while that lane is open one fix
  item and the blocked item (`--phase build --lane <its lane>`) may start. A ratchet lane takes only a free lane
  slot (the lane-cap gate counts it like any lane) that no queued or waiting work of the owner's needs, at most
  one working ratchet builder at a time, never an issue that is claimed or has an open lane, and never one whose
  likely files overlap what an open lane changes. `lane open --ratchet` refuses the exact ones (an open lane for
  the issue, an issue not `open`); the free slot, the queue, one working ratchet builder (a blocked item's lane
  waits open beside its fix item's) and the file overlap are the coordinator's to check (`bosun-ratchet`): the
  scout's brief names each open lane's changed files, and the coordinator checks the pick against them before
  `--phase build`.
- **No prompts.** No ratchet agent waits at a permission prompt. A coordinator started while the period is
  on, draining or unreadable, and every `--ratchet` lane (and its restart), launch on the harness's optional
  `unattended()` copy, with lane policy on or off; ordinary lanes and a coordinator started with the ratchet
  off launch as before. For `claude` and `claude-team` that copy adds `permissions.denyInsteadOfPrompting`
  to the `--settings` it writes: a command that would ask becomes a refusal the agent routes around or
  reports. `opencode` has no such setting (its own permission config decides, and `ask` there still asks):
  bosun warns when it starts a ratchet agent on a harness without `unattended()`. The coordinator record
  keeps `unattended` (true, false, or null for a harness without it). The coordinator the owner typed
  `/ratchet on` into was started outside the period (false, or absent in an older record): the tick, finding
  it idle (its turn is over, so nothing is cut off) or blocked (stuck at a prompt: only that step is lost)
  and a start due at once (no backoff, no crash loop), stops it through its orchestrator, clears the record
  and emits `coordinator.stopped`, then starts it as gone, with the reason `coordinator <id> was started
  without the ratchet's no-prompt setting` (still one line per project); the new one picks the period up
  from `bosun ratchet status`. A stop that fails warns `<project>: could not stop coordinator <id> to start
  it with the ratchet's no-prompt setting (<error>); the next tick tries again`, keeps the record and starts
  nothing. A working one is left alone, and so is one recorded `unattended` true or null.
- **Sync** (`bosun ratchet sync`, between cycles: on, cycle idle; and `drained`, at wrap-up). When the away branch on origin lacks
  commits of the integration branch, bosun merges the integration tip into it lane-free, gated as the away
  merge is, but a real merge, not a squash (so ancestry shows what is taken): a `--no-ff` merge
  `away: sync <integration>` in a clean detached worktree, the project's
  checks run there (log `<state>/<project>/checks/sync.log`), then under the ratchet lock a compare-and-swap
  push to the away branch (refused if it moved: run it again; nothing recorded), an entry in `syncs`, and
  a refresh of the draft summary PR's body (a failure only warns). It lands only in the away branch and
  never counts toward `--max-items`. A conflict or a red check pushes
  nothing and records `blocked`, which keeps its notice and its summary line but holds no cycle back; the
  coordinator tries `sync` again before each cycle, and one that lands (or finds the away branch already
  has the integration branch, after the owner settled it there) clears it. bosun never resolves a
  conflict, and the coordinator never does by dropping either side; the owner learns of it from the notice.
  No checks named:
  refused, as for an away merge. Files written before this (no `syncs` or `blocked`) read as empty.
- **Away merge** (`bosun lane merge <lane> --head <sha>` for a lane opened with `--ratchet`). The gate is
  the project's own local checks, and GitHub CI only as the project's `away_ci` says (default `none`; see
  Checks): CI belongs to the integration branch and always gates the summary PR, which lands on the owner's
  yes. A local red the item did not cause is fixed by a later item on the away branch (bosun-7qc.7). One
  refusal line and exit 1, nothing merged (or, on a rerun of an item already
  pushed, `<sha12> is already on <branch> but not recorded; run the merge again or take it out of <branch>`:
  its scan, a check or the gate under the lock refused it), unless: the ratchet is on or
  draining (the running item still lands) with this lane's away branch; `--max-items` is not reached (a
  period at its cap is wrapped up: nothing more merges); the cycle is at `review` or `merge` with this
  lane as its build lane and an item; the project names its checks; the PR is open, not a draft, still at
  `<sha>` and into the away branch; `<sha>` merges cleanly onto the away branch's tip on origin and carries
  no commit of the integration branch that the away tip lacks (a squash would flatten it into the item, and a
  sync would bring it again: a ratchet lane merges the away branch, never the integration branch); no path
  the item changes (both sides of a rename) matches a `deny_paths` glob (fnmatch: `*` crosses `/`; a glob
  also denies what is under a folder it matches, ignoring a leading `./` or `/` and a trailing `/`, and
  `**/` also matches no folder);
  nothing it would publish holds a secret or a private name (below); and every check passes. bosun runs
  the checks itself, in a clean detached worktree of that very commit (the
  reviewed head squashed onto the away tip as one single-parent commit `away: <item>` (whatever the project's
  `merge` says: Drop reverts an item as its one single-parent commit, the trial and `ratchet checks` match on that
  commit's tree, and the summary lists each item as one commit), its body
  `Pull request #<n> (lane <lane>, head <sha>)` and then the message of each commit it squashes, oldest
  first, committed with `--no-verify`: the lane's commits passed the project's hooks, and the checks are the
  gate here; a sync stays a real merge, so `lacks` counts by ancestry; a squash whose tree equals the tip's
  is refused, `changes nothing on the away branch`), each an
  argv without a shell, in order, each with the project's timeout (the check and what it started are
  killed past it); their output goes to `<state>/<project>/checks/<lane>.log`, which a refusal names.
  Only with `reuse_checks = true` in the project file (off by default: the record is plain JSON in bosun's
  state folder, which a lane could write, and it matches the tree, not the commit, so a check that reads the
  commit's message or history could pass on the trial and fail on the real squash), the merge does not run
  them again when the cycle's `checked` record (written by `bosun ratchet checks`) passed on exactly this squash commit's tree, onto exactly this away tip, with the very list,
  profile and timeout that gate it now: it prints `checks: reused from <time>; ...` and records those results,
  each with `reused` (the record's time). Anything else, a red or partial record included, runs them.
  Then, under the ratchet lock, it reads the state again (another coordinator may have taken the last
  slot meanwhile), pushes that squash commit to the away branch as a compare-and-swap on the tip it was built on
  (`--force-with-lease=<branch>:<tip>`; the commit descends from that tip, so it is still a fast-forward):
  refused if the branch moved, forward or back (run it again) and records it: the cycle goes to `merge` and closes as `merged` with the squash
  commit's sha, counted in `merges` (a `ratchet.cycle` close event). A run that died after its push and
  before that write (bosun-7qc.62) is safe to run again: when the away tip's message carries this lane's and
  head's `Pull request #<n> (lane <lane>, head <sha>)` line, the merge takes that commit (onto its parent)
  instead of making a new one, runs the checks on it, pushes nothing and, under the lock, records it only
  while origin's away branch still has it (else `<sha12> is no longer on <branch>; run the merge again`). If
  that commit is in the away branch's first-parent history below a later commit, the merge refuses and names
  it (`its squash commit <sha12> is already on <branch> but not recorded, below a later commit`).
  Then, after the write and in a second hold of the lock, it refreshes the draft summary PR's body (opening
  it and recording `git.pr` if none is recorded; a failure only warns, even when that hold itself refuses,
  `could not refresh the summary PR (...)`), so a death in its `gh` calls loses nothing recorded, and the PR
  and the lane still close. A run that died after the write (bosun-7qc.70) is also safe to run again: when
  the gate refuses and origin's away branch has this lane's and head's squash commit, recorded in `merges`
  (or the period's record is gone: wrapped up meanwhile), the merge exits 0 and only closes what was left
  open: `<lane> PR #<n> <sha7> is already merged into <branch> as <sha7> (items <i>/<n>); closed what was
  left open` (`is already on <branch> as <sha7> (the ratchet is off)` when the record is gone; a lane branch
  already deleted is not retried). GitHub does not see the item PR as merged, so bosun
  closes it (`gh pr close --comment`) with a note naming the squash commit (a failure only warns: close it
  by hand). It deletes the lane's branch on origin, emits
  `lane.merged` {pr, sha, merge, target} and runs the close pipeline. CI on the PR is read and shown, never
  required. Not yet: the entry headings and the review-comment proof (bosun-7qc.9).
- **Secret and private-name scans** (`src/bosun/scan.py`; the away branch and its summary PR may be public).
  Before the checks run, an away merge scans what the item would publish: every line it adds against the
  away branch's tip (`git diff --no-renames`, so a renamed file's lines all count at its new path; binary
  files and deletions add none) and the paths it adds, which is the squash commit's diff; the squash
  commit's message, through its parts: the item title and the message of each commit it squashes (the
  reviewed head's commits not on the away tip, each scanned and named on its own); and the item PR's body. `drained`
  scans its `--summary-file` before it changes anything. Text already on the away branch is not scanned
  again. The secret scan is lessons' private-data scan (see Lessons: home paths, private IPs, tokens,
  private key blocks), on every project. The names scan looks for this machine's user name, its host name
  (and the host's first label) and every other registered project's name, as whole words in any case
  (names under three characters and generic ones such as `root`, `localhost` or `runner` are left out); it
  runs unless gh reads the repo's visibility (once per merge or wrap-up) as `PRIVATE` or `INTERNAL`, so an
  unreadable visibility scans (fail closed). A hit refuses like any away-merge refusal (exit 1, nothing
  merged or changed, the cycle as it was): one line, then one line per hit (at most 40, then how many
  more) naming the kind and where (`<file>, line <n>`, `the commit message of <sha12>, line <n>`, `the item
  title`, `the PR body, line <n>`, `the summary, line <n>`), never the value; a file whose own path holds a
  hit is not named. A scan is no proof.
- **Push scan** (a ratchet lane's own pushes). A lane pushes its branch, and opens its PR, long before the
  away merge scans: a ratchet lane's pushes are scanned on this machine before they reach the Git host.
  `lane open --ratchet` wraps the workspace provider (`PushScanPlacer`): after the worktree is made, it
  writes a hooks folder `bosun-hooks` into the worktree's own git dir (`git rev-parse --git-dir`, outside
  the working tree, so `git clean` never removes it; `git worktree remove` does) and sets it as
  `core.hooksPath` in that worktree's own config (`git config --worktree`, turning on
  `extensions.worktreeConfig` in the shared config if it is off; refused, and the worktree removed, when the
  shared config sets `core.worktree` or `core.bare = true`, which that extension would apply to every
  worktree). Its `pre-push` runs `bosun ratchet push-scan` (this checkout's launcher by the same Python,
  else `bosun` on PATH), then the project's own `pre-push`; it also hands on each other hook the project
  had, at lane open, in the hooks folder the worktree used before (one added later does not run in the
  lane). The project's hooks, the main checkout and other worktrees are untouched; the worktree's config
  goes with the worktree, while `extensions.worktreeConfig` stays on in the shared config. Needs git 2.31
  or newer (`--path-format`). The scan is the away merge's, on every commit the push carries that no
  remote-tracking branch has yet (already pushed ones were scanned when pushed), each on its own, since a
  push publishes the whole history and not only the branch's end state: the lines and paths it adds
  against its parent (a merge: only what it adds against every parent, so text a merged-in away branch
  already holds is not scanned again), and its message. A hit refuses the push (exit 1 from the hook,
  nothing pushed) with the same lines, each followed by `(commit <sha12>)`; the lane fixes it by
  rewriting the unpushed commits so none holds the text (`git commit --amend`, or `git rebase -i` to edit
  or drop an earlier one): a new commit on top would still push the one that holds it. There is no bypass flag; git's own `--no-verify` skips
  every pre-push hook, so the away merge's scan stays the gate. The PR's title and body are written by the
  lane's own `gh pr create`, after the push and outside git: nothing scans them before they are published,
  and the away merge scans the body later. Only ratchet lanes get it: an ordinary lane's pushes are not
  scanned (the same placer on `lane open` without `--ratchet`, measured against its base, would do it),
  and a lane on another machine would need the hooks written and the config set there through the
  orchestrator's `write_file` and `run_command`, so `--ratchet` refuses `--machine`.
- **Draft summary PR.** Opened at `on` (or by the next sync, away merge or `drained` if `gh` could
  not), titled `away: <date> (<project>)`, as a draft. Its body is a fixed intro outside the markers plus
  two generated regions: the coordinator's summary (`away-summary`, at wrap-up, at most 8000 characters,
  shortened to fit) and the merged-items list (`away-items`: `items <n>/<max>` and one line per merge with
  its title, PR, squash commit sha, issue when known and `shares files with #<pr>` naming the earlier items of the period that changed a file it changes (from each merge's recorded `paths`, the sorted paths the squash commit changes; a merge recorded without them never flags); a dropped item's line ends `dropped: reverted as <sha12>` and names instead the later items, not dropped, that share its files (`shares files with #<pr> after it`); `items <n>` counts the items not dropped; shortened to fit a 60000-character body, keeping the newest
  items; at `drained`, the region also ends with `## Held back for the owner`: the queued items that waited on
  the owner (lane reported or `waiting` label; at most 20 shown), read from the queue then, and a line `The owner's queue could not be read at <time>` when it could not be read during the period). Each region is wrapped in `<!-- bosun:<name> digest=<sha256> -->` and
  `<!-- /bosun:<name> -->` markers; the digest is of the exact content bosun last wrote. Every away merge
  and sync refreshes the regions under the ratchet lock: a region is rewritten only when its digest still
  matches, so a human edit inside it is left alone and warns, and text outside the markers is never
  touched. Body writes use REST `PATCH` through `gh api --method PATCH repos/{owner}/{repo}/pulls/<n>` and
  fall back to `gh pr edit --body`. A failed refresh only warns: it never blocks or undoes a merge or sync,
  and the next merge or `drained` catches up. `drained` writes the summary and items through the same
  region logic, marks the PR ready, and fails as before if the body cannot be written or read. A body
  from before the generated regions existed keeps its old static list above the added regions; delete
  that old list by hand. It stays a draft while the ratchet runs (`drained` readies it); no agent merges
  or closes it.
- **Checks** are named in `.bosun/project.toml`, project only: `checks = ["python3 -m unittest", ...]`,
  each a command line split into words as a POSIX shell would (shlex), never run through one, and
  `checks_timeout` (seconds per check, default 1800). An optional `away_checks` (same form, never empty) is
  what an item's away merge and a drop run instead of `checks`; every sync and the summary PR's CI keep the
  full `checks`, and each recorded check result carries `profile` (`away_checks` or `checks`). `checks` unset: every away merge is refused, saying to set it.
  `away_ci` (project only; `none`, `delta` or `full`, default `none`) gates an item's away merge on its PR's
  CI (gh's `statusCheckRollup`), before bosun's own checks, which still run: `none` shows it only; `full` and
  `delta` refuse a pending check, a PR with no CI (naming the docs/ratchet.md CI-cost section), a PR whose
  checks are all skipped or neutral (`no successful check yet`; with `delta` a red shared with the tip still
  counts as CI that ran) and a check the away tip's commit runs that the PR lacks; `full` refuses any check not green (success, skipped and neutral
  are green); `delta` refuses a red one unless the same check is red on the away tip. A check is its Actions
  workflow's name and its name (a status: its context); red on the tip is a check run completed as failure or
  timed out, or a status failure or error, read with `gh api repos/{owner}/{repo}/commits/<tip>/check-runs`,
  `.../status` and `actions/runs?head_sha=<tip>` (for the workflow names); what gh cannot read is absent, and
  so is an Actions check whose workflow it cannot name (that never matches an item check by name alone). A
  rerun that finds its squash commit already pushed at the tip does not gate again. The summary PR's CI still
  gates `land`.
  The list comes from the main checkout, so an item cannot change it, but each check runs in the merged
  tree: the item's own test files, check scripts and modules. An item that weakens or deletes tests, or
  shadows what a check runs, can make the checks pass. The review lane and the owner's `deny_paths` are
  what guard the tests; bosun adds no test-path refusal of its own.
- **Wrap-up and landing.** `drained` leaves the summary PR ready: synced, the summary in its body, out of
  draft, its head, CI and mergeability printed. The body write goes through the generated regions, REST
  `PATCH` through `gh api` first and `gh pr edit` as fallback. The coordinator gives the owner that line and
  runs `ratchet land --pr <n> --head <sha>` only on the owner's typed yes for that PR; a standing yes never
  covers it. No agent closes it. An item the owner does not want is dropped before landing with `ratchet drop`
  (below), which prints the new head, CI and mergeability line after the wrap-up; the head has moved, so the
  owner's yes is for that new head.
- **Drop** (`bosun ratchet drop <item>`, bosun-7qc.52; the owner's call, run by the coordinator or by them). It
  reverts the item's squash commit on the away branch in a clean detached worktree (`git revert --no-commit`
  onto the away tip on origin, then one commit `away: drop <item>` whose body holds git's own `This reverts
  commit <sha>` line, committed with `--no-verify`), runs the project's checks there (log
  `<state>/<project>/checks/drop.log`), and pushes it as the away merge does: a compare-and-swap on the tip it
  was built on, under the ratchet lock. A conflict is refused, naming the later items, not dropped, whose
  recorded `paths` share a file with it (or saying none records one), and changes nothing; a red check, a
  revert that changes nothing, or a squash commit not on the away branch pushes nothing. During a period the
  drop is recorded in the same hold of the lock (`dropped` on its merge, a `ratchet.cycle` event with outcome
  `dropped`): the item stays listed, marked, and frees its `--max-items` slot (a period at its cap may start
  cycles again). After `drained` the record is the `ratchet.drained` event's `merges` with each later drop
  event of that branch applied; a drop then needs the summary PR open (`gh pr view --json state`), pushes
  under the lock only while no new period has started, and records its event after the push. Then, best effort
  (each failure only warns), it refreshes the summary PR's items region (after the wrap-up with the queue's
  held-back items read again), reopens the item's issue when the tracker says it is closed (`release`, then a
  comment naming the revert), and, after the wrap-up, prints the summary PR line. A run that died is safe to
  run again: an item already recorded dropped only finishes the refresh and the reopening; a revert of its
  squash commit already in the away branch's first-parent history (a run that died after its push, or the
  owner's own `git revert` pushed by hand) is recorded without a second revert, and without running the checks
  again. When later items share its files, even a clean drop warns: they may lean on it.
- **Tick** (`bosun ratchet tick [--project P] [--digest-hour HH:MM]`, the watchdog; `src/bosun/ratchet.py` decides, the CLI acts).
  A systemd user timer runs it every 15 minutes over every registered project, so a crash, a reboot or a
  lost wake costs at most one tick plus backoff. Off: nothing. Unreadable: nothing, exit 1. Each project's
  tick runs under its own time limit (`TICK_PROJECT_TIMEOUT`, 120 s, through `SIGALRM`): a hung
  orchestrator, `gh` call or other wait stops only that project, with the fixed warning
  `<project>: the tick timed out after 120s`, a `ratchet.tick` event (`action` `timeout`, `ok` false,
  `reason` that fixed line) and exit 1, and the projects after it are still ticked. The alarm is held
  only between a coordinator's spawn and the record of its terminal (a flag, not a signal mask, so no
  child inherits a blocked signal), so a pending timeout fires after the record and the next tick cannot
  start a second coordinator; every other wait of a start is under the limit. A spawn that never returns
  is left to the service's backstop, sized for up to ~30 projects (30 × 120 s = 1 h). A stopped call ends its direct child only, not grandchildren it started. The ratchet
  lock is released and any state already written stands. Otherwise,
  under the ratchet lock, it applies the lazy end rule (writing the drain and its `ratchet.off`), decides
  and writes the `tick` field before it acts, so a crash never repeats an action; then it acts, with one
  `ratchet.tick` event per action. The coordinator is what the orchestrator says (invariant 8):
  - **gone** (no record, `exited`, or not listed by an orchestrator that answered; or idle or blocked and recorded
    without `unattended`, which the tick stops first, see "No prompts"): `bosun coordinator
    start <project>` at its recorded tier, then the message `bosun ratchet tick started you: <why>.
    Pending: <…>. Read bosun ratchet status and follow bosun-ratchet.` Never beside a live one: a start
    holds the project's coordinator lock (`.coordinator.json.lock`) across its live check, spawn and record,
    so a tick and the owner's start at once make one coordinator. The crash-loop breaker counts starts in
    a rolling six-hour window (each recorded in `tick.starts` before the start acts): past three starts in
    that window it starts nothing more, queues one `coordinator keeps dying` owner notice, and exits 1. A
    start that holds for a full window leaves the window and resets the count; a coordinator seen alive
    clears only the start backoff, not this count.
  - **unreachable** (the orchestrator cannot be listed): nothing started, nothing sent, exit 1.
  - **working:** left alone. **blocked** (at a prompt), or **unknown** (listed, status not known: alive)
    with work pending: never started again, never typed to; exit 1.
  - **idle or done** with work pending, or a running cycle past its `deadline`: one message naming it all,
    ending `Read bosun ratchet status and follow bosun-ratchet.`
  Work pending: an open lane's report not answered yet (`blocked` too: the coordinator answers it or parks the
  item), a lane that exited without one, messages in the coordinator's inbox, a draining period whose cycle
  is idle, and an idle on period at its `--max-items` cap (each: wrap up; or, with a sync block
  recorded, run `drained` again, which syncs first), an idle cycle a new one may follow (on, below its caps,
  the owner's queue not holding it back, and no `scouts-empty` report still holding, as under `reports` above;
  `on --continue --focus` with a new focus drops that report; with a sync block recorded the line says to run
  `sync` again first), and a running cycle none of whose
  lanes is open (a running lane at work is not pending, draining or not; one with no lane recorded, as after a
  gate deferred `lane open`, says to open it again, and its deadline parks it in the end). Backoff per kind (`start`,
  `nudge`, `deadline`, `blocked`, `unknown`, `unreachable`): 45, then 90, then 180 minutes between
  repeats. Each record keeps what it is `about` (the pending lines' hash, the deadline); the backoff starts
  again from 45 only when that changes or goes (a start's when the coordinator is seen alive), never
  because the coordinator worked in between. Exit 1 when it could not act: unreadable, unreachable,
  blocked or unknown with work pending, gone and waiting out its start backoff, the crash-loop breaker
  holding a start, a start or send that failed, a project's tick timing out, or a notice or digest comment
  it could not post.
  - **Daily digest on the summary PR.** On the first tick at or after `--digest-hour` local time (default
    `08:00`) each local day, the tick queues and posts one fixed-wording comment on the period's draft summary
    PR. Its text is `bosun ratchet digest: last 24h: N merged, N parked, N syncs, N nudges sent, N starts
    sent; checks took Ns; phase <phase> (cycle <phase>); next deadline <time>; items <n>/<max>; PR #<n>; at <time>.` All
    values come from bosun's own fields: merges, parks and syncs whose recorded `at` lies in the last 24 hours;
    tick actions (`nudge` and `deadline` counted as nudges, `start` as starts) in `tick.actions` in the last 24
    hours; the cycle phase; the earliest of the running cycle's deadline and the period's end (`none` when
    neither is set); the item counts, PR and time. No item text, findings or other agent-written text is
    used. The local day is recorded in `tick.owner.digest` under the ratchet lock before the comment is
    queued on the same pending path as the notices, so a second tick that day queues nothing and the next
    day's first tick after the hour does; a failed post stays pending and is retried later that day without
    queuing a second digest. A digest still unposted when the next one is queued (an outage) is replaced by
    it, so only the newest posts when posting works again.
  - **Owner notice on the summary PR.** The tick comments on the period's draft summary PR once for each
    new state it sees that stops the ratchet or needs the owner: a sync block recorded; a coordinator the
    tick cannot start or reach (`blocked`, `unknown`, a failed start, the orchestrator unreachable), once
    the tick has failed; a coordinator it stopped starting because it keeps dying (three starts in the
    rolling six-hour window); a period that is draining or at its cap with an idle cycle the coordinator has not
    wrapped up for two ticks running; a period still on with no `ratchet.cycle` step or close for 12 hours
    (one notice per stall, wording `no progress since <time>; N nudges sent`, where N counts the tick's nudge
    and deadline actions); and the period wrapped up (`drained` ran). The coordinator also
    records two states the tick cannot see, with `bosun ratchet cycle` itself: both scout passes came up
    empty (`--phase idle --scouts-empty`) and an item parked with a question for the owner (`--close parked
    ... --ask <issue>`). Each record holds only that kind and, for a parked item, its bosun issue id (one
    validated token; never the findings or other agent-written text), written in `reports` under the lock,
    and queues fixed `OWNER_WORDING` text on the same pending path, posted once (the same state again is no
    new record) and retried by a later tick if the post fails. One comment per new state, nothing while
    nothing changed; recovery from a coordinator state gets one short `running again` comment. The comment
    text is fixed wording filled only from bosun's own fields (phase, state kind, PR and item counts, issue
    id, times), never from lane- or agent-written text, so there is nothing to scan. What was announced is
    recorded under the ratchet lock in `tick.owner` before posting, as the nudges are; a sync block is one
    state per outcome and integration head, so `sync` failing the same way again posts nothing. Each
    pending notice is posted and removed in one hold of the ratchet lock, so two runners (a manual tick
    beside the timer's, or `drained` beside a tick) never both post it. A crash between a post and its
    removal leaves it pending: it errs toward posting that one notice twice, never toward losing it. A
    failed post stays pending, is retried on a later tick and makes the tick exit 1; `cycle` recording one
    of the coordinator's states tries to post it at once and exits 1 with a warning if that post fails. The
    cycle state and record stand, so the tick retries the notice. `drained` records and posts its wrap-up
    notice before removing `ratchet.json`, draining a period still on at its cap as it records it; if that
    post fails the period stays draining (so `on --continue` refuses it) with the PR ready, and the next
    tick retries it and finishes the wrap-up.
  Install, once per machine (on a box add `loginctl enable-linger`, so it runs without a login):
  `mkdir -p ~/.config/systemd/user && cp contrib/systemd/bosun-ratchet-tick.* ~/.config/systemd/user/ &&
  systemctl --user daemon-reload && systemctl --user enable --now bosun-ratchet-tick.timer`. The service
  runs `~/.local/bin/bosun` (where `bosun install` links it) with a login-like `PATH`; change either with
  `systemctl --user edit bosun-ratchet-tick.service`. It sets `TimeoutStartSec=1h`, a finite backstop
  above the per-project limits: a hang the per-project alarm cannot end (such as a coordinator start that
  never returns) would otherwise keep the oneshot service activating and the timer from starting a new
  run. When it trips, systemd kills the whole service cgroup, which also reaps any orphaned grandchildren
  of an interrupted call, and the next timer run starts afresh.

## Events

`lane.requested`, `lane.deferred`, `lane.denied`, `lane.started`, `lane.reported`, `lane.asked`,
`lane.stuck`, `lane.exited`, `lane.merged`, `lane.closed`, `coordinator.started`, `coordinator.stopped`,
`ratchet.on`, `ratchet.cycle`, `ratchet.off`, `ratchet.drained`, `ratchet.sync`, `ratchet.tick`.

`coordinator.started` has `attached: true` when `coordinator attach` moved the record rather than
bosun starting an agent (see the command).

`lane.started` says what ran the lane: `role`, `tier`, `model` (the `harness:model` that ran it: the
owner's `--model` override when one was given, else the tier's, as `Ports.model` gives it; left out when
the caller gives none) and `persona_sha` (sha1 of the persona text it was launched with); `restarted: true` when `lane restart`
started it again (see "Restart"). Fields of an
event are only added; a reader ignores the ones it does not know.

**The ledger** (hook `ledger`) writes one line per `lane.merged` and `lane.closed` to
`~/.local/state/bosun/<project>/ledger.jsonl`. To the event's data it adds those four fields, read from
the lane's `lane.started` in the event log (so a persona or tier edited since does not change them), and
`review_rounds`, the highest round a `ratchet.cycle` recorded for the lane. What it does not know it
leaves out: a lane outside the ratchet has no `review_rounds`.

## The Herdr adapter

`adapters/herdr/`:

- **orchestrator.py**: `spawn` runs `hc run --bg --name <derived name> --cwd <ws> --label …` with the persona
  template when one is installed. The terminal name is derived from the project and the lane id to fit what the
  orchestrator accepts; the lane id itself stays in the `bosun.lane` label (the naming rule and template
  pruning: `adapters/herdr/README.md`). The pipeline installs the
  persona after the wrappers ran (so `command` is the final argv, launched without the persona) and sets
  `spec.template`; the task goes to `hc run` as the first message, never wait-then-send. Env is refused on a
  template launch (a template is shared by identical launches and carries no env), so a wrapper that sets env
  needs an orchestrator without `persona_templates`. When the coordinator itself runs in an hc terminal
  (`$HC_TERMINAL_ID`), its lanes become its children, so Herdr nests them and reports to it.
  `next_event` is `hc wait --children any`; `send` is `hc send`; `list` is `hc ls --json` filtered on
  `bosun.*` labels. A plain launch (no template) waits and then sends the task. If either step fails, for
  example as `blocked` because the agent is at a prompt, `spawn` still returns the handle and
  `undelivered(handle)` gives the reason.
- **Parents on Herdr:** a lane opened by a coordinator runs with `--parent <coordinator> --outlive-parent`
  (it nests under the coordinator but survives its restarts). A terminal without a parent (the coordinator, or
  a lane opened by hand) runs with `--no-parent`, so it never ends with the shell that ran `bosun`, and gets
  the labels `herdr.space=bosun-<project>` and `herdr.tab=<project>.<lane>`, which Herdr adopts as a space and tab.
- **mods/bosun-sidebar**: a sidebar showing projects → coordinator → lanes → each lane's reviewers, nested.
  Each row shows live status (working, blocked, done, idle), issue, the lane's model label (`bosun.model`; its
  tier in the tooltip, and the tier itself for a lane from before the label), branch and PR state. Each project
  shows its count of workable ready issues (a fold-out list, each opening `bd show`) and a ratchet badge. Clicking focuses the terminal; right-clicking a lane row opens a menu (peek, open, show the report, open the PR, copy the branch or lane id);
  a lane with a parent starts without a pane, so the first click labels it as above, which gives it a pane,
  then focuses it. A lane's PR badge (or its report mark, on a lane with no PR) opens a dialog with the
  `doc` status names (report.md, else brief.md) as text, with an "Open PR" link (a GitHub pull request URL, on click). Data: `agents()`
  and `terminals()` (labels, parent) for live state, plus `bosun status --json` (shape:
  `docs/status-json.md`) for PRs, the queue and the ratchet, refreshed with `watchFolder` on the state
  directory. Without the CLI it shows the live lanes from their labels.
- **layouts/bosun.json**: a clone of Herdr's `main` with the sidebar in place of the agents block
  (Spaces stays). Install and tests: `adapters/herdr/README.md`.

## Not in the core (on purpose)

Budget accounting, machine load caps, sandboxing, SSH boxes, other harnesses, lessons stores and
notifications are all extensions behind the ports above. They come in when there is a real need, not to
match lane-control. `docs/scope.md` lists what is in and out.

### Tools in contrib

`contrib/` holds things that work beside bosun and that the core never calls:

- `contrib/systemd/`: the timer that runs `bosun ratchet tick` (see "The ratchet").
- `contrib/heavy/heavy`: machine-wide slots for heavy jobs (builds, full test suites, CI jobs), with a memory
  cap, named locks and a time limit, for any caller. Its slots come from the active profile of `machine.toml`
  (see "The machine profiles"), read by its own copy of the rules. Its contract is `contrib/heavy/README.md`.
