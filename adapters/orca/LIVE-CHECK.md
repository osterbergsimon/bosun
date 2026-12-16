# Live check of the Orca adapter

This script first ran on 2026-12-13 against a live Orca (results in [README.md](README.md)) and is kept for
reruns: each step, and what it should show. It opens up to three real agents in your Orca (tier
`standard`) on a scratch repo, and removes the lanes and the repo again; step 10 says what stays behind.
Your own bosun config and state are not touched.

It was also run headless on 2026-12-14 with Orca 1.4.308, both ways: from the server tarball and from a
desktop install with `ORCA_SERVE_RUNTIME=orcad` (results in
[README.md](README.md#what-works-and-what-does-not)). Headless, there is no sidebar to look at, and step 8
is stopping and starting `serve` (shown below as `orca-ide`; on a box with the server tarball linked as
`orca-server`, use that command or its own name in your PATH).

Run it in bash or zsh, all in one Orca terminal (so your own terminal's handle is checked too), with Orca
running and agent hooks on (`orca-ide agent hooks --help`).

- **A permission menu** can come up in any step, if your Claude settings ask before a command or a file
  write. `lane wait` then shows `lane.asked <lane> orchard` instead: answer the menu in that lane's tab and
  run the same `wait` again. Step 7's lane `live-c` is the exception: `lane wait` never shows its menus.
- **Anything else that differs:** stop, note what you saw, and go to
  [If you stop early](#if-you-stop-early). Do not delete the scratch folder before that.

## 0. Version: the tested floor

```bash
orca-ide --version
```

Shows a version (the adapter was written against 1.4.308). **Note it**: when this check passes, it is the
floor to record in `README.md`.

## 1. A scratch project on Orca

```bash
export BOSUN_SRC=/path/to/bosun          # the checkout under test
export T=$(mktemp -d); echo "$T"        # keep this path: a new shell needs it
# A config folder of our own that still shows orca-ide, git and the rest their real settings.
mkdir "$T/config" "$T/state"
for f in "${XDG_CONFIG_HOME:-$HOME/.config}"/*; do ln -s "$f" "$T/config/"; done
rm -f "$T/config/bosun"                  # the link only
mkdir "$T/config/bosun"
printf 'orchestrator = "orca"\nworkspace = "orca-worktree"\n' > "$T/config/bosun/config.toml"
bo() { XDG_CONFIG_HOME="$T/config" XDG_STATE_HOME="$T/state" "$BOSUN_SRC/bin/bosun" "$@"; }

git init -q -b main "$T/orchard" && git init -q --bare "$T/origin.git" && cd "$T/orchard"
git remote add origin "$T/origin.git"
bd init --prefix demo --skip-hooks --skip-agents --non-interactive
bo project init --key DEMO
git add -A && git commit -qm "scratch project" && git push -qu origin main
bd create --title "Say hello" --description "Write the report; change nothing." --type task
orca-ide repo add --path "$T/orchard"
bo doctor
```

`bd create` prints the issue id (`demo-...`): `export ISSUE=demo-...`. `doctor` shows
`orchestrator: orca`, `workspace: orca-worktree` and the project. If it says the folder is untrusted, run
`claude` once in `$T/orchard`, accept, quit, and run `bo doctor` again.

## 2. One builder lane

```bash
printf 'Live check. Run `until [ -e "%s/go" ]; do sleep 2; done` in the foreground with the longest timeout your shell tool allows (if it times out, run it again), then write your report to <report path> with status done and end your turn. Change no tracked file.\n' "$T" > "$T/brief.md"
bo lane open "$ISSUE" --role builder --tier standard --lane live-b --brief "$T/brief.md"
bo lane wait --timeout 5          # exit 2: "bosun: timeout: no lane event"
```

The lane's agent now waits for a file that step 3 creates, so it stays `working` while you look.

Run all three at once: the `wait` lets bosun see the lane while it works (a lane first seen already
finished is only recorded). `open` prints `live-b term_... <branch>` and no warning. In Orca: a new worktree
under the project, with **two** tabs: the lane's (titled `live-b`, the agent running) and the idle one Orca
opens itself.

**The first message reaches the agent, never a bare shell.** Look at the lane's tab: the brief's
instruction is in the agent's input history, and no shell line tried to run it (`command not found`, a
stray `>` prompt). `export H=term_...` (the address `open` printed), then:

```bash
orca-ide terminal read --terminal "$H" --screen
orca-ide agent list
ls "$T/state/bosun/orca/"         # seen-term_<yours>.json
```

The screen is the agent's, and `agent list` has a row for it with state `working`. No `seen-` file means
your own terminal has no `ORCA_TERMINAL_HANDLE`. If `open` instead warns that the message was not
delivered, check the tab before doing anything: was it still booting (the boot race), stopped at a trust or
permission prompt, or did Orca not list the agent (no agent hooks)?

## 3. Wait wakes on the report

When step 2's checks are done, let the agent go on:

```bash
touch "$T/go"
bo lane wait --timeout 600
```

Once the agent has written its report: `lane.reported live-b orchard status=done ... report=.../report.md`.
If this shows `lane.reported live-b orchard` with no `status=`, the agent's shell timed out and its turn had
ended: run the same `wait` again.

## 4. Send, and a turn end without a report

```bash
bo lane send live-b 'Run `sleep 20; echo "${ORCA_TERMINAL_HANDLE:-unset}"`, tell me what it printed, and end your turn. Write no report.'
bo lane wait --timeout 600
```

`send` prints `sent to live-b`, and the text appears once in the lane's tab. `wait` returns when the turn
ends (20 s or more, not at once): `lane.reported live-b orchard`, with no `status=`. That event is from
`next_event`, not from the report file. The tab shows the lane's handle, the same as `$H`: **note whether
it was set**.

```bash
bo lane wait --timeout 15         # exit 2: the same turn end is not given twice
```

**The whole persona arrived.** It reaches the agent as one long, multi-line word on the command line
that Orca types into your shell:

```bash
tail -n 1 "$BOSUN_SRC/personas/builder.md"
bo lane send live-b 'Quote the last line of the instructions appended to your system prompt, then end your turn.'
bo lane wait --timeout 600
```

The agent's tab quotes the line `tail` printed. `wait` shows `lane.reported live-b orchard`.

**A send at a permission menu** (skip if your agents never ask):

```bash
bo lane send live-b 'Run a shell command that needs my permission, then end your turn.'
bo lane wait --timeout 600        # lane.asked live-b orchard
bo lane send live-b 'still there?'   # fails: agent_prompt_blocked
```

Answer the menu in the tab, and take that turn end before going on:

```bash
bo lane wait --timeout 600        # lane.reported live-b orchard
```

**A timed-out send** cannot be forced. If `send` ever says "the text may have arrived", look at the tab
before sending again, and note whether it had arrived.

## 5. One reviewer lane

```bash
printf '%s\n' 'Live check. Write your report to <report path> with status done and verdict approve, then end your turn. Change nothing.' > "$T/review.md"
bo lane open "$ISSUE" --role reviewer --tier standard --lane live-r --brief "$T/review.md" --commit "$(git rev-parse HEAD)"
bo lane wait --timeout 600
git -C "$T/orchard" worktree list
```

`open` prints `live-r term_... <sha>`; its first message arrives as in step 2. `wait` shows
`lane.reported live-r ... status=done`. The review worktree is `(detached HEAD)`.

## 6. An agent that quits, then a closed tab

In the reviewer's tab, quit the agent (`/exit`). Then:

```bash
bo lane wait --timeout 15         # exit 2: the tab's shell lives on (--keep-open), so no event
orca-ide agent list               # note what it shows for live-r now
```

Close the reviewer's tab, and:

```bash
bo lane wait --timeout 30         # lane.exited live-r orchard
bo lane close live-r --outcome abandoned --reason "live check"; echo "exit $?"
```

`close` prints `live-r closed (abandoned, workspace removed)` and exits 0: a closed tab counts as stopped.

## 7. A lane with a parent

`BOSUN_LANE` opens a lane as if `live-b` had started it:

```bash
bd create --title "Say hello again" --description "Write the report; change nothing." --type task
```

`bd create` prints the issue id: `export ISSUE2=demo-...`. Then:

```bash
printf '%s\n' 'Live check. Write your report to <report path> with status done, then end your turn. Change nothing.' > "$T/child.md"
BOSUN_LANE=live-b bo lane open "$ISSUE2" --role builder --tier standard --lane live-c --brief "$T/child.md"
```

`live-c` belongs to `live-b`, not to you, so your `wait` shows only its report, never `lane.asked` or
`lane.exited`. Watch the `live-c` tab until its agent ends its turn, answering any menu there, then run:

```bash
bo lane wait --timeout 600        # lane.reported live-c orchard status=done
```

In Orca's sidebar, `live-c`'s worktree is nested under `live-b`'s.

**Orca's sidebar.** `live-c`'s worktree shows the name `live-c · builder`, the comment
`demo-... · standard · reported` and the board status in review. Note the comment and status `live-b` shows,
then change `live-b`'s comment by hand in Orca, run `bo lane send live-b 'Say ok and end your turn.'`,
`bo lane wait --timeout 600` and `bo status`: your comment stays.

## 8. Restart Orca with a lane open (optional)

This stops whatever else runs in your Orca, so skip it if that matters now, and say so. Note `$T` and `$H`,
quit Orca, start it again, and in an Orca terminal set `BOSUN_SRC`, `T`, `H` and the `bo` function again
(step 1) and `cd "$T/orchard"`.

```bash
orca-ide terminal list            # is $H still listed, or did live-b get a new handle? Is live-c's tab listed?
bo lane close live-c --outcome abandoned --reason "live check" --force; echo "exit $?"
ls -l /proc/[0-9]*/cwd 2>/dev/null | grep '(deleted)'    # Linux: processes left in a removed folder
bo lane wait --timeout 30         # exit 2 is right; lane.exited live-b means the restart read as an exit
bo lane send live-b 'Say ok and end your turn.'
bo lane wait --timeout 600        # lane.reported live-b orchard
```

Do not open `live-c`'s tab before its `close`: the point is what `close` does with a tab Orca has not
shown since the restart. It should print `live-c closed (abandoned, workspace removed)` and exit 0. **Note**
the exit status and any error, whether `terminal list` showed `live-c`'s tab just before, whether Orca still
shows the tab afterwards, and any process listed in `live-c`'s removed worktree. On a stale handle `close`
takes "not in `terminal list`" as stopped, and that list is what Orca reports, not a check of processes. A
`close` that fails to stop the terminal exits 1 but still closes the lane and tries to remove its worktree.

Note what each other command shows. A new handle for your own terminal starts a new `seen-` file, which
hides an exit: say if that happened.

## 9. Close the rest

`live-r` was closed in step 6, and `live-c` in step 8. If you skipped step 8, close `live-c` here too.

```bash
bo lane close live-c --outcome abandoned --reason "live check" --force    # only if you skipped step 8
bo lane close live-b --outcome abandoned --reason "live check" --force
bo lane list
orca-ide worktree list --repo "path:$T/orchard"
orca-ide terminal list
git -C "$T/orchard" worktree list; git -C "$T/orchard" branch
```

No open lanes; Orca lists no lane worktree and none of their tabs (**the idle tab goes with its
worktree**); git shows the main checkout and `main` only.

## 10. Clean up

```bash
orca-ide repo hide --repo "path:$T/orchard"
cd ~ && rm -rf "$T"               # removes the links in $T/config, not what they point at
unset -f bo; unset T ISSUE ISSUE2 H BOSUN_SRC
```

What stays behind:

- **The project in Orca.** `repo hide` only takes it out of the sidebar: `orca-ide repo list` still lists
  it, with a path that no longer exists. The CLI has no command to remove it; remove it in the Orca app if
  your version offers that (not checked).
- **Claude's folder trust**, if you accepted it: the `projects` entry for `$T/orchard` in `~/.claude.json`
  (`$CLAUDE_CONFIG_DIR/.claude.json` if set). It points nowhere; delete it by hand if you like. The
  agents' session logs stay under `~/.claude/projects/` too.

## If you stop early

Agents, worktrees and tabs are still there, and bosun needs `$T` to remove them. From `$T/orchard` (in a
new shell, set `BOSUN_SRC`, `T` and `bo` again as in step 1):

```bash
bo lane list
bo lane close <lane> --outcome abandoned --reason "live check" --force    # each lane listed
orca-ide worktree list --repo "path:$T/orchard"
orca-ide terminal list
```

Only the main checkout should be left, with no tab of a lane. If something is (a failed open or close), remove
it by hand, and note that you had to:

```bash
orca-ide worktree rm --worktree "path:<the lane worktree>" --force
orca-ide terminal close --terminal <handle> --tab
```

Then do [step 10](#10-clean-up).

## Send back

- the `orca-ide --version` output;
- whether `ORCA_TERMINAL_HANDLE` was set, in your terminal and in the lane's;
- whether the persona arrived whole, `live-c` was nested, and what the restart did (or that you skipped it);
- what `close` did after the closed tab (step 6) and after the restart (step 8);
- any step that differed, with what you saw: above all the boot race, a timed-out send, and whether the
  extra idle tab per worktree bothers you.
