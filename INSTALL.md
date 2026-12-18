# Set bosun up for a repo

For an agent. The owner asked you to set [bosun](README.md) up for the repo you are in. Do the three steps
in order.

Coming from lane-control? [Moving a project from lane-control to bosun](docs/migrating-from-lane-control.md).

- Change nothing without the owner's yes, except what that yes covers. Name each write before you ask.
- Show a warning or error from `bosun` as printed, and stop there unless a step says to carry on. Never
  remove or overwrite a file to get past one.
- Do not run `bd init` or `bd bootstrap`, and do not edit the repo's code, CI or agent instructions. bosun
  needs no adapting to a project.

## 1. bosun on this machine

`command -v bosun`. If it is there, run `bosun doctor`; when it names bosun skills as not installed, ask to
run `bosun install`.

If it is not, bosun needs git and Python 3.11 or newer (`python3 --version`). Ask the owner two things at
once: where to clone it (there is no default), and whether to run its install, which links `bosun` into
`~/.local/bin` and its skills into the skill folders of their agents. Then:

```sh
git clone https://github.com/osterbergsimon/bosun.git <their folder>
<their folder>/bin/bosun install
bosun doctor
```

If `install` warns that `~/.local/bin` is not on PATH, tell the owner to add it, and use
`<their folder>/bin/bosun` for `bosun` until they have.

`doctor` exits 1 while something needed is `MISSING` or a project is `UNTRUSTED`. Installing a program or
answering a folder-trust prompt is the owner's.

