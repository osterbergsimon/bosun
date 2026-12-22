# heavy

Limits how many heavy jobs (builds, full test suites, CI jobs) run at once on this machine, whoever starts
them: lanes, CI runners, Makefiles, you. One Python 3.11+ file, standard library only. bosun's core never
calls it and works without it.

```
heavy [--pool NAME] [--mem SIZE] [--lock NAME]... [--max TIME] -- <command> [args]
heavy --status
```

It waits for a free slot, runs the command in it and exits with the command's exit code (see "Exit codes").

## Install

Link it into a folder on `PATH`, from the root of this repo:

```bash
ln -sf "$PWD/contrib/heavy/heavy" ~/.local/bin/heavy
```

## Options

| Option | Default | Meaning |
|---|---|---|
| `--pool NAME` | `lanes` | Whose slots to use. CI jobs use `ci`, so lanes and CI do not starve each other. |
| `--mem SIZE` | one slot | Memory the job needs (`512M`, `12G`, `1T`). It takes as many slots as that fills: with 8G slots, `12G` takes 2. A job that asks for more than the pool has takes the whole pool, with the pool's total memory. |
| `--lock NAME` | none | A named lock to hold as well; repeatable. One job at a time holds a name, across all pools. |
| `--max TIME` | `2h` | Stop the job after this long (`30s`, `90m`, `2h`); at most 30 days (`720h`). |
| `--status` | | Each slot and what holds it: pid, age, CPU time (`-` where there is no `/proc`), locks and command. A `turn` row shows a large job that holds its pool back, and for how long (see "A large job gets its turn"). |

Names use letters, digits, `-` and `_`.

## The limits file

`~/.config/heavy/limits.toml` (under `$XDG_CONFIG_HOME` if set; `HEAVY_LIMITS` names another file):

```toml
slot_mem = "8G"   # memory per slot

[slots]           # slots per pool
lanes = 3
ci = 2
```

- What the file leaves out keeps its default: `lanes = 2`, `ci = 1`, 1 for any other pool, `slot_mem = "8G"`.
  No file means all defaults.
- A waiting `heavy` reads it again at every try (twice a second), so a change applies at once. Running jobs are
  never stopped by a lower limit, but they count: nothing new starts until the pool is under it.
- `0` pauses a pool: its jobs wait until the number goes up.
- `heavy` knows nothing of day, night or who is at the machine. A script of yours that does can write this
  file. Write a new file and rename it into place: a broken file is an error for a `heavy` that starts, while
  one already waiting keeps the limits it read before.

## Examples

A Makefile that uses `heavy` where it is installed:

```make
HEAVY := $(if $(shell command -v heavy),heavy --lock orchard-build --,)

test:
	$(HEAVY) python3 -m unittest discover -s tests
```

A CI job on a runner of your own:

```yaml
- run: heavy --pool ci --lock orchard-build --mem 12G --max 45m -- make test
```

An outer `heavy` must name every lock used inside it: here the `orchard-build` of the Makefile above.

## How it works

- **The slot lives as long as the job.** A slot is a file under `flock`, and the job inherits the open file.
  When the job is gone the kernel frees the slot, so there is nothing stale to clean up. If `heavy` itself is
  killed, the job runs on and keeps its slot.
- **What a job leaves running is stopped.** When the command ends, background processes it started (a build
  daemon, say) are stopped, as they would otherwise keep the slot. `heavy` does this, so if it was killed they
  run on and keep the slot: until `--max` with systemd, without it for as long as they run.
- **The lock is taken with the slot.** Slots and named locks are taken together or not at all, and a waiter
  holds no slot and no named lock. Taken one after the other they can deadlock: one run holds the project's
  lock and waits for a slot, while every slot is held by a run waiting for that lock. So use `--lock`, not a
  `flock` of your own around or inside `heavy`.
- **Inside a heavy job**, `heavy` runs its command in the slot the job already has; its `--pool`, `--mem` and
  `--max` do nothing. A `--lock` the outer job does not hold is an error: waiting for it while holding a slot
  is that same deadlock. (`HEAVY_JOB_LOCKS`, set in the job's environment, is how it knows.)
- **A large job gets its turn.** There is no queue among one-slot jobs: whoever tries first when a slot frees
  gets it. A job that needs several slots, and whose named locks are free, holds the pool's turn (a `flock` on
  `turn.<pool>`) while it waits, and no other job in the pool starts until it has. So it waits only for the
  jobs already running, and for other large jobs that got the turn before it. The price is that one-slot jobs
  wait although a slot is free:
  - as long as large jobs keep coming;
  - when a process that outlived its job keeps a slot the large job needs, until that process ends. The slot's
    row in `--status` then still shows the job, whose pid may be gone;
  - when the large job's `heavy` is stopped while it waits. It ignores Ctrl-Z until its job starts, but
    `kill -STOP` works.

  When jobs wait beside free slots, look at the `turn` row of `heavy --status`: PID is the waiting `heavy`, AGE
  how long it has held the turn. Stopping that `heavy` (`kill`, and `kill -CONT` if it is suspended) lets the
  others go on.
- The job runs in its own session: `heavy` passes SIGINT, SIGTERM and SIGHUP on to it. It reads `heavy`'s stdin,
  so pipes work, but it has no controlling terminal, so `/dev/tty` does not.

Slot files are in `$XDG_RUNTIME_DIR/heavy`; without that variable in `/run/user/<uid>/heavy`, or if there is
no such folder in `/tmp/heavy-<uid>`. `HEAVY_DIR` names another folder. The limit is per user: jobs of
two users do not see each other's slots.

## With and without systemd

**With a systemd user session** the job runs in a scope of its own (`systemd-run --user --scope`), in the
slice of its caller, so a CI runner's own cap still holds. The scope has:

- `MemoryMax` of its slots' memory, and no swap: a job over it is killed, not the machine's other work;
- low CPU and IO weight (20, where the default is 100);
- `RuntimeMaxSec` from `--max`, which holds even if `heavy` is killed.

`systemd-run` by itself expands `${name}` and `$$` in the command it is given, which would change a `sh -c`
script without a word. `heavy` turns that off with `--expand-environment=no`, so the command arrives as you wrote it.
A `systemd-run` without that option does not expand, and `heavy` leaves the option out there.

**Without** (a container, a Mac, a service with no user session) slots and locks work the same, and `heavy`
says once on stderr that there is no memory cap. `heavy` itself then enforces `--max`, on the job's process
group: SIGTERM, and SIGKILL 10 seconds later. So the limit is gone if `heavy` is killed, and a process that
left the group is not stopped and keeps the slot until it ends.

## Exit codes

- The job's own code; `128 + n` when signal `n` ended it (143 for `--max`, 137 for the memory cap, usually),
  with a line on stderr.
- `124` when the `--max` time was up and the job exited 0: told to stop, or by itself at that very moment. Any
  other code of such a job stays its own. A line on stderr says that the time was up in every case.
- `125` for an error of `heavy` itself: a bad option, no such command, a broken limits file, a new lock inside
  a heavy job.

## Tests

`python3 -m unittest tests.test_heavy`, from the root of this repo. They use a temporary state folder and a
fake `systemd-run`.
