# How bosun works

How you are meant to use bosun, and where it is meant to run. [tenets.md](tenets.md) says why and
[architecture.md](architecture.md) is the contract.

## The workflow

You talk to one **coordinator** per project. It is an agent that plans, decides and checks, and never
edits the project's files.

1. You ask for something. The coordinator turns it into issues in the tracker
   ([beads](https://github.com/gastownhall/beads)).
2. For each issue it writes a brief and opens a **lane**: one worker agent with one issue, one branch, one
   worktree and one PR. The lane builds, proves the change, opens the PR and writes a report. It never
   merges.
3. The coordinator checks the diff and reruns the fast checks; CI runs the full suite. A fresh **reviewer**
   lane, which did not write the change, reviews the exact commit; a change to docs or tests only may skip this
   when checks pass.
4. The coordinator merges on your yes, or on a **standing yes**: an approval you gave once, in your own
   words, for cases like this one.
5. While you are away, the **ratchet** (only when you turn it on) keeps improving the product on an
   `away/<date>` branch. It merges into that branch only, and you review the summary PR. The
   [ratchet guide](ratchet.md) covers turning it on, the tick timer, what you see and coming back.

The full rules are in [the tenets](tenets.md#from-issue-to-merge).

### Team lanes

A **team lane** is a lane whose worker, the `team-lead`, splits one issue across up to three teammates in
its own worktree. Use it for an issue that is big but breaks into independent pieces; the coordinator opens
one with role `team-lead`, and it still ends in one PR. The `team` tier is off until you map it, because
it costs more usage: add it to the project's `tiers`, for example `tiers = { team = "claude-team:opus+sonnet" }`
in `.bosun/project.toml`, or pass `--tiers team=claude-team:opus+sonnet` to `bosun project init`.

## Where it runs

### One machine

The simple case: the orchestrator (the program that runs the agents' terminals), the coordinator, its lanes
and bosun all run on the machine you work at. When that machine sleeps or shuts down, the work stops.

### A standalone box

The way bosun is meant to run when work should go on without you: everything runs on a **box**, a server or
VM with no desktop or display, and your own machine only shows the UI. Turning your machine off does not
stop the box. A coordinator that needs an answer from you waits for it.

```mermaid
flowchart LR
    subgraph yours["Your machine (may be off)"]
        ui["Desktop UI"]
    end
    subgraph box["box1 (headless, stays on)"]
        server["Orchestrator server"]
        agents["Coordinator and lanes"]
        files["bosun, beads, checkouts, worktrees"]
        server --- agents
        agents --- files
    end
    ui -. "pairing or ssh" .-> server
    agents --> model["Model endpoint"]
    files --> git["Git host"]
```

| What | Where |
|---|---|
| Orchestrator server, without a window | box |
| Agent program, for the coordinator and every lane | box |
| bosun, its config and its state | box |
| The project's beads database | box, synced to its own remote (`bd dolt push`) |
| Git checkouts and worktrees | box |
| Desktop UI | your machine |
| Model endpoint | wherever the box's agent program is set up to reach it; bosun does not configure or call it |
| Git host (branches, PRs, CI) | a service the box reaches, signed in with `git` and `gh` |

The box needs a model endpoint that its agent program (such as Claude Code) can reach, and a Git host
where `gh` can open pull requests.

bosun runs on the box only. Your machine needs no bosun for it, and a bosun on your machine does not
drive the box's lanes: it reads worktrees and reports from its own disk.

## Connecting your desktop

This depends on the [orchestrator adapter](architecture.md#layers).

**Orca** pairs. The box runs `orca-server serve`, and your desktop Orca adds it with an access link. A paired
client can open terminals on the box, so treat the link as a password. The steps are in
[the standalone box guide](../adapters/orca/README.md#guide-a-standalone-box). A desktop Orca has been
paired to a headless box, and the coordinator there started and driven from it (2026-12-14).

A machine where you cannot install Orca can use a browser: it opens, over ssh, the web client that a desktop
Orca on a third host (a hub) serves, one tab per box; `box pair --web` prints a box's link for it, to a
terminal only. See [Drive boxes from a browser](../adapters/orca/box/README.md#drive-boxes-from-a-browser)
and [Keep browser pairings safe](../adapters/orca/box/README.md#keep-browser-pairings-safe).

**Herdr** (here herdr-core, `hc`, and its desktop app `herdr-app`) has no pairing link. Your desktop reaches
the box over ssh. From hc's and herdr-app's own help, **not run with bosun on a box**:

- On your machine, `hc machine add box1` adds the box.
- `hc ls --all` then lists the box's terminals, and `hc attach box1/t1` puts you in one, say the
  coordinator's.
- On a Linux box, check that programs keep running after logout (`hc machine ls` marks `stops at logout`;
  the fix is `sudo loginctl enable-linger -- <user>` on the box).
- The desktop app's window does not show another machine's terminals as spaces unless it started them
  there. The [bosun sidebar](../adapters/herdr/README.md#the-sidebar-modsbosun-sidebar) is built for the
  projects of the machine it runs on; what it shows of a box is not verified.

There is no step-by-step box guide for Herdr yet. Install bosun on the box as on any machine
([INSTALL.md](../INSTALL.md)); the adapter is described in
[its README](../adapters/herdr/README.md).

## Not the same: lanes on other machines

`bosun lane open --machine <name>` is another arrangement. The coordinator stays on one machine, its
**home**, and places single lanes on other machines that opted in (`accept_lanes_from`).

| | Standalone box | Lanes on other machines |
|---|---|---|
| Coordinator and bosun state | on the box | on the home |
| Lanes | on the box | on the machines you name |
| If your desktop is off | the box carries on | if it is the home, nothing coordinates the lanes |
| Settings it needs | none for this | `machine` at home, `accept_lanes_from` on each target |

You can have the box be a home, with further machines under it. Which lanes and adapters support this is in
[Lanes on another machine](architecture.md#lanes-on-another-machine); for Herdr, see
[multi-host](../adapters/herdr/docs/multi-host.md).

### A box's coordinator with a lane on your machine

A project homed on a box can place a lane on your own machine, say for a GPU or a display. It is the same
mechanism with the roles swapped: the box is the **home** (its coordinator, bosun state, events and the
reading of reports live there), your machine is the **target**, called `desk` below. It needs an
orchestrator that can start lanes on another machine, and both Orca and Herdr can. What you set up once
depends on how the box reaches your machine:

| Where | What, once |
|---|---|
| your machine | `accept_lanes_from = ["box1"]` in `~/.config/bosun/config.toml` (that path, whatever `XDG_CONFIG_HOME` says) |
| your machine | `bosun`, `git` and the agent program (`claude`) on the login PATH; `git` and `gh` signed in, able to reach the project's origin with the URL the box uses |
| your machine | Claude Code trusts the project's clone: `git clone <origin url> ~/.local/share/bosun/clones/<project>`, run `claude` there once and accept (bosun reuses that clone; every lane worktree inherits its trust) |
| the box | `machine = "box1"` in its bosun config |
| **Orca:** both | the box (a native ssh host by default) paired by hand as a client of your desktop's Orca, through the `ssh -R` tunnel unit that `box desk-tunnel` prints for your machine, and a folder workspace there; `bosun doctor` on the box shows whether the desktop answers: [the Orca guide](../adapters/orca/README.md#guide-a-lane-on-your-own-machine) |
| **Herdr:** your machine | an ssh login the box may use (a key in `authorized_keys`; a separate user is safer) |
| **Herdr:** the box | `hc machine add <user>@desk.example.com --name desk`; `hc machine ls` shows `desk` connected ([multi-host](../adapters/herdr/docs/multi-host.md#a-lane-on-your-machine-from-a-box)) |

The box's calls reach your machine in both routes. On Orca they go through a tunnel that your machine
opens to the box (`ssh -R`, so your machine needs ssh to the box and no open port); on Herdr the box
opens ssh to your machine. What that grants is the same: **whoever controls
the box can run anything as your user on your machine** (Orca: a paired client may open terminals there;
Herdr: the ssh login). The opt-in is the owner's consent, not access control. From the coordinator's
terminal on the box: `bosun lane open <issue> --role builder --machine desk`. bosun checks the opt-in and
the programs, makes a worktree under `~/.local/share/bosun/worktrees/<project>/<lane>` on your machine,
writes the brief there and starts the lane. The lane pushes and opens its PR with your machine's sign-ins
and writes its report on your machine; the box's `lane wait` reads it there, and `lane send`, `lane list`,
`status`, `lane merge` and `lane close` work from the box as for any lane. Review lanes run on the box
(they check out the pushed commit from origin).

Not supported: review, scout or ratchet lanes on your machine; a lane on your machine opening lanes of
its own. Your machine's bosun does not show these lanes and its `max_lanes` does not count them (the box's
does). While your machine sleeps or is unreachable the lane is `unknown` and the box waits; it goes on when
your machine wakes. bosun leaves the clone in place after the last lane. The Orca route was built from the
code and tested against a fake of Orca's CLI; no live run has been made.
