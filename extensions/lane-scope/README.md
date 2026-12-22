# lane-scope: closing a lane ends everything it started

A Wrapper (`lane-scope`, `docs/architecture.md`) that runs each lane's agent in a systemd scope of its own,
in a slice of its own. Every process the lane starts stays in that slice, also one that left the terminal
(`setsid`, `nohup`, a daemon). Closing the lane stops the slice. Without it a close ends the terminal, and
what had left the terminal runs on. Off unless a machine turns it on.

## Turn it on

In the machine config, `~/.config/bosun/config.toml`:

```toml
wrappers = ["lane-scope"]             # last, after any sandbox

[extensions]
lane-scope = { module = "bosun_lane_scope", path = "~/code/bosun/extensions/lane-scope" }
```

It has no settings. It works for lanes opened or restarted from then on. Turn it off only when no lane is
open: a close without it does not stop the slice.

## What it does

The agent is started as

```
env XDG_RUNTIME_DIR=… systemd-run --user --scope … --unit=bosun-orchard-abc:1.scope --slice=bosun-orchard-abc:1.slice -- <agent>
```

for lane `abc-1` of project `orchard`. `systemd-run` becomes the agent: same pid, terminal, folder and
environment. In a slice's name `-` means nesting, and stopping lane `8dc` would stop `8dc-2` too, so a `-`
within a project's name or a lane id is written `:`.

- **Close**, and an open or restart that fails, stops the slice. Processes get SIGTERM, and SIGKILL 10
  seconds later. If the slice does not stop, the close goes on and reports it.
- **Restart** (`bosun lane restart`) first stops what the earlier run left, then uses the same names.
- **No limits.** Memory and CPU are not capped; `contrib/heavy` caps jobs, and its jobs run in the lane's
  slice, so a close ends them too. When the kernel kills one process for memory, the rest of the lane runs
  on (systemd's default would end it all; needs systemd 254 or newer).

To look at a lane, or stop one by hand (quote the name):

```
systemctl --user status 'bosun-orchard-abc:1.scope'
systemctl --user stop 'bosun-orchard-abc:1.slice'
```

## Where there is no scope

The lane opens as it would without the extension, with one warning that says why:

```
bosun: warning: lane-scope: no scope for lane abc-1 (Failed to connect to user scope bus …): closing it ends only its terminal
```

- No systemd user manager can be reached: no systemd, a container, a Mac.
- The lane runs on another machine (`--machine`).
- What an earlier run of the lane left does not stop.

A close that cannot reach the user manager gives the same warning and does not fail.

## With a sandbox

Each wrapper goes in front of the ones before it, so the last in `wrappers` is the outermost. Put
`lane-scope` last:

```toml
wrappers = ["sandbox-srt", "lane-scope"]    # systemd-run … -- srt … -- <agent>
```

- `systemd-run` must reach the user manager, which a sandbox hides. The other way round it runs inside the
  sandbox and the agent does not start. The check at open runs outside, so it cannot see this.
- Teardown runs in reverse: the lane's processes end first, then the sandbox removes its files.

A project's `wrappers = ["+sandbox-srt"]` adds at the end, after `lane-scope`: the wrong order. Name the
sandbox in the machine config.

## Limits

- Only what the lane itself starts is in the slice. Docker containers (the Docker daemon starts them), and
  units started through systemd without the slice (`systemctl --user start`, `systemd-run --user` without
  `--slice-inherit`), run on after a close.
- The other way round, a shared daemon that a lane happens to start first (a build daemon, a `tmux` server)
  is in its slice and ends with it. Start those outside a lane.
- Run `bosun lane close` from outside the lane: from inside, it ends itself halfway.
- Coordinators get no scope; wrappers are applied to lanes only.
