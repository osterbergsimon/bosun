# bosun-herdr

The `Orchestrator` port over `hc` (herdr-core). Capabilities: `parent_child`,
`labels`, `persona_templates`, `remote`, `remote_report`, `ui`; plus `read_file`.
What works across machines, and what does not: [docs/multi-host.md](docs/multi-host.md). To let a
coordinator on another machine open lanes on this one, see
[Lanes from another machine's coordinator](docs/multi-host.md#lanes-from-another-machines-coordinator).

    registry.load_extension("bosun_herdr", path="adapters/herdr")
    registry.create("Orchestrator", "herdr")

- `spawn` -> `hc run --bg --json --name N --cwd C --label k=v... [--on M] [--parent P --outlive-parent --no-notify] --keep (TEMPLATE [TASK] | -- ARGV...)`
  `N` is `<project>-<lane id>-<6 hex>`: lowercased, other characters turned into `-`, cut to hc's 32, a
  project prefix the id already has (`<project>-coord`) not repeated. The hash of project and lane id keeps
  two projects, or two ids that read the same after that, apart. Without a `bosun.project` label a name hc
  accepts is used as is. The real lane id is the `bosun.lane` label; bosun addresses terminals by address.
  With the `bosun.prompt_flag` label (the program may not report a status before its first message, so hc would
  not send it one) the launch is a plain one even with a template: the persona, read from the local template
  file, and the task go in argv after that flag, env is accepted, and nothing is waited for or sent afterwards. No
  terminal names that template, so a later open prunes it once it is an hour old.
- On another machine (`spec.machine`, so `--on M`) hc looks `--parent` up on M, not here: a bare `tN`
  names whatever terminal has that id there, which would then hear the lane, and a qualified one is
  refused. So a remote spawn never passes `--parent`. A lane with a parent is started only from that
  parent's own terminal (`$HC_TERMINAL_ID` is the parent's address), where hc's default parent, the
  caller, is right; it keeps `--outlive-parent --no-notify`. Any other parent is refused with a PortError
  before anything starts. A remote spawn with no parent is refused with a PortError: nobody would hear the lane (a local
  lane with no parent is the owner's hand-opened one and keeps `--no-parent`).
- A remote template launch of a template this adapter wrote (a name `install_persona` writes, `bosun-<role>-<tier>-<hash>`) first copies it from the
  local templates folder to `~/.config/herdr-core/templates/` on M (`hc file write --on M`), overwriting a
  file of that name, since hc there reads only its own folder. Any other template name goes to hc unchanged. A template that is not in the local folder, or a copy that fails, refuses the spawn. Copies on
  M are not pruned.
- `read_file(machine, path)` -> `hc file read --json --on M PATH` (PATH absolute or from M's home; 35 s timeout).
  None when hc says `not_found`; any other failure, a timeout or a file given only in part is a
  PortError, saying what to run for `machine_unknown` (`hc machine add`), `unavailable`
  (`hc machine login`) and `needs_update` (`hc machine update`). The core reads M's bosun config with it
  before it places a lane there.
- `send` -> `hc send`.
- `stop` -> `hc get`, `hc kill` unless it already finished, then `hc rm` once it has finished (up to 10 s),
  so closed lanes do not pile up in `hc ls --all`. A closed lane's scrollback is gone with it; its report
  lives in the lane folder. Only the handle's own lane is removed: its `bosun.lane` label is the handle's
  lane id, it is not a coordinator (`bosun.role=coordinator`) and it is not the caller's own terminal. Any
  other terminal is only killed, as before. A terminal hc no longer knows counts as stopped, also one that vanishes
  while stop waits. The caller's seen file records it as exited before the kill, so its end and its removal
  are no lane.exited. A kill that fails on a terminal that has finished meanwhile is not an error. A kill
  that works but whose program outlives the 10 s leaves the terminal in `hc ls --all` and stop raises;
  the address is kept in the seen file and the next
  `next_event` (`bosun lane wait`) from the same caller terminal runs `hc rm` on it once it has finished
  (every hc call made under the seen-file lock times out after 35 s, and the reap pass stops after 35 s in all;
  an entry it cannot finish is retried by each later wait until it is removed or hc says not_found). A caller with no seen file (no `$HC_TERMINAL_ID`, or no store)
  or a different terminal keeps nothing: run `hc rm <address>` by hand.
- `list` -> `hc ls --json` + `hc get --json` per terminal (ls omits labels), kept when any `bosun.*` label
  is set; a terminal once found to carry none is not asked again.
- A lost link leaves a machine's terminals out of `hc ls`. A lane in the caller's seen file that is on
  another machine and not listed counts as exited only when `hc get` says finished or `not_found`;
  otherwise, or when the machine's state is not `connected`, it is listed as `unknown` and makes no event
  ([docs/multi-host.md](docs/multi-host.md)).
- `next_event` -> a diff of the lane terminals against what was last seen; if nothing changed,
  `hc wait --children any --json`, then the diff again (see the class docstring). What was last seen, and
  events found but not yet returned, are kept in `<state dir>/herdr/seen-<caller terminal>.json` (written
  atomically and fsynced, under a lock). The diff runs before the wait because a change made between two
  calls may be no news to `hc wait`. A lane with a parent is started with `--no-notify`, so hc types no
  notes of its own about it into the parent's input. That does not stop the lane itself: hc tags its first
  message with `reach="hc send <parent> ..."`, so `spawn` ends the task of such a lane with an instruction
  not to `hc send` the parent but to write its report and end its turn. A lane with no parent
  (`--no-parent`), spawned from an hc terminal (`$HC_TERMINAL_ID`) and not a coordinator, is told the same
  about that terminal, since hc may tag it with the caller's reach too. This is an instruction to the agent,
  not a block: hc still accepts the send.

  The guarantee: a caller in a terminal (`$HC_TERMINAL_ID` set, as a coordinator is) gets each lane.asked,
  lane.stuck and lane.exited of a lane its file knows at most once across separate `bosun lane wait` calls,
  and once in practice. Its gaps:
  - No caller terminal (a shell, a script, cron): memory only, as before this file existed, so only changes
    during one call are seen. A shared file would let `lane wait --project A` consume project B's events.
  - One project set per caller terminal: the file is keyed on the terminal only, and `next_event` takes
    every lane on the machine, while `bosun lane wait` drops the events of lanes outside its `--project`
    filter after the adapter has marked them taken. A terminal that waits with `--project A` and later
    with `--project B` (or from another project directory) loses B's events that the first call took. A
    coordinator with one project per terminal, the normal case, is not affected. Fixing it means passing
    the project set through the port into the file's key; left out of scope for now (bosun-hka.25).
  - At most once: an event is written as taken when `next_event` returns it, before the CLI prints it. A
    process killed in between (milliseconds; timeouts land in `hc wait`, which takes nothing) loses it.
  - A lane the caller's file does not know yet (opened from a shell, or before the coordinator moved to a
    new terminal and so a new file) is reported on first sight only if it is blocked or in error. One that
    already finished is only recorded: no lane.exited. A lane that wrote its report is still found by the
    report-file scan.
  - Cost: every call runs `hc ls --all`, plus `hc get` only for a terminal it has not seen yet (a live one,
    or a finished one its file knows as not yet exited). Lanes it knows are read from `hc ls`; terminals
    without a `bosun.*` label are remembered in the file and not asked again.
  - A lane closed by another terminal (so another seen file) whose terminal is then removed is still a
    lane.exited for this caller; `bosun lane wait` drops events of lanes that are no longer open.
  - Files of terminals that are gone are not pruned (one small file per coordinator terminal).
- `caller_address()` (optional, outside the port) -> `$HC_TERMINAL_ID`, so `bosun lane open` run by a
  coordinator makes it the lane's parent.
- `install_persona` -> `~/.config/herdr-core/templates/bosun-<role>-<tier>-<hash>.md`, the hash taken over
  command and persona: lanes that differ never share a file, an identical one is reused. Each install also
  removes hashed templates, and old unhashed `bosun-<role>-<tier>.md` ones, that no terminal in `hc ls --all`
  was started from and that were not installed in the last hour. Only files whose frontmatter shows bosun
  wrote them are removed; other files in the folder are left alone.

hc limits: no env flag (env is applied via `env K=V` on a plain launch; a template launch with env is refused
with a PortError, since a template cannot carry it); a plain launch cannot carry
a first message, so the task is sent after `hc wait` for readiness, while a template launch passes the task to
`hc run` and never waits-then-sends. `spec.files` is placed by the pipeline, not the adapter. The template's
`command` is one string (hc's manual: "`command` (including model)").
Integration test: `BOSUN_HERDR_IT=1 python -m unittest tests.test_herdr_orchestrator` (spawns `sleep`, kills it).

## The sidebar: `mods/bosun-sidebar`

A tree of every bosun project on this machine. Until the first `bosun status` returns, a sidebar with no project
to draw says "Loading…"; after that, failed or not, it says how to start one (`bosun project init`).

```
Needs you                           1
  ● bosun  eny.6          needs you
─────────────────────────────────────
bosun                         4 ready
  ● coordinator
    ● Herdr sidebar: nested projects > …
      bosun-hka.3 · reported · stand…           #9 …
      ● reviewer
        deep                                    #9 …
    ● CLI: bosun lane open|wait|send|list…
      needs you  bosun-eny.6 · deep
orchard      [ratchet · build]  2 ready
  ● Faster import of large CSV files
    orc-12 · standard                           #41 ✓
Other agents                                  3
```

- **Needs you**, above the first project: one row for each coordinator or lane, of any project, whose dot is
  needs-you (a blocked agent, or a report mark), folded or not, with its project, label and mark. The label
  is the issue id, or "coordinator"; a reviewer's is its lane id, as is that of rows that would otherwise
  read the same. A leading "<project>-" is left off, and the tooltip has the full id. Five rows show; "N more"
  opens the rest. Click and right-click do what they do on the lane's own row, which stays in the tree. With
  nothing blocked the group is not there. The rail has none: it draws every dot.
- A 1 px line in the theme's border color, with a little space around it, stands before every project after
  the first and before "Other agents"; the rail has the same line between projects.
- Each project shows its count of workable ready issues (epics and decisions are not counted); click
  "N ready" to fold open a Ready group above the coordinator: a priority chip (P0 red, P1 amber), the
  issue id and the title. Click an issue to read `bd show` for it in a dialog (Esc or ✕ closes it).
- Each project shows while the ratchet is on, a badge with its phase.
- Each lane shows a status mark (working a spinning arc, needs-you and done a dot, idle a ring, a grey ring
  when exited or not seen) and its title; on the second line its issue id, phase when not plain "started", its
  model from the status file (or the terminal's `bosun.model` label), and its PR
  number with a mark for checks (✓ passing, ✗ failing, … pending; color by state). The branch and phase are in the
  row's tooltip, with the tier. The model is the model part alone (`deepseek-v4-pro`) on the project's default
  harness (the harness of its `standard` tier), else `harness:model` (`claude:opus`); a lane from before the label
  shows its tier instead. A lane's reviewers nest under it, beside a 1 px guide line in the border color (each
  level of project, coordinator, lane and reviewer is indented 10 px), and leave the issue id to the row above. A marked row with a PR leaves the model
  off line 2 when the issue id is there.
- A lane's title, and the word "coordinator", are muted while idle, done, exited or not seen, and in the text color
  while working or needs-you. The muted color is the theme's with a little of the text color mixed in, to
  read at 4.5:1.
- **Another machine:** a lane that `bosun status --json` places on another machine (`machine`) names it on
  line 2 ("on <machine>", after the issue id), in its tooltip and rail tooltip, and on its "Needs you" row.
  A marked row with its own PR badge drops the issue id to make room; at narrow widths or with a long name the
  machine can still be cut there or on the "Needs you" row, where it gives way before the project name. The
  tooltip has it in full. When the lane's state is unknown, the tooltip says "not connected", unless the lane
  has no terminal yet or its machine has another live terminal in the window. A lane that is lost alone on its
  machine reads the same way, connected or not. A local lane, the coordinator, a closed lane under "Open PRs" and the view without the CLI say nothing about machines.
- **Time in state:** how long a lane or coordinator has been as its terminal says, as "45s", "12m", "3h" or
  "2d". A working row's line 2 ends with it, never cut; a blocked one's starts "needs you · 12m", or the report's mark with
  the age (with a PR badge and no mark, the age alone). On such a line the model is left off and the issue id
  drops the project's prefix, so the line is not cut sooner. The coordinator says it at the end of its one
  line, in place of its model (its tier from before the label). Idle and done rows say it in the tooltip only, "Needs you" rows next to their
  mark. An exited or unseen lane, or one whose time nothing knows, shows none. The time is Herdr's
  (`agents()`'s `since`); a lane with no pane yet is not there, so the sidebar asks `hc get` for its
  `status_ms` when its status changes and every 45 s. A state that left and came back between two looks keeps
  the older time until the next 45 s pass.
- A lane whose report says `status: blocked`, `failed` or `needs-tier`, or `verdict: block`, starts its second
  line with "needs you", "failed", "needs tier" or, for a review, the count of its worst findings ("2 blockers",
  "1 major"), in a needs-you red mixed with the text color, in place of the phase "reported". Its dot turns needs-you unless
  the agent is working, folded rows show it too, and the tooltip says the mark and the report's summary (cut
  at 160 characters). A folded lane's tooltip also lists the marks of the lanes under it. `bosun lane send`
  to the lane clears the mark.
- A lane closed with its PR still open moves to a folded "Open PRs · N" group under the project's lanes. Folded,
  the header ends with a PR icon in the color of its worst PR (red failing, amber pending, blue passing; none for
  a draft or unchecked one, where the rail shows a dim icon); the rail shows the same icon, never a lane mark, and nothing spins. Open it for
  one row per PR, with the PR number and its checks. Right-click a row for its menu.
- Click a row to focus that agent. A row with no terminal left (sample data, a merged lane, an ended terminal with no pane)
  gets an info toast instead, naming the lane, the cause and whether the menu has a report or PR.
  Right-click a lane, coordinator or Open PRs row for a menu: Peek, Open in a tab, Show report (or brief), Open PR (GitHub pull URLs only), Copy branch, Copy lane id. It stays open on the row it belongs to (highlighted), hangs below the row and covers the rows under it until closed. Escape or a click outside closes it. Nothing in it changes the lane. It is mouse only for now: the rows are not keyboard reachable either (bosun-8wt). Other agents and the rail dots peek on right-click.
- A lane is started without a pane, so the
  first click gives it one: the sidebar labels its terminal `herdr.space=bosun-<project>` and
  `herdr.tab=<project>.<lane id>`, Herdr adopts it as a new tab of the project's space, and it is focused
  (`open.js`). **From then on, closing its pane, its tab or the project's space ends the lane's program.**
  To put it away and keep it running, send it back (the pane's menu, "Send back"); it loses those labels
  and gets them again on the next click.
- Chevrons fold projects and lanes; folds are kept across restarts. Agent navigation (`agent.next`,
  `agent.select`) follows the tree's order. Agents that aren't bosun lanes sit in a folded "Other agents"
  group.
- Narrower than 160 px, it becomes a rail of status marks.

Data: live status comes from Herdr itself (`agents()`, `terminals()` and their `bosun.*` labels). PRs,
the queue and the ratchet come from `bosun status --json` (shape: `docs/status-json.md`), run again when
anything under the state directory (`$XDG_STATE_HOME/bosun`, else `~/.local/state/bosun`) changes, and
every 45 s while the window is visible. Without the CLI, or when it fails, the sidebar shows the live
lanes from their labels and says so in a dim line.

Props: `{"fixture": "<path>"}` reads a status JSON file instead of running bosun (and watches its
folder), for working on the sidebar; `{"stateDir": "<dir>"}` watches another state directory.

## Install

Herdr's own layouts are read-only, so the sidebar comes with its own layout, `layouts/bosun.json`: Herdr's
`main` with the Agents list replaced by the bosun tree (Spaces stays above it). **Copy** both into Herdr's
folder; never link them into your checkout, because then a write to the checkout (a lane, a reviewer, a
`git pull`) changes your live app, and the other way round.

Coming from links? Remove the two links first (`cp` refuses with "same file" while they exist):

```sh
rm -f ~/.config/herdr-app/mods/bosun-sidebar ~/.config/herdr-app/layouts/bosun.json
```

Then install, and later update after a `git pull`, with the same lines (the `rm -rf` drops files removed upstream):

```sh
rm -rf ~/.config/herdr-app/mods/bosun-sidebar
cp -rf ~/code/bosun/adapters/herdr/mods/bosun-sidebar ~/.config/herdr-app/mods/
cp -f  ~/code/bosun/adapters/herdr/layouts/bosun.json ~/.config/herdr-app/layouts/bosun.json
herdr-app check ~/.config/herdr-app/mods/bosun-sidebar
herdr-app do layout.switch '{"name":"bosun"}'     # or Settings > Look, or ctrl-shift-l
```

To try it on sample data without the CLI, set the block in your copy of the layout to
`"content": {"mod": "bosun-sidebar", "props": {"fixture": "<your herdr-app folder>/mods/bosun-sidebar/fixture.json"}}`
(a copy's own `fixture.json`, an absolute path; `~` means the current HOME).

### Rendering it as a reviewer or lane

Never write to `adapters/herdr/layouts/` in the main checkout, and never touch `~/.config/herdr-app`, the
owner's window or their core (no `do`, `shot`, `ls` or `status` without the private environment below).

**No window needed:** `adapters/herdr/tests/check-fixture.sh` renders the mod's fixture and checks it
(changes nothing outside a temp dir); `herdr-app check <mod folder>` loads a mod once.

**A real window:** run a second window with its own core, on its own virtual display, all in one subshell
so nothing leaks into your shell. Every Herdr command starts with `"$@"`, set to `env -i` and only the
private folders and the virtual display: a lane's shell carries `HC_*`, `HERDR_*` and session variables that
can point at the owner's core or window (`hc` follows `HC_SOCKET`). `"$@"` is a plain command, so `$!` is the
window itself. Never `export HOME` here, and never run `herdr-app` or `hc` without `"$@"`. From your own worktree:

```sh
(
  shots=$PWD/.bosun/lanes/YOUR-LANE-ID   # set your lane id: the dir is gitignored; a shot elsewhere leaves the worktree dirty
  priv=$(mktemp -d)
  Xvfb -displayfd 3 -screen 0 1400x900x24 -nolisten tcp 3>$priv/disp 2>$priv/xvfb.log & xvfb=$!
  for _ in $(seq 20); do [ -s $priv/disp ] && break; sleep 1; done
  [ -s $priv/disp ] || { cat $priv/xvfb.log >&2; echo "Xvfb did not start" >&2; kill $xvfb 2>/dev/null; rm -rf "$priv"; exit 1; }
  apphome=$priv/home/.config/herdr-app
  # clean environment: nothing from this shell (HC_*, HERDR_*, D-Bus, Wayland) reaches Herdr
  set -- env -i PATH="$PATH" LANG="${LANG:-C.UTF-8}" DISPLAY=":$(cat $priv/disp)" HOME="$priv/home" \
    XDG_RUNTIME_DIR="$priv/run" XDG_CONFIG_HOME="$priv/home/.config" XDG_STATE_HOME="$priv/home/.local/state" \
    XDG_DATA_HOME="$priv/home/.local/share" HERDR_APP_HOME="$apphome"
  mkdir -p $apphome/mods $apphome/layouts $priv/home/.local/state $priv/home/.local/share $priv/run
  chmod 700 $priv/run
  cp -rf adapters/herdr/mods/bosun-sidebar $apphome/mods/
  cp -f  adapters/herdr/layouts/bosun.json $apphome/layouts/
  # a fixture prop goes in $apphome/layouts/bosun.json, as an absolute path under $apphome
  "$@" herdr-app > $priv/app.log 2>&1 & app=$!
  for _ in $(seq 20); do "$@" herdr-app status >/dev/null 2>&1 && break; sleep 1; done
  "$@" herdr-app status >/dev/null 2>&1 || { cat $priv/app.log >&2; echo "herdr-app did not start" >&2; kill $app $xvfb 2>/dev/null; rm -rf "$priv"; exit 1; }
  "$@" herdr-app do layout.switch '{"name":"bosun"}'
  "$@" herdr-app shot "$shots/sidebar.png"
  kill $app; sleep 1; "$@" hc server stop; sleep 1; kill $xvfb; rm -rf "$priv"
)
```

What isolates it: the virtual display (the window cannot appear on the owner's screen), and a private
`HOME` and `XDG_RUNTIME_DIR` (the window and its core get their own config, state and sockets; checked: its
core had another id and no terminals, and the owner's window, core and config were unchanged). Its sidebar has
no lanes, so use the fixture prop for data. Stop only what you started: `kill` the window first, then `"$@" hc server stop` in
that subshell stops the private core (the other way round, the window restarts it), then `kill` Xvfb, by the pids you saved. Check with `pgrep -a herdr` that only the
owner's processes remain.

To remove: delete the two copies and switch back to `main`.

## Tests

```sh
node --test 'adapters/herdr/tests/*.test.js'     # the tree builder (no dependencies)
adapters/herdr/tests/check-fixture.sh            # herdr-app check, rendering fixture.json
herdr-app check adapters/herdr/mods/bosun-sidebar
```
