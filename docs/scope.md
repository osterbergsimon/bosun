# Scope

What bosun does now, what it will do, and what it leaves to extensions or drops. An item moves between
lists only with an issue that says why.

## In the core (v0)

- **Coordinator:** one per project. Plans from the tracker, writes briefs, opens and reviews lanes, merges
  on the owner's word, raises decisions to the owner (batched, each with a recommendation).
- **Owner's queue:** tracker issues the owner marked (beads label `queued`), each with `on_done` merge or
  stop-and-ask; shown by `bosun status` and `/lanes`, worked in order by the coordinator. No store or command of
  its own.
- **Lanes:** one issue → one branch, one worktree, one PR, one worker on a tier. Roles: `builder`,
  `frontend-builder`, `reviewer`, `design-reviewer`, `team-lead`
  (a builder that splits one issue across teammates; see [how it works](how-it-works.md#team-lanes)),
  `debugger` and `scout`.
- **Role kits:** `[roles.<role>]` in config names the skills and tools a role's brief tells it to use
  (machine-wide, a project overrides); `bosun doctor` names configured skills it cannot find.
- **Brief and report contract:** a fixed template in each direction.
- **Tiers:** `swift`, `standard`, `deep` and `top`, mapped per project to harness:model, or `none`; plus the
  opt-in `team` tier for team lanes (`none` until a project maps it; see
  [architecture](architecture.md#personas-and-skills)).
- **Review:** a fresh reviewer lane per round. Findings are tagged blocker/major/minor/nit, and after two
  rounds the coordinator settles it or escalates.
- **Merge gate:** pinned to the head SHA; checks green; the issue is closed in the same step. A ratchet
  item merges into its away branch on the project's own local checks, which bosun runs itself; GitHub CI
  is shown, not required.
- **Ratchet:** `bosun ratchet on|off|status|cycle|drained|sync|land|tick|push-scan` (`land` merges the summary PR on the owner's typed yes), one `away/<date>` branch per project, a scout →
  build → review → merge cycle, caps (`--max-items`, `--until`), a draft summary PR, and a drain on off, and the
  away merge: `lane open --ratchet` and `lane merge` into the away branch as `away: <item>`, gated on local
  checks, counted under the lock. It runs beside ordinary work: the owner's work and open lanes first (no new
  cycle while a queued item of lane work is ready or in a lane), one ratchet builder in a free slot, and `bosun
  ratchet sync` keeps the away branch up with the integration branch between cycles (gated on the same checks,
  not an item, refused on a conflict). `bosun ratchet tick`, run every 15 minutes by a systemd user timer
  (`contrib/systemd/`), is its watchdog: it restarts a project's coordinator when it is gone and nudges one
  that sits idle with work pending or past the cycle's deadline, with backoff; it replaces the night manager.
- **Decide vs ask** and the "Standing yes" list ([tenets](tenets.md#the-owner-and-the-coordinator)).
- **Ports:** Tracker, Gate, Workspace, Harness, Wrapper, Orchestrator, Hook and Lessons
  (`docs/architecture.md`).
- **Lanes on another machine:** `bosun lane open --machine <name>` on a machine that opted in; the
  built-in remote worktree (a clone of origin there) reaches it through the orchestrator.
- **Per-project orchestrator:** a project may choose its own orchestrator and workspace; open lanes keep theirs.
- **Built-ins:** beads tracker, `git-worktree` workspace, `claude`, `claude-team` and `opencode` harnesses,
  `remote-worktree` workspace (a lane's clone on another machine), `clean-checkout` and `lane-cap` gates,
  `ledger` hook, `headless` orchestrator (tests).
- **Orca adapter and box kit:** orchestrator over `orca-ide` (`adapters/orca/`), and standalone boxes, a
  container image that carries a coordinator and its lanes (`adapters/orca/box/`;
  [how it works](how-it-works.md#a-standalone-box)).
- **Herdr adapter:** orchestrator over `hc`, persona templates, and the nested sidebar mod with a layout.
- **Lessons:** `bosun lessons search|read|add`, each project its own store (set per project, off when
  unset); coordinators write, lanes never; `add` refuses private data. The `basic-memory` extension is the
  first store.
- **Skills:** `/coordinator`, `/lanes` and `/ratchet` for the owner; `bosun-lanes` and `bosun-ratchet`
  for agents.

## Next, as extensions (when needed)

- **sandbox:** a Wrapper (srt, bubblewrap or containers); the first proof that the ports hold.
- **budget:** built as `extensions/budget/`: a Gate over a usage feed (weekly ceiling, two steps) and the
  `bosun-budget` line. Next: telling running lanes to stop.
- **machine room:** a Gate (load, memory, CPU and disk before a launch).
- **lessons across projects:** a machine coordinator with its own store, and coordinators reading each
  other's stores. A store is already addressed by its project (`--project`).
- **codex, pi:** Harnesses.
- **exec bridge:** ports implemented by any executable speaking JSON.

## Optional addons

Things a person can add to their own setup, outside bosun's default install
([tenets](tenets.md#the-core)).

- **better-alerts** (Herdr mod from munza/herdr-mods): desktop notifications when a lane is blocked or
  done. Needs `notify-send` and a notification daemon. Evaluated as safe; tracked in
  bosun-hka.7.

## Out (dropped from lane-control)

- The machine coordinator as a separate persona. Revisit only if several projects need splitting a budget
  by judgment rather than by caps.
- Coordinator liveness detection by process tree, person-only command gates, relay, broker and
  `lane-wait`. The orchestrator's parent/child events replace them.
- Generated per-project settings files, `AGENTS.lane-control.md` sections and project additions. A
  project has one `.bosun/project.toml` and its own AGENTS.md, which holds its project facts, per-role
  additions (under a heading per role) and path routing.
- Compatibility names, old-path symlinks and the versioned install tree. `bosun install` symlinks the
  skills and puts the CLI on PATH.
- The lane ledger's promotion and demotion rules, until data shows they're needed.

## Not bosun's job

CI, hosting, human review of risky changes, and choosing models for you.
