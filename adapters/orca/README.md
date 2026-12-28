# bosun-orca

The `Orchestrator` and `Workspace` ports over Orca's CLI. Tested floor: Orca 1.4.308.
The orchestrator starts, messages, watches, lists and stops lanes, on this machine or on a paired one
([below](#a-lane-on-another-machine)). Its capability flags: `remote` and `remote_report`.
[LIVE-CHECK.md](LIVE-CHECK.md) first ran on 2026-12-13 against a live Orca, from a terminal outside Orca:
steps 0-5, 7, 9 and 10 passed and 8 (an Orca restart) was skipped. In step 6 an exit was seen only within
one `wait`, and closing a lane whose tab was already closed failed; that was fixed and passed in the
headless rerun on 2026-12-14 ([below](#what-works-and-what-does-not)).
Lanes need the `orca-worktree` workspace (below).

The CLI is `orca-server` on a box (the headless server tarball's `bin/orca-ide`, linked as
`orca-server`) and `orca-ide` on a desktop Orca install (the IDE's CLI). Never `orca`: on Linux `orca` is
the GNOME screen reader, and a configured program whose basename is `orca` is refused. The adapter runs
`orca-server` when it is on PATH, else `orca-ide`, so a box and a desktop both work without setup; when
both are on PATH `orca-server` wins, so a desktop with both installed sets `ORCA_PROGRAM=orca-ide`. Set
`ORCA_PROGRAM` to a program name or path to force another.
With no `orchestrator` configured, bosun picks this adapter when either command is on PATH and no orchestrator
earlier by name (`herdr`) is usable; `orchestrator = "orca"` in `~/.config/bosun/config.toml` always
chooses it. With no `workspace` configured it then uses `orca-worktree` (below); with another one
configured, `bosun doctor` warns.

## Guide: a standalone box

A box that runs Orca without a window or display, bosun, the coordinator and its lanes. It is meant to keep
working when your own machine is off; you watch and drive it from the Orca on your machine, over pairing.
Lanes were run this way on one machine, and a first box in a container was paired and ran a coordinator
([what works](#what-works-and-what-does-not)).

**The short way is the [box kit](box/README.md):** a Dockerfile and one script for podman or docker, and a
guide for testing it. The rest of this section is what the kit does, by hand.

### Get the headless server

There are two routes. Both ran LIVE-CHECK with Orca 1.4.308, with `DISPLAY` and `WAYLAND_DISPLAY` unset.

| Route | The box needs | The server is started with |
|---|---|---|
| **Server tarball (recommended)** | nothing from Orca but the tarball: it ships its own Node and `bin/orca-ide`. No Electron | `orca-server serve` (link `bin/orca-ide` as `orca-server`) |
| Orca desktop install | the whole install: its `orca-ide` runs the Electron binary as plain Node | `ORCA_SERVE_RUNTIME=orcad orca-ide serve` |

For the tarball, download `orca-server-linux-x64.tar.gz` and `orca-server-sha256sums.txt` from the Orca
release, then check and unpack it:

```sh
sha256sum -c --ignore-missing orca-server-sha256sums.txt
mkdir -p ~/orca-server && tar -xzf orca-server-linux-x64.tar.gz -C ~/orca-server
```

Put the unpacked `bin/orca-ide` on PATH as `orca-server`, the box's server command:

```sh
mkdir -p ~/.local/bin && ln -s ~/orca-server/bin/orca-ide ~/.local/bin/orca-server
```

Do not use the `orcad-template` folder inside a desktop install: it is not a usable server by itself.

### Set up the box

1. Install git, `bd`, `gh` (signed in), Python 3.11 or newer and your agent program (signed in).
2. **Put the agent on your login shell's PATH.** Orca's terminals run your login shell, not the server's
   PATH, so a shell config that rebuilds PATH can hide it. Check in a new login shell (`type -a claude`).
3. Install bosun ([INSTALL.md](../../INSTALL.md)):

```sh
git clone https://github.com/osterbergsimon/bosun.git
bosun/bin/bosun install
```

### Choose Orca

bosun picks Orca when `orca-server` or `orca-ide` is on PATH and `hc` (Herdr) is not usable. To say so
whatever is installed:

```toml
# ~/.config/bosun/config.toml
orchestrator = "orca"
```

The workspace then defaults to [`orca-worktree`](#workspaces-orca-worktree), which lanes on Orca need.

### The environment setting

`environment` names the Orca that bosun drives, and is passed to every call as `--environment`.

```toml
# ~/.config/bosun/config.toml (or a project's own .bosun/project.toml)
environment = "local"   # the default when unset: this user's Orca on this machine
```

- Any other value is the id or name of a saved environment (`orca-server environment list`). `ORCA_ENVIRONMENT`
  and `ORCA_PAIRING_CODE` are overridden either way.
- **It must be an Orca on this same machine.** bosun reads worktrees and reports from the local disk, so a
  server on another machine does not work: the worktree would be made there. A saved environment is for an
  Orca on this machine that `local` does not reach, say one running under another data folder; pair with it
  (`orca-server environment add --name <name> --pairing-code <code>`). That case is not checked either.
- A project's own `environment` wins over the machine's. A project on another orchestrator than the
  machine's does not inherit the machine's.
- Each lane and coordinator keeps the environment it was opened on, and `send`, `wait`, `close`, `merge`,
  `list`, `status` and the sidebar use that one, so changing the setting never points an open lane at another
  server. A record made before the setting means `local`.
- `bosun doctor` shows it, and warns when Orca does not know it (`orca-server environment show`).

### Run the headless server

```sh
orca-server serve --bind 100.64.1.20 --pairing-address 100.64.1.20   # the box's address on your VPN or LAN
orca-server status                                                   # from another shell on the box
```

With the desktop install, use `orca-ide` in those commands and put `ORCA_SERVE_RUNTIME=orcad` before
`orca-ide serve`. Run `serve` and bosun as the same user, with the same `ORCA_USER_DATA_PATH` and
`XDG_CONFIG_HOME`: that is how `local` (below) finds the server. Keep the profile out of a temporary folder:
there the server's log warns that credentials are stored unencrypted (a permanent profile was not tried).

`serve` runs in the foreground, on port 6768 unless `--port` says otherwise. For a service manager there is
`orca-server serve --supervise` (not run). Read `orca-server serve --help` before you expose it beyond your
VPN or LAN. The check bound only 127.0.0.1, with `--no-pairing --refuse-public`.

**Stopping `serve` does not stop lanes.** Their terminals and agents run on, and the next `serve` picks them
up with the same handles. To end a lane, `bosun lane close` it.

### Pair your own machine, for the UI

These steps are from `orca-server ... --help`. A desktop was paired with a first box on 2026-12-14;
`pair devices` and `revoke` have not been run.

1. Run `serve` bound to an address your machine can reach (not 127.0.0.1), without `--no-pairing`.
2. Take the access link it prints, or run `orca-server pair --address 100.64.1.20` on the box.
3. On your machine, in Orca: Settings, Remote Orca Servers, Add Server, and paste the link.

**A paired client can open terminals on the box**, so treat the link as a password. `orca-server pair devices`
lists clients and `orca-server pair revoke <id>` removes one. bosun on the box needs no pairing of its own.

On a machine where you cannot install Orca, use a browser instead, through a hub that runs desktop Orca:
[Drive boxes from a browser](box/README.md#drive-boxes-from-a-browser). With the kit's container,
`box pair --web <local port>` prints the browser's link (terminal only) and the `ssh -L` line it needs.
What a browser pairing grants, where the browser keeps it and how to revoke it:
[Keep browser pairings safe](box/README.md#keep-browser-pairings-safe).

### A first lane

Once per project, on the box, in its main checkout:

```sh
orca-server repo add --path "$PWD"                      # bosun never does this
bosun project init "$PWD" --key ORC --check "<your test command>"
```

If the project has a setup script, add [the trap line](#setup) to `orca.yaml`. Commit what `init` and you
changed. Then **run your agent once in the main checkout and accept its folder trust**, before the first
lane: `bosun lane send` cannot answer that prompt (`agent_prompt_blocked`). The check answered it in the
first lane's terminal instead, and the next lane did not ask.

```sh
bosun doctor                                         # orchestrator: orca, environment: local
bosun coordinator start <project>                    # then type to it in its Orca terminal
```

Or open a lane yourself: `bosun lane open <issue> --role builder`, then `bosun lane wait`.

### What works and what does not

| | |
|---|---|
| Lanes on the box's own Orca (desktop app) | run live on 2026-12-13 ([LIVE-CHECK.md](LIVE-CHECK.md)), except the steps noted above |
| Lanes on a headless server, both routes above | run on 2026-12-14, Orca 1.4.308, Claude agents; details below |
| Pairing a desktop Orca, and a coordinator on the box | worked on a first box in a container, 2026-12-14; not scripted |
| `bosun lane merge` and the ratchet, on a box | not run |
| OpenCode lanes on a headless server | not run |
| `serve --supervise`, restarting a box's container | not run |
| An `environment` other than `local` | passed through and tested against a fake; not run live, and only for an Orca on this machine |
| An Orca server on another machine as `environment` | does not work (above) |
| `bosun lane open --machine <name>` | a lane in a paired Orca: [set up](#guide-a-lane-on-your-own-machine), [how it works](#a-lane-on-another-machine); tested against a fake only, not run live |

The headless run, the same on both routes unless said:

- **Passed:** steps 0, 1, 3-7, 9 and 10, and the persona arriving whole. Step 2 passed after one manual
  step: the first lane stopped at folder trust, which was answered in its terminal.
- **Step 8** was run by stopping and starting `serve`: terminals and agents kept running, `lane close`
  worked and `live-b` took a new message and reported.
- **Setup:** `worktree create --setup run` ran the project's setup script and its status line was written.
- **Sidebar:** the fields for opened, working and reported, the nesting and a hand-edited comment
  staying were right. The PR link and merged were skipped.
- **Skipped:** the send at a permission menu (the agent never asked), and a timed-out send was not forced.
  A failing setup was not tried.

### Troubleshooting

| You see | Do |
|---|---|
| `doctor`: `orchestrator: MISSING` | put `orca-server` (a box) or `orca-ide` (desktop) on PATH, or check `orchestrator` in the config |
| `doctor`: `Orca does not know the environment` | `orca-server environment list`; fix or remove `environment` |
| `orca: ... gave no JSON`, or a timeout | `orca-server status` as the same user; is `serve` running? |
| `status` says `not_running` while `serve` runs | `serve` and your shell differ in user, `ORCA_USER_DATA_PATH` or `XDG_CONFIG_HOME` |
| `serve` exits with code 3 | another Orca already serves this profile |
| `set workspace = "orca-worktree" and add the project` | `orca-server repo add --path <main checkout>` |
| the first message is reported undelivered | look at the lane's terminal: a trust or permission menu, or no agent listed (`orca-server agent hooks status`). A trust menu is answered there, not with `lane send` |
| no agent starts in a lane's terminal | the agent is not on your login shell's PATH |
| `lane wait` misses a finished turn | see [next_event](#next_event) |

## Guide: a lane on your own machine

A coordinator on a box can place a lane on your own machine (`bosun lane open <issue> --role builder
--machine desk`), in your own desktop Orca. It is the standalone box turned around: the box is the
**home** (coordinator, bosun state, events), your desktop (`desk`) the **target**. How the code does it:
[A lane on another machine](#a-lane-on-another-machine) and [the helper terminal](#another-machine-the-helper-terminal).

**The default box is a native ssh host**: a small always-on machine you log in to by ssh, like a home
server, where bosun and Orca run on the host itself (`box native`, or the hand setup above). That route is
first below. A box in the kit's container is an option, with one more setting
([the container option](#the-container-option)).
Tested against a fake of Orca's CLI only; **not run live**. The commands are from `--help`, from `box`'s
own output and from a scout's run of 1.4.308, with made-up names: `box1` (the box), `desk` (your
desktop), `box1.example.com`, `orchard` (the project).

### Which way each connection goes

| Connection | From, to | Carries |
|---|---|---|
| your UI pairing | your desktop Orca, to the box's server | what you watch and drive on the box ([above](#pair-your-own-machine-for-the-ui)) |
| the tunnel | **your desktop to the box**, `ssh -R` | opens a port on the box's loopback that leads to your desktop's Orca |
| the box's pairing | **the box to your desktop's Orca**, through that port | `bosun`'s calls: `terminal create`, `send`, `read` in a helper terminal there |

The two pairings are separate: your desktop is a client of the box's Orca, and the box is a client of yours.
The tunnel is dialed from your desktop, so the desktop needs no open port and the box needs no route to it.

### Set up, once

| Where | What |
|---|---|
| desktop | `~/.config/bosun/config.toml`: `accept_lanes_from = ["box1"]` (the box's `machine` name below) |
| desktop | `bosun`, `git`, `gh` (signed in, able to reach `orchard`'s origin by the URL the box uses) and `claude` on the **login** PATH: Orca's terminals run your login shell |
| desktop | the project's clone, trusted: `git clone <origin url> ~/.local/share/bosun/clones/orchard`, then run `claude` there once and accept its folder trust. Lanes cannot answer that prompt, and every worktree of the clone inherits the trust |
| desktop | a folder workspace for the helper terminal: `mkdir -p ~/.local/share/bosun && orca-ide repo add --kind folder --path ~/.local/share/bosun`, and the clone: `orca-ide repo add --path ~/.local/share/bosun/clones/orchard` (bosun adds the clone itself if Orca does not know it, but then a folder you do not know of appears in your Orca) |
| box | `machine = "box1"` in `~/.config/bosun/config.toml` |
| desktop to box | the tunnel, then the pairing: below |

Use the same Orca version on both (send and worker events broke across versions in lane-control).

**1. The tunnel, as a unit on the desktop.** `box desk-tunnel` prints it and starts nothing. Run it from a
checkout of bosun (it only prints); `BOX` is the box's ssh destination, and `--desk-port` a free port on the box's loopback,
**not 6768**, which the box's own server uses:

```sh
adapters/orca/box/box desk-tunnel box1.example.com --desk-port 16768 > bosun-desk-bosun-box.service
```

The unit is one `ssh -N ... -R 127.0.0.1:16768:127.0.0.1:6768 box1.example.com` with `Restart=always`;
`--port` changes the desktop Orca's port (default 6768), `box --name NAME` (before the command) the
unit's name. Its first line says where to save it: `~/.config/systemd/user/bosun-desk-<name>.service` **on the desktop**. Then, on the desktop:

```sh
systemctl --user daemon-reload && systemctl --user enable --now bosun-desk-bosun-box.service
loginctl enable-linger $USER      # so it runs without you logged in
```

ssh from the desktop must log in to the box without a prompt (a key, no password). The unit keeps
`ControlPath=none` (a multiplexed ssh would hand the forward to a master and exit) and
`ExitOnForwardFailure=yes` (a forward that cannot be made fails loudly). Never add `GatewayPorts`: the forward
must stay on the box's loopback, where only the box's own users reach it. Keep the box's sshd `GatewayPorts` at
`no` (the default) or `clientspecified`; `yes` forces the wildcard address. Any supervisor that restarts the same ssh line does as well.

**2. Keep the desktop's Orca on loopback.** `ss -ltn | grep 6768` on the desktop should show `127.0.0.1:6768`
only, before and after the pairing. Two facts from the scout's run of 1.4.308 headless: `orca-ide serve`
with no `--bind` listened on `0.0.0.0` from the start, while `--bind 127.0.0.1` stayed loopback through
`pair --address 127.0.0.1:N`. So if the desktop's server is started from the CLI, pin `--bind 127.0.0.1`.
Whether the desktop app widens by itself is **not verified**; `orca-ide pair --help` says the first network
pairing makes a loopback-only Orca listen on every interface. If `ss` shows `0.0.0.0` or `*`, your desktop's
port is open to your network: revoke the pairing (below) and restart Orca.

**3. The pairing, by hand.** In the desktop's window use **Share this computer**, with "this computer" chosen:
that keeps the desktop on loopback. The link must point at the port the box dials, `127.0.0.1:16768` (the
tunnel's port; whether the window lets you choose it is **not checked**). If it does not, make the link on
the desktop with `orca-ide pair --address 127.0.0.1:16768` instead (the scout's step) and keep the
`--bind 127.0.0.1` pin from step 2. The code in it is a password. Then,
**in a terminal on the box**:

```sh
orca-server environment add --name desk --pairing-code <code>
orca-server environment list                 # desk is there
```

`orca-ide environment add --help` (1.4.308) takes
the code only as `--pairing-code <code>`: no stdin, no file, so a shell variable does not help (the argument is
still the process's); `orca-server` is expected to take the same, not checked. **`ps` shows it to every user on the box until it is used or expires** (it is single
use). This is fine **only on a box nobody else logs in to**; otherwise skip it. Revoke the pairing if you
think it was seen. bosun does not do this step for you: it is a one-time step you do by hand.

- A failed `environment add` needs a new code, not a retry. One environment name per desktop on a box.
- `desk` is the environment's name and the `--machine` value. The opt-in uses another name: your desktop's
  `accept_lanes_from` lists the home, `box1`, never `desk`.
- **A direct address instead** (a VPN or LAN): skip the tunnel and share an address the box can reach. Then
  the desktop's Orca must listen on that address, and anything that reaches it can try to pair. The tunnel is
  safer.

**4. Check it from the box.** `bosun doctor` on the box lists `machines to place lanes on:` and a line per
machine: whether it answers, that it `accepts lanes from box1` and the programs on its PATH. A desktop that is
off, a tunnel that is down or a pairing that was revoked shows as `warning: does not answer: <reason>`.

### The container option

If the box runs in the kit's container (rootless podman only; docker is refused for now), the tunnel's port
lands on the container host's loopback, which the container's own `127.0.0.1` is not. `--desk-port` closes
the gap: with rootless podman 4.4 or later (pasta) it forwards the box's `127.0.0.1:16768` to the host's
`127.0.0.1:16768`, and only that port. On the box host:

```sh
./box up --bind 192.0.2.20 --desk-port 16768     # the same flag on `box quadlet`; add your other options
```

`--desk-port` must differ from `--port`. Make the tunnel unit with the same `--desk-port`, and pair as above:
`orca-server environment add` runs inside the box (`./box shell orca-server environment add --name desk
--pairing-code <code>`), and its argv is then visible to the host's users too. `up` and `quadlet` refuse
`--desk-port` on docker, rootful podman or podman older than 4.4, with the reason.

### Security

- **What the pairing grants.** A paired client with runtime scope opens terminals on your desktop. So
  **whoever controls the box can run anything there as you**: its coordinator, any lane, anyone with the box's
  login. Treat the box as part of your desktop's trust. Desktop control (windows, the screen) is not granted
  without `--grant-desktop-control`; do not pass it.
- **What the opt-in is.** `accept_lanes_from` is your consent for bosun's lanes, not access control: the
  pairing already grants the rest.
- **What the tunnel grants.** A port on the box's loopback that leads to your Orca, and nothing without the
  pairing. Anyone on the box can reach that port, so the code is what keeps them out: it is single use.
- **Revoke.** `orca-ide pair devices` lists clients (the box is one; note its id), `orca-ide pair revoke
  <id>` removes it and the box is refused at once (seen on 1.4.308). If the desktop's Orca widened (above),
  restart it afterwards. Stop the tunnel (`systemctl --user disable --now bosun-desk-bosun-box.service`) and
  forget `desk` on the box (the remove command of `orca-server environment --help`; not run). Remove `box1`
  from `accept_lanes_from` to stop new lanes. Lanes already running keep running on your desktop; close them
  first. Then close the `bosun-exec` terminal in your Orca (bosun keeps that helper open) and delete any
  `~/.local/share/bosun/.bosun-spool-*` left in it.

### What then happens

`bosun lane open orchard-7 --role builder --machine desk`, in the coordinator's terminal on the box:

1. the core reads `~/.config/bosun/config.toml` on your desktop through the helper terminal: no file, an
   unreadable one or no `box1` in `accept_lanes_from` refuses the lane, with the reason;
2. it checks `bosun`, `git` and `claude` on the desktop's PATH, makes or reuses the clone, a worktree under
   `~/.local/share/bosun/worktrees/orchard/<lane>` and writes the brief;
3. `spawn` creates the lane's terminal in your Orca (you see it there) and sends the task. The lane's address
   on the box is `desk/<handle>`.

**Where things live.** On the desktop: the clone, the worktree, the brief, the agent, its report and its
PR login (your `git`/`gh`, your Claude login and usage). On the box: the lane record, the project's
state, the events, `lane wait`'s view and `max_lanes` (the box counts the lane; your desktop's bosun does not
show it). The report is read from the desktop each time `lane wait` looks. The box's `lane wait` sees the
agent's state through the pairing, `send` types into the terminal there, `close` and `merge` run their
checks on the desktop. A pairing that does not answer (desktop asleep, tunnel down) gives `unknown`, never
`exited`; the box waits and the lane goes on when the link returns.

**Not supported** (also in [the table below](#what-works-and-what-does-not)): review, scout and ratchet lanes
on the desktop; a lane there opening lanes; an Orca setup script (`orca.yaml`) in the worktree; an
Orca server on another machine as the box's own `environment`; a live run.

# Reference

## Command map

Commands here are shown as `orca-server` (a box); use `orca-ide` on a desktop install.

| Port | Orca command |
|---|---|
| `list()` | `orca-server terminal list --limit 10000` and `orca-server agent list` |
| `stop(handle)` | `orca-server terminal close --terminal <handle> --tab` (on a stale handle, `terminal list`: below) |
| `spawn(spec)` | `terminal create`, `terminal wait`, `terminal send` (below) |
| `send(handle, text)` | `orca-server terminal send --terminal <handle> --text=<text> --enter --wait-submit 10` |
| `next_event(timeout)` | polls `terminal list` and `agent list`; with one working lane, `terminal wait` (below) |
| `install_persona(...)` | none: gives None |
| `capabilities()` | `remote`, `remote_report` |
| `requires()` | `orca-server`, else `orca-ide` |
| `workspaces()` (optional) | `orca-worktree`: used when `workspace` is unset; `doctor` warns about any other |
| `undelivered(handle)` (optional) | why spawn's first message did not arrive |
| `caller_address()` (optional) | `$ORCA_TERMINAL_HANDLE`, so a coordinator in an Orca terminal is its lanes' parent |
| `run_command`, `read_file`, `write_file` (optional) | a helper terminal on the paired machine: [below](#another-machine-the-helper-terminal) |

Every call goes through one `_run(argv)`, which adds `--environment <environment> --json` (`local` unless
[set](#the-environment-setting), whatever `ORCA_ENVIRONMENT` or `ORCA_PAIRING_CODE` say), reads Orca's `{ok, result, error.code}`
answer and raises `PortError` for `ok: false`, output that is not JSON, a timeout (30 s; 70 s for
`terminal wait`) or a missing program. `terminal wait` and `send` exit 1 with `ok: true` to say no; their
result says why.

## spawn

1. `terminal create --worktree path:<spec.cwd> --title <spec.name> --command <command> --keep-open`.
   `--keep-open` keeps a lane alive after an Orca worker that started it closes.
2. `terminal wait --terminal <handle> --for tui-idle --timeout-ms 60000`.
3. An agent must be in the terminal: `agent list` has a row for its pane. bosun looks up to 30 times, a second
   apart, and waits for idle again when the agent only appears later. An agent that never starts leaves a bare
   shell, which would run the task as commands.
4. `terminal send` with the task (no task: steps 2 to 4 are skipped).
5. `terminal list`, to record the terminal's `ptyId`, `tabId` and `leafId` for [`stop`](#stop), in
   `<state dir>/orca/pane-<address>.json`.

**A program Orca cannot see ready.** With the `bosun.prompt_flag` label (a harness sets it when its program
may not report a status before the first message, so `terminal wait --for tui-idle` may never be satisfied and
`agent list` may never show it — OpenCode's full TUI under `--standalone`), steps 2 to 4 are skipped: the task
goes in argv after that flag, `<flag> <message>`, the program is started from argv, and nothing is waited for or
sent afterwards. The `--prompt` flag makes the full TUI submit the message as the session opens, which also
starts the turn the inbox plugin waits for (below).

**The command** is `sh -c '<argv>'`, with `env K=V...` before the argv when the spec has env (the CLI has no
env flag). Orca types it into your login shell, so it is quoted to read the same in sh, bash, zsh and fish. A
control character other than a newline (a tab, say) in an env value or argv word is refused before anything
is made, since a shell acts on it instead of passing it on.

In a worktree bosun made, `spawn` does none of this until the project's [setup](#setup) has succeeded.

Once Orca has given a terminal, `spawn` returns its handle. If the agent does not get ready (a trust dialog,
say), none is seen, or the send fails, nothing more is sent and `undelivered(handle)` says why.

If `create` times out or gives no handle, bosun takes the one terminal of that worktree titled `<spec.name>`
that was not there before it asked. If there is none or more than one, the open fails and says to check
`orca-server terminal list`: a terminal may be left running (also when the agent has already retitled it).

Orca needs to see the agent: it did in the live check, with agent hooks on. Whether it lists a `claude` or
`opencode` started this way without them is not checked. If it does not, every first message is reported
undelivered.

**The terminal Orca opens itself.** Orca opens a first terminal in each worktree it makes. bosun leaves it
idle and does not use it: the only way in would be typing the command into its shell, and a terminal list
does not tell it apart from one you opened. `stop` closes only the lane's own tab; removing the worktree
closes the idle one with it.

### A lane on another machine

With `spec.machine` (`bosun lane open --machine desk`), the machine is the name of a saved Orca environment,
a paired Orca (desktop or server). The core makes the worktree there first (through `run_command`, below), in
its clone `~/.local/share/bosun/clones/<project>`. Then `spawn` runs steps 1 to 4 with `--environment desk`,
and the lane's address is `desk/<handle>`; `send`, `stop`, `list` and `next_event` send each address to its
own environment. The setup wait is skipped: there is no Orca setup in a worktree bosun made there. Step 5
lists desk, and `stop` checks a stale handle there (a tab closed by hand in desk's Orca counts as stopped).
A machine named as this Orca's own environment (`local` by default) is refused: that lane needs no `--machine`.

If Orca there does not know the worktree (`selector_not_found`), `spawn` finds its clone with `git rev-parse
--path-format=absolute --git-common-dir` there (the last line of what it prints), runs `repo add --path <clone>
--environment desk` once and tries the create again. If finding or adding the clone fails, `spawn` says so:
no terminal was made. Later lanes of the project find the clone known. Tested against a fake of the Orca CLI
only; not run live.

## send

The text is typed into the lane's terminal (bracketed paste for an agent Orca recognises), so it can land in
the middle of what you are typing there. At a permission or trust menu Orca refuses it
(`agent_prompt_blocked`, a `PortError` naming it). Accepted input counts as sent even when Orca does not see
the turn start within 10 s; `send` never resends. When Orca gives no answer (a timeout), the error says to
check the terminal before sending again.

A lane has no parent in Orca: bosun records it itself, from `caller_address()`.

## next_event

Orca cannot wait for several terminals, so `next_event` (`bosun lane wait`) looks at them until the timeout.

| The lane's terminal | Event |
|---|---|
| agent `done` | `lane.reported` |
| agent `blocked` or `waiting` | `lane.asked` |
| not connected with an `exitCause`, or gone from `terminal list` | `lane.exited` |

- **Whose lanes.** Orca keeps no labels or parents on a terminal, so they come from bosun's own lane
  records: open lanes opened by the caller's terminal or by the owner (no parent), and every lane of a
  project whose coordinator the caller is. From a shell outside Orca: every open lane. Only lanes of the
  environment being asked; `bosun lane wait` asks each one in turn. Lanes on another machine are among them:
  each look takes one `terminal list` and `agent list` per environment the lanes are on.
- **A machine that does not answer** gives no event: its lanes read `unknown`, not gone, so a lost link is
  never taken for `lane.exited`. A lane gone from the list of a machine that answers is `lane.exited`.
- **Once.** What each lane was last seen as is kept in `<state dir>/orca/seen-<caller terminal>.json`
  (`seen-<caller terminal>@<environment>.json` for an environment other than
  `local`; written atomically, under a lock), so a new `lane wait` does not repeat an event. A terminal first seen
  already `done` or exited is only recorded; first seen `blocked`, it is reported. No agent row, a cut
  agent list or a state bosun does not know changes nothing.
- **After a send.** `send` marks the lane in the sender's file, with the agent row's `updatedAt` from just
  before it. A `done` or `blocked` row that still has that time belongs to the turn before and is ignored; a
  turn that starts and ends before the next look shows a newer one, and is reported. This takes Orca to move
  `updatedAt` only when the agent does (not yet checked live).
- **Waiting.** When the caller has one lane and its agent is working, `terminal wait --for tui-idle` blocks
  for it (once per call, 60 s at most). Otherwise the looks are 1 s apart, doubling to 5 s; an event resets
  that. `bosun lane wait` calls with 2 s at a time, to scan the report files in between, so there it is one
  look every 2 s.

Gaps:

- An agent that quits leaves its tab's shell running (`--keep-open`): no event until the tab is closed.
- A turn that starts and ends between two looks, without a `bosun lane send` from the same terminal, is
  missed, and so is a lane that finished or exited before the first look. A written report is still found by
  `lane wait`'s own scan.
- At most once: an event is recorded as taken before the CLI prints it.
- A handle Orca reissues (`terminal_handle_stale`), or a terminal list without the terminal (Orca still
  restoring its tabs), reads as an exit, and that lane gets no later events.
- No caller terminal (a shell outside Orca, cron): memory only, so only changes during one call are seen.
- One file per caller terminal, for every project: a terminal that waits with `--project A` and later
  `--project B` loses B's events that the first call took.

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

Every terminal of the environment's Orca is listed, with no lane id, labels or parent: Orca keeps none on a
terminal. So is every terminal of each machine an open lane runs on, as `<machine>/<handle>`; a machine that
does not answer gives its lanes as `unknown`. A terminal list that Orca cut short is an error.

So the project's coordinator, a terminal of the environment, is listed with its status, and `coordinator
start`, `coordinator attach` and the tick see a live one. When Orca has reissued its handle (a reloaded
window), the recorded handle is listed too, with the status of the terminal that has the `ptyId` `spawn`
recorded for it (see [stop](#stop)); with no such terminal, or nothing recorded, it is not listed (gone). An
attached coordinator has no recorded pane: not listed, it counts as unknown in the core, never gone.

## OpenCode lanes

An `opencode` tier lane runs the full TUI with a private server (both started by the harness's launcher, which
sets the model; see [the harness](../../docs/architecture.md)), which reports its state through OpenCode's
TUI plugin host (Orca's status plugin is the user's `~/.config/opencode/plugins/orca-opencode*-status.js`,
read-only to bosun) and OpenCode's program status (OSC 7501). What Orca can and cannot say about such a lane:

| Orca says | What it means for an opencode lane |
|---|---|
| terminal not connected, with an `exitCause`, or gone from `terminal list` | `exited` — from the terminal, not the agent, so this still works |
| agent `working` / `done` / `blocked` or `waiting` | when Orca's status plugin reports the full TUI's state; if it does not, the lane reads `idle` (connected, no agent row) instead of `working` |

- **First message** does not depend on any of this: the `bosun.prompt_flag` path (above) puts persona and task
  in argv, so `bosun lane open` reaches the agent without a manual send.
- **`bosun lane send`** goes through the lane's inbox (the opencode harness places `.opencode/plugins/bosun-inbox-<lane>.js`
  in the worktree), so it works whether or not Orca sees the agent. The plugin arms once the session reports its
  first event, which the `--prompt` first message starts.
- **Report.** `next_event` gives `lane.reported` only from a `done` agent; when Orca's status plugin does not
  report one, `bosun lane wait` still finds the written `report.md` by its own scan (the report file is newer
  than the last message), so `lane.reported status=...` arrives all the same. `lane.asked` (blocked) and
  `lane.stuck` come from an opencode lane when Orca reports its blocked/error state.

## stop

`terminal_not_found` and `terminal_gone` count as stopped.

Orca answers `terminal_handle_stale` both for a closed tab and for a terminal that runs on under a new handle
(a reloaded window reissues handles). So bosun then looks at `terminal list` for what `spawn` recorded. A
terminal listed under another handle with the recorded `ptyId` is that one: `stop` closes it by its new handle,
and `send` types to it there (Orca refused the old handle, so nothing was typed twice). Otherwise it counts the
terminal stopped only when a whole list shows none of: the handle, the `ptyId` (kept when a handle
is reissued), the `tabId` and `leafId` pane (kept when the PTY is replaced, as a restart may). It stays a
`PortError` when one of them is listed, the list fails or is cut short, or nothing was recorded: a lane opened
by an earlier bosun, or a pane Orca could not tell at spawn. Which fields survive is read from Orca 1.4.308's
code; only the closed tab's answer has been seen live.

`terminal list` is what Orca reports, not a check of processes: a terminal it leaves out counts as stopped
even if something in it still runs. The pane records (`pane-<address>.json`) stay after `stop`; bosun never
removes them.

Any other failure is a `PortError`.

## Another machine: the helper terminal

`run_command(machine, argv, timeout)`, `read_file(machine, path)` and `write_file(machine, path, text)` act on
a paired Orca server: `machine` is its saved environment (id or name), passed as `--environment`. The core
uses them for a [lane there](#a-lane-on-another-machine): its opt-in, its worktree, its brief and its report.
Tested against a fake of the Orca CLI only; not run live.

Orca has no command that runs a program or reads a file there, so each machine gets one terminal titled
`bosun-exec`, made on first use with `terminal create --worktree path:<folder> --command "exec /bin/sh"
--keep-open` and kept open (a shell takes seconds to start). Its handle is kept in
`<state dir>/orca/exec-<machine>.json`.

- **The folder.** It runs in the folder workspace `~/.local/share/bosun` there, found in `repo list`. Add it
  once: `mkdir -p ~/.local/share/bosun` there, then `orca-server repo add --path <its absolute path> --kind folder
  --environment <machine>`. Without it each call fails and says so.
- **A call** reads the cursor (`terminal read --limit 1`), types one line with `terminal send --enter`, then reads
  with `--cursor` every 0.25 s, paging while the answer is `limited`, until the end marker. The line runs
  the script as `sh -c`, with stdin from `/dev/null`; the output, stderr included, and the exit code come
  back gzip+base64 between two markers that carry a random nonce (a marker is found at the end of its
  line: bash as `/bin/sh` prints an escape before it). The typed line holds only base64 and fixed text, so
  argv and file content never meet a line editor, and its echo never holds a marker: `printf '%s-%s'` joins
  them only in the output. The helper needs `sh`, `gzip`, `gunzip`, `base64` and `find` there.
- **Line length.** A pty keeps at most 4095 bytes of a typed line, and a shell without a line editor (dash)
  then waits for the rest, so a line stays under 4000 bytes. A longer script goes first, in parts, to a
  spool file `~/.local/share/bosun/.bosun-spool-<random>` (mode 600), which is run and removed. One a timed-out
  call leaves is removed by the next new helper once it is an hour old.
- **One at a time.** A lock per machine (`<state dir>/orca/.exec-<machine>.json.lock`) makes calls take turns.
  The wait for it is not part of a call's timeout: a call can wait for the one ahead of it (600 s at most).
- **A timeout** (run_command's, at most 600 s; 120 s for a file read or write) starts once the helper
  answers. It closes the helper with `terminal close --tab`, which ends what it ran; the next call makes a
  new one. A recorded helper Orca no longer has, or whose shell exited, is replaced the same way. A new
  helper is pinged every 5 s, for 60 s at most besides the call's own timeout, until its shell answers.
- **Files.** `write_file` sends the content gzip+base64 in the script, which unpacks it beside the target and
  moves it into place, making the folders; a directory at the target is refused, and a failed unpack
  removes its temporary file. `read_file` gives None when there is no such file. Paths are
  absolute or from the home folder. Text must be UTF-8.
- **run_command** gives stdout and stderr together, as stdout. A program not found gives 127. It runs with
  `GIT_TERMINAL_PROMPT=0`, so git fails instead of asking. A program that writes to the terminal itself (a
  password or host-key prompt) breaks the answer, which then says so. A NUL in argv or a path is refused.

## Workspaces: `orca-worktree`

Orca runs terminals only in worktrees it knows, so lanes on Orca use worktrees Orca makes:

```toml
# ~/.config/bosun/config.toml
orchestrator = "orca"
# workspace = "orca-worktree" is what an unset workspace gives under this orchestrator
```

Once per project, add it to Orca yourself: `orca-server repo add --path <main checkout>`. bosun never does.
Orca chooses where its worktrees go (its own settings), not bosun's worktree root.

| Lane | What happens |
|---|---|
| builder, debugger (`branch`) | `worktree create --repo path:<repo> --name B --branch B --base-branch origin/<base> --setup run` |
| reviewer (`commit`) | `worktree create` with `--base-branch <sha>`, then `git checkout --detach` and `git branch -D` in it: Orca always makes a branch |
| scout (`none`) | the main checkout; nothing is made |
| remove | `worktree rm --worktree path:<path> [--force]`, then bosun deletes the branch |
| list | `worktree list --repo path:<repo>`, keeping the worktrees bosun made |

- **Parent.** A lane is nested under the Orca worktree of its starter's terminal; with no starter, or one
  Orca does not know, under the project's main checkout (`--parent-worktree path:<repo>`, where the
  coordinator runs). `--no-parent` is never passed. Orca looks the parent up in the lane's own
  environment, like `--repo`, so no `--parent-environment` is needed: this provider makes lanes only
  where the repo is.
- **Checked, not trusted.** Orca may reuse or suffix a taken branch name. Unless the new worktree has
  exactly the lane's branch, cut from `origin/<base>` (a review: the commit), it is removed again and the
  open fails.
- **Removal rules** are git-worktree's (see `docs/architecture.md`, "Workspace by role"), with one
  difference: instead of "under the worktree root", bosun removes only a worktree carrying its marker
  (`bosun-lane.json` in the worktree's git dir) for that lane. Worktrees git-worktree made before a config
  change stay: close those lanes first.
- **Orca's own behaviour.** `worktree rm` stops every terminal in the worktree, one you opened there
  included. Orca opens a first terminal in each worktree it makes.
- A `create` that times out may still finish in Orca; see `orca-server worktree list`.

The live check above ran with this provider.

## Setup

A lane's worktree gets the project's own Orca setup: `scripts.setup` in `orca.yaml`, which Orca runs in a
`Setup` terminal there (`worktree create --setup run`). Orca's CLI does not say when it ends, so the script
reports for itself. **Add this as its first line:**

```yaml
# orca.yaml
scripts:
  setup: |
    trap 'echo $? > "$(git rev-parse --git-dir)/bosun-setup-status"' EXIT
    npm ci
```

| The project | `bosun lane open` |
|---|---|
| no setup script | starts the agent at once, as before |
| a script with the line, exit 0 | starts the agent when it has ended |
| a script with the line, another status, or none within 10 minutes | fails, naming the setup; no agent is started |
| a script without the line | starts the agent at once, with a warning: the setup may still be running |

- **After a failure** the worktree and its branch stay, for you to read the `Setup` tab. Then remove them
  yourself (`orca-server worktree rm --worktree path:<path> --force`, `git branch -D <branch>`); until the
  branch is gone, the lane cannot be opened again.
- **The line** must not be replaced by a later `trap ... EXIT` of your own (put both in one), and the script
  must end inside the worktree, or `git rev-parse` names another git dir. bosun only looks for
  `bosun-setup-status` on a line that is not a comment.
- **It takes as long as your setup.** Give `bosun lane open` more time than the setup needs: an open that is
  killed while waiting records no lane and leaves the worktree behind.
- **It runs without Orca's approval prompt.** `--setup run` runs the `orca.yaml` of the commit the worktree
  is at; for a reviewer that is the commit under review.
- **Run headless on 1.4.308** (2026-12-14, both routes): Orca ran the setup for a CLI `worktree create`, and
  the line wrote status 0. A failing setup was not run live.

## Orca's sidebar

Lanes in `orca-worktree` worktrees show in Orca's own sidebar through the worktree's metadata, with no
plugin. A scout has no worktree of its own, so it shows nothing.

| Lane | Comment | Board status |
|---|---|---|
| opened | `<issue> · <model> · opened` | `in-progress` |
| reported, with a `pr:` in its report (not a reviewer) | `... · in review` | `in-review` |
| reported otherwise | `... · reported` | `in-review` |
| sent back (`lane send`) | `... · working` | `in-progress` |
| merged | `... · merged` | `completed` |
| closed, worktree kept | `... · closed` | `completed` |

- **Fields.** The display name is `<lane> · <role>`; `<model>` is the `harness:model` that ran the lane
  from its record (the tier's mapping or the `--model` override), or its tier for a lane from before that was
  recorded; the PR is `--pr` with the number under `## Result` in the lane's report. Nesting is set once, by
  `worktree create --parent-worktree` (spawn, Workspaces below), and never rewritten.
- **The argv** is `worktree set --worktree path:<path>` with only the flags that change, among
  `--display-name`, `--comment`, `--workspace-status` and `--pr`, after a `worktree show`.
- **When.** At open, as soon as the worktree is made. Later changes are read from the lane record and
  written the next time bosun calls the orchestrator: `lane wait`, `status` and `lane list` (live status),
  `lane open` and `lane close`. So a report that `lane wait` has just returned shows from the next of these,
  and so does a kept lane's `closed`. No port tells an adapter about these changes (bosun gives hooks no
  `lane.reported`).
- **Yours stays yours.** A field is written only while it holds what bosun last wrote there, or, before its
  first write, what Orca gave the new worktree (or a value bosun sent since and got no answer to). Change
  one (or link a PR yourself), even to what bosun was about to write, and bosun leaves that field alone; the
  others still follow. This is per lane, in `<state dir>/orca/meta/<project>/<lane>.json`, removed once a closed lane's worktree is gone. A worktree with no such file (opened by an earlier bosun,
  or Orca did not answer the first `show`) is never written.
- **Best effort.** A failure prints `bosun: warning: orca sidebar: ...` and never fails the command. It is
  tried again on a later call, a minute on at the earliest (or at the next change). When Orca does not
  answer at all, the other lanes are left for the next call.
- Run live on headless servers on 2026-12-14, except the PR link and merged
  ([above](#what-works-and-what-does-not)).

## Tests

`python -m unittest discover -s tests` uses an injected runner or a stub `orca-server`/`orca-ide`; it never
runs the real one.
