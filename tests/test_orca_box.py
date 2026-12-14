"""The standalone box kit (adapters/orca/box): the host script against a fake docker/podman, the serve
wrapper against a fake orca-ide. No engine, no Orca, no network."""

import json
import os
import pty
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from bosun.config import load_config  # noqa: E402

BOX = ROOT / "adapters" / "orca" / "box"
SCRIPT = BOX / "box"
LINK = "orca://pair?code=SECRETCODE"

# Logs its argv; answers `container inspect` from $FAKE_STATE (missing, running, stopped).
ENGINE = f"""#!{sys.executable}
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps([os.path.basename(sys.argv[0]), *argv]) + "\\n")
if argv[:2] == ["container", "inspect"]:
    state = os.environ.get("FAKE_STATE", "missing")
    if state == "missing":
        sys.exit(1)
    print("true" if state == "running" else "false")
elif "devices" in argv:
    print("device d1  laptop  {LINK}")
    print("web http://192.0.2.10:6768/#pairing=SECRETCODE")
elif "pair" in argv[-1]:
    print("{LINK}")
elif argv[:1] == ["exec"] and "claude" in argv and "status" in argv:
    print("someone@example.invalid")
    sys.exit(int(os.environ.get("FAKE_CLAUDE_AUTH", "0")))
"""

TOOLS = ("bash", "sh", "env", "sed", "git", "dirname", "basename", "tr", "cat", "cut", "readlink", "uname", "id")


