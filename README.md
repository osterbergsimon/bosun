# bosun

Run software projects with coding agents. One **coordinator** per project takes issues from
[beads](https://github.com/gastownhall/beads), writes a brief for each and opens **lanes**: one issue, one
branch, one worktree, one PR, run by a worker agent on a tier. Fresh reviewer lanes check the work and the
coordinator merges it on your word. While you're away, the **ratchet** keeps improving the product on an
`away/<date>` branch for you to review.

Status: **design and skeleton.** The successor to lane-control, rebuilt small.

- [Tenets](docs/tenets.md): what bosun does and how we work, from issue to merge, and why the core is
  orchestrator-agnostic and is to become agent-agnostic.
- [Architecture](docs/architecture.md): the contract. It covers ports, the lane pipeline, state and
  extensions.
- [Scope](docs/scope.md): what is in the core, what comes later as extensions, and what was dropped.

## Get started

```sh
~/code/bosun/bin/bosun install            # links bosun into ~/.local/bin and the skills for agents
bosun doctor                              # what is configured, what is missing
cd ~/code/orchard && bosun project init --key ORC --check "python3 -m unittest discover -s tests"
git add .bosun .gitignore && git commit -m "bosun" && git push
bosun coordinator start orchard
bosun status
```

`--check` (repeatable) names your project's own test command; the ratchet merges nothing without one.

`bosun install` also links the skills into `~/.claude/skills` and `~/.agents/skills`: `/coordinator <project>`
and `/lanes` for you, `bosun-lanes` for the coordinator. It replaces only links it made itself; when a file,
folder or link of yours is in the way it changes nothing and names it.

Commands: [the CLI](docs/architecture.md#the-cli).

## Develop

```sh
python3 -m unittest discover -s tests
```

Python 3.11+, standard library only.

## License

MIT
