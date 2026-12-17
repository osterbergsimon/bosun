# bosun

Run software projects with coding agents. One **coordinator** per project takes issues from
[beads](https://github.com/gastownhall/beads), writes a brief for each and opens **lanes**: one issue, one
branch, one worktree, one PR, run by a worker agent on a tier. Fresh reviewer lanes check the work and the
coordinator merges it on your word. While you're away, the **ratchet** keeps improving the product on an
`away/<date>` branch for you to review.

Status: **Working: runs real projects on Herdr or Orca; the ratchet and boxes are newer.** The successor to
lane-control, rebuilt small.

**New here? Read [How bosun works](docs/how-it-works.md):** the workflow from your request to the merge,
and how to run coordinators on a box that keeps working when your own machine is off.

Coming from lane-control? [Moving a project from lane-control to bosun](docs/migrating-from-lane-control.md)
moves one project first, then removes lane-control from the machine once no project uses it.

- [Running the ratchet while you are away](docs/ratchet.md): setup on a box, caps, the tick timer,
  what you see while away, and coming back.
- [Tenets](docs/tenets.md): what bosun does and how we work, from issue to merge, and why the core is
  orchestrator-agnostic and is to become agent-agnostic.
- [Architecture](docs/architecture.md): the contract. It covers ports, the lane pipeline, state and
  extensions.
- [Scope](docs/scope.md): what is in the core, what comes later as extensions, and what was dropped.
- [status.json](docs/status-json.md): the file each lane writes for tools that watch lanes.
- Adapters: [Herdr](adapters/herdr/README.md) ([multi-host](adapters/herdr/docs/multi-host.md)) and
  [Orca](adapters/orca/README.md), with its [box kit](adapters/orca/box/README.md) and
  [live check](adapters/orca/LIVE-CHECK.md).
- Extension: [Basic Memory](extensions/basic-memory/README.md).
- Research notes: [agent teams](docs/research/agent-teams.md),
  [Claude permissions](docs/research/claude-permissions.md),
  [folder trust](docs/research/folder-trust.md) and [ratchet port](docs/research/ratchet-port.md).

## Get started

In your agent, in the repo you want to work on:

```text
Read https://raw.githubusercontent.com/osterbergsimon/bosun/main/INSTALL.md, then set bosun up for this repo.
```

It follows [INSTALL.md](INSTALL.md): installs bosun if it is missing, proposes a project key and your
test commands, and writes nothing without your yes. You then make the commit and type
`/coordinator <project>`.

The skills it installs: `/coordinator <project>`, `/lanes` and `/ratchet` for you; `bosun-lanes` and
`bosun-ratchet` for the coordinator.
`bosun install` replaces only links it made itself; when a file, folder or link of yours is in the way it
changes nothing and names it.

Commands: [the CLI](docs/architecture.md#the-cli).

## Develop

```sh
python3 -m unittest discover -s tests
```

Python 3.11+, standard library only.

## License

MIT
