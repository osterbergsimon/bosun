# Set bosun up for a repo

For an agent. The owner asked you to set [bosun](README.md) up for the repo you are in. Do the three steps
in order.

- Change nothing without the owner's yes, except what that yes covers. Name each write before you ask.
- Show a warning or error from `bosun` as printed, and stop there. Never remove or overwrite a file to get
  past one.
- Do not run `bd init`, and do not edit the repo's code, CI or agent instructions. bosun needs no
  adapting to a project.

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

`doctor` exits 1 while something needed is `MISSING` or a project is `UNTRUSTED`. Tell the owner what it
names; installing a program or answering a folder-trust prompt is theirs. A problem with another project
does not stop this setup.

## 2. Register the repo

Work in the repo's main checkout, not a linked worktree: `bosun` registers the folder you run it for.
Look, without changing anything:

- **Git:** `git rev-parse --show-toplevel` and `git remote -v`. Lanes push branches and open pull requests,
  so without a remote, say so. If `git symbolic-ref refs/remotes/origin/HEAD` fails and the default branch
  is not `main`, tell the owner: bosun would branch from `main`. `git remote set-head origin -a` sets it.
- **Beads**, the issue tracker bosun takes its work from: `bd where`. Note whether it finds a database.
- **Checks:** the commands CI runs to test the repo (its workflow files), else the project's own (package
  scripts, Makefile, its README or agent instructions). Each check is one command line run without a shell,
  in a fresh checkout: no `&&`, pipes, `cd` or `VAR=value`, and a glob stays unexpanded.
- **Already set up?** `bosun project list`, and read `.bosun/project.toml` if it exists.

### No `.bosun/project.toml`

Put one list to the owner and ask for a yes:

- key: a short prefix for lane ids, letters and digits (`ORC` for a repo named `orchard`)
- name: the repo folder's name (`--name` if another project has it)
- checks: each command, and where you found it. With none, say that the ratchet (unattended improvement)
  merges nothing
- writes: `.bosun/project.toml`, a `.bosun/lanes/` line in `.gitignore`, and this machine's project list in
  bosun's config folder

On their yes, with one `--check` for each command:

```sh
bosun project init --key ORC --check "python3 -m unittest discover -s tests"
```

### `.bosun/project.toml` exists

The repo is set up, at least on another machine. Listed by `bosun project list`: go to step 3. Not listed:
ask to register it, which keeps the file as it is (pass the key the file has):

```sh
bosun project init --key ORC
```

Without `--force`, `--check` is ignored on an existing file. `--force` rewrites the whole file from the flags:
it drops comments and every key but `key`, `tiers` and `checks` (such as `lessons`, `roles`, gates and
`checks_timeout`), drops the old checks unless you pass them again, and resets `tiers` to the defaults unless
you pass `--tiers`. If the checks should change, show the owner the new `checks` line and, on their yes, edit
that line only. Use `--force` only when they ask for a fresh file, after telling them what it would drop.

## 3. Hand over

Run `bosun doctor` once more. Then tell the owner, in a few lines:

- the commit to make, if `git status --short` shows these files changed (lanes branch from it):
  ```sh
  git add .bosun/project.toml .gitignore && git commit -m "bosun" && git push
  ```
  Say so if `.gitignore` also holds other uncommitted changes of theirs.
- if `bd where` found no database: the beads setup line, `bd init`, for them to run in the repo. It adds
  its own files (agent instructions and hooks among them) and commits them itself.
- then type `/coordinator <name>`, with the name `bosun` registered. If their agent does not know the
  command, a new session will.

Stop there. Starting the coordinator is the owner's step.
