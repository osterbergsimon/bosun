# The Herdr adapter across machines

What the adapter can and cannot do when lanes run on another machine. Facts about hc were tested with
hc 0.1.23 on 2026-12-11, against one real remote machine or, for bare parent ids and templates, a
loopback machine; anything marked **untested** was not. `<hub>` and `<remote>` stand for machine names.

**Today: a remote lane is started from its parent's own terminal; with no parent it is refused.** The adapter's `spawn` never passes
a parent that hc would look up on the target machine, and copies the persona template there:

- A lane with a parent can be placed on another machine only from that parent's terminal (the
  coordinator's own). Any other parent is refused before anything starts. See [Parenting](#parenting).
- A templated launch copies the template to the target first, or the spawn is refused. See
  [Persona templates](#persona-templates).
- Before a lane goes to another machine, the core reads that machine's bosun config with `read_file`
  (`hc file read --on`) and refuses the lane unless it opts in. See
  [Lanes from another machine's coordinator](#lanes-from-another-machines-coordinator).
- `bosun lane open --machine <remote>` prepares the lane's workspace there (a clone of origin and a
  worktree), writes its brief, and first checks the programs the lane needs on that machine's PATH. The
  adapter does that with `run_command` (`hc exec --on`) and `write_file` (`hc file write --on`). See
  [A lane's workspace on another machine](#a-lanes-workspace-on-another-machine).

## Model

- The **hub** is the machine where the coordinator's hc core runs. Other machines are added to it with
  `hc machine add`.
- A terminal on another machine is addressed as `machine/tN`. A machine name resolves only on the
  machine it is used on, so the adapter must always store and use full addresses.
- `$HC_TERMINAL_ID` is a local id (`t1`), not a full address.

## What each side can reach

**Hub to machine: everything.** `run --on` (with labels, `--keep` and a parent), `send`, `read`, `get`,
`wait`, `kill`, `rm`, `put`, `exec --on` and `file read|write|edit --on`. On the hub, `hc ls --all` lists
terminals on connected machines, including ones that other remote terminals started there, and
`hc wait --children any` sees remote children end.

**Machine to hub: little.**

- Only `send`, `read`, `get` and `wait`, and only to hub terminals that have started at least one
  terminal on that machine. Once is enough: the right stays after that child is gone.
- Anything else is `denied` (exit 1).
- There is no `run`, `exec`, `file` or `put` towards the hub: a remote core has no machine entry for the
  hub ("unknown machine").

## Parenting

- With `--on`, `--parent` must name a terminal on the target machine.
- Without `--parent`, the parent is the caller. So the only hub terminal that can parent a remote lane is
  the one that runs `hc run --on`.
- The lane finds its parent with `hc get $HC_TERMINAL_ID` (`parent: "<hub>/tN"`).
- Parent death crosses machines (`die_with_parent`). Lanes started with `--outlive-parent` survive their
  coordinator.

**What the adapter's `spawn` does.**

- On another machine (`spec.machine`) it never passes `--parent` itself: hc looks the id up on the
  **target**, where a bare `t1` names whatever terminal has that id (the lane would become that
  stranger's child and its `hc send` to its parent would be typed there, with no error) and a qualified
  `<hub>/tN` is refused with `unknown machine`.
- With a parent in the spec, it starts the lane only when that parent is the caller's own terminal
  (`$HC_TERMINAL_ID`), leaving hc's default parent, the caller, in place, which is the right one. It keeps
  `--outlive-parent --no-notify`. Any other parent is refused with a PortError before anything starts.
- Without a parent in the spec, it refuses with a PortError: a remote lane with no parent has nobody to report to, and it is not shown that Herdr gives it a pane.
- A lane with a parent is told to write its report and end its turn, not to `hc send` its parent. That
  is an instruction, not a block: hc still accepts the send, and it reaches the hub terminal that
  started the lane.

So `bosun lane open` from a coordinator terminal parents a remote lane correctly; from a plain shell,
cron or another terminal a lane with a parent cannot be placed remotely.

## Persona templates

A template named in `hc run --on` is looked up on the **target** machine. `install_persona` writes it only
to `~/.config/herdr-core/templates` on the hub, so before a remote templated launch `spawn` copies the
template from the hub's templates folder to the same path on the target (`hc file write --on`). If the
template is not in the hub's folder, or the copy fails, the spawn is refused with a PortError. Copies on
the target are not pruned.

## Staging files and running commands

- `hc file write --on <remote>` writes a file and makes its folders. `hc file edit` changes one.
- `hc exec --on <remote>` runs a command: 60 s by default, 600 s at most. A clone of a big repository may
  not fit; use `hc run --on` for that. Its stdout and stderr come back base64 in `--json` output, with
  `code`, `signal`, `timed_out` and `truncated`. Its environment is the remote core's, not a login shell's.
- `hc put` is not for `spec.files`: it lands in the terminal's private files folder, not the worktree,
  and is removed with the terminal.

## The remote environment

A terminal's `PATH` comes from the remote login profile. Do not assume any tool is there. On the tested
machine (a NixOS root account) `~/.local/bin/hc` was not on `PATH`, and neither were `bosun`, `bd`, `gh`,
`python3` or the agent CLI. A remote lane that speaks only `bosun` needs bosun installed there and `hc`
reachable on `PATH`: the adapter or provisioning has to check for all of these.

## Logout and link loss

**Linger.** On Linux, `hc machine add` turns linger on for the ssh user when it is allowed to (it did for
root), so terminals outlive logout. If it could not, `hc machine ls` shows
`keeps_running_after_logout: false` and the owner has to run `sudo loginctl enable-linger -- <user>`.

**`needs_login`.** A link whose ssh login fails shows `needs_login`:

- Calls that name a terminal there (`get`, `send`, `kill`) fail with exit 5, `kind: unavailable`, but its
  terminals keep running.
- `hc ls` and `hc ls --all` still exit 0, with that machine's terminals left out.

**What bosun does when a terminal is left out.** hc does not notice every lost link at once: with the link
carrying no bytes, or the remote core not answering, `machines[].state` stayed `connected` for about 45 s
while `hc ls` already left the terminals out. So the adapter does not take a missing remote lane as exited:

- With the machine in any state but `connected`, it keeps what it last saw: the lane is listed as
  `unknown` and gets no event.
- With the machine `connected` (or no longer in `machines`), it asks `hc get <address>`. Only a finished
  terminal, `kind: not_found` or `kind: machine_unknown` is an exit; `unavailable`, a `get` that hangs
  past the timeout, or any other error keeps the lane `unknown`. Such a `get` can take 30 s, so after one
  `unavailable` or hang the machine is not asked again in that listing. The seen-file lock is held meanwhile,
  so `bosun lane list`, `lane wait`, `lane open` and `lane close` by the same caller may each be that much
  slower (unmeasured for open and close) until hc notices the loss.
- A machine removed from hc (`hc machine rm`), or renamed, makes `hc get` on its old addresses fail with
  `machine_unknown`. That ends the tracking: the lane gets `lane.exited`, is dropped, and `stop` treats it
  as gone. That `lane.exited` means "bosun can no longer reach it", not "it stopped": its data carries
  `unreachable` saying so. The terminals keep running on that machine and `stop` does not kill them, so
  after a rename (or a removal and re-add under the same name) end the old terminals by hand on that
  machine. Do not open a replacement lane on the strength of that event alone.
- When the link returns, the lane is compared with what was last seen, so one that ended in the meantime
  is reported then.
- This covers the lanes the caller's seen file holds. A caller without one (a shell, a script) does not
  list them at all, so the adapter gives them no `unknown` entry. `bosun lane list` still shows every recorded
  lane that is not live as `unknown`.
- hc retries by itself (its manual says up to every 10 minutes; recovery took about 2 minutes in the
  test) and comes back with the terminals intact.
- `hc machine login <remote>` needs a person.

## Lanes from another machine's coordinator

A project homed on another machine (here `hub`, where its coordinator, its hc core and its bosun state
live) can open lanes on this one (`box1`), for example for a GPU or a display. In hc terms `hub` is the hub
and `box1` one of its machines, so everything above holds with `hub` as `<hub>` and `box1` as `<remote>`.
Not tested end to end with bosun yet: the hc calls it makes were, one by one.

**Set it up once:**

1. **On `hub`: ssh trust `hub` -> `box1`.** The user that runs hc on `hub` must reach `box1` with
   `ssh` and a key, with no prompt (`box1`'s `~/.ssh/authorized_keys` holds `hub`'s key; a `Host box1` in
   `hub`'s `~/.ssh/config` if the target needs a user or port).
2. **On `hub`: `hc machine add <ssh target> --name box1`.** The name is how `hub` addresses `box1`: bosun
   on `hub` passes the machine it places a lane on to `hc run --on` and `hc file read --on` unchanged, so
   it must be this hc name. `hc machine ls` should then show `box1` as `connected`, with
   `keeps_running_after_logout: true` (else see [Logout and link loss](#logout-and-link-loss)).
3. **On `hub`: name the home** in its bosun machine config: `machine = "hub"`.
4. **On `box1`: opt in** in `~/.config/bosun/config.toml`: `accept_lanes_from = ["hub"]`. It is read
   from that path under `box1`'s home (hc's start for `--on`), whatever `XDG_CONFIG_HOME` is on `box1`.
5. **On `box1`: what a lane needs**: `bosun`, `git` and the agent CLI on the login `PATH` (checked at
   every open; a missing one is named in the refusal), and `hc` there too. `box1` must reach the project's
   `origin` with the URL the home's main checkout has for it (for an ssh URL: `box1`'s own key on the git
   host). See [The remote environment](#the-remote-environment).

**What then happens** when the coordinator runs `bosun lane open` for a lane placed on `box1`, from its own
terminal on `hub`:

- The core checks that the adapter has `remote` and `remote_report`, then reads `box1`'s opt-in with
  `read_file("box1", ".config/bosun/config.toml")` (`hc file read --json --on box1`, 35 s timeout). No file
  is no opt-in. A `box1` that hc on `hub` does not know (`machine_unknown`), that does not answer
  (`unavailable`, or the timeout), or whose hc is too old (`needs_update`) refuses the lane, with the hc
  command to run in the reason.
- With the opt-in and the programs there, the workspace is prepared on `box1` (next section) and `spawn`
  starts the lane in it with `hc run --on box1 --cwd <the worktree there>`. hc makes the coordinator's terminal its
  parent, so the lane's events reach that coordinator: `hc wait --children` and `hc ls --all` on `hub`
  see it. While the link is down it is listed as `unknown` (see [Logout and link loss](#logout-and-link-loss)).

**What the opt-in is not.** It says what `box1`'s owner allows; it is not access control. `hc machine add`
gives `hub`'s hc user what its ssh login on `box1` can do (`run`, `exec`, `file`). To stop new lanes,
remove `hub` from `accept_lanes_from`; to take the reach away, `hc machine rm box1` on `hub` and remove
its key on `box1` (running terminals keep running there).

## A lane on your machine, from a box

The other way round: a project homed on a box (`box1`, where its coordinator and its hc core run) places a
lane on your own machine (`desk`). **Hub** is hc's word for the machine that runs the coordinator, so here
`box1` is the hub and `desk` its machine; elsewhere in bosun's docs "hub" can mean your desktop. Everything
in [Lanes from another machine's coordinator](#lanes-from-another-machines-coordinator) holds with `box1` as
`<hub>` and `desk` as `<remote>`:

- on `box1`: ssh trust `box1` to `desk` (a key in `desk`'s `authorized_keys`; a separate user is safer, since
  whoever controls the box can then run anything as that user), `hc machine add <user>@desk.example.com
  --name desk`, `machine = "box1"` in its bosun config;
- on `desk`: `accept_lanes_from = ["box1"]`, `bosun`, `git` and the agent CLI on the login PATH, the clone
  trusted once, `hc` too.

Not tested: whether the hc core `hc machine add` starts on `desk` for the box is the one your own desktop app
uses (so its UI shows the lane) or a second one, and whether `hc machine add` turning on linger for that user
is acceptable. For Orca see [its guide](../../orca/README.md#guide-a-lane-on-your-own-machine).

## A lane's workspace on another machine

`bosun lane open <issue> --role builder --machine box1`, run in the coordinator's terminal on `hub`. Not
tested against a real machine: the tests drive a fake hc and a folder standing in for `box1`.

- **`run_command(machine, argv, timeout)`** is `hc exec --json --on box1 --timeout <s> -- sh -lc
  'exec "$@"' sh ARGV...`. The login shell (`sh -l` reads `/etc/profile` and `~/.profile`) gives the
  command the PATH a lane's terminal gets, which hc exec's own environment may lack. The timeout is capped
  at 600 s (hc's limit); the hc call itself gets 30 s more. A program not found gives exit 127. A timeout,
  a signal, cut output or an hc error (with what to run for `machine_unknown`, `unavailable`,
  `needs_update`) raises PortError. A login profile that prints to stdout would mix that into what bosun
  reads (`printenv HOME`), so keep it quiet for non-interactive shells.
- **`write_file(machine, path, text)`** is `hc file write --json --on box1 <path>` with the text on stdin
  (35 s); hc makes the folders.
- **What the core does with them**: it checks `bosun`, `git` and the agent CLI on the PATH; reuses or makes
  the clone `~/.local/share/bosun/clones/<project>` (`git init`, `remote add origin <url>`, `fetch` in a folder of the lane's own, then `mv`, each
  a separate hc exec; a fetch past 600 s refuses the lane and says to clone it there once by hand); adds
  the worktree `~/.local/share/bosun/worktrees/<project>/<lane>` on the lane's branch; writes the brief.
  The lane's report stays on `box1`. The coordinator hears the lane's turn end through hc, as for any
  lane; `bosun lane wait` then reads the report with `read_file` (`hc file read --json --on box1
  <absolute path>`, 35 s), and gives a `reason` instead of a result when the file is not there or
  `box1` cannot be reached.
- **Close and merge** check and remove the worktree there by the same rules as a local one (refuse
  uncommitted changes or commits not on `origin/<base>` without `--force`), through `run_command`. While
  `box1` is unreachable the remove fails and says so; the lane is closed and the worktree stays.

## Multi-hop (untested)

None of this was tested end to end. An address `a/b/tN` used on the hub is passed on to `a`, which
resolves `b` among its own machines. `--on` takes only one name. Relaying through a third machine needs
that machine added on `a`.

## What the adapter can promise the core

This table is what the adapter's calls and hc allow for a terminal that is on another machine.

| For a remote lane | How | Today |
|---|---|---|
| start it | `spec.machine` becomes `--on`; template copied there | yes, from the parent's own terminal ; no parent, or any other parent, is refused |
| see, list, wait on and stop it from the hub | `ls`, `wait`, `kill`, `rm` | while the link is up; listed as `unknown` while it does not answer |
| send it messages | `send` | yes |
| have it send to its parent on the hub | `hc send` | yes for a lane started from its parent's terminal |
| keep it running through logout | linger on | yes, with linger |
| keep it running through link loss | the terminal lives in the remote machine's core | yes |
| show a lost login as a clear error, not a hang | `unavailable`, `machines[].state` | in part: calls naming the lane fail `unavailable`; lists say `unknown` without the reason |
| read a file there (the target's opt-in) | `read_file`: `hc file read --json --on` | yes; refused with the reason when the machine is unknown, unreachable or needs an update |
| run a command there (the workspace, the PATH check) | `run_command`: `hc exec --json --on`, through a login shell | yes; 600 s at most per command |
| write a file there (the brief, `spec.files`) | `write_file`: `hc file write --json --on` | yes |

The adapter passes `spec.cwd` straight to `--cwd`; for a lane opened with `--machine` it is the worktree's
path on the remote machine.

The adapter cannot:

- let a remote lane start a lane on the hub or on a third machine, unless that machine is added on the
  remote one (for example, a builder on `<remote>` opening its reviewer lane on the hub);
- let a remote lane message a hub terminal that never started anything on its machine;
- let a remote lane `exec` or use `file` on the hub, so issues and reports travel back as the lane's
  report or a `send`;
- make a hub process other than the caller of `hc run` the parent of a remote lane (a shell, cron, or
  `bosun lane open` from a plain shell cannot hand the lane to a coordinator; `spawn` refuses it);
- deliver anything while the link is `needs_login`;
- promise a multi-hop relay (untested).

In capability terms, hc allows starting on another machine and reach from a lane to the coordinator that
started it, but not a lane on one machine starting lanes on another. The adapter reports `remote` and
`remote_report`, and has `read_file`, `run_command` and `write_file`. Starting a lane there, and the lane reaching its parent, work from the
parent's own terminal; `spawn` refuses any other parent, which is why `remote_report` holds. A lane starting
lanes elsewhere does not.
