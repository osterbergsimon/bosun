# basic-memory: a project's lessons in Basic Memory

An implementation of bosun's Lessons port (`docs/architecture.md`, Lessons) that keeps a project's
lessons in a [Basic Memory](https://github.com/basicmachines-co/basic-memory) project. Off unless a
project asks for it.

## Turn it on

Load the extension in the machine config, `~/.config/bosun/config.toml`:

```toml
[extensions]
basic-memory = { module = "bosun_basic_memory", path = "~/code/bosun/extensions/basic-memory" }
```

Then give each project that wants lessons its own Basic Memory project, in its `.bosun/project.toml`:

```toml
lessons = "basic-memory:orchard-lessons"
```

The Basic Memory project must exist (`uvx basic-memory@1.0.0 project add orchard-lessons <folder>`).
Give each bosun project its own: two projects naming the same one would share their lessons, and
`bosun doctor` reports that as an error. It shows each project's setting, or `off`.

## What it does

- Notes go in the `lessons/` folder of that project, as `type: lesson`. `search` and `read` reach only
  that folder; a lesson's id is its permalink there (`lessons/<id>`).
- `search --path` and `read` take a path's first part as a project name when any Basic Memory project has
  that name, so both are given `<project>/lessons`: a project of yours called `lessons` changes nothing.
  `write --directory` is only a folder name and is given `lessons`.
- A note whose title is taken is refused, never replaced.
- `bosun lessons search` and `read` may reach another project's store (`--project`); `bosun lessons add`
  writes only to the store of the project it runs in.
- Every call runs the pinned CLI, `uvx basic-memory@1.0.0 tool <verb> --project=<project> --json`, with
  `BASIC_MEMORY_MCP_PROJECT` set to that project and a 900 s timeout (a first run downloads the package and
  its models). It needs `uvx` on PATH.
