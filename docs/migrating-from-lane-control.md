# Moving a project from lane-control to bosun

This guide moves one project from [lane-control](https://github.com/osterbergsimon/lane-control) to
bosun, then cleans lane-control out of the project and, once no project uses it, off the machine. The
two can run side by side: other projects stay on lane-control while one moves.

**Clean-up:** [Part 2](#part-2-clean-up) covers removing lane-control from one project after the move is
proven, removing it from the machine once no project uses it, and stale leftovers lane-control leaves
behind even while it is still in use.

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
`AGENTS.lane-control.md` and the lane-control pointer line in `AGENTS.md` in place until the clean-up in
[Part 2A](#a-per-project-after-the-move-is-proven), and keep copies of everything you change until the
move is proven.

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
abandoned`, or `kept` to keep its worktree). To go back to lane-control before the clean-up in Part 2A,
run `lane-control project start <project>`; its files are still there. Never run both coordinators on
the same project at once.

### 10. Prove the move, then clean up

**Do:** Run ordinary bosun work in the project for some days (at least one merged lane through lane, PR,
review and merge) and watch `bosun status` and `bosun doctor` for trouble. Once it has run without
trouble, clean lane-control out of the project in [Part 2A](#a-per-project-after-the-move-is-proven).

**Check:** `bosun status` shows no stuck lane, `bosun doctor` is clean, and the issue is closed with its
PR merged.

**Undo:** Before starting the clean-up, stop the bosun coordinator and start lane-control's as in step 9;
nothing has been removed from the project yet.

## Part 2: Clean-up

Clean-up has two stages in this order: the project after the move is proven ([2A](#a-per-project-after-the-move-is-proven)),
and the machine once no project uses lane-control ([2B](#b-machine-wide-final-removal-once-no-project-uses-lane-control)).
[2C](#c-stale-leftovers-also-while-lane-control-is-still-in-use) lists stale leftovers you can clean even
while lane-control is still in use. Make a backup outside any repository before deleting anything if you
may want to roll back.

### A. Per project, after the move is proven

Back up `.lane-control/`, `AGENTS.lane-control.md`, `CLAUDE.local.md`, `.claude/settings.local.json`,
`.git/info/exclude`, and the project's lane-control settings store first. Each item below says how to
find what lane-control left, how to remove it, how to check it is gone, and how to undo that item. Work
in the main checkout.

#### 1. `.lane-control/`

- **Find:** `ls -la .lane-control`; `git ls-files .lane-control`. It holds `project.md`, `routing.md`,
  `additions/<role>.md`, generated `settings.md` (kept out of git), and possibly older persona files or
  custom additions. Its facts, role notes and routing were moved to `AGENTS.md` in step 7.
- **Remove:** `git rm -r .lane-control` if it is tracked; otherwise `rm -rf .lane-control`.
- **Check:** `test ! -e .lane-control` succeeds and `git ls-files .lane-control` prints nothing.
- **Undo:** Restore the backup, or `git checkout <previous commit> -- .lane-control` if it was tracked.

#### 2. `AGENTS.lane-control.md` and its pointer line in `AGENTS.md`

- **Find:** `ls AGENTS.lane-control.md` and `grep -n "lane-control" AGENTS.md`. lane-control added one
  pointer line to `AGENTS.md` (it ends `<!-- lane-control:pointer -->` and names `AGENTS.lane-control.md`).
- **Remove:** `git rm AGENTS.lane-control.md`; edit `AGENTS.md` to remove that pointer line only and keep
  the project's own text.
- **Check:** `test ! -e AGENTS.lane-control.md` and `grep -n "AGENTS.lane-control\|lane-control" AGENTS.md`
  print nothing (unless you intentionally kept a prose mention).
- **Undo:** Restore both files from the backup or the previous commit.

#### 3. The persona anchor in `CLAUDE.local.md`

- **Find:** `grep -n "lane-control\|\.lane-control\|settings.md" CLAUDE.local.md`. lane-control put lines
  there telling a hand-started session to read `.lane-control/settings.md` and its persona; it kept the
  file out of git. (Step 7 already removes them; this checks the result.)
- **Remove:** Delete only those lane-control lines; keep the file's other lines.
- **Check:** The same `grep` prints nothing, and the other lines of the file are intact.
- **Undo:** Restore `CLAUDE.local.md` from your backup. While lane-control is installed,
  `lane-control project refresh <project>` can also put its anchor back.

#### 4. `.claude/settings.local.json` hooks and permissions

- **Find:** `python3 -m json.tool .claude/settings.local.json | grep -n "lane-control\|persona-hook\|settings.md"`
  and `grep -n "lane-control\|persona-hook" .claude/settings.local.json`. lane-control added a
  `SessionStart` persona hook entry (it runs lane-control's `persona-hook.sh`) and, when away mode was
  used, permission deny rules for merging pull requests and pushing the integration branch.
- **Remove:** Delete the lane-control hook entry from `hooks.SessionStart` (and the lane-control away
  deny rules if present); keep other hooks, such as beads' `bd prime`, and keep the file valid JSON. If
  nothing remains, remove the empty keys or the file.
- **Check:** `python3 -m json.tool .claude/settings.local.json` succeeds and the grep prints no
  lane-control hook; your other hooks are still there.
- **Undo:** Restore `.claude/settings.local.json` from your backup. While lane-control is installed,
  `lane-control project refresh <project>` regenerates its hook and deny rules.

#### 5. Project OpenCode plugin (if the project used OpenCode)

- **Find:** `ls .opencode/plugins 2>/dev/null` and
  `grep -RIl "lane-persona\|lane-control" .opencode 2>/dev/null`. lane-control's project-level OpenCode
  persona plugin is `.opencode/plugins/lane-persona.js`.
- **Remove:** Delete the lane-control plugin files in `.opencode/plugins/`; keep the project's own
  OpenCode files.
- **Check:** `grep -RIl "lane-persona\|lane-control" .opencode 2>/dev/null` prints nothing.
- **Undo:** Restore the file from your backup, or while lane-control is installed run
  `lane-control project refresh <project>`.

#### 6. `.git/info/exclude` lines

- **Find:** `grep -n "lane-control\|\.lane-control\|settings.md\|settings.local.json\|CLAUDE.local.md\|lane-persona" .git/info/exclude`.
  lane-control added local ignore lines for `.lane-control/settings.md`, `.claude/settings.local.json`,
  `.opencode/plugins/lane-persona.js` and `CLAUDE.local.md`.
- **Remove:** Delete the lines lane-control added; keep your own ignore rules.
- **Check:** The grep prints no lane-control ignore lines; `git status` still ignores what it should.
- **Undo:** Restore `.git/info/exclude` from your backup.

#### 7. The project's lane-control settings store

- **Find:** `ls ~/.config/lane-control/projects/` and, while lane-control is installed,
  `lane-control project show <project>` prints the store path: a folder named
  `<folder name>-<short hash of the path>/` holding `settings.json`, `lanes.tsv`, and any extras or runs.
- **Remove:** Delete only this project's store folder.
- **Check:** The folder is gone and is no longer listed under `~/.config/lane-control/projects/`.
- **Undo:** Restore the folder from your backup (or `lane-control project setup <project>` recreates a
  clean store while lane-control is installed, though its old values come only from the backup).

#### 8. Stale worktrees from lane-control lanes and reviews

- **Find:** In the main checkout, `orca-ide worktree list --repo path:<main checkout>` and
  `git worktree list`; `orca-ide workspace cleanup preview --json` shows what Orca would remove and why.
  Look for worktrees left by lane-control lane or reviewer runs (branches like `<KEY>-<n>`, detached
  review worktrees, or folders with a removed or missing branch).
- **Remove:** For each stale worktree whose work is pushed or merged, remove it with
  `orca-ide worktree rm --worktree path:<path>`; delete a merged local branch with `git branch -d <branch>`
  (or Orca's cleanup run when its rule matches). Then `git worktree prune` cleans entries whose folders
  are already gone. Never remove a dirty or unmerged worktree without backing up its changes first.
- **Check:** `git worktree list` shows the main checkout and only active bosun lanes (or none), and
  `orca-ide worktree list --repo path:<main checkout>` has no lane-control leftovers.
- **Undo:** A removed worktree cannot be restored locally; recreate it from its branch on origin (or
  from your backup of uncommitted files). That is why only clean, pushed or merged worktrees go.

#### 9. Leftover references in the repo and `.claude/`

- **Find:** `grep -RIn --exclude-dir=.git -e "lane-control" -e "\.lane-control" . .claude 2>/dev/null`
  (or `grep -RIl ...` for just the file names). Check `orca.yaml` too: if its setup script calls
  lane-control helpers (`lane-heavy`, `lane-control lane ...`, `~/.agents/bin/...`), replace those
  calls with plain setup commands or the project's checks; keep `orca.yaml` itself, because bosun runs
  its setup script.
- **Remove:** Edit out remaining lane-control paths, hooks and helper calls. Keep historical mentions in
  docs if you want them; they are not settings.
- **Check:** The same grep shows no lane-control settings or helper calls; only intentional prose
  mentions remain.
- **Undo:** Restore the edited files from git or your backup.

#### Per-project check and undo

- **Check:** `grep -RIn --exclude-dir=.git -e "lane-control" -e "\.lane-control" . .claude 2>/dev/null`
  shows only intentional prose; `.lane-control/`, `AGENTS.lane-control.md`, the lane-control settings
  store and stale lane-control worktrees are gone; `.claude/settings.local.json` is valid JSON with no
  lane-control hook; `AGENTS.md` holds the moved facts, roles and routing; `bosun doctor` is clean and a
  bosun lane still runs.
- **Commit:** Commit the tracked removals (`.lane-control/`, `AGENTS.lane-control.md`, the `AGENTS.md`
  pointer, and any edited tracked files) through a PR. Local-only files and the settings store need no
  commit.
- **Undo:** Revert the cleanup PR and restore the local files and settings store from your backup. While
  lane-control is still installed, `lane-control project refresh <project>` can put its hook, anchor and
  links back.

Old `lane:<KEY>-<n>` labels on beads issues may remain; bosun's release drops every `lane:*` label. To
remove them by hand before then, use `bd update <issue> --remove-label lane:<KEY>-<n>` (undo: add the
label back with `--add-label`).

### B. Machine-wide final removal, once no project uses lane-control

The order is users first, then the installed tree, then state: nothing should be left pointing at a tree
or helper that is already gone. Each item says how to find it, how to remove it, how to check it is gone
and how to undo it.

#### 1. Confirm no project uses lane-control

- **Find:** `ls ~/.config/lane-control/projects/` lists the projects lane-control still has settings for.
  Check each one's main checkout for `.bosun/project.toml` and the absence of `.lane-control/`, and check
  no lane-control coordinator, lane or reviewer terminal is running (`orca-ide terminal list`,
  `lane-control coordinator status <project>`).
- **Remove:** Nothing; this is the precondition.
- **Check:** Every project in the list has moved, and no lane-control terminal or worker runs in Orca.
- **Undo:** None; this step changes nothing.

#### 2. Other callers of lane-control's helpers

- **Find:** Search everywhere outside lane-control's own checkout (project build scripts, CI workflows,
  Makefiles, dotfiles, container definitions, timers) for names `lane-heavy`, `lane-room`, `lane-tier`,
  `lane-limits.sh`, `design-shots`, `lane-control`, and reads under `~/.config/lane-control`:
  `grep -RIn --exclude-dir=.git --exclude-dir=lane-control -e "lane-heavy" -e "lane-room" -e "lane-tier" -e "lane-limits.sh" -e "design-shots" -e "lane-control" <your scripts and repos>`.
- **Remove:** Replace each caller before removing the helper. For example, CI that takes `lane-heavy`
  slots must run the command directly or throttle it in CI; bosun has a machine-wide lane count
  (`max_lanes`) but no load gate (bosun-8dc).
- **Check:** The search finds no remaining caller, and the affected builds and CI commands run once
  without the lane-control helper.
- **Undo:** Restore the edited files from version control or your backup; nothing has been removed yet.

#### 3. Machine coordinator, its scheduled sessions and its folder anchor

- **Find:** In Orca, `orca-ide terminal list` for the `machine coordinator` terminal and
  `orca-ide automations list` for lane-control's automations: `night manager`, `lane sweep`,
  `machine check` and `away watchdog`. While lane-control is installed, `lane-control doctor` also names
  any automation whose path no longer matches the current tree. If the machine coordinator had its own
  folder, check its `CLAUDE.local.md` for lane-control lines.
- **Remove:** Close the `machine coordinator` terminal; remove each lane-control automation with
  `orca-ide automations remove <id>` (leave your own automations); remove lane-control's lines from that
  folder's `CLAUDE.local.md`.
- **Check:** `orca-ide terminal list` has no `machine coordinator` terminal, `orca-ide automations list`
  has no lane-control automations, and that folder's `CLAUDE.local.md` has no lane-control lines.
- **Undo:** While lane-control is installed, `lane-control machine setup` recreates the machine
  coordinator and its automations. Restore the folder's `CLAUDE.local.md` from your backup.

#### 4. Orca plugin `local.lane-control`

- **Find:** `orca-ide plugin list` shows `local.lane-control` when it is installed.
- **Remove:** `orca-ide plugin uninstall local.lane-control`.
- **Check:** `orca-ide plugin list` has no `local.lane-control` entry.
- **Undo:** `orca-ide plugin install ~/.local/share/lane-control/current/orchestrators/native-orca/plugin`
  (or the checkout path) and run the approval command Orca prints.

#### 5. lane-control systemd user units, timers and scopes

- **Find:** `systemctl --user list-units --all`, `systemctl --user list-timers`,
  `systemctl --user list-unit-files` and `systemctl --user list-scopes` (or `list-units --type=scope`)
  for lane-control names: `ci-presence.service`, `ci-presence.timer`, `lane-control-box-runner.*`,
  `lane-tunnel@*`, `lane-heavy-*`, `lc-*` scopes and `app-lane_heavy_*` / CI slices.
- **Remove:** Back up any unit files you remove. For units and timers:
  `systemctl --user disable --now <unit>`; remove lane-control's unit files from
  `~/.config/systemd/user` and run `systemctl --user daemon-reload`. Stop leftover scopes/slices with
  `systemctl --user stop <unit>` and clear failed ones with `systemctl --user reset-failed <unit>`.
  Never stop a unit that belongs to another program.
- **Check:** `systemctl --user list-unit-files`, `list-units --all`, `list-timers` and the scope list
  show no lane-control units, timers, scopes or slices.
- **Undo:** Restore the unit files and run `systemctl --user daemon-reload`, then enable the units again;
  while lane-control is installed, `lane-control machine setup` also recreates its units and timers.

#### 6. lane-control containers, unused container images and volumes

- **Find:** For podman or docker,
  `podman ps -a` / `docker ps -a` for lane-control containers (box runner, sandbox or broker containers),
  `podman images` / `docker images` for lane-control tags or images only lane-control used, and
  `podman volume ls` / `docker volume ls` for volumes those containers created. Also check
  `~/.local/share/lane-control/containers` if it exists.
- **Remove:** Stop and remove those containers with the runtime's `rm`, remove unused lane-control images
  with `rmi` (or `image rm`), and remove their unused volumes with `volume rm` only after confirming
  nothing else needs the data.
- **Check:** The container, image and volume lists show no lane-control containers, images or volumes.
- **Undo:** Re-pull the image or recreate it from its source and rebuild the container with
  `lane-control box setup` (while lane-control is installed) or your saved definitions; restore volumes
  from your backup.

#### 7. Skill links (keep the generic design skills)

- **Find:** In every skill folder your agents load (`~/.agents/skills`, `~/.claude/skills`,
  `~/.config/opencode/skills`, or wherever your agents find skills), list links into lane-control:
  `find ~/.agents/skills ~/.claude/skills ~/.config/opencode/skills -maxdepth 1 -type l -lname '*lane-control*' -ls 2>/dev/null`.
  lane-control links `away-improve`, `native-orca-lanes` and `component-gallery` into them. Keep generic
  design skills bosun's roles name (for example `frontend-design`, `modern-web-guidance` and
  `ui-ux-pro-max`, or whichever you configured under `[roles.<role>]`); lane-control may have installed
  them, but they are not part of its tree.
- **Remove:** Delete only those symlinks into lane-control's tree.
- **Check:** The `find` prints nothing, and `bosun doctor` still finds the design skills bosun's roles
  name.
- **Undo:** From your lane-control checkout, `scripts/lane-control install` recreates the tool links and
  `scripts/lane-control project refresh <project>` restores a project's skill links while it still has
  its lane-control files.

#### 8. lane-control's OpenCode user plugins

- **Find:** `ls ~/.config/opencode/plugins` and
  `grep -Il "lane-persona\|lane-away-guard\|lane-control" ~/.config/opencode/plugins/* 2>/dev/null`.
  lane-control installs `lane-persona.js` (its `id` is `lane-persona`) and, with away mode or the
  guard, `lane-away-guard.js`.
- **Remove:** Delete only lane-control's plugin files; keep other OpenCode plugins.
- **Check:** No `lane-persona.js` or `lane-away-guard.js` from lane-control remains in the plugins
  folder.
- **Undo:** Restore them from your backup, or while lane-control is installed run
  `lane-control machine setup` / `lane-control project refresh <project>` to regenerate them.

#### 9. `~/.agents/bin` and `~/.local/bin` links

- **Find:** `find ~/.agents/bin ~/.local/bin -maxdepth 1 -type l -lname '*lane-control*' -ls 2>/dev/null`.
  lane-control links `lane-control`, `lane-heavy`, `lane-room`, `lane-tier`, `lane-limits.sh` and
  `design-shots` into `~/.agents/bin`, and `lane-control` into `~/.local/bin`.
- **Remove:** Delete only links whose target is under lane-control's installed tree; leave links to
  other tools, and leave `~/.local/bin` on PATH.
- **Check:** The `find` prints nothing, and in a new shell
  `command -v lane-control lane-heavy lane-room lane-tier design-shots` prints nothing.
- **Undo:** From your lane-control checkout, `scripts/lane-control install` recreates the tool and CLI
  links.

#### 10. Shell profile lines

- **Find:** `grep -n "lane-control" ~/.bashrc ~/.bash_profile ~/.profile ~/.zshrc ~/.config/fish/conf.d/* 2>/dev/null`.
  lane-control setup may have added a PATH line pointing at a lane-control checkout's `core/scripts` and
  a line sourcing its model environment (`~/.config/lane-control/model-env.sh` or its fish conf).
- **Remove:** Delete only the lane-control lines; keep `~/.agents/bin` on PATH if other tools there
  still need it.
- **Check:** A new shell's `grep` finds no lane-control lines, and `command -v lane-control` prints
  nothing.
- **Undo:** Restore the shell profile file from your backup.

#### 11. The installed tree (and old trees)

- **Find:** `ls -la ~/.local/share/lane-control` (or `$XDG_DATA_HOME/lane-control`). It holds several
  versioned `<sha>/` folders, `current` as a symlink, and possibly box copies or container records.
  While lane-control is installed, `lane-control prune` (without `--apply`) prints the old trees that
  nothing uses or names; `lane-control status` shows the current sha.
- **Remove:** While lane-control is still in use, `lane-control prune --apply` removes old trees not
  used by a running process, link, hook, unit or plugin, and leaves flat-layout leftovers (remove those
  by hand only after checking nothing names them). When no project uses lane-control, remove the whole
  tree: `rm -rf ~/.local/share/lane-control` (or `$XDG_DATA_HOME/lane-control`). A box lane-control
  copied itself to has its own tree; clean each host the same way once its projects have moved. The
  checkout you cloned (for example `~/code/lane-control`) is yours; remove it too if you do not want to
  keep it.
- **Check:** After prune, only `current` and its target `<sha>/` remain and `lane-control prune` names
  nothing to remove. After final removal, `~/.local/share/lane-control` does not exist and no link
  points into it.
- **Undo:** Prune: `lane-control install --version <sha>` reinstalls a deleted old tree, or restore your
  backup copy; the dry run named what it would remove. Final removal: clone lane-control again and run
  `scripts/lane-control install`, or restore your backup.

#### 12. State, config and budget config

- **Find:** `ls -d ~/.config/lane-control ~/.local/state/lane-control ~/.cache/lane-control 2>/dev/null`
  (or under `$XDG_CONFIG_HOME`, `$XDG_STATE_HOME`, `$XDG_CACHE_HOME`). They hold machine config, project
  settings stores, extras, budget and ratchet state, sessions, helper records and caches. Also find any
  budget config you made for lane-control separately (for example under `~/.config/rove`).
- **Remove:** Back up first, then `rm -rf` those three lane-control folders and remove the separate
  budget config if it was only lane-control's.
- **Check:** Those folders do not exist, and no remaining script or config points into them.
- **Undo:** Restore the folders from your backup. Without a backup, reinstall lane-control from its repo,
  run `lane-control machine setup`, and set each project up again with `lane-control project setup`.

#### Final machine-wide check and undo

- **Check:** `systemctl --user list-units --all` and `list-timers` show no lane-control units;
  `orca-ide plugin list` has no `local.lane-control`; `orca-ide automations list` has no lane-control
  automations; the container runtime has no lane-control containers, images or volumes;
  `command -v lane-control lane-heavy lane-room lane-tier design-shots` is empty; no lane-control state
  or config folder remains; and a bosun lane in a moved project still runs.
- **Undo:** Restore the backups of the tree, config, state and unit files, or reinstall lane-control,
  run `lane-control machine setup`, and run `lane-control project setup` for each project. Keep backups
  until bosun has run this way for a while.

### C. Stale leftovers, also while lane-control is still in use

These can be cleaned at any time, before the final removal in 2B. Each item has a check and an undo.

#### 1. Old installed trees (`lane-control prune`)

- **Find:** `lane-control status` and `ls -la ~/.local/share/lane-control`. Each update or setup keeps
  the old `<sha>/` trees a running process may still read.
- **Remove:** Run `lane-control prune` (dry run: names each tree it would keep or remove and why), then
  `lane-control prune --apply`. It removes trees that are not current, unused by any running process,
  and not named by a hook, persona, user unit, plugin or `~/.agents/bin` link. Flat-layout leftovers it
  names are left in place; remove them by hand only after checking nothing names them. Do the same on
  each box with its own tree.
- **Check:** `ls -la ~/.local/share/lane-control` shows only `current` and its target `<sha>/` (plus any
  flat leftovers you chose to keep), and `lane-control prune` again names no old tree.
- **Undo:** The dry run lists what it would remove; reinstall that commit with
  `lane-control install --version <sha>`, or restore your backup copy.

#### 2. Leftover worktrees

- **Find:** Across repositories lane-control worked in, `git worktree list` and
  `orca-ide worktree list --repo path:<main checkout>` show linked worktrees; for Orca projects,
  `orca-ide workspace cleanup preview --json` is read-only and shows what Orca's cleanup would remove
  and why. Look for old lane-control lane and reviewer worktrees whose branch is merged or whose work
  is pushed, and folders left after a branch was deleted.
- **Remove:** After confirming the worktree is clean and its branch is on origin or merged, remove it
  with `orca-ide worktree rm --worktree path:<path>` (Orca's cleanup rules remove merged ones too), then
  delete its merged local branch with `git branch -d <branch>` and run `git worktree prune` for entries
  whose folders are already gone. Never remove a dirty or unmerged worktree without backing it up.
- **Check:** `git worktree list` and `orca-ide worktree list` show only main checkouts and active work
  (such as open bosun lanes); no old lane-control lane or reviewer worktree remains.
- **Undo:** Removed worktrees cannot be restored locally; recreate one from its branch on origin, or
  keep it until you are sure its branch is pushed or merged. Worktree branches on origin are untouched.

#### 3. Leaked helper processes and stale scopes

- **Find:** While lane-control is installed, `lane-control sandbox check` reports leftover srt helper
  records and orphan bridges (`leftovers`, `orphan_bridges`) and stops nothing. Also check:
  `ps -eo pid,ppid,lstart,args | grep -E 'lane-srt|lane-broker|lane-relay|lane-heavy|lane-control|claude-(http|socks)-'`
  (excluding the grep itself), `systemctl --user list-units --all | grep -E 'lane-heavy|lc-|lane-control'`,
  and records under `~/.local/state/lane-control/srt/run/helpers/`. Leftover helpers are usually socat
  bridges (`claude-http-*.sock`, `claude-socks-*.sock`) after a killed runner, a relay, a broker, or a
  `lane-heavy` scope/slice whose job was SIGKILLed.
- **Remove:** Stop only processes and units you have confirmed are lane-control's, by exact pid or unit
  name (never by pattern): `systemctl --user stop <unit>` and `systemctl --user reset-failed <unit>` for
  scopes and slices; `kill <pid>` for a leftover helper after checking its command line and owner. The
  helper records name their owner's pid and start time; stop a helper only when it matches its record.
  Stale `lane-heavy` slice records under the lane-heavy state directory are swept by its next job; stop
  a recorded slice manually only if its job is gone and nothing runs in it.
- **Check:** `lane-control sandbox check` reports no leftovers or orphan bridges (while installed); the
  `ps` and `systemctl --user` checks show no lane-control helper process, scope or slice.
- **Undo:** Restart the lane-control session, sandbox or relay if you stopped one in use (its next run
  recreates its helpers); stale leftovers need no undo. Do not stop processes that a live lane or
  coordinator still needs.

#### 4. Unused container images and containers

- **Find:** `podman ps -a`, `podman images` and `podman volume ls` (or the `docker` equivalents), and
  `ls ~/.local/share/lane-control/containers`. Look for containers, images and volumes created for
  lane-control boxes, sandboxes, brokers or trials and no longer used.
- **Remove:** Stop and remove those containers with the runtime's `rm`, remove unused lane-control images
  with `rmi` (or `image rm`), and remove their unused volumes with `volume rm` after confirming nothing
  else needs their data. Remove only what you know lane-control created.
- **Check:** The runtime lists no lane-control containers, images or volumes, and
  `~/.local/share/lane-control/containers` (if it existed) is empty or gone.
- **Undo:** Re-pull the image or recreate it from its source, rebuild the container with
  `lane-control box setup` or your saved definition, and restore volumes from your backup.

## Gaps: what bosun does not do yet

lane-control features a project may rely on and their state in bosun. Each was checked against
`bosun --help` and its issue; items already done are left out. The night manager is not a gap: the
timer-driven `bosun ratchet tick` (a systemd timer, see [ratchet.md](ratchet.md)) replaces its night
check-ins and ratchet wake-ups.

| lane-control feature | What bosun does now | Issue |
|---|---|---|
| Machine load caps and the heavy-work gate (`lane-heavy`, `lane-room`) | A machine-wide lane count (`max_lanes`) and the per-project `lane-cap` gate; no load or memory gate and no heavy-work slots | bosun-8dc |
| Unregistering a project (`project remove`) | `bosun project list` only; remove the line from `~/.config/bosun/projects.toml` by hand | bosun-rlq |
| Choosing the orchestrator at `project init` | No flag; set `orchestrator = "orca"` in `.bosun/project.toml` by hand | bosun-o0i |
| Budget stops (ceilings, usage feed, `budget-stopped`) | A weekly ceiling in two steps at lane open: the `budget` extension ([extensions/budget/](../extensions/budget/README.md)), off unless loaded; stopping running lanes is still to come | bosun-ero.3.2 |
| Machine coordinator (cross-project budget split and night judgment) | Dropped as a separate persona; not planned ([scope.md](scope.md), Out) | none filed (dropped) |
