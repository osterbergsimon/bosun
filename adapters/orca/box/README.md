# A standalone box: set it up and test it

A box is a Linux host that runs Orca without a display, bosun, a project's coordinator and its lanes. It
keeps working when your own machine is off; you watch and drive it from your desktop Orca, over pairing.
This guide takes you from a host with podman or docker to a coordinator you talk to from your desktop.

**It is a test setup, not a hardened service.** A paired desktop, and anyone who holds a pairing link, can
open terminals in the box, and the agents in it push with your GitHub login.

**How far it has been tried.** A box built by hand on the same lines (docker, Orca 1.4.308, paired desktop,
coordinator on the box) worked on 2026-12-14. This kit's `box` script, image and Quadlet unit have **not**
been run against a real engine yet, and nothing here has been run on Rocky, CentOS or Fedora, under
podman, with SELinux enforcing or behind firewalld. Those parts are what you are testing.

## You need

- An x86_64 Linux host with **podman** (the default on Rocky, CentOS and Fedora: `sudo dnf install podman`)
  or **docker**, git to fetch this folder, and internet access to build the image.
- About 4 GB of memory and 2 CPUs to spare (the box's default caps).
- An address of the host that your desktop can reach, on a LAN or VPN such as Tailscale. Below it is
  `192.0.2.10`. The box refuses clients from public addresses.
- A GitHub account that can push to the project, and a Claude account.
- A desktop Orca (tested floor 1.4.308) on your own machine.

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
| 4 | `./box project https://github.com/you/orchard.git --check "python3 -m unittest"` | one `--check` for each command that tests the project |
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

## The firewall

The script never changes the host's firewall. If your desktop cannot reach the box and the host runs
firewalld:

```sh
sudo firewall-cmd --permanent --add-port=6768/tcp && sudo firewall-cmd --reload
```

Add `--zone=<zone>` if the address is on an interface outside the default zone (`firewall-cmd
--get-active-zones`). A rootful engine may publish the port past firewalld's rules anyway, so do not count
on the firewall to hide the box: `--bind` is what limits where it listens. Bind a LAN or VPN address, not
`0.0.0.0`, on a host with a public interface.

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
so instead of acting, and `./box up` only rebuilds the image. **Stopping or restarting the container stops
its lanes.** For rootful podman, run `box` with `sudo`, save the unit under `/etc/containers/systemd/` and
use `systemctl` without `--user` (no linger needed).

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
the home volume or files from it (`~/.claude*`, `~/.config/gh`, `~/.config/orca`), or a screenshot that
shows any of these. If a link got out: `./box shell orca-ide pair devices`, then
`./box shell orca-ide pair revoke <id>`.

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
| The log ends with `serve` exiting with code 3 | Orca thinks another server holds this profile. With the box stopped: `podman run --rm --hostname bosun-box -v bosun-box-home:/home/box:Z localhost/bosun-box:local orca-ide serve --reclaim-stale-lock` and follow what it says |
| `claude` or `gh` is missing in an Orca terminal | terminals run a login shell; check `./box shell bash -lc "type -a claude gh"` |
| A lane is slow or killed | the box is capped at 4 GB and 2 CPUs: `./box up --bind ... --memory 8g --cpus 4 --recreate` (stops running lanes) |

## Upgrade, stop, remove

- A newer bosun or Orca: `git pull`, then `./box up --bind 192.0.2.10 --no-cache --recreate` (add
  `--orca-version` or `--bosun-ref` to pick one). This stops running lanes. The home volume stays, so
  logins and projects stay; Claude Code in it updates itself.
- `./box down` stops the box. `./box rm` removes the container. `./box rm --volume` also deletes the home
  volume: logins, projects, unpushed work and pairings.

## Without a container

Rocky, CentOS and Fedora run glibc programs, so the Orca server tarball can also run directly on the host.
**Prefer the container**: it works on any Linux, NixOS included, keeps the agents away from the host's
files and needs one script. Go native when the lanes must use tools or hardware of the host that you cannot
put in an image, or when no container engine is allowed. **This route has not been run on these systems.**

1. Make a user for the box, and do the rest as that user (`sudo useradd -m box`).
2. Install git, `gh` ([its dnf repository](https://github.com/cli/cli/blob/trunk/docs/install_linux.md)),
   `bd` ([beads releases](https://github.com/gastownhall/beads/releases), check `checksums.txt`), Claude Code
   and Python 3.11 or newer. On Rocky and CentOS 9 `python3` is 3.9, which bosun refuses:
   ```sh
   sudo dnf install git python3.11
   mkdir -p ~/.local/bin && ln -s /usr/bin/python3.11 ~/.local/bin/python3
   ```
3. Unpack the server and install bosun, as in [the Orca guide](../README.md#get-the-headless-server):
   ```sh
   v=1.4.308
   for f in orca-server-linux-x64.tar.gz orca-server-sha256sums.txt; do
     curl -fsSLO "https://github.com/stablyai/orca/releases/download/v$v/$f"
   done
   sha256sum -c --ignore-missing orca-server-sha256sums.txt
   mkdir -p ~/orca-server && tar -xzf orca-server-linux-x64.tar.gz -C ~/orca-server --strip-components=1
   ln -s ~/orca-server/bin/orca-ide ~/.local/bin/orca-ide
   orca-ide --version                      # if this fails, the host cannot run the tarball: use the container
   git clone https://github.com/osterbergsimon/bosun.git ~/bosun && ~/bosun/bin/bosun install
   mkdir -p ~/.config/bosun && cp ~/bosun/adapters/orca/box/config.toml ~/.config/bosun/
   ```
4. Check that a new login shell finds the programs: `bash -lc "type -a claude orca-ide bosun python3"`.
5. Save this as `~/.config/systemd/user/bosun-box.service`. `serve.sh` keeps pairing links out of the
   journal. `KillMode=process` is meant to leave lanes running when the server restarts.
   ```ini
   [Unit]
   Description=bosun box (Orca server)

   [Service]
   Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
   ExecStart=%h/bosun/adapters/orca/box/serve.sh --bind 192.0.2.10 --port 6768 --pairing-address 192.0.2.10 --refuse-public
   KillMode=process
   Restart=on-failure
   RestartSec=10

   [Install]
   WantedBy=default.target
   ```
6. Start it, and let it run without you logged in:
   ```sh
   systemctl --user daemon-reload && systemctl --user enable --now bosun-box
   sudo loginctl enable-linger "$USER"
   ```
   Reach the user's systemd through a real login (`ssh box@host`), not `su`.
7. Open the firewall port ([above](#the-firewall)). Then sign in (`gh auth login`, `gh auth setup-git`,
   `claude`), set your git identity, run `orca-ide pair --address 192.0.2.10`, and add a project as in
   [A first lane](../README.md#a-first-lane).
