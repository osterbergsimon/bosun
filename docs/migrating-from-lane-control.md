# Moving a project from lane-control to bosun

This guide moves one project from [lane-control](https://github.com/osterbergsimon/lane-control) to
bosun, then, once no project uses lane-control, removes lane-control from the machine. The two can run
side by side: other projects stay on lane-control while one moves.

Run commands in the project's main checkout unless a step says otherwise. Examples use `orchard` as
the project, `ORC` as its key, and `<project>`, `<KEY>` and `<main checkout>` as placeholders. A
"check" proves the step worked; an "undo" says how to put the step back.

## Part 1: Move one project

### 1. Pick a quiet project and run both side by side

**Do:** Choose a project with no running lanes and few open issues, such as `orchard`. Install bosun as
[INSTALL.md](../INSTALL.md) says; it writes bosun's own config and leaves lane-control alone. Keep the
other projects on lane-control for now.

**Check:** `bosun doctor` names no missing `git` or `bd`. `bosun project list` does not include
`orchard` yet, and `lane-control project status <other>` still shows the other projects.

**Undo:** Nothing has changed yet. Stop here if you decide not to move.

### 2. Freeze lane-control for the project

**Do:** Finish or park any lane still running for the project from its lane-control coordinator.
lane-control refuses to stop a project while a lane or reviewer runs. Then stop its coordinator:

```sh
lane-control project stop <project>
```

**Check:** No terminal titled `<project> coordinator` and no lane or reviewer worker of the project runs
in Orca. `lane-control coordinator status <project>` does not say it is running.

**Undo:** `lane-control project start <project>` resumes the old coordinator from the project's
lane-control files, which are not removed yet.

### 3. Clear claims

**Do:** For each issue an unfinished lane-control lane claimed, release it in beads:

```sh
bd update <issue> --status open --assignee ""
```

Old `lane:<KEY>-<n>` labels may stay: bosun's release drops every `lane:*` label, and bosun claims
with `lane:<lane id>`.

**Check:** `bd show <issue>` says `open` with no assignee, and `bd ready` lists the issues you want
bosun to pick up.

**Undo:** Put a claim back by hand with `bd update <issue> --claim --add-label lane:<KEY>-<n>`. Do not
let lane-control and bosun work the same issue at once.

### 4. Add the repo to Orca

**Do:** If Orca does not have the project yet, add it from its main checkout:

```sh
orca-ide repo add --path <main checkout>
```

On Linux the CLI is `orca-ide`; use your Orca CLI's name elsewhere. bosun's Orca workspace runs lanes
only in worktrees of a repo Orca knows.

**Check:** `orca-ide repo show --repo path:<main checkout>` prints the repo, and Orca lists it.

**Undo:** If Orca did not have it before and you are stopping the move, hide it with
`orca-ide repo hide --repo path:<main checkout>`. Orca has no CLI command to unregister a repo; hiding
only removes it from the sidebar, and `orca-ide repo list` still shows it.

### 5. Register the project with bosun

**Do:** In the main checkout (not a linked worktree), run `bosun project init` with the project's
checks. Each check is one command line run without a shell: no pipes, `&&`, `cd` or `VAR=value`; repeat
`--check` once per check:

```sh
bosun project init --key <KEY> --check "<test command>" --check "<second check if any>"
```

If the project had its own tier table (lane-control's `lanes.tsv`), carry it over with `--tiers` or by
editing `tiers` in `.bosun/project.toml`. `init` writes `.bosun/project.toml`, adds `.bosun/lanes/` to
`.gitignore`, and registers the project in `~/.config/bosun/projects.toml`.

Then choose the project's orchestrator in `.bosun/project.toml` by hand, because `init` has no flag for
it yet (bosun-o0i):

```toml
orchestrator = "orca"
```

Leave `workspace` unset: under the Orca orchestrator it defaults to `orca-worktree`, the workspace
provider bosun's Orca lanes need. If `bosun doctor` warns about the workspace, set
`workspace = "orca-worktree"`.

**Check:** `bosun project list` lists the project with its key. `bosun doctor` shows
`orchestrator: orca   workspace: orca-worktree` for the project, with no missing program or unregistered
tier harness. If `doctor` prints `UNTRUSTED`, run the agent once in the main checkout and accept its
folder-trust prompt before the first lane.

**Undo:** `bosun project remove` does not exist yet (bosun-rlq). Remove the project's line from
`~/.config/bosun/projects.toml`, delete `.bosun/project.toml`, and revert the `.gitignore` change
(`git restore .gitignore` before the commit in step 8, or revert the PR after it). Delete
`~/.local/state/bosun/<project>/` if it exists.

### 6. Add the setup status line to `orca.yaml`

**Do:** bosun's Orca workspace creates lane worktrees with Orca's `--setup run`, so `scripts.setup` in
`orca.yaml` runs in every new lane worktree. Orca's CLI does not say when the setup ends, so bosun waits
for it (up to 10 minutes) only if the script writes its exit status to the worktree's git dir. Add this
as the first line of the setup script, keeping the project's existing setup commands:

```yaml
# orca.yaml
scripts:
  setup: |
    trap 'echo $? > "$(git rev-parse --git-dir)/bosun-setup-status"' EXIT
    # existing setup: install dependencies, link .beads, ...
```

If the setup script already has a `trap ... EXIT`, combine both actions in one trap. The script must
end inside the worktree. Check that it provides everything a lane worktree needs: dependencies and the
project's `.beads` link, among anything else it sets up.

**Check:** `git show HEAD:orca.yaml` has the status line. On the first lane (step 9), while it is open,
check its worktree: dependencies are installed, `.beads` resolves to the project's beads database, and
`$(git rev-parse --git-dir)/bosun-setup-status` contains `0`. A failing setup leaves the worktree and
branch behind and starts no agent; `bosun lane open` names the failure.

**Undo:** Restore `orca.yaml` from git (`git restore orca.yaml`, or revert its commit). After a failed
setup, remove the leftover worktree yourself with
`orca-ide worktree rm --worktree path:<worktree> --force`, then `git branch -D <branch>`.

### 7. Move the project's instructions into `AGENTS.md`

**Do:** lane-control kept project facts in `.lane-control/project.md`, per-role additions in
`.lane-control/additions/<role>.md`, and path routing in `.lane-control/routing.md`, with `AGENTS.md`
often only a pointer. In bosun all of that goes into the project's `AGENTS.md`:

- move the project facts from `.lane-control/project.md` and the path routing from
  `.lane-control/routing.md` into `AGENTS.md`;
- move each role's additions into `AGENTS.md` under a heading per role (for example `## builder`,
  `## reviewer`, `## coordinator`). bosun has no per-role addition files;
- if a role needs skills or tools, name them in `[roles.<role>]` in `.bosun/project.toml` (or
  machine-wide in `~/.config/bosun/config.toml`) with `skills = [...]` and `tools = [...]`. The prose
  additions still go in `AGENTS.md`; `[roles]` only tells the role's brief what to use.

Remove lane-control's persona anchor from the main checkout's `CLAUDE.local.md`: the lines that send a
hand-started session there to `.lane-control/settings.md` and its lane-control persona. It would confuse
a bosun coordinator. Keep the file's other lines, and copy the file aside first. Keep `.lane-control/`,
`AGENTS.lane-control.md` and the lane-control pointer line in `AGENTS.md` in place until step 10, and
keep copies of everything you change until the move is proven.

**Check:** `AGENTS.md` holds the project facts, a heading per role and the routing rules; nothing is
left only in `.lane-control/`. `grep -n "lane-control\|\.lane-control" CLAUDE.local.md` prints nothing,
and the file's other lines are intact.

**Undo:** Restore `AGENTS.md` from git and `CLAUDE.local.md` from your copy. `.lane-control/` and
`AGENTS.lane-control.md` were not removed, so lane-control's `project refresh <project>` can regenerate
its anchor.

### 8. Commit the bosun setup through a PR

**Do:** Put the changes on a branch and merge them through a pull request into the default branch. Include
`.bosun/project.toml`, `.gitignore`, `AGENTS.md`, and `orca.yaml` if you changed it. Do not commit
`.claude/settings.local.json` or the lane-control files you are still keeping. Lanes are cut from
origin, so merge the PR and update the main checkout before starting a coordinator.

**Check:** The PR is merged; `git show origin/<default>:.bosun/project.toml` prints the project file; `git
status -sb` in the main checkout is clean and up to date with origin; `bosun project list` still lists
the project.

**Undo:** Before merge, close the PR; after merge, revert its commit. Restore `.gitignore` and the other
files with git. The machine registration from step 5 is undone as in that step.

### 9. Start the coordinator and run one small lane

**Do:** Create one small issue in beads. Start the project's coordinator with `/coordinator <project>`
in a new agent session, or from a shell with:

```sh
bosun coordinator start <project>
```

Ask the coordinator to take the small issue as a lane. Let it run through lane, PR, review and merge,
and answer yes when it asks to merge. If `doctor` said `UNTRUSTED`, run the agent once in the main
checkout and accept folder trust before the first lane; `bosun lane send` cannot answer that prompt.

**Check:** `bosun status` shows the coordinator and the lane, then the closed lane; the issue is closed
(`bd show <issue>`), the PR is merged, and the lane's worktree is removed. While the lane is open, check
the step 6 setup in its worktree (dependencies, `.beads`, setup status `0`). `bosun lane list` shows no
open lane for the project.

**Undo:** Stop the bosun coordinator with `bosun coordinator stop <project>`. List open lanes with
`bosun lane list --project <project>` and close any that remain (`bosun lane close <lane> --outcome
abandoned`, or `kept` to keep its worktree). To go back to lane-control before step 10, run
`lane-control project start <project>`; its files are still there. Never run both coordinators on the
same project at once.

### 10. After the move is proven, clean lane-control out of the project

**Do:** Wait for one merged lane and some days without trouble. Back up what you are about to delete
(the items below, plus `.claude/settings.local.json`) to a folder outside the repo, then:

- remove `.lane-control/`, `AGENTS.lane-control.md`, and the lane-control pointer line in `AGENTS.md`;
- remove the `SessionStart` persona hook entry lane-control put in `.claude/settings.local.json`; keep
  other hooks there (such as beads' `bd prime`) and leave the file valid JSON. If the project used
  OpenCode, remove `.opencode/plugins/lane-persona.js` too;
- remove the project's lane-control settings store: its folder under `~/.config/lane-control/projects/`
  (owned by lane-control; `lane-control project show <project>` prints the path);
- keep `orca.yaml`: it belongs to the project and bosun uses its setup script.

Commit the removal of the tracked files (`.lane-control/`, `AGENTS.lane-control.md`, the `AGENTS.md`
pointer) through a PR. Local-only files and the settings store outside the repo need no commit.

**Check:** `git ls-files .lane-control AGENTS.lane-control.md` prints nothing and `AGENTS.md` has no
lane-control pointer. `.claude/settings.local.json` parses as JSON and has no lane-control persona hook.
No folder for the project remains under `~/.config/lane-control/projects/`. `bosun doctor` is still
clean and `bosun lane list` works.

**Undo:** Revert the cleanup PR (or restore the tracked files from the previous commit) and restore the
local files and settings store from your backup. While lane-control is still installed,
`lane-control project refresh <project>` can put its hook and anchor back.

## Part 2: Remove lane-control from the machine

Do this only when no project uses lane-control. The order is users first, then the installed tree, then
state: nothing should be left pointing at a tree or helper that is already gone. Make a backup outside
any repo before deleting anything in steps 5 and 6 if you may want to roll back.

### 1. Confirm no project uses lane-control

**Do:** List the project settings store (`ls ~/.config/lane-control/projects/`) and check each project
it names: its main checkout has a `.bosun/project.toml` and no `.lane-control/`. Check no lane-control
coordinator, lane or reviewer terminal is running.

**Check:** Every project in that list has moved, and no lane-control terminal or worker runs in Orca.

**Undo:** None; this step changes nothing.

### 2. Replace other callers of lane-control's helpers

**Do:** Search the machine outside lane-control's own checkout for anything that calls lane-control's
helpers: project build scripts, CI workflows, Makefiles, dotfiles, container definitions and timers
naming `lane-heavy`, `lane-room`, `lane-tier`, `lane-limits.sh`, `design-shots`, `lane-control`, or
reading files under `~/.config/lane-control`. Replace each caller first. For example, CI that takes
`lane-heavy` slots must be changed before those links go: run the command directly or throttle it in
CI, since bosun has no equivalent yet (bosun-8dc).

**Check:** A search for those names outside the lane-control checkout finds no remaining caller, and the
affected builds and CI commands run once without the lane-control helper.

**Undo:** Restore the edited files from version control or your backup. Nothing has been removed yet.

### 3. Stop lane-control's machine-wide agents and Orca plugin

**Do:**

- Close the `machine coordinator` terminal in Orca. If it had its own folder, remove lane-control's
  lines from that folder's `CLAUDE.local.md` too.
- Remove lane-control's Orca automations by name from `orca-ide automations list` and
  `orca-ide automations remove <id>`: `night manager`, `lane sweep`, `machine check` and
  `away watchdog`. Leave automations of your own.
- Uninstall the Orca plugin `local.lane-control`:
  `orca-ide plugin uninstall local.lane-control`.
- Disable and stop any lane-control systemd user units and timers (for example `ci-presence.timer` and
  `ci-presence.service`, and box or tunnel units). List them with `systemctl --user list-units --all`,
  `systemctl --user list-timers` and `systemctl --user list-unit-files`, back up any unit files you
  remove, then `systemctl --user disable --now <unit>` and `systemctl --user daemon-reload`.
- Stop and remove any containers lane-control started (box, sandbox or broker containers), by name with
  `podman ps -a` or `docker ps -a` and the runtime's `rm`. Remove only containers you know lane-control
  started.

**Check:** `orca-ide automations list` and `orca-ide plugin list` have no lane-control entries;
`orca-ide terminal list` has no `machine coordinator` terminal; `systemctl --user list-timers` and
`list-units --all` have no lane-control units; the container runtime lists no lane-control containers.

**Undo:** While lane-control is still installed, `lane-control machine setup` recreates the machine
coordinator and its automations. Reinstall the plugin with
`orca-ide plugin install ~/.local/share/lane-control/current/orchestrators/native-orca/plugin` and run
the approval command Orca prints. Re-enable kept unit files and restart containers you removed.

### 4. Remove lane-control's user links

**Do:**

- Remove lane-control's skill links `away-improve`, `native-orca-lanes` and `component-gallery` from
  every skill folder your agents load (`~/.agents/skills`, `~/.claude/skills`,
  `~/.config/opencode/skills`, or wherever your agents find skills). They point into
  `~/.local/share/lane-control`; check with `ls -l` and remove only those links. Keep generic design
  skills bosun's roles name (for example `frontend-design`, `modern-web-guidance` and `ui-ux-pro-max`,
  or whichever you configured under `[roles.<role>]`); lane-control may have installed them, but they
  are not part of its tree.
- Remove the links in `~/.agents/bin` whose target is lane-control's installed tree: `lane-control`,
  `lane-heavy`, `lane-room`, `lane-tier`, `lane-limits.sh` and `design-shots`. Check `ls -l
  ~/.agents/bin` and remove only links into lane-control. Remove `~/.local/bin/lane-control` if it is a
  symlink into lane-control.
- Remove lane-control's lines from your shell profile: the `PATH` line that points at a lane-control
  checkout's `core/scripts`, and any line sourcing lane-control's model environment. Keep `~/.agents/bin`
  on `PATH` if other tools there still need it.

**Check:** `ls -l` over the skill and bin folders shows no lane-control links. In a new shell,
`command -v lane-control lane-heavy lane-room lane-tier design-shots` prints nothing. `bosun doctor`
still finds the design skills bosun's roles name.

**Undo:** From your lane-control checkout, `scripts/lane-control install` recreates the tool and CLI
links; `scripts/lane-control project refresh <project>` restores a project's skill links while it still
has its lane-control files.

### 5. Remove the installed tree

**Do:** Make sure no lane-control process is running. Then remove the installed tree
`~/.local/share/lane-control` (or `$XDG_DATA_HOME/lane-control`): its `<sha>/` folders, the `current`
link, and any box copies. A box lane-control copied itself to has its own tree; clean each host the same
way once its projects have moved. The checkout you cloned (for example `~/code/lane-control`) is yours;
remove it too if you do not want to keep it.

**Check:** `~/.local/share/lane-control` does not exist, and no link on the machine points into it.

**Undo:** Clone lane-control again and run `scripts/lane-control install`, or restore your backup copy.

### 6. Remove state, config and leftovers

**Do:** Back up first if you may want a rollback, then remove:

- `~/.config/lane-control` (or `$XDG_CONFIG_HOME/lane-control`): machine config, project settings
  stores, extras, budget and ratchet state;
- `~/.local/state/lane-control` (or `$XDG_STATE_HOME/lane-control`): sessions and extras state;
- `~/.cache/lane-control` (or `$XDG_CACHE_HOME/lane-control`);
- lane-control's budget config if you set one up separately, and any remaining lane-control unit files
  in `~/.config/systemd/user` (then `systemctl --user daemon-reload`) and lane-control container
  definitions, volumes and images you no longer need.

**Check:** Those folders do not exist; `systemctl --user list-units --all` and `list-timers` show no
lane-control units; the container runtime has no lane-control containers; `orca-ide plugin list` has no
`local.lane-control`; `command -v lane-control lane-heavy lane-room lane-tier design-shots` is empty; and
a bosun lane in a moved project still runs.

**Undo:** Restore the folders and unit files from your backup. Without a backup, reinstall lane-control
from its repo, run `lane-control machine setup`, and set each project up again with
`lane-control project setup`. Keep backups until bosun has run this way for a while.

## Gaps: what bosun does not do yet

lane-control features a project may rely on and their state in bosun. Each was checked against the
current code; items already done are left out.

| lane-control feature | What bosun does now | Issue |
|---|---|---|
| Machine load caps and the heavy-work gate (`lane-heavy`, `lane-room`) | Only the per-project `lane-cap` gate; no machine-wide heavy-work slots or load/memory gate | bosun-8dc |
| Unregistering a project (`project remove`) | `bosun project list` only; remove the line from `~/.config/bosun/projects.toml` by hand | bosun-rlq |
| Choosing the orchestrator at `project init` | No flag; set `orchestrator = "orca"` in `.bosun/project.toml` by hand | bosun-o0i |
| Budget stops (ceilings, usage feed, `budget-stopped`) | No budget gate or usage hook built in; planned as an extension (Gate + Hook) | bosun-ero.3 |
| Night manager (scheduled night check-ins and ratchet wake-ups) | `bosun ratchet` exists, but there is no timer-driven tick or night check-in | bosun-7qc.4 |
| Machine coordinator (cross-project budget split and night judgment) | Dropped as a separate persona; not planned ([scope.md](scope.md), Out) | none filed (dropped) |