- `git` or `bd` `MISSING`: stop until they have installed it. `bd` is
  [beads](https://github.com/gastownhall/beads).
- Anything else (another program or the orchestrator `MISSING`, `gh`, `UNTRUSTED`, a problem with another
  project): tell the owner, and carry on. Repeat at the handover what concerns this repo.

### What this machine needs by hand

Each of these is the owner's to install or sign in to. Name what is missing, and carry on without it unless
a step needs it.

- **The agent program**, the default harness: `command -v claude`. The owner runs it and signs in (`/login`
  inside it). Lanes start it from a shell, so check it in a new login shell too (`type -a claude`).
- **`gh`**: `gh auth status` must pass. Lanes push branches and open and merge pull requests with it; sign in
  with `gh auth login`.
- **The orchestrator**: the program lanes run in. Its machine setup is in its own README under `adapters/`
  (one folder each): what to install, what must be running, and any registration of the repo. `bosun doctor`
  names what is missing. With no `orchestrator` set, bosun picks the first one whose program is on PATH.
  Where one orchestrator has two programs on PATH, its README says which one wins and how to force the other.
  To choose an orchestrator, the owner sets `orchestrator = "<name>"` in `~/.config/bosun/config.toml`.
- **The machine file**, `~/.config/bosun/config.toml`, only for what is not the default: the orchestrator
  choice above, or the lessons extension below. bosun does not write it.
- **Lessons**, only for a project whose `.bosun/project.toml` sets `lessons`. In the machine file, load the
  extension, with the path of bosun's clone (`<their folder>` from step 1):

  ```toml
  [extensions]
  basic-memory = { module = "bosun_basic_memory", path = "<their folder>/extensions/basic-memory" }
  ```

  It runs `uvx basic-memory@1.0.0`, so `uvx` must be on PATH (`uvx --version`; install
  [uv](https://docs.astral.sh/uv/) if not). Create each project's Basic Memory project once. `<name>` is the
  part after `basic-memory:` in the project's `lessons` setting: `lessons = "basic-memory:orchard-lessons"`
  gives `orchard-lessons`. `<folder>` is a folder for that project's Basic Memory notes, not the repo; its
  notes go in a `lessons/` folder inside it:

  ```sh
  uvx basic-memory@1.0.0 project add <name> <folder>
  ```

  Check the Python it picks: the first `uvx basic-memory@1.0.0 --help` may download and build it. On
  2026-12-18 `onnxruntime`, one of its dependencies, had no wheel for Python 3.15, so the install failed; a
  uv-managed Python 3.14 pinned in `~/.config/uv/.python-version` worked. If that happens here, install it
  (`uv python install 3.14`) and pin it (`echo 3.14 > ~/.config/uv/.python-version`), and tell the owner. A
  check, not a rule: drop the pin once `onnxruntime` has a wheel for the default Python.
  `bosun doctor` shows each project's lessons setting.

## 2. Register the repo

Work in the repo's main checkout, not a linked worktree: `bosun` registers the folder you give it. The
first line of `git worktree list` is the main checkout (`<main>` below). Run the rest there. Look, without
changing anything:

- **Git:** `git remote -v`. Lanes push branches, and open and merge pull requests with `gh`, so tell the
  owner when there is no remote, the remote is not on GitHub or `gh auth status` fails. Carry on.
- **Branch:** `git branch --show-current`. Lanes branch from origin's default branch, named by
  `git symbolic-ref refs/remotes/origin/HEAD`; when that fails, bosun takes `main`. If the default branch is
  another, tell the owner (`git remote set-head origin -a` sets it). If the current branch is not the default
  one, say so before anything is written.
- **Beads**, the issue tracker bosun takes its work from: `bd list`. It fails when there is no database.
  Then note whether `<main>/.beads` exists, which decides the line at the handover.
- **Checks:** the commands CI runs to test the repo (its workflow files), else the project's own (package
  scripts, Makefile, its README or agent instructions). Each check is one command line run without a shell,
  in a fresh checkout: no `&&`, pipes, `cd` or `VAR=value`, and a glob stays unexpanded.
- **Already set up?** `bosun project list`, and read `.bosun/project.toml` if it exists.

### No `.bosun/project.toml`

Put one list to the owner and ask for a yes:

- key: a short prefix for lane ids, letters and digits (`ORC` for a repo named `orchard`)
- repo: `<main>`
- name: the repo folder's name (`--name` if another project has it)
- checks: each command, and where you found it. With none, say that the ratchet (unattended improvement)
  merges nothing
- writes: `.bosun/project.toml`, a `.bosun/lanes/` line in `.gitignore`, this machine's project list in
  bosun's config folder, and, if the beads database holds no issues yet, its issue prefix set to the key's
  lowercase form

On their yes, with one `--check` for each command:

```sh
bosun project init <main> --key ORC --check "python3 -m unittest discover -s tests"
```

### `.bosun/project.toml` exists

The repo is set up, at least on another machine. Listed by `bosun project list`: go to step 3. Not listed:
ask to register it. Put to the owner:

- repo: `<main>`, and the key the file has
- checks: the file's `checks`, word for word. bosun will run these commands on this machine.
- writes: this machine's project list in bosun's config folder, a `.bosun/lanes/` line in `.gitignore` if it
  is missing, and, if the beads database holds no issues yet, its issue prefix set to the key's lowercase
  form. `.bosun/project.toml` is kept as it is.

On their yes:

```sh
bosun project init <main> --key ORC
```

Without `--force`, `--check` is ignored on an existing file. `--force` rewrites the whole file from the flags:
it drops comments and every key but `key`, `tiers` and `checks` (such as `lessons`, `roles`, gates and
`checks_timeout`), drops the old checks unless you pass them again, and resets `tiers` to the defaults unless
you pass `--tiers`. If the checks should change, show the owner the new `checks` line and, on their yes, edit
that line only. Use `--force` only when they ask for a fresh file, after telling them what it would drop.

### The orchestrator's repo registration

Some orchestrators need the repo registered with them once, before the first lane. bosun never does it. Find
out from the orchestrator's README under `adapters/` whether this one does; if it does, put the command the
README gives to the owner, with `<main>`, and run it on their yes (it writes the orchestrator's own list on
this machine). The orchestrator's CLI differs between a box and a desktop install: use the program this
machine has, and the README's setting for choosing between them, if it sets one, wins. That README's
first-lane steps also say what to run in `<main>` before a lane, such as accepting the agent's folder trust.

## 3. Hand over

Run `bosun doctor` once more, and look at `git status -sb` in `<main>`. Then tell the owner, in a few lines,
what to run there, in this order. Leave out what does not apply.

1. Only if the current branch is not the default one, or the default branch takes changes only through a
   pull request (ask if you cannot tell): a branch for the setup, before anything is committed.
   ```sh
   git switch -c bosun-setup origin/<default>
   ```
2. Only if `bd list` found no database, the beads setup line:
   - `<main>/.beads` exists: `bd bootstrap`, which sets up the database of a repo that already uses beads.
     Never `bd init` here: it would start an empty one. `bd bootstrap --dry-run` shows what it will do:
     "create fresh database" means it found no issues to fetch, so they push them first (`bd dolt push`, on
     the machine that has them).
   - no `<main>/.beads`: `bd init --prefix <key>`, with the project's key in lowercase (`ORC` gives
     `orc-12`): the key is the issue prefix, and `bosun doctor` warns when they differ (rename with
     `bd rename-prefix <key>-`). It adds its own files (agent instructions and hooks among them) and
     commits them, with anything already staged, but does not push. Nothing should be staged.
3. If `git status --short` shows these files changed, the commit, limited to the two:
   ```sh
   git add .bosun/project.toml .gitignore && git commit -m "bosun" .bosun/project.toml .gitignore
   ```
   Say so if `.gitignore` also holds other uncommitted changes of theirs.
4. If 2 or 3 made a commit: `git push`, or after 1 `git push -u origin bosun-setup`, then a pull request to
   merge first. Lanes are cut from origin, so they see only what is there. A push sends every unpushed
   commit of the branch: name the ones `git status -sb` showed as ahead.
5. Then type `/coordinator <name>`, with the name `bosun` registered. If their agent does not know the
   command, a new session will.

Stop there: starting the coordinator is the owner's step. The exception: you came here from `/coordinator`
and 1 to 4 all left out. Then go back to it.
