# bosun-orca

The `Orchestrator` port over `orca-ide` (Orca IDE's CLI), written against Orca 1.4.308. A first slice:
`list` and `stop` work; **no lane can be started, messaged or waited for yet.** It has no capability flags.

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

## Tests

`python -m unittest discover -s tests` uses an injected runner or a stub `orca-ide`; it never runs the
real one.