class BoxCase(unittest.TestCase):
    engines = ("docker",)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bin, self.tools, self.home = self.tmp / "bin", self.tmp / "tools", self.tmp / "home"
        for folder in (self.bin, self.tools, self.home):
            folder.mkdir()
        for tool in TOOLS:  # a PATH with no real docker or podman on it
            found = shutil.which(tool)
            if found:
                (self.tools / tool).symlink_to(found)
        for engine in self.engines:
            self.fake(engine, ENGINE)
        self.log = self.tmp / "log"
        self.env = {"PATH": f"{self.bin}{os.pathsep}{self.tools}", "HOME": str(self.home),
                    "FAKE_LOG": str(self.log), "GIT_CONFIG_NOSYSTEM": "1"}

    def fake(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def box(self, *args, state="missing", **env):
        return subprocess.run([str(self.tools / "bash"), str(SCRIPT), *args], text=True, capture_output=True,
                              env={**self.env, "FAKE_STATE": state, **env}, stdin=subprocess.DEVNULL, timeout=30)

    def ok(self, *args, **kw):
        done = self.box(*args, **kw)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def calls(self, *head):
        """Engine calls (without the engine's name) that start with `head`."""
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        calls = [json.loads(line)[1:] for line in lines]
        return [c for c in calls if c[:len(head)] == list(head)]

    def engine_used(self):
        return {json.loads(line)[0] for line in self.log.read_text().splitlines()}


def after(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


class EngineTest(BoxCase):
    engines = ("docker", "podman")

    def test_podman_is_picked_when_both_are_there(self):
        self.ok("down", state="running")
        self.assertEqual(self.engine_used(), {"podman"})

    def test_docker_is_picked_when_it_is_the_only_one(self):
        (self.bin / "podman").unlink()
        self.ok("down", state="running")
        self.assertEqual(self.engine_used(), {"docker"})

    def test_the_flag_and_the_variable_choose(self):
        self.ok("--engine", "docker", "down", state="running")
        self.ok("down", state="running", BOX_ENGINE="docker")
        self.assertEqual(self.engine_used(), {"docker"})

    def test_no_engine_is_an_error_that_says_what_to_install(self):
        (self.bin / "podman").unlink()
        (self.bin / "docker").unlink()
        done = self.box("status")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("podman", done.stderr)
        self.assertIn("docker", done.stderr)

    def test_an_unknown_command_or_option_is_refused_before_the_engine(self):
        for args in (("frob",), ("up", "--bind", "192.0.2.10", "--frob"), ("rm", "--frob"), ("up", "--bind")):
            with self.subTest(args):
                self.assertEqual(self.box(*args).returncode, 2)
        self.assertEqual(self.calls(), [])


class UpTest(BoxCase):
    def test_up_builds_then_runs_with_volume_caps_port_and_restart(self):
        done = self.ok("up", "--bind", "192.0.2.10", "--bosun-ref", "v9", "--memory", "6g", "--cpus", "3")
        (build,), (run,) = self.calls("build"), self.calls("run")
        self.assertIn("BOSUN_REF=v9", after(build, "--build-arg"))
        self.assertIn("ORCA_VERSION=1.4.308", after(build, "--build-arg"))
        self.assertEqual(build[-1], str(BOX))
        self.assertEqual(after(run, "--name"), ["bosun-box"])
        self.assertEqual(after(run, "--hostname"), ["bosun-box"])
        self.assertEqual(after(run, "-v"), ["bosun-box-home:/home/box:Z"])
        self.assertEqual(after(run, "-p"), ["192.0.2.10:6768:6768"])
        self.assertEqual(after(run, "--memory"), ["6g"])
        self.assertEqual(after(run, "--cpus"), ["3"])
        self.assertEqual(after(run, "--restart"), ["unless-stopped"])
        self.assertEqual(after(run, "-e"), ["BOX_PAIRING_ADDRESS=192.0.2.10"])
        image = after(build, "-t")[0]
        self.assertEqual(run[run.index(image) + 1:], [
            "box-serve", "--bind", "0.0.0.0", "--port", "6768", "--pairing-address", "192.0.2.10",
            "--refuse-public"])
        self.assertIn("logins", done.stdout)
        self.assertIn("firewall-cmd", done.stdout)

    def test_up_needs_an_address(self):
        done = self.box("up")
        self.assertEqual(done.returncode, 2)
        self.assertIn("--bind", done.stderr)
        done = self.box("up", "--bind", "0.0.0.0")
        self.assertEqual(done.returncode, 2)
        self.assertIn("--pairing-address", done.stderr)
        self.assertEqual(self.calls("build"), [])

    def test_up_leaves_a_running_box_alone(self):
        done = self.box("up", "--bind", "192.0.2.10", state="running")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--recreate", done.stderr)
        self.assertEqual(self.calls("build") + self.calls("run") + self.calls("rm"), [])

    def test_recreate_and_a_stopped_box_replace_the_container_never_the_volume(self):
        for state, args in (("running", ["--recreate"]), ("stopped", [])):
            with self.subTest(state):
                self.log.unlink(missing_ok=True)
                self.ok("up", "--bind", "192.0.2.10", *args, state=state)
                order = [c[0] for c in self.calls() if c[0] in ("build", "rm", "run", "volume")]
                self.assertEqual(order, ["build", "rm", "run"])

    def test_the_name_flag_names_container_volume_and_host(self):
        self.ok("--name", "orchard", "up", "--bind", "192.0.2.10")
        (run,) = self.calls("run")
        self.assertEqual(after(run, "-v"), ["orchard-home:/home/box:Z"])
        self.assertEqual(after(run, "--hostname"), ["orchard"])


class LifeTest(BoxCase):
    def test_down_stops_and_keeps_everything(self):
        self.ok("down", state="running")
        self.assertEqual(self.calls("stop"), [["stop", "bosun-box"]])
        self.assertEqual(self.calls("rm") + self.calls("volume"), [])

    def test_rm_keeps_the_volume_unless_asked(self):
        done = self.ok("rm", state="stopped")
        self.assertEqual(self.calls("rm"), [["rm", "-f", "bosun-box"]])
        self.assertEqual(self.calls("volume"), [])
        self.assertIn("bosun-box-home", done.stdout)
        self.ok("rm", "--volume", state="missing")
        self.assertEqual(self.calls("volume"), [["volume", "rm", "bosun-box-home"]])


class QuadletTest(BoxCase):
    engines = ("podman",)

    def unit(self):
        folder = self.home / ".config" / "containers" / "systemd"
        folder.mkdir(parents=True)
        (folder / "bosun-box.container").write_text("")

    def test_the_unit_runs_the_same_box(self):
        done = self.ok("quadlet", "--bind", "192.0.2.10")
        for line in ("ContainerName=bosun-box", "Image=localhost/bosun-box:local",
                     "Volume=bosun-box-home:/home/box:Z", "PublishPort=192.0.2.10:6768:6768",
                     "Environment=BOX_PAIRING_ADDRESS=192.0.2.10", "WantedBy=default.target",
                     "PodmanArgs=--hostname=bosun-box --memory=4g --cpus=2 --init"):
            self.assertIn(line, done.stdout.splitlines())
        self.assertIn("enable-linger", done.stderr)
        self.assertNotIn("enable-linger", done.stdout)

    def test_under_systemd_down_and_rm_send_you_to_systemctl(self):
        self.unit()
        for command in ("down", "rm"):
            with self.subTest(command):
                done = self.box(command, state="running")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("systemctl", done.stderr)
        self.assertEqual(self.calls("stop") + self.calls("rm"), [])

    def test_under_systemd_up_only_builds(self):
        self.unit()
        done = self.ok("up", "--bind", "192.0.2.10", state="running")
        self.assertEqual(len(self.calls("build")), 1)
        self.assertEqual(self.calls("run") + self.calls("rm"), [])
        self.assertIn("systemctl --user restart bosun-box", done.stdout)


class LoginsTest(BoxCase):
    def test_logins_set_up_gh_git_and_claude(self):
        self.ok("logins", "--git-name", "Ada O'Brien", "--git-email", "ada@example.invalid", state="running")
        inside = [c[c.index("bosun-box") + 1:] for c in self.calls("exec")]
        self.assertEqual(inside, [
            ["git", "config", "--global", "user.name", "Ada O'Brien"],
            ["git", "config", "--global", "user.email", "ada@example.invalid"],
            ["gh", "auth", "login"], ["gh", "auth", "setup-git"], ["claude"]])
        for call in self.calls("exec"):
            if call[-1] == "claude" or call[-1] == "login":
                self.assertIn("-it", call)

    def test_the_identity_defaults_to_the_hosts(self):
        (self.home / ".gitconfig").write_text("[user]\n\tname = Ada\n\temail = ada@example.invalid\n")
        self.ok("logins", state="running")
        sets = [c[c.index("bosun-box") + 1:] for c in self.calls("exec") if "config" in c]
        self.assertEqual(sets[1][-1], "ada@example.invalid")

    def test_no_identity_is_refused_before_any_login(self):
        done = self.box("logins", state="running")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--git-email", done.stderr)
        self.assertEqual(self.calls("exec"), [])

    def test_a_stopped_box_is_refused(self):
        for command in (("logins",), ("trust", "orchard"), ("project", "orchard"), ("shell",)):
            with self.subTest(command):
                done = self.box(*command, state="stopped")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("up", done.stderr)
        self.assertEqual(self.calls("exec"), [])


class PairTest(BoxCase):
    def test_pair_prints_the_link_to_a_terminal(self):
        leader, follower = pty.openpty()
        self.addCleanup(os.close, leader)
        done = subprocess.run([str(self.tools / "bash"), str(SCRIPT), "pair"], stdout=follower,
                              stderr=subprocess.PIPE, env={**self.env, "FAKE_STATE": "running"},
                              stdin=subprocess.DEVNULL, timeout=30, text=True)
        os.close(follower)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(LINK, os.read(leader, 4096).decode())
        (call,) = self.calls("exec")
        self.assertIn('orca-ide pair --address "$BOX_PAIRING_ADDRESS"', call[-1])

    def test_pair_refuses_to_write_the_link_to_a_file_or_pipe(self):
        done = self.box("pair", state="running")
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn("SECRET", done.stdout + done.stderr)
        self.assertEqual(self.calls("exec"), [])


class StatusTest(BoxCase):
    def test_status_shows_logins_and_no_secret(self):
        done = self.ok("status", state="running", FAKE_CLAUDE_AUTH="1")
        out = done.stdout + done.stderr
        self.assertIn("gh login: yes", out)
        self.assertIn("claude login: no", out)
        self.assertIn("device d1", out)
        self.assertNotIn("SECRET", out)
        self.assertNotIn("someone@example.invalid", out)
        inside = [" ".join(c) for c in self.calls("exec")]
        for command in ("orca-ide status", "orca-ide pair devices", "bosun doctor"):
            self.assertTrue(any(c.endswith(command) for c in inside), command)

    def test_status_of_a_box_that_is_not_running_fails(self):
        done = self.box("status", state="stopped")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("stopped", done.stdout)
        self.assertEqual(self.calls("exec"), [])


class ProjectTest(BoxCase):
    def inside(self):
        """The arguments the in-box script of `project` got."""
        (call,) = [c for c in self.calls("exec") if "bash" in c]
        return call[call.index("box-project") + 1:]

    def test_a_url_is_cloned_under_projects(self):
        self.ok("project", "https://git.example.invalid/acme/orchard.git", "--check", "make test; echo $x",
                state="running")
        self.assertEqual(self.inside(), [
            "clone", "https://git.example.invalid/acme/orchard.git", "/home/box/projects/orchard", "ORC",
            "make test; echo $x"])

    def test_a_name_is_made_under_projects_and_the_key_can_be_given(self):
        done = self.ok("project", "demo", "--key", "DMO", state="running")
        self.assertEqual(self.inside(), ["init", "demo", "/home/box/projects/demo", "DMO"])
        self.assertIn("trust /home/box/projects/demo", done.stdout)
        self.assertIn("coordinator start demo", done.stdout)

    def test_a_name_that_gives_no_key_or_is_unsafe_is_refused(self):
        for args in (("123",), ("..",), ("demo", "--key", "a b")):
            with self.subTest(args):
                self.assertNotEqual(self.box("project", *args, state="running").returncode, 0)
        self.assertEqual(self.calls("exec"), [])

    def test_trust_runs_the_agent_in_the_folder(self):
        self.ok("trust", "orchard", state="running")
        (call,) = self.calls("exec")
        self.assertEqual(call, ["exec", "-it", "-w", "/home/box/projects/orchard", "bosun-box", "claude"])


class ServeTest(BoxCase):
    def test_the_servers_output_carries_no_pairing_link(self):
        self.fake("orca-ide", "#!/bin/sh\n"
                  f'echo "args: $*"\necho "Pair: {LINK} now"\n'
                  'echo "Web: http://192.0.2.10:6768/web#pairing=SECRETCODE" >&2\n'
                  'echo "Listening on ws://0.0.0.0:6768"\n')
        self.fake("bosun", f'#!/bin/sh\necho "$*" >> "{self.tmp}/bosun-calls"\n')
        done = subprocess.run([str(self.tools / "bash"), str(BOX / "serve.sh"), "--bind", "0.0.0.0"],
                              env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        out = done.stdout + done.stderr
        self.assertIn("args: serve --bind 0.0.0.0", out)
        self.assertIn("Listening on ws://0.0.0.0:6768", out)
        self.assertNotIn("SECRET", out)
        self.assertEqual((self.tmp / "bosun-calls").read_text(), "install\n")


class ImageTest(unittest.TestCase):
    def test_the_machine_config_chooses_orca_and_keeps_the_gates_and_hooks(self):
        cfg = load_config(machine_path=BOX / "config.toml")
        self.assertEqual(cfg.orchestrator, "orca")
        self.assertEqual(tuple(cfg.gates), ("clean-checkout", "lane-cap"))
        self.assertEqual(tuple(cfg.hooks), ("ledger",))

    def test_the_image_checks_what_it_downloads_and_runs_as_a_user(self):
        text = (BOX / "Dockerfile").read_text()
        self.assertIn("sha256sum -c --ignore-missing orca-server-sha256sums.txt", text)
        self.assertIn("sha256sum -c --ignore-missing checksums.txt", text)
        self.assertIn("ARG ORCA_VERSION=1.4.308", text)
        self.assertIn("\nUSER box\n", text)


if __name__ == "__main__":
    unittest.main()
