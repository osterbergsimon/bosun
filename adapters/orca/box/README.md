# A standalone box: set it up and test it

A box is a Linux host that runs Orca without a display, bosun, a project's coordinator and its lanes. It
keeps working when your own machine is off; you watch and drive it from your desktop Orca, over pairing.
This guide takes you from a host with podman or docker to a coordinator you talk to from your desktop.
**No internet on that host? Start at [Air-gapped](#air-gapped).**
No Orca on the machine you sit at? See [Drive boxes from a browser](#drive-boxes-from-a-browser).

**It is a test setup, not a hardened service.** A paired desktop, and anyone who holds a pairing link, can
open terminals in the box, and the agents in it push with your GitHub login.

**Which command is which.** On a box the Orca server's CLI is `orca-server`: the kit links the server
tarball's `bin/orca-ide` under that name, and `box`, `serve.sh` and the native steps use `orca-server`.
`orca-ide` is the full desktop IDE's command. bosun's Orca adapter runs `orca-server` when it is on PATH
and `orca-ide` otherwise, so a desktop host and an older box whose link is still `orca-ide` both work
without setup. When both are on PATH, `orca-server` wins; a desktop with both installed sets
`ORCA_PROGRAM=orca-ide`.

**Versions.** The default Orca, Node, bd, gh and Claude Code versions and the bosun source live in
`versions.env` beside `box`. The online image, bundles, `--list-urls` and `native` all read them from
there. `--orca-version`, `--bd-version`, `--gh-version`, `--claude-version`, `--bosun-ref` and
`--bosun-repo` override them for a build or bundle; `up --offline` and `native` take the versions
recorded in the bundle.

**How far it has been tried.** A box built by hand on the same lines (docker, the kit's default Orca,
paired desktop, coordinator on the box) worked on 2026-12-14. This kit's `box` script, image and Quadlet
unit have **not** been run against a real engine yet, and nothing here has been run on Rocky, CentOS or
Fedora, under podman, with SELinux enforcing or behind firewalld. Those parts are what you are testing.

## You need

- An x86_64 Linux host with **podman** (the default on Rocky, CentOS and Fedora: `sudo dnf install podman`)
  or **docker**, git to fetch this folder, and internet access to build the image.
- About 4 GB of memory and 2 CPUs to spare (the box's default caps).
- An address of the host that your desktop can reach, on a LAN or VPN such as Tailscale. Below it is
  `192.0.2.10`. The box refuses clients from public addresses.
- A GitHub account that can push to the project, and a Claude account.
- A desktop Orca (tested floor: the kit's default Orca version in `versions.env`) on your own machine.

## Set it up

```sh
git clone https://github.com/osterbergsimon/bosun.git
cd bosun/adapters/orca/box
```

Run these in order. Each says what to do next. `./box --help` lists every option.

| # | Command | What you do |
|---|---|---|
| 1 | `./box up --bind 192.0.2.10` | wait for the build; open the firewall if needed (below) |
| 2 | `./box logins --git-name "Your Name" --git-email you@example.com` | **you:** the GitHub code in a browser, then Claude's sign-in, then `/exit`. Without the flags the host's global git identity is used |
| 3 | `./box pair` | **you:** paste the link in your desktop Orca: Settings, Remote Orca Servers, Add Server |
| 4 | `./box project https://github.com/<you>/orchard.git --check "python3 -m unittest"` | one `--check` for each command that tests the project |
| 5 | `./box shell git -C /home/box/projects/orchard push` | pushes bosun's setup commit; lanes are cut from origin |
| 6 | `./box trust orchard` | **you:** accept Claude's folder trust, then `/exit` |
| 7 | `./box shell bosun coordinator start orchard` | |
| 8 | in the paired desktop | **you:** open the coordinator's terminal and accept any trust prompt still there |
| 9 | `./box shell bosun coordinator send orchard "Say what you see in bd ready."` | |

Notes on `project`:

- A URL is cloned to `/home/box/projects/<name>`. A plain name makes a new, empty project there; give it a
  remote (`git remote add origin ...`, in `./box shell`) before you push. A path that starts with `/` is a
  path **in the box**, not on the host.
- If it says the repo has no beads database, run the command it names in `./box shell` before step 7:
  `bd bootstrap` for a repo that has a `.beads` folder, else `bd init` (which adds files and a commit).
- `--key` sets the short prefix of lane ids; by default the first three letters of the name.
- Your checks run in the box. The image has git, Python and tmux, not your project's other tools; install
  them in your home folder there, or add them to the `Dockerfile` and run `up --recreate`.

## Another user, group or home

The container and `up --offline` run as user `box`, group `box`, in `/home/box`, clone projects under
`/home/box/projects`, and mount the home volume there. Set these environment variables before every `box`
command to use another identity; the defaults keep today's box as it is:

| Variable | Default | What it sets |
|---|---|---|
| `BOX_USER` | `box` | the user the image builds and runs as |
| `BOX_GROUP` | `BOX_USER` | the user's group |
| `BOX_HOME` | `/home/box` | the home folder and where the home volume is mounted |
| `BOX_PROJECTS` | `$BOX_HOME/projects` | the folder `project` and `trust` use; it must be inside `BOX_HOME` so projects stay on the home volume |

For example, `BOX_USER=orchard BOX_GROUP=orchard BOX_HOME=/home/orchard ./box up --bind 192.0.2.10`.
`box` passes all four as build args to `Dockerfile` and `Dockerfile.offline`, so rebuild with
`--recreate` after changing them, and use the same values on later commands. A `BOX_PROJECTS` outside
`BOX_HOME`, or either path with `.`, `..` or an empty component, is refused: only the home volume persists
across `up --recreate`. Under systemd (Quadlet),
`up` only rebuilds the image and leaves the installed unit alone: write the unit again with
`./box quadlet` under the same `BOX_*` values, then `systemctl --user daemon-reload && systemctl --user
restart bosun-box` (or the matching system `systemctl` and unit path). If a base image already has the
user or group, the build reuses them when its home and primary group match; if not, it stops and names
the variable to set.

## Port, bind and pairing address

`up` and `quadlet` publish the box on `--bind ADDR`; `native` writes a unit that listens on it when you
pass `--bind`. Each option has an environment variable, read by every `box` command; a flag wins over its
variable. Defaults keep the first setup as it is:

| Variable | Default | What it sets |
|---|---|---|
| `BOX_PORT` | `6768` | the TCP port the server serves on and the host publishes |
| `BOX_BIND` | none | the host address the port is published on, or the address `native` serves on; `up` and `quadlet` need it |
| `BOX_PAIRING_ADDRESS` | `BOX_BIND` | the address your desktop dials; required when the bind address is `0.0.0.0` or `::`. For `native` it may be `HOST:PORT` (`[IPv6]:PORT`): what the desktop dials through a forward |

For example, `BOX_BIND=192.0.2.20 BOX_PORT=7000 BOX_PAIRING_ADDRESS=box.example.internal ./box up`
publishes port 7000 on `192.0.2.20` and pairs at `box.example.internal:7000`. `--bind`, `--port` and
`--pairing-address` override the variables for that command; use the same values on later commands
(`quadlet`, `native`, `up --recreate`). An IPv6 bind address is given bare (`2001:db8::10`); `-p` and
`PublishPort` get it bracketed. `box` refuses a port outside 1-65535, an address that is not IPv4 or IPv6
(or, for `BOX_PAIRING_ADDRESS`, a host name), and any invalid value before it calls the container engine.

## The firewall

The script never changes the host's firewall. If your desktop cannot reach the box and the host runs
firewalld:

```sh
sudo firewall-cmd --permanent --add-port=<port>/tcp && sudo firewall-cmd --reload
```

Use the port your box listens on: `BOX_PORT` (or `--port`). Add `--zone=<zone>` if the address is on an
interface outside the default zone (`firewall-cmd --get-active-zones`). A rootful engine may publish the
port past firewalld's rules anyway, so do not count on the firewall to hide the box: `--bind` is what
limits where it listens. Bind a LAN or VPN address, not `0.0.0.0`, on a host with a public interface.

## Keep it running

**docker** restarts the box after a reboot by itself (`--restart unless-stopped`).

**podman** has no daemon, so run the box as a systemd service (a Quadlet unit, podman 4.4 or newer). After
step 1 has built the image and your logins are done:

```sh
./box rm        # the container only; the home volume, with your logins, stays
mkdir -p ~/.config/containers/systemd
./box quadlet --bind 192.0.2.10 > ~/.config/containers/systemd/bosun-box.container
systemctl --user daemon-reload
systemctl --user start bosun-box
loginctl enable-linger "$USER"   # rootless: run without you logged in, and after a reboot
```

From then on `systemctl --user stop|restart bosun-box` stops and starts it, `./box down` and `./box rm` say
so instead of acting, and `./box up` only rebuilds the image: it does not apply `--bind`, `--port`,
`--memory` or other run options. To change those, write the unit again with `./box quadlet`, then
`systemctl --user daemon-reload` and restart. Give `quadlet` every `--memory`, `--cpus`, `--port` and
`--pairing-address` you want to keep; one you leave out takes its default. It refuses the version options:
the unit runs the image `up` built, so give those to `up`. **Stopping or restarting the container stops
its lanes.** For rootful podman, run `box` with `sudo`, save the unit under `/etc/containers/systemd/` and
use `systemctl` without `--user` (no linger needed).

**Reaching your desktop from the box.** `up` and `quadlet` take `--desk-port N` (rootless podman 4.4 or later;
refused on docker and rootful podman). It adds pasta's `-T,N` (`--network pasta:-T,N`, Quadlet `Network=pasta:-T,N`):
the box's `127.0.0.1:N` is the host's `127.0.0.1:N`, where your desktop's `ssh -R` lands, and nothing else of the
host's loopback. `./box desk-tunnel BOX --desk-port N [--port 6768]` prints that desktop's systemd user unit
(`BOX` is the box host's ssh destination, `--port` your desktop's Orca); it asks for `127.0.0.1` only and never sets `GatewayPorts`, but the box host's sshd decides: keep its `GatewayPorts` at `no` (the default) or `clientspecified`, since `yes` forces the wildcard address.

## The ratchet's tick timer

The [ratchet](../../../docs/ratchet.md) needs `bosun ratchet tick` every 15 minutes: it restarts a
coordinator that is gone and nudges an idle one. `box timer` makes the user units for it, on the host, under
the same `--name` and `--engine` (or `BOX_NAME`, `BOX_ENGINE`) as the box. One step, for the container and
for Quadlet:

```sh
./box timer --install && systemctl --user daemon-reload && systemctl --user enable --now bosun-box-ratchet-tick.timer
loginctl enable-linger "$USER"   # so it runs without you logged in, and after a reboot
```

On a box installed with [`box native`](#without-a-container-air-gapped), run it as the box's user, with the
same `HOME` and XDG settings as the install:

```sh
~/box-bundle/kit/box timer --native --install && systemctl --user daemon-reload && systemctl --user enable --now bosun-box-ratchet-tick.timer
```

- It writes `<name>-ratchet-tick.service` and `.timer` to `${XDG_CONFIG_HOME:-~/.config}/systemd/user`.
  Without `--install` it only prints them. It starts nothing, and the box need not be running; a tick while
  the box is down fails, and the next one tries again.
- The container's service runs `<engine> exec <name> timeout 1h bosun ratchet tick`, with the engine's
  full path. Settings your shell gives the engine (`DOCKER_HOST`, `CONTAINER_HOST`) are not copied: add
  them with `systemctl --user edit bosun-box-ratchet-tick.service`.
- The native service runs the installed `bosun` with the same `PATH` and `bosun-box.env` as the box's unit,
  and your `XDG_CONFIG_HOME`, `XDG_DATA_HOME` and `XDG_STATE_HOME` when set.
- Rootful podman: `sudo ./box --engine podman timer --install` writes to `/etc/systemd/system`; then use
  `systemctl` without `--user`, as it prints.
- After you change the name or the engine, write the units again. Disable and delete the old ones.
- See what it did: `journalctl --user -u bosun-box-ratchet-tick -n 50`.

## What working looks like

`./box status` shows:

```text
engine: podman
container bosun-box: running
--- server            (Orca says it is running and ready)
--- logins (on the box)
gh login: yes
claude login: yes
git identity: yes
--- paired devices    (your desktop)
--- bosun doctor      (orchestrator: orca, workspace: orca-worktree, gates: clean-checkout, lane-cap)
```

- In your desktop Orca, under the added server: the project, and the coordinator's terminal with Claude in it.
- The coordinator answers the message of step 9.
- Ask it for a small piece of work. A new worktree appears under the project with the lane's terminal, and
  `./box shell bosun status` lists the lane.
- Turn your own machine off for a while: the lane goes on, and you see it again when you reconnect.

## A lane on your own machine

The box's coordinator can place a lane on your desktop. The default box for that is a native ssh host
(`box native`, below), not a container. It needs the box paired as a client of your desktop's Orca, through an
`ssh -R` tunnel that your desktop opens to the box, and the opt-ins on both sides. The kit helps in two
places and does the rest by your hand (the pairing stays a step you do yourself):

- `box desk-tunnel BOX --desk-port N` prints the desktop's systemd user unit for the tunnel; it starts nothing.
- For a container box, `box up --desk-port N` (also `quadlet`; rootless podman 4.4 or later only, docker is
  refused for now) lets the container reach the port the tunnel opens on the host's loopback.

Steps, security and revoking:
[a lane on your own machine](../README.md#guide-a-lane-on-your-own-machine). In this README "hub" means the
desktop that serves Orca's web client (below); in that guide, and in Herdr's docs, your desktop is `desk`
and the box's coordinator is the home.

## Drive boxes from a browser

For a machine where you cannot install Orca. Three hosts:

| Host | Runs |
|---|---|
| each **box** (`orchard.example.com`, `demo.example.com`) | the Orca server only; it ships no web client |
| the **hub** (`hub` in your ssh config) | desktop Orca, left running; its port also serves Orca's web client |
| the **laptop** | a browser, and ssh to the hub. It needs no route to the boxes; the hub does |

Orca's web client holds **one server per origin** (scheme, host and port), and adding another replaces it.
So give each box its own local port on the laptop, and one tab. Each box takes two forwards: the page, from
the hub's Orca, and the box's server, through the hub. `box tunnel` prints them (no engine, no changes):

```sh
./box tunnel orchard.example.com 18001     # the box's address as the hub reaches it, and the page's local port
```

```text
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18001:127.0.0.1:6768 -L 127.0.0.1:19001:orchard.example.com:6768 hub
```

1. Run that line on the laptop (plain ssh; no copy of this kit needed) and leave it running.
2. On the box's host, make a link that points at the second forward:
   `./box shell orca-server pair --address 127.0.0.1:19001` (without the kit's container, `orca-server pair
   --address 127.0.0.1:19001`). **The link is a password**: do not save or send it.
3. Open `http://localhost:18001/web-index.html` and paste the link.
4. For the next box take the next port (`./box tunnel demo.example.com 18002`) and open a second tab.

- The second port is the first plus 1000. `--hub user@host` names the hub (default `hub`), `--port` the
  box's port and `--hub-port` the hub's Orca port (both 6768 by default). If another program on the hub
  holds 6768, its Orca serves on another port: `curl -sI http://127.0.0.1:<port>/web-index.html` on the hub
  answers 200 for the right one.
- **Keep a box's ports the same every time.** The browser keeps the pairing under the page's port, and the
  link holds the other one. Open `localhost`, not a VPN address over plain http.
- Instead of the long line, `~/.ssh/config` on the laptop can hold every box, then `ssh -N boxes`:

  ```text
  Host boxes
      HostName hub.example.com
      ExitOnForwardFailure yes
      # orchard
      LocalForward 127.0.0.1:18001 127.0.0.1:6768
      LocalForward 127.0.0.1:19001 orchard.example.com:6768
      # demo
      LocalForward 127.0.0.1:18002 127.0.0.1:6768
      LocalForward 127.0.0.1:19002 demo.example.com:6768
  ```

- Each browser you pair stays paired on its box until you revoke it: see
  [Keep browser pairings safe](#keep-browser-pairings-safe).

### One command for the link: `box pair --web`

With the kit's container, `./box pair --web 18001` on the box's host does steps 2 and 3 as one link, and
prints the ssh line of step 1 with it (over ssh: `ssh -t`). It writes the link only to a terminal, with the
same warning as `pair`:

```text
http://localhost:18001/web-index.html#pairing=<the box's link>
```

The page is the hub's web client; the box's link rides after the `#`, which a browser never sends to a
server, so the hub's Orca never receives it. The page reads it, saves the box and connects.

- `--address HOST:PORT` is where the browser dials the box; the default is `127.0.0.1` on the page's port
  plus 1000. For a loopback address (`127.0.0.1`, `localhost`, `[::1]`) the ssh line forwards that address
  and port to the box; for any other it forwards the page only.
- The box forward goes to the box's pairing address (`BOX_PAIRING_ADDRESS`, read from the box), which must
  be how the hub reaches it; if it is not, use `box tunnel` instead.
- `--port` (or `BOX_PORT`) is the box's port: give the one you gave `up`. `--hub` and `--hub-port` work as
  in `tunnel`.

### Keep browser pairings safe

**What a link grants.** It holds the box's address, a device token and the box's public key. Whoever
opens it pairs a device that can open terminals in the box, and so act with the box's GitHub and Claude
logins. It cannot control the desktop: Orca grants that only with `--grant-desktop-control`, which the kit
never passes. The hub's page itself is no secret; the link is.

**Where the browser keeps it** (read from Orca's code, not tried): the token goes into the page's
`localStorage`, under its origin. On a secure origin (`localhost`, https) the page also makes a key and
keeps it in IndexedDB; over plain http to any other address it runs on the token alone. So:

- Open the page through a tunnel to `localhost`, as above, or over https. Never plain http to a VPN or LAN
  address (`http://192.0.2.10:18001`).
- Never open a link in a shared or synced browser profile, or on a machine someone else administers. On
  a borrowed machine use a private window, and revoke the device when you are done.
- Never save or send a link. If one got out, revoke it.

**Revoke what you no longer use.** Closing the tab, clearing the browser or giving the tab another box
revokes nothing on the box. `./box status` lists the devices and links, with a note when there are more
than three. `Last seen Never` is a link that was never opened.

```sh
./box shell orca-server pair devices          # one line each: the id first
./box shell orca-server pair revoke <id>
```

**Who can reach the port.** The kit serves with `--refuse-public`, which refuses all but loopback, LAN and
Tailscale addresses, as the server sees them. In a container that is the address port publishing hands
on: behind rootful docker's `-p` a client arrived as the bridge's gateway, `172.17.0.1` (checked
2026-12-17), so `--refuse-public` refused nothing. Assume the same under podman, rootless and Quadlet,
until checked; a `native` box sees the client's real address. Count on `--bind`: a LAN or VPN address,
never `0.0.0.0` or `::` on a host with a public interface ([The firewall](#the-firewall) says why the
firewall is not enough under a rootful engine). `--refuse-public` is a second guard, not the first.

### When the hub and a box run different Orca versions

The web client is the **hub's** Orca; the box runs the version in `versions.env`, or the one you built it
with. Orca compares protocol versions, not app versions, so they need not match: the kit's default Orca
speaks protocol 3 and accepts 2 or newer on both sides. A pair too far apart is refused:

| It says | Do |
|---|---|
| `Update this Orca client before adding the remote host.` | update Orca on the hub, then reload the tab |
| `Update Orca on the remote host before adding it.` | update the box ([Upgrade](#upgrade-stop-remove)) |

For a box already added, it says that the client or the server is too old, with both protocol numbers.
**This is read from the kit's default Orca's code; two different versions have not been run together.**

**How far this has been tried.** With the kit's default Orca: a web client served on one local port drove a
server on another, also through `ssh -L`, and two origins kept their own servers. **Not run, read from
Orca's code:** the page served by a desktop Orca's own port, the two forwards above together through a hub,
and `pair --address` with a port. `box pair --web` is tested against a fake box; its link has not been opened
in a browser (the page's reading of `#pairing=` is read from Orca's code).

## Report a problem

Send:

- what you did (the command and its output), what you expected and what happened;
- the output of `./box status` (pairing links are blanked, but it names your projects and paths: read it
  before you send it);
- the server log: `podman logs --tail 200 bosun-box` or `docker logs ...`; under systemd,
  `journalctl --user -u bosun-box -n 200`;
- the host's OS (`cat /etc/os-release`), `podman --version` or `docker --version`, `getenforce` if you have
  it, and the bosun commit (`git rev-parse HEAD`).

**Do not send** a pairing link or anything `./box pair` printed, a GitHub or Claude token or sign-in code,
the home volume or files from it (`~/.claude*`, `~/.config/gh`, `~/.config/orca`),
`${XDG_CONFIG_HOME:-~/.config}/bosun-box.env` (it may hold your model endpoint's token), or a screenshot
that shows any of these. If a link got out: `./box shell orca-server pair devices`, then
`./box shell orca-server pair revoke <id>`.

## Pitfalls

| You see | Why, and what to do |
|---|---|
| Orca's server will not run on a **NixOS** host | the tarball's Node does not run there and Orca insists on that exact binary. Use the container, not the native route |
| Over ssh, a command runs partly on the host, or loses its quotes | ssh joins the words and the remote shell reads them again. Wrap the whole command in double quotes: `ssh host "docker exec bosun-box bash -lc 'bosun doctor'"` |
| `logins`, `trust` or `pair` fail over ssh | they need a terminal: `ssh -t host "cd bosun/adapters/orca/box && ./box pair"` |
| The coordinator or a lane never gets its first message | a folder-trust or permission prompt blocks it. Answer it in the paired desktop, then `./box shell bosun coordinator send ...` |
| `Permission denied` on a folder you mounted yourself, SELinux enforcing | add `:Z` (this container only) or `:z` (shared) to the mount. The kit's own volume has `:Z` |
| Rootless podman: `controller cpu is not available` | your user may not set CPU caps. As root, put `[Service]` and `Delegate=cpu cpuset io memory pids` in `/etc/systemd/system/user@.service.d/delegate.conf`, run `systemctl daemon-reload` and log in again |
| The box is gone after a reboot (podman) | see [Keep it running](#keep-it-running) |
| The log ends with `serve` exiting with code 3 | Orca thinks another server holds this profile. With the box stopped: `podman run --rm --init --hostname bosun-box -v bosun-box-home:${BOX_HOME:-/home/box}:Z localhost/bosun-box:local box-serve --bind 127.0.0.1 --no-pairing --reclaim-stale-lock`, follow what it says, then Ctrl-C. `docker run` takes the same words. With `--name orchard` it is `orchard` for `bosun-box` in all three places; with another `BOX_HOME`, `${BOX_HOME:-/home/box}` takes its value. `box-serve` keeps pairing links out of the output; do not start the server any other way |
| `claude` or `gh` is missing in an Orca terminal | terminals run a login shell; check `./box shell bash -lc "type -a claude gh"` |
| A lane is slow or killed | the box is capped at 4 GB and 2 CPUs: `./box up --bind ... --memory 8g --cpus 4 --recreate` (stops running lanes). Under systemd `up` does not apply these: write the unit again, `./box quadlet --bind ... --memory 8g --cpus 4 > ~/.config/containers/systemd/bosun-box.container`, then `systemctl --user daemon-reload && systemctl --user restart bosun-box` |
| bosun on a box runs without its gates or ledger | a `~/.config/bosun/config.toml` that names no `gates` or `hooks` turns them off. A config you keep yourself (`native` leaves yours) needs `gates = ["clean-checkout", "lane-cap"]` and `hooks = ["ledger"]` |

## Upgrade, stop, remove

- A newer bosun, Orca, bd, gh or Claude Code: `git pull`, then
  `./box up --bind 192.0.2.10 --no-cache --recreate` (add `--orca-version`, `--bd-version`,
  `--gh-version`, `--claude-version`, `--bosun-ref` or `--bosun-repo` to pick one). This stops running
  lanes. The home volume stays, so logins and projects stay.
- Claude Code in the box does not update itself: rebuild as above. A box from an older kit has its own
  natively installed `claude` on the home volume; the new image removes that link (`~/.local/bin/claude`)
  when the server starts, so the image's version runs. `claude doctor` on such an upgraded box still
  reports a missing or broken native install and says to run `claude install`: that is expected, do not
  run it.
- `./box down` stops the box. `./box rm` removes the container. `./box rm --volume` also deletes the home
  volume: logins, projects, unpushed work and pairings.

## Without a container

Rocky, CentOS and Fedora run glibc programs, so the Orca server tarball can also run directly on the host.
**Prefer the container**: it works on any Linux, NixOS included, keeps the agents away from the host's
files and needs one script. Go native when the lanes must use tools or hardware of the host that you cannot
put in an image, or when no container engine is allowed. **This route has not been run on these systems.**
Without internet, use [`box native`](#without-a-container-air-gapped), which does most of this.

These steps use the same layout as `box native`, under the box user's `HOME` and XDG settings. Do the rest
as that user, not root: `box native` refuses root because it writes into the user's home and a systemd user
unit. The placeholders in this section hold:

| Placeholder | Value |
|---|---|
| `<user>` | the box's own user, for example `demo` (nothing here needs the name `box`) |
| `<host>` | the box's host name |
| `<bin-dir>` | `$HOME/.local/bin` |
| `<data-dir>` | `${XDG_DATA_HOME:-$HOME/.local/share}/bosun-box` |
| `<config-dir>` | `${XDG_CONFIG_HOME:-$HOME/.config}` |
| `<orca-version>` | the `ORCA_VERSION` value in this folder's `versions.env` |

Those values are shell expressions; systemd does not expand `$HOME` or `${VAR:-default}`, so the unit in
step 5 needs the resolved absolute paths: for `<user>` = `demo` with the default XDG settings they are
`/home/demo/.local/bin`, `/home/demo/.local/share/bosun-box` and `/home/demo/.config`.

1. Make the user and do the rest as that user:
   ```sh
   sudo useradd -m <user>
   sudo -iu <user>        # or ssh <user>@<host>
   ```
2. Install git, `gh` ([its dnf repository](https://github.com/cli/cli/blob/trunk/docs/install_linux.md)),
   `bd` ([beads releases](https://github.com/gastownhall/beads/releases), check `checksums.txt`), Claude Code
   and Python 3.11 or newer. On Rocky and CentOS 9 `python3` is 3.9, which bosun refuses:
   ```sh
   sudo dnf install git python3.11
   mkdir -p "<bin-dir>" && ln -s /usr/bin/python3.11 "<bin-dir>/python3"
   ```
3. Unpack the server and install bosun into the bundled layout, as in
   [the Orca guide](../README.md#get-the-headless-server):
   ```sh
   v=<orca-version>
   for f in orca-server-linux-x64.tar.gz orca-server-sha256sums.txt; do
     curl -fsSLO "https://github.com/stablyai/orca/releases/download/v$v/$f"
   done
   sha256sum -c --ignore-missing orca-server-sha256sums.txt
   mkdir -p "<data-dir>/orca-$v" "<bin-dir>" "<data-dir>/kit" "<config-dir>/bosun"
   tar -xzf orca-server-linux-x64.tar.gz -C "<data-dir>/orca-$v" --strip-components=1
   ln -s "<data-dir>/orca-$v/bin/orca-ide" "<bin-dir>/orca-server"
   orca-server --version                   # if this fails, the host cannot run the tarball: use the container
   git clone https://github.com/osterbergsimon/bosun.git "<data-dir>/bosun"
   "<data-dir>/bosun/bin/bosun" install
   cp -r "<data-dir>/bosun/adapters/orca/box/." "<data-dir>/kit/"
   cp "<data-dir>/kit/config.toml" "<config-dir>/bosun/"
   ```
4. Check that a new login shell finds the programs: `bash -lc "type -a claude orca-server bosun python3"`.
   If it does not, add `<bin-dir>` to the login shell's `PATH` in your shell profile; `box native` checks
   this and warns when the directory is missing.
5. Save this as `<config-dir>/systemd/user/bosun-box.service`, replacing `<bind-address>`, `<port>`,
   `<pairing-address>` and the path placeholders with your values (`BOX_BIND`, `BOX_PORT` and
   `BOX_PAIRING_ADDRESS`; see [Port, bind and pairing address](#port-bind-and-pairing-address)). Use the
   resolved absolute paths from the table above, not the shell expressions. `serve.sh` keeps pairing links
   out of the journal. `KillMode=process` is meant to leave lanes running when the server restarts.
   ```ini
   [Unit]
   Description=bosun box (Orca server)

   [Service]
   Environment=PATH=<bin-dir>:/usr/local/bin:/usr/bin:/bin
   Environment=DISABLE_AUTOUPDATER=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
   EnvironmentFile=-<config-dir>/bosun-box.env
   ExecStart=<data-dir>/kit/serve.sh --bind <bind-address> --port <port> --pairing-address <pairing-address> --refuse-public
   KillMode=process
   Restart=on-failure
   RestartSec=10

   [Install]
   WantedBy=default.target
   ```
6. Start it, and let it run without you logged in:
   ```sh
   systemctl --user daemon-reload && systemctl --user enable --now bosun-box
   sudo loginctl enable-linger <user>
   ```
   Reach the user's systemd through a real login (`ssh <user>@<host>`), not `su`.
7. Open the firewall port ([above](#the-firewall)). Then sign in (`gh auth login`, `gh auth setup-git`,
   `claude`), set your git identity, run `orca-server pair --address <pairing-address>`, and add a project
   as in "A first lane" in bosun's `adapters/orca/README.md` (`<data-dir>/bosun/adapters/orca/README.md`
   from step 3).

## Air-gapped

For a host with no internet, at build time or at run time. You collect everything on a machine that has
internet, carry one folder across, and build or install from that folder alone.

**Tried so far:** `bundle --no-image` against the real releases (every checksum matched), the same from a
folder filled from the `--list-urls` addresses, and the image's unpack commands on those files. **Not run:** saving and loading the base image, the offline image build,
`box native` on a real host, and anything on a network without internet.

### What must still be reachable while it runs

The box does not work without these. **None of them is verified, and this kit provides none of them.**

| Requirement | Why | Notes |
|---|---|---|
| **A model endpoint for Claude Code** | every coordinator and lane is an agent that calls a model | what your site offers, and how to sign in to it, is yours to find out. Claude Code reads settings such as `ANTHROPIC_BASE_URL` from its `env` settings. It must serve the models in the project's `tiers` (`.bosun/project.toml`), or change those |
| **A GitHub server** (GitHub Enterprise Server) | lanes push branches and open pull requests with `gh` | a plain Git server takes the pushes, but `gh` cannot open a pull request there |
| Package mirrors for your project | your checks install and build | only what your project needs |
| A route from your desktop to the box, on the port chosen by `BOX_PORT` | pairing and the UI | your desktop also needs Orca, installed your usual way; the bundle does not hold it |

### 1. Collect, on a machine with internet

It needs x86_64 Linux with bash, git, curl, tar, and podman or docker (the same one as the air-gapped host
uses, if you can).

```sh
git clone https://github.com/osterbergsimon/bosun.git
bosun/adapters/orca/box/box bundle ~/box-bundle          # about 500 MB, plus the base image
```

It downloads the Orca server tarball, the Node that tarball carries (from nodejs.org, checked to be the same
binary), bosun at `--bosun-ref` (default from `versions.env`), `bd`, `gh` and Claude Code, checks each
against its publisher's checksums, saves the base image as `base.tar`, copies this kit into `kit/`, and
writes `manifest.txt` (versions) and `SHA256SUMS`. For a host without an engine, `--no-image` leaves
`base.tar` out. `--orca-version`, `--bd-version`, `--gh-version`, `--claude-version`, `--bosun-ref` and
`--bosun-repo` pick others.

**Write down the hash it prints** and carry it apart from the folder. On the other side, **before you run
anything from the folder**:

```sh
sha256sum ~/box-bundle/SHA256SUMS                        # the same hash as the one you wrote down
(cd ~/box-bundle && sha256sum -c SHA256SUMS)             # every line OK
```

The first shows that the list is the one that was made, the second that the files are the ones it lists.
`kit/box` checks again, but it is itself one of those files.

### Or: collect from files you downloaded

For when the machine with internet cannot run this script, say a download desk fetches files for you. Get
the list, with the exact address of each file, and hand it over:

```sh
bosun/adapters/orca/box/box bundle --list-urls --claude-version 2.1.346
```

It runs nothing and needs no network. `latest` at
`https://downloads.claude.ai/claude-code-releases/latest` says which Claude Code version is current; without
`--claude-version` the list has `latest` in it and `<CLAUDE>` where the version goes. For an `--orca-version`
other than this kit's, the Node version is `<NODE>`: the `node` line of the `VERSION` file in the Orca
tarball. Put all the files, under the names in the list, in one folder, say `~/downloads`, and add:

- **`bosun.bundle`**, which is not a download. Where there is git:
  `git clone https://github.com/osterbergsimon/bosun.git && git -C bosun bundle create ../bosun.bundle main`.
  It has no publisher checksum, so you trust whoever made it.
- **`base.tar`**, the container's base image, if the machine that runs the next step cannot make it. On any
  machine with internet and an engine, in this folder of the kit (`bosun/adapters/orca/box`):
  `podman build --platform linux/amd64 -t localhost/bosun-box-base:local -f Dockerfile.base .` then
  `podman save -o base.tar localhost/bosun-box-base:local` (`docker build` and `docker save` take the same
  words). The box is x86_64: on an arm64 machine the build also needs x86_64 emulation (qemu).

Then, on any x86_64 Linux machine with bash, git, tar and this kit (the air-gapped host itself will do;
`git clone -b main bosun.bundle bosun` gets you the kit from the bundle):

```sh
bosun/adapters/orca/box/box bundle ~/box-bundle --from ~/downloads --claude-version 2.1.346
```

It fetches no release file: it runs the same checksum and Node checks on yours and writes the same folder.
A missing or wrong file stops it, with the file's name and address; put that right and run the same command
again. **With `--from` you trust whoever filled the folder, for every file.** The checksum files and
`manifest.json` come out of it too, so the checks show that the files agree with each other, not that a
publisher made them, and `base.tar` is taken as it is, unchecked. Without a `base.tar` it builds the base
image with your engine, **which downloads from Debian**; with no engine, or with `--no-image`, the folder is
for `native` only. Go on with 2a below, or with [native](#without-a-container-air-gapped).

### 2a. The container, on the air-gapped host

The host needs podman or docker, and nothing else.

After the two checks above:

Replace `<bind-address>` with the host address your desktop can reach (`BOX_BIND`):

```sh
cd ~/box-bundle
kit/box up --offline ~/box-bundle --bind <bind-address>
```

It checks every file, loads `base.tar` and builds with `--network none`. The base image is Debian slim with
`ca-certificates curl git python3 tmux procps less openssh-client`; the build adds nothing from a package
manager. If you bring your own base instead, tag it `localhost/bosun-box-base:local` and give it those, plus
bash, `tar`, `useradd`, `update-ca-certificates` and Python 3.11 or newer.

- **An internal certificate authority:** put its `*.crt` files in `~/box-bundle/ca/` before `up`. No
  checksum covers `ca/`, so `up` names every certificate the image will trust: stop if one is not yours.
  Anywhere else in the folder, a file that `SHA256SUMS` does not list stops `up` and `native`.
- **Sign in:** `kit/box logins --git-name "Your Name" --git-email you@example.com --gh-host
  github.example.internal --skip-claude`, pasting a token at gh's prompt.
- **Point Claude Code at your endpoint**, with a `settings.json` you write outside the bundle folder:
  ```sh
  kit/box shell sh -c 'mkdir -p ~/.claude && cat > ~/.claude/settings.json' < ~/settings.json
  kit/box shell claude -p 'say ok'       # must answer before you go on
  ```
  ```json
  { "env": { "ANTHROPIC_BASE_URL": "https://models.example.internal" } }
  ```
  The key or token it needs goes there too, if that is how your endpoint signs you in. The file stays in the
  home volume; treat it as a secret.
- Then go on from step 3 of [Set it up](#set-it-up), with `kit/box`; `project` takes your internal URL.

Claude Code in this image does not update itself or send optional traffic. For podman after a reboot, see
[Keep it running](#keep-it-running); `kit/box quadlet` works the same.

### Without a container, air-gapped

On Rocky, CentOS or Fedora. First, from your internal mirror: `git`, `tar` and Python 3.11 or newer
(`sudo dnf install git tar python3.11`). Then, as the box's own user (not root: `box native` refuses root),
after comparing the hash ([step 1](#1-collect-on-a-machine-with-internet)):

```sh
(cd ~/box-bundle && sha256sum -c SHA256SUMS)             # before anything from the folder runs
~/box-bundle/kit/box native ~/box-bundle --bind <bind-address>
```

It checks every file and follows the user's `HOME` and XDG settings: `<data-dir>` is
`${XDG_DATA_HOME:-$HOME/.local/share}/bosun-box`, `<bin-dir>` is `$HOME/.local/bin`, and `<config-dir>` is
`${XDG_CONFIG_HOME:-$HOME/.config}`. It installs the versions and `kit/` under `<data-dir>` with links in
`<bin-dir>`, writes `<config-dir>/bosun/config.toml` if there is none, and writes the user unit
`<config-dir>/systemd/user/bosun-box.service`. The unit's ExecStart, EnvironmentFile
(`<config-dir>/bosun-box.env`) and PATH (`<bin-dir>`) are those resolved paths. `native` checks the
login shell's PATH for `<bin-dir>` and warns when it is missing. It runs nothing as root and starts
nothing: run the `systemctl` and `loginctl` lines it prints. Your own `node`, `bd`, `gh` or `claude` is
kept when you have one.

`box pair`, `box status` and `box shell` work on a native install too, as the box's user: they find it by
`<data-dir>/bosun` and run the installed programs (`<bin-dir>` first on PATH) in place of `exec` into a
container. They run with the unit's environment: its `DISABLE_*` settings and the `NAME=value` lines of
`<config-dir>/bosun-box.env` (read, never run or printed). A container of the same `--name` wins. A
`--engine` other than podman or docker is refused here too. `pair` uses the address in the unit's `--pairing-address`
(`BOX_PAIRING_ADDRESS` or `pair --address HOST[:PORT]` overrides it), and says what to pass when it finds none. `status` and `pair`
say so when the unit is not running; start it with `systemctl --user start <name>`. `up`, `logins`,
`project`, `trust`, `down` and `rm` stay container-only.

**Pairing through a forward.** When the desktop reaches the box only through a forward, for example its own
`127.0.0.1:35029` forwarded to the box's `--port`, store that address:
`box native DIR --bind <bind-address> --pairing-address 127.0.0.1:35029`. The unit advertises it and a plain
`box pair` makes the link for it. `native` warns when the unit would advertise a loopback address without a
port, which a desktop on another machine cannot dial, and `pair` says so when its link dials a loopback
address. Orca keeps one unused link and hands it out again whatever address it was made for, so a `pair`
for another address than the last one replaces it (`--rotate`): no link for the old address is left to
use. Links already used keep working. A `pair` that fails leaves the last-offered address unknown, so the next one
replaces the link. A `pair` that cannot write that record refuses, with an error, and makes no link. A container box's `pair --address` does the same. Tested against a fake
server; that `serve --pairing-address` takes `HOST:PORT` is read from Orca's code.

**Node.** Orca runs the Node inside its server tarball, never yours. The host's Node is for your projects;
`native` installs the bundle's only when the host has none, and says how yours compares. To check by hand:

```sh
grep '^node ' <data-dir>/orca-*/VERSION           # the version Orca carries
node --version                                    # yours
ls <data-dir>/orca-*/runtimes/                    # node-<sha256 of Orca's binary>
sha256sum "$(readlink -f "$(command -v node)")"   # the same hash: the same binary
```

Settings for your endpoint and CA: the `env` block of `~/.claude/settings.json`, or lines like
`NAME=value` in `<config-dir>/bosun-box.env`, which the unit reads (then restart it). Add your CA to the
host's store (`sudo cp ca.crt /etc/pki/ca-trust/source/anchors/ && sudo update-ca-trust`); if Claude Code
still refuses it, set `NODE_EXTRA_CA_CERTS=/etc/pki/tls/certs/ca-bundle.crt` there. Then
`gh auth login --hostname ...`, `gh auth setup-git --hostname ...`, your git identity, `box pair`, and the steps of
"A first lane" in bosun's `adapters/orca/README.md` (the
bundle holds it: `<data-dir>/bosun/adapters/orca/README.md` after `native`,
`/opt/bosun/adapters/orca/README.md` inside the container).

### Update an air-gapped box

Make a **new** bundle folder with internet (`git pull` first, so the kit is current), carry it over, compare
the hash, run `(cd new-bundle && sha256sum -c SHA256SUMS)`, then:

- container: `new-bundle/kit/box up --offline new-bundle --bind <bind-address> --recreate`. This stops
  running lanes; the home volume with logins, settings and projects stays;
- native: `new-bundle/kit/box native new-bundle --bind <bind-address>`, then
  `systemctl --user daemon-reload && systemctl --user restart bosun-box`. Old versions stay in
  `<data-dir>/` until you delete them.

`manifest.txt` in each folder says what it holds; send it with a problem report.
