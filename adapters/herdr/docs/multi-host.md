# The Herdr adapter across machines

What the adapter can and cannot do when lanes run on another machine. Facts about hc were tested with
hc 0.1.23 against one real remote machine on 2026-12-11; anything marked **untested** was not. `<hub>`
and `<remote>` stand for machine names.

**Today:** hc can start a lane on another machine, but the adapter cannot yet do it for a lane with a
parent, which is how a coordinator opens lanes. See [Parenting](#parenting).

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

The adapter's `spawn` passes `--parent <coordinator> --outlive-parent` when the spec has a parent. For a
remote spawn that address is a hub terminal, and hc refuses it (`unknown machine`). A remote spawn
therefore has to run inside the coordinator's own terminal with the default parent, or go through a
helper there. Otherwise no hub terminal can receive the lane's reports. The adapter does neither yet.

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
reachable on `PATH`: the adapter or provisioning has to check for both.

## Logout and link loss

**Linger.** On Linux, `hc machine add` turns linger on for the ssh user when it is allowed to (it did for
root), so terminals outlive logout. If it could not, `hc machine ls` shows
`keeps_running_after_logout: false` and the owner has to run `sudo loginctl enable-linger -- <user>`.

**`needs_login`.** A link whose ssh login fails shows `needs_login`:

- Every call to that machine fails with exit 5, `kind: unavailable`, but its terminals keep running.
- hc retries by itself (its manual says up to every 10 minutes; recovery took about 2 minutes in the
  test) and comes back with the terminals intact.
- `hc machine login <remote>` needs a person.

## Multi-hop (untested)

None of this was tested end to end. An address `a/b/tN` used on the hub is passed on to `a`, which
resolves `b` among its own machines. `--on` takes only one name. Relaying through a third machine needs
that machine added on `a`.

## What the adapter can promise the core

These rest on what hc allows. Starting a lane with a parent on another machine, and so its reports back,
waits on the `spawn` change described under [Parenting](#parenting).

| The adapter can | How |
|---|---|
| start a lane on any added machine | `spec.machine` becomes `--on` |
| see, list, wait on and stop it from the hub | `ls`, `wait`, `kill`, `rm` |
| send it messages | `send` |
| write files and run commands on its machine, for a workspace provider | `file --on`, `exec --on` |
| have the lane report to its parent on the hub | `hc send`, if the lane was started from the coordinator's own terminal |
| keep the lane running through link loss and logout | linger on |
| show a lost login as a clear error, not a hang | `unavailable` |

It cannot:

- let a remote lane start a lane on the hub or on a third machine, unless that machine is added on the
  remote one (for example, a builder on `<remote>` opening its reviewer lane on the hub);
- let a remote lane message a hub terminal that never started anything on its machine;
- let a remote lane `exec` or use `file` on the hub, so issues and reports travel back as the lane's
  report or a `send`;
- make a hub process other than the caller of `hc run` the parent of a remote lane (a shell, cron, or
  `bosun lane open` from a plain shell cannot hand the lane to a coordinator);
- deliver anything while the link is `needs_login`;
- promise a multi-hop relay (untested).

In capability terms: starting on another machine, yes; reach from a lane to the coordinator that started
it, yes; a lane on one machine starting lanes on another, no.
