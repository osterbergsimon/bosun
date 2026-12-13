# bosun-orca

The `Orchestrator` and `Workspace` ports over `orca-ide` (Orca IDE's CLI), written against Orca 1.4.308.
The orchestrator is a first slice: `list` and `stop` work; **no lane can be started, messaged or waited for yet.** It has no capability flags.

The program is `orca-ide`, never `orca`: on Linux `orca` is the GNOME screen reader. bosun never picks
this adapter by default (`never_default`, until `bosun-ero.13` and `bosun-ero.14` are done); set
`orchestrator = "orca"` in `~/.config/bosun/config.toml` to choose it.

## Command map

| Port | Orca command |
|---|---|
| `list()` | `orca-ide terminal list --limit 10000` and `orca-ide agent list` |
| `stop(handle)` | `orca-ide terminal close --terminal <handle> --tab` |
| `spawn(spec)` | not built yet (`bosun-ero.13`): PortError |
| `send(handle, text)` | not built yet (`bosun-ero.13`): PortError |
| `next_event(timeout)` | not built yet (`bosun-ero.14`): PortError |
| `install_persona(...)` | none: gives None |
| `capabilities()` | empty |
| `requires()` | `orca-ide` |

Every call goes through one `_run(argv)`, which adds `--environment local --json` (this machine's own
Orca, whatever `ORCA_ENVIRONMENT` or `ORCA_PAIRING_CODE` say), reads Orca's `{ok, result, error.code}`
answer and raises `PortError` for `ok: false`, output that is not JSON, a timeout (30 s) or a missing
program.

## list

A lane's address is its Orca terminal handle. An agent is matched to its terminal by `paneKey`, which is
`<tabId>:<leafId>`. The first row that applies:

| Orca says | Status |
|---|---|
| terminal not connected, with an `exitCause` | `exited` |
| agent `working` | `working` |
| agent `blocked` or `waiting` | `blocked` |
| agent `done` | `done` |
| terminal connected, no agent | `idle` |
| anything else (also: no agent row while the agent list is cut short) | `unknown` |

Every terminal of this machine's Orca is listed, with no lane id, labels or parent: Orca keeps none on a
terminal. A terminal list that Orca cut short is an error.

## stop

`terminal_not_found` and `terminal_gone` count as stopped. Any other failure, `terminal_handle_stale`
included (the terminal may run on under a new handle), is a `PortError`.

## Workspaces: `orca-worktree`

Orca runs terminals only in worktrees it knows, so lanes on Orca use worktrees Orca makes:

```toml
# ~/.config/bosun/config.toml
orchestrator = "orca"
workspace = "orca-worktree"   # not implied by orchestrator; the default stays git-worktree
```

Once per project, add it to Orca yourself: `orca-ide repo add --path <main checkout>`. bosun never does.
Orca chooses where its worktrees go (its own settings), not bosun's worktree root.

| Lane | What happens |
|---|---|
| builder, debugger (`branch`) | `worktree create --repo path:<repo> --name B --branch B --base-branch origin/<base> --setup skip` |
| reviewer (`commit`) | `worktree create` with `--base-branch <sha>`, then `git checkout --detach` and `git branch -D` in it: Orca always makes a branch |
| scout (`none`) | the main checkout; nothing is made |
| remove | `worktree rm --worktree path:<path> [--force]`, then bosun deletes the branch |
| list | `worktree list --repo path:<repo>`, keeping the worktrees bosun made |

- **Parent.** A lane is nested under the Orca worktree of its starter's terminal; with no starter, or one
  Orca does not know, it gets `--no-parent`.
- **Checked, not trusted.** Orca may reuse or suffix a taken branch name. Unless the new worktree has
  exactly the lane's branch, cut from `origin/<base>` (a review: the commit), it is removed again and the
  open fails.
- **Removal rules** are git-worktree's (see `docs/architecture.md`, "Workspace by role"), with one
  difference: instead of "under the worktree root", bosun removes only a worktree carrying its marker
  (`bosun-lane.json` in the worktree's git dir) for that lane. Worktrees git-worktree made before a config
  change stay: close those lanes first.
- **Orca's own behaviour.** `worktree rm` stops every terminal in the worktree, one you opened there
  included. Orca opens a first terminal in each worktree it makes. No setup hooks are run (`--setup skip`,
  as git-worktree runs none).
- A `create` that times out may still finish in Orca; see `orca-ide worktree list`.

Not run against a live Orca yet.

## Tests

`python -m unittest discover -s tests` uses an injected runner or a stub `orca-ide`; it never runs the
real one.
