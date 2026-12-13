# First live check of the Orca adapter

Nothing in this adapter has run against a live Orca yet. This is the script for the first run: each step,
and what it should show. It opens two real agents in your Orca (tier `swift`), and takes one scratch repo,
which it removes again. Your own bosun config and state are not touched.

Run it all in one Orca terminal (so the check also covers a starter inside Orca), with Orca running and
agent hooks on (`orca-ide agent hooks --help`). Stop at the first step that shows something else and note
what you saw.

## 0. Version: the tested floor

```bash
orca-ide --version
```

Shows a version (the adapter was written against 1.4.308). **Note it**: when this check passes, it is the
floor to record in `README.md`.

## 1. A scratch project on Orca

```bash
export BOSUN_SRC=/path/to/bosun          # the checkout under test
export T=$(mktemp -d)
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
printf '%s\n' 'Live check. Wait 60 seconds (`sleep 60`), then write your report to <report path> with status done and end your turn. Change no tracked file.' > "$T/brief.md"
bo lane open "$ISSUE" --role builder --tier swift --lane live-b --brief "$T/brief.md"
orca-ide terminal list
```

`open` prints `live-b term_... <branch>` and no warning. In Orca: a new worktree under the project, with
**two** tabs: the lane's (titled `live-b`, the agent running) and the idle one Orca opens itself.

**The first message reaches the agent, never a bare shell.** Look at the lane's tab: the brief's
instruction is in the agent's input history, and no shell line tried to run it (`command not found`, a
stray `>` prompt). `export H=term_...` (the address `open` printed), then:

```bash
orca-ide terminal read --terminal "$H" --screen
orca-ide agent list
```

The screen is the agent's, and `agent list` has a row for it with state `working`. If `open` instead
warns that the message was not delivered, check the tab before doing anything: was it still booting (the
boot race), stopped at a trust or permission prompt, or did Orca not list the agent (no agent hooks)?

While it still works, let bosun see it once (a lane first seen already finished is only recorded):

```bash
bo lane wait --timeout 5          # exit 2: "bosun: timeout: no lane event"
ls "$T/state/bosun/orca/"         # seen-term_<yours>.json
```

No `seen-` file means your own terminal has no `ORCA_TERMINAL_HANDLE`.

## 3. Wait wakes on the report

```bash
bo lane wait --timeout 600
```

About a minute later: `lane.reported live-b orchard status=done ... report=.../report.md`.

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

**A permission menu** (if this agent asks before running commands): send something that needs a yes and
run `wait`: it shows `lane.asked live-b orchard`. `bo lane send` now fails with `agent_prompt_blocked`.
Answer the menu in the tab.

**A timed-out send** cannot be forced. If `send` ever says "the text may have arrived", look at the tab
before sending again, and note whether it had arrived.

## 5. One reviewer lane

```bash
printf '%s\n' 'Live check. Write your report to <report path> with status done and verdict approve, then end your turn. Change nothing.' > "$T/review.md"
bo lane open "$ISSUE" --role reviewer --tier swift --lane live-r --brief "$T/review.md" --commit "$(git rev-parse HEAD)"
bo lane wait --timeout 600
git -C "$T/orchard" worktree list
```

`open` prints `live-r term_... <sha>`; its first message arrives as in step 2. `wait` shows
`lane.reported live-r ... status=done`. The review worktree is `(detached HEAD)`.

## 6. Exit, then close both

Quit the agent in the reviewer's tab (`/exit`), then close the tab, and:

```bash
bo lane wait --timeout 30
```

Shows `lane.exited live-r orchard`. Quitting the agent alone gives no event (the tab's shell lives on:
`--keep-open`): note what `orca-ide agent list` shows then.

```bash
bo lane close live-r --outcome abandoned --reason "live check"
bo lane close live-b --outcome abandoned --reason "live check" --force
bo lane list
orca-ide worktree list --repo "path:$T/orchard"
orca-ide terminal list
git -C "$T/orchard" worktree list; git -C "$T/orchard" branch
```

No open lanes; Orca lists neither lane worktree and neither of their tabs (**the idle tab goes with its
worktree**); git shows the main checkout and `main` only.

## 7. Clean up

```bash
orca-ide repo hide --repo "path:$T/orchard"
cd ~ && rm -rf "$T"               # removes the links in $T/config, not what they point at
unset -f bo; unset T ISSUE H BOSUN_SRC
```

## Send back

- the `orca-ide --version` output;
- whether `ORCA_TERMINAL_HANDLE` was set, in your terminal and in the lane's;
- any step that differed, with what you saw: above all the boot race, a timed-out send, and whether the
  extra idle tab per worktree bothers you.
