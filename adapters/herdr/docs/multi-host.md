# The Herdr adapter across machines

What the adapter can and cannot do when lanes run on another machine. Facts about hc were tested with
hc 0.1.23 on 2026-12-11, against one real remote machine or, for bare parent ids and templates, a
loopback machine; anything marked **untested** was not. `<hub>` and `<remote>` stand for machine names.

**Today: do not place a bosun lane on another machine.** hc can run terminals there, but the adapter's
`spawn` is not ready for it:

- A coordinator's remote spawn is not reliably refused. It can **silently succeed with the lane parented
  under an unrelated terminal on the remote machine**, and anything it sends to its parent is typed there.
  See [Parenting](#parenting).
- The persona template is only installed on the hub, so a templated launch does not start. See
  [Persona templates](#persona-templates).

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

**What the adapter's `spawn` does today.**

- With a parent in the spec, it passes `--parent <coordinator> --outlive-parent --no-notify`, where
  `<coordinator>` is the bare local id from `$HC_TERMINAL_ID` (`t1`). hc resolves a bare id on the **target** machine.
  - If a terminal with that id exists there (likely, as ids start at `t1`), the spawn succeeds. The lane
    is that stranger's child and outlives it, and anything it `hc send`s to its parent is typed into the
    stranger's input. Nothing reports an error. `spawn` ends the task with an instruction never to
    `hc send` the parent, but that is not a block: hc still accepts the send.
  - If none exists, hc answers `not_found`.
  - Only a qualified `<hub>/tN` is refused with `unknown machine`, and the adapter does not pass that.
- Without a parent in the spec, it passes `--no-parent`, so the remote lane has no parent to report to.

Do not try a remote spawn until `spawn` changes. For a hub terminal to be the parent, `hc run --on`
has to run in that terminal with no `--parent` and no `--no-parent` (or through a helper there). The
adapter does neither.

## Persona templates

A template named in `hc run --on` is looked up on the **target** machine. The adapter has
`persona_templates`, so the pipeline launches a template, and `install_persona` writes it only to
`~/.config/herdr-core/templates` on the hub. A remote launch then fails (`cannot start`, exit 1), with or
without a parent. It needs the template installed on the target machine too (for example with
`hc file write --on`), which the adapter does not do.

## Staging files and running commands

- `hc file write --on <remote>` writes a file and makes its folders. `hc file edit` changes one.
- `hc exec --on <remote>` runs a command: 60 s by default, 600 s at most. A clone of a big repository may
  not fit; use `hc run --on` for that.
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
  terminal or `kind: not_found` is an exit; `unavailable` or any other error keeps the lane `unknown`.
  Such a `get` can take 30 s, so after one `unavailable` the machine is not asked again in that listing;
  a `bosun lane list` or `lane wait` may be that much slower until hc notices the loss.
- When the link returns, the lane is compared with what was last seen, so one that ended in the meantime
  is reported then.
- This covers the lanes the caller's seen file holds. A caller without one (a shell, a script) does not
  list them at all; `bosun lane list` shows a lane that is not listed as `unknown` too.
- hc retries by itself (its manual says up to every 10 minutes; recovery took about 2 minutes in the
  test) and comes back with the terminals intact.
- `hc machine login <remote>` needs a person.

## Multi-hop (untested)

None of this was tested end to end. An address `a/b/tN` used on the hub is passed on to `a`, which
resolves `b` among its own machines. `--on` takes only one name. Relaying through a third machine needs
that machine added on `a`.

## What the adapter can promise the core

Starting a lane on another machine waits on two changes to `spawn`: [parenting](#parenting) and
[templates](#persona-templates). The rest of this table is what the adapter's calls and hc allow for a
terminal that is on another machine.

| For a remote lane | How | Today |
|---|---|---|
| start it | `spec.machine` becomes `--on` | not usable: parenting and templates |
| see, list, wait on and stop it from the hub | `ls`, `wait`, `kill`, `rm` | while the link is up; listed as `unknown` while it does not answer |
| send it messages | `send` | yes |
| have it send to its parent on the hub | `hc send` | no: needs the parenting change |
| keep it running through logout | linger on | yes, with linger |
| keep it running through link loss | the terminal lives in the remote machine's core | yes |
| show a lost login as a clear error, not a hang | `unavailable`, `machines[].state` | in part: calls naming the lane fail `unavailable`; lists say `unknown` without the reason |

bosun does not ask lanes to `hc send` their parent: a lane with a parent is told to write its report and end
its turn.

**hc allows it, bosun does not do it yet:** writing files and running commands on the machine
(`file --on`, `exec --on`). The adapter has no method for either, and the core cannot prepare a remote
workspace: a lane there gets no brief, and `spec.files` is refused. The adapter also passes `spec.cwd`
straight to `--cwd`, so it has to be a path on the remote machine.

The adapter cannot:

- let a remote lane start a lane on the hub or on a third machine, unless that machine is added on the
  remote one (for example, a builder on `<remote>` opening its reviewer lane on the hub);
- let a remote lane message a hub terminal that never started anything on its machine;
- let a remote lane `exec` or use `file` on the hub, so issues and reports travel back as the lane's
  report or a `send`;
- make a hub process other than the caller of `hc run` the parent of a remote lane (a shell, cron, or
  `bosun lane open` from a plain shell cannot hand the lane to a coordinator);
- deliver anything while the link is `needs_login`;
- promise a multi-hop relay (untested).

In capability terms, hc allows starting on another machine and reach from a lane to the coordinator that
started it, but not a lane on one machine starting lanes on another. The adapter reports `remote` today,
but the first two wait on the changes above.
