# machine-room: no new lane while memory is short

A Gate (`machine-room`, `docs/architecture.md`) that defers a lane while the machine's available memory is
under a floor. It reads `MemAvailable` from `/proc/meminfo` (Linux); load and CPU are not looked at. Off
unless a machine turns it on.

## Turn it on

In the machine config, `~/.config/bosun/config.toml`:

```toml
gates = ["clean-checkout", "lane-cap", "machine-room"]

[extensions]
machine-room = { module = "bosun_machine_room", path = "~/code/bosun/extensions/machine-room" }

[gate.machine-room]
required = true       # a project's own file cannot remove the gate
```

## The floor

6 GiB. To change it, write `machine-room.toml` beside the machine config
(`~/.config/bosun/machine-room.toml`, or under `$XDG_CONFIG_HOME`):

```toml
floor_gib = 8         # a number above 0; the only key
```

The active profile of `machine.toml` may raise the floor with `room_floor_gib` (`docs/architecture.md`, "Lane
limits in a profile"):

```toml
[profiles.gaming]
when_file = "~/.local/state/demo/gaming"
room_floor_gib = 12
```

The higher of the two floors holds: a profile's lower one has no effect, and `bosun doctor` notes it. A wrong
`machine.toml` is a configuration error. Both files are read at every check. The gate takes no `[gate.machine-room]` options beyond `required`, in either
config file: a project's file could otherwise lower the floor.

## What it does

With less than the floor available, `bosun lane open` exits 3 (retry after 300 s) for every role,
reviewers included:

```
machine-room: 4.25 GiB of memory available, under the floor of 6.00 GiB
```

A floor from a profile is followed by its name: `... under the floor of 12.00 GiB (profile gaming)`.

A machine with no readable `MemAvailable`, or a wrong `machine-room.toml`, is a configuration error:
`lane open` fails with what is wrong and opens nothing.

The gate runs when a lane is opened. It does not stop running lanes, and `lane restart` and
`coordinator start` run no gates. It reads the machine `bosun` runs on, also for a lane placed elsewhere
with `--machine`.
