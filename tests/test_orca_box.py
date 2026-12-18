"""The standalone box kit (adapters/orca/box): the host script against a fake docker/podman, the serve
wrapper against a fake orca-ide. No engine, no Orca, no network."""

import hashlib
import io
import json
import os
import pty
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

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
elif argv[:1] == ["save"]:
    with open(argv[argv.index("-o") + 1], "w") as f:
        f.write("base image")
elif any("devices" in arg for arg in argv):
    print("device d1  laptop  {LINK}")
    print("web http://192.0.2.10:6768/#pairing=SECRETCODE")
    for n in range(int(os.environ.get("FAKE_DEVICES", "0"))):  # in Orca's own shape
        print(f"dev{{n}}  browser-{{n}} (Remote Orca)  Created 2026-12-01T00:00:00.000Z  Last seen Never")
elif any("pair --address" in arg for arg in argv):
    if os.environ.get("FAKE_PAIR_FAIL"):
        print("Pairing is unavailable (no_endpoint). Start the server first.")
        sys.exit(1)
    print("Paste this link in Orca: Settings → Remote Orca Servers → Add Server.")
    print(os.environ.get("FAKE_LINK", "{LINK}"))
    print()
    print("Treat the link like a password: it grants access to this Orca.")
elif argv[-2:] == ["printenv", "BOX_PAIRING_ADDRESS"]:
    print(os.environ.get("FAKE_PAIRING", "192.0.2.10"))
elif argv[:1] == ["exec"] and "claude" in argv and "status" in argv:
    print("someone@example.invalid")
    sys.exit(int(os.environ.get("FAKE_CLAUDE_AUTH", "0")))
"""

TOOLS = ("bash", "sh", "env", "sed", "git", "dirname", "basename", "tr", "cat", "cut", "readlink", "uname", "id",
         "tar", "gzip", "sha256sum", "mkdir", "rm", "cp", "mv", "ln", "ls", "chmod", "grep", "mktemp", "head",
         "gettext")  # gettext: Fedora's command_not_found_handle (run by `bash -l`) recurses without it


# Only a hang bound, never what a test proves: a script that ends takes seconds, and one that runs while other
# suites load the machine took over 30s. It grows with the load at start so a busy machine does not fail a test.
TIMEOUT = 120 * max(1, round(os.getloadavg()[0] / (os.cpu_count() or 1)))


def tool_path(name, path=None):
    """Where `name` is on `path`, preferring a real binary to a script: a shell wrapper first on PATH (an rm guard
    that runs the next rm on PATH) breaks once linked into a PATH of its own."""
    found = []
    for folder in (os.environ["PATH"] if path is None else path).split(os.pathsep):
        candidate = os.path.join(folder, name)
        if folder and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            found.append(candidate)
    for candidate in found:
        with open(candidate, "rb") as f:
            if f.read(2) != b"#!":
                return candidate
    return found[0] if found else None


def run(argv, *, timeout=None, capture_output=False, **kw):
    """subprocess.run in a session of its own, and on a timeout the whole session is killed, not only its leader:
    a runaway (a login shell's command-not-found handler that recurses) must not outlive its test."""
    timeout = TIMEOUT if timeout is None else timeout
    if capture_output:
        kw.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with subprocess.Popen(argv, start_new_session=True, **kw) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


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
            found = tool_path(tool)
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
        return run([str(self.tools / "bash"), str(SCRIPT), *args], text=True, capture_output=True,
                              env={**self.env, "FAKE_STATE": state, **env}, stdin=subprocess.DEVNULL, timeout=TIMEOUT)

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
        build_args = after(build, "--build-arg")
        self.assertIn("BOSUN_REF=v9", build_args)
        self.assertIn("ORCA_VERSION=1.4.308", build_args)
        self.assertIn("BD_VERSION=1.4.0", build_args)
        self.assertIn("GH_VERSION=2.107.0", build_args)
        self.assertIn("CLAUDE_VERSION=latest", build_args)
        self.assertIn("BOSUN_REPO=https://github.com/osterbergsimon/bosun.git", build_args)
        for arg in ("BOX_USER=box", "BOX_GROUP=box", "BOX_HOME=/home/box",
                    "BOX_PROJECTS=/home/box/projects"):
            self.assertIn(arg, build_args)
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

    def test_version_flags_and_repo_reach_the_online_build(self):
        self.ok("up", "--bind", "192.0.2.10", "--orca-version", "1.4.400", "--bd-version", "1.5.0",
                "--gh-version", "2.108.0", "--claude-version", "2.1.346", "--bosun-ref", "v9",
                "--bosun-repo", "https://git.example.invalid/bosun.git")
        (build,), = self.calls("build"),
        build_args = after(build, "--build-arg")
        for arg in ("ORCA_VERSION=1.4.400", "BD_VERSION=1.5.0", "GH_VERSION=2.108.0",
                    "CLAUDE_VERSION=2.1.346", "BOSUN_REF=v9",
                    "BOSUN_REPO=https://git.example.invalid/bosun.git"):
            self.assertIn(arg, build_args)

    def test_a_custom_port_bind_and_pairing_address_reach_run_and_the_message(self):
        done = self.ok("up", "--bind", "192.0.2.20", "--port", "7000",
                       "--pairing-address", "box.example.invalid")
        (build,), (run,) = self.calls("build"), self.calls("run")
        self.assertEqual(after(run, "-p"), ["192.0.2.20:7000:7000"])
        self.assertEqual(after(run, "-e"), ["BOX_PAIRING_ADDRESS=box.example.invalid"])
        image = after(build, "-t")[0]
        self.assertEqual(run[run.index(image) + 1:], [
            "box-serve", "--bind", "0.0.0.0", "--port", "7000",
            "--pairing-address", "box.example.invalid", "--refuse-public"])
        self.assertIn("192.0.2.20:7000", done.stdout)
        self.assertIn("add-port=7000/tcp", done.stdout)

    def test_the_port_bind_and_pairing_address_variables_work_and_a_flag_wins(self):
        self.ok("up", BOX_BIND="192.0.2.20", BOX_PORT="7000", BOX_PAIRING_ADDRESS="box.example.invalid")
        (build,), (run,) = self.calls("build"), self.calls("run")
        self.assertEqual(after(run, "-p"), ["192.0.2.20:7000:7000"])
        self.assertEqual(after(run, "-e"), ["BOX_PAIRING_ADDRESS=box.example.invalid"])
        image = after(build, "-t")[0]
        self.assertEqual(run[run.index(image) + 1:], [
            "box-serve", "--bind", "0.0.0.0", "--port", "7000",
            "--pairing-address", "box.example.invalid", "--refuse-public"])
        self.log.unlink()
        self.ok("up", "--port", "7001", BOX_BIND="192.0.2.20", BOX_PORT="7000",
                BOX_PAIRING_ADDRESS="box.example.invalid")
        (run,) = self.calls("run")
        self.assertEqual(after(run, "-p"), ["192.0.2.20:7001:7001"])

    def test_an_ipv6_bind_is_bracketed_in_publish_and_kept_raw_for_pairing(self):
        done = self.ok("up", "--bind", "2001:db8::10", "--port", "7000")
        (build,), (run,) = self.calls("build"), self.calls("run")
        self.assertEqual(after(run, "-p"), ["[2001:db8::10]:7000:7000"])
        self.assertEqual(after(run, "-e"), ["BOX_PAIRING_ADDRESS=2001:db8::10"])
        image = after(build, "-t")[0]
        self.assertEqual(run[run.index(image) + 1:], [
            "box-serve", "--bind", "0.0.0.0", "--port", "7000",
            "--pairing-address", "2001:db8::10", "--refuse-public"])
        self.assertIn("[2001:db8::10]:7000", done.stdout)

    def test_the_ipv6_wildcard_bind_needs_a_pairing_address(self):
        done = self.box("up", "--bind", "::")
        self.assertEqual(done.returncode, 2)
        self.assertIn("--pairing-address", done.stderr)
        self.assertEqual(self.calls("build"), [])
        self.ok("up", "--bind", "::", "--pairing-address", "box.example.invalid")
        (run,) = self.calls("run")
        self.assertEqual(after(run, "-p"), ["[::]:6768:6768"])

    def test_an_invalid_port_or_address_is_refused_before_the_engine(self):
        cases = (
            (("up",), {"BOX_PORT": "0"}, "port"),
            (("up",), {"BOX_PORT": "65536"}, "port"),
            (("up",), {"BOX_PORT": "abc"}, "port"),
            (("up",), {"BOX_PORT": "7000x"}, "port"),
            (("up",), {"BOX_PORT": "-1"}, "port"),
            (("up", "--bind", "192.0.2.10"), {"BOX_PORT": "0"}, "port"),
            (("up", "--bind", "192.0.2.10", "--port", "65536"), "port"),
            (("up", "--bind", "192.0.2.10", "--port", "abc"), "port"),
            (("up",), {"BOX_BIND": "not-an-address"}, "bind"),
            (("up",), {"BOX_BIND": "999.0.0.1"}, "bind"),
            (("up",), {"BOX_BIND": "192.0.2.10:80"}, "bind"),
            (("up",), {"BOX_BIND": "192.0.2.10\nEnvironment=EVIL=1"}, "bind"),
            (("up", "--bind", "not-an-address"), "bind"),
            (("up", "--bind", "192.0.2.10"), {"BOX_PAIRING_ADDRESS": "bad host"}, "pairing"),
            (("up", "--bind", "192.0.2.10"), {"BOX_PAIRING_ADDRESS": "192.0.2.10:80"}, "pairing"),
            (("up", "--bind", "192.0.2.10"), {"BOX_PAIRING_ADDRESS": "host;evil"}, "pairing"),
            (("up", "--bind", "192.0.2.10"), {"BOX_PAIRING_ADDRESS": "a::b::c"}, "pairing"),
            (("up", "--bind", "192.0.2.10", "--pairing-address", "bad host"), "pairing"),
        )
        for item in cases:
            args, env, word = item if len(item) == 3 else (item[0], {}, item[1])
            with self.subTest(args=args, env=env):
                done = self.box(*args, **env)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn(word, done.stderr)
        self.assertEqual(self.calls(), [])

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

    def test_a_custom_identity_reaches_the_build_and_the_volume_mount(self):
        self.ok("up", "--bind", "192.0.2.10", BOX_USER="orchard", BOX_GROUP="team",
                BOX_HOME="/home/orchard")
        (build,), (run,) = self.calls("build"), self.calls("run")
        build_args = after(build, "--build-arg")
        for arg in ("BOX_USER=orchard", "BOX_GROUP=team", "BOX_HOME=/home/orchard",
                    "BOX_PROJECTS=/home/orchard/projects"):
            self.assertIn(arg, build_args)
        self.assertEqual(after(run, "-v"), ["bosun-box-home:/home/orchard:Z"])

    def test_the_group_defaults_to_the_user_and_projects_can_be_given(self):
        self.ok("up", "--bind", "192.0.2.10", BOX_USER="orchard", BOX_HOME="/home/orchard",
                BOX_PROJECTS="/home/orchard/work")
        (build,), = self.calls("build"),
        build_args = after(build, "--build-arg")
        self.assertIn("BOX_GROUP=orchard", build_args)
        self.assertIn("BOX_PROJECTS=/home/orchard/work", build_args)

    def test_paths_with_dot_or_empty_components_are_refused_before_the_engine(self):
        escapes = (
            {"BOX_HOME": "/home/box/.."},
            {"BOX_HOME": "/home/box/."},
            {"BOX_HOME": "/home/box//srv"},
            {"BOX_HOME": "/home/box/../srv"},
            {"BOX_PROJECTS": "/home/box/../srv"},
            {"BOX_PROJECTS": "/home/box/projects/../../srv"},
            {"BOX_PROJECTS": "/home/box/./projects"},
            {"BOX_PROJECTS": "/home/box//projects"},
        )
        for env in escapes:
            with self.subTest(env=env):
                done = self.box("project", "demo", state="running", **env)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertEqual(self.calls("exec"), [])

    def test_a_bad_identity_is_refused_before_the_engine(self):
        bad_envs = (
            {"BOX_USER": "a b"}, {"BOX_GROUP": "a:b"}, {"BOX_HOME": "home/orchard"},
            {"BOX_HOME": "/home/orchard:x"}, {"BOX_HOME": "/home/orchard\nEnvironment=EVIL=1"},
            {"BOX_HOME": "/home/orchard space"}, {"BOX_HOME": "/home/orchard%"},
            {"BOX_HOME": "/home/orchard\\x"}, {"BOX_HOME": "/home/orchard'x"},
            {"BOX_HOME": "/home/orchard$x"}, {"BOX_HOME": "/home/orchard`x"},
            {"BOX_HOME": "/home/orchard;x"}, {"BOX_HOME": "/"},
            {"BOX_PROJECTS": "relative"}, {"BOX_PROJECTS": "/srv/orchard-projects"},
            {"BOX_PROJECTS": "/home/box\nEnvironment=EVIL=1"},
            {"BOX_PROJECTS": "/home/box/a b"})
        for command in (("up", "--bind", "192.0.2.10"), ("quadlet", "--bind", "192.0.2.10")):
            for env in bad_envs:
                with self.subTest(command=command[0], env=env):
                    done = self.box(*command, **env)
                    self.assertEqual(done.returncode, 2)
        self.assertEqual(self.calls(), [])


class LifeTest(BoxCase):
    def test_down_stops_and_keeps_everything(self):
        self.ok("down", state="running")
        self.assertEqual(self.calls("stop"), [["stop", "bosun-box"]])
        self.assertEqual(self.calls("rm") + self.calls("volume"), [])

    def test_the_way_back_does_not_send_you_to_a_new_online_build(self):
        for done in (self.ok("down", state="running"), self.box("status", state="stopped"),
                     self.box("shell", state="stopped")):
            out = done.stdout + done.stderr
            if "status" not in done.args:
                self.assertIn("docker start bosun-box", out)
        done = self.ok("down", state="running")
        self.assertIn("--offline", done.stdout)
        done = self.box("shell", state="missing")
        self.assertNotIn("docker start", done.stderr)
        self.assertIn("--offline", done.stderr)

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

    def test_a_custom_home_is_mounted_in_the_unit(self):
        done = self.ok("quadlet", "--bind", "192.0.2.10", BOX_USER="orchard", BOX_HOME="/home/orchard")
        self.assertIn("Volume=bosun-box-home:/home/orchard:Z", done.stdout.splitlines())

    def test_the_port_bind_and_pairing_address_reach_the_unit(self):
        for publish, args, env in (
                ("PublishPort=192.0.2.20:7000:7000",
                 ("--bind", "192.0.2.20", "--port", "7000", "--pairing-address", "box.example.invalid"), {}),
                ("PublishPort=[2001:db8::10]:7000:7000", (),
                 {"BOX_BIND": "2001:db8::10", "BOX_PORT": "7000", "BOX_PAIRING_ADDRESS": "box.example.invalid"})):
            done = self.ok("quadlet", *args, **env)
            for line in (publish,
                         "Environment=BOX_PAIRING_ADDRESS=box.example.invalid",
                         "Exec=box-serve --bind 0.0.0.0 --port 7000 "
                         "--pairing-address box.example.invalid --refuse-public"):
                with self.subTest(line=line):
                    self.assertIn(line, done.stdout.splitlines())

    def test_invalid_values_are_refused_before_the_engine(self):
        cases = (
            (("quadlet", "--bind", "192.0.2.10"), {"BOX_PORT": "0"}, "port"),
            (("quadlet", "--bind", "192.0.2.10", "--port", "65536"), {}, "port"),
            (("quadlet",), {"BOX_BIND": "not-an-address"}, "bind"),
            (("quadlet", "--bind", "192.0.2.10"), {"BOX_PAIRING_ADDRESS": "bad host"}, "pairing"),
            (("quadlet", "--bind", "192.0.2.10", "--pairing-address", "bad host"), {}, "pairing"),
        )
        for args, env, word in cases:
            with self.subTest(args=args, env=env):
                done = self.box(*args, **env)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn(word, done.stderr)
        self.assertEqual(self.calls(), [])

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

    def test_under_systemd_up_says_which_options_it_did_not_apply(self):
        self.unit()
        out = self.ok("up", "--bind", "192.0.2.99", "--port", "7000", "--memory", "8g", "--cpus", "4",
                      "--recreate", state="running").stdout
        self.assertIn("NOT applied: --bind --port --memory --cpus --recreate", out)
        self.assertIn("quadlet --bind 192.0.2.99 --port 7000 --memory 8g --cpus 4 > ", out)
        self.assertIn(".config/containers/systemd/bosun-box.container", out)
        self.assertIn("systemctl --user daemon-reload", out)

    def test_under_systemd_a_stopped_box_is_started_with_systemctl(self):
        self.unit()
        done = self.box("logins", state="stopped")
        self.assertIn("systemctl --user start bosun-box", done.stderr)


    def test_version_flags_are_refused_not_ignored(self):
        for flag in ("--orca-version", "--bd-version", "--gh-version", "--claude-version", "--bosun-ref",
                     "--bosun-repo"):
            with self.subTest(flag):
                done = self.box("quadlet", "--bind", "192.0.2.10", flag, "9.9.9")
                self.assertEqual(done.returncode, 2, done.stdout)
                self.assertIn(f"quadlet does not take {flag}", done.stderr)


class LoginsTest(BoxCase):
    def test_an_internal_github_and_no_claude_sign_in(self):
        self.ok("logins", "--git-name", "Ada", "--git-email", "ada@example.invalid",
                "--gh-host", "github.example.invalid", "--skip-claude", state="running")
        inside = [c[c.index("bosun-box") + 1:] for c in self.calls("exec")][2:]
        self.assertEqual(inside, [
            ["gh", "auth", "login", "--hostname", "github.example.invalid"],
            ["gh", "auth", "setup-git", "--hostname", "github.example.invalid"]])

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
        done = run([str(self.tools / "bash"), str(SCRIPT), "pair"], stdout=follower,
                              stderr=subprocess.PIPE, env={**self.env, "FAKE_STATE": "running"},
                              stdin=subprocess.DEVNULL, timeout=TIMEOUT, text=True)
        os.close(follower)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(LINK, os.read(leader, 4096).decode())
        (call,) = self.calls("exec")
        self.assertEqual(call[-1], "box-pair")  # no address: the box's own
        self.assertIn("want=${1:-$BOX_PAIRING_ADDRESS}", call[-2])
        self.assertIn('then orca-server "$@"', call[-2])

    def test_pair_takes_another_address_for_the_box(self):
        leader, follower = pty.openpty()
        self.addCleanup(os.close, leader)
        done = run([str(self.tools / "bash"), str(SCRIPT), "pair", "--address", "[2001:db8::7]:35029"], stdout=follower,
                   stderr=subprocess.PIPE, env={**self.env, "FAKE_STATE": "running"},
                   stdin=subprocess.DEVNULL, timeout=TIMEOUT, text=True)
        os.close(follower)
        self.assertEqual(done.returncode, 0, done.stderr)
        (call,) = self.calls("exec")
        self.assertEqual(call[-2:], ["box-pair", "[2001:db8::7]:35029"])

    def test_pair_refuses_to_write_the_link_to_a_file_or_pipe(self):
        done = self.box("pair", state="running")
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn("SECRET", done.stdout + done.stderr)
        self.assertEqual(self.calls("exec"), [])


class PairWebTest(BoxCase):
    def web(self, *args, **env):
        """`box pair --web ...` with stdout on a terminal: (result, what the terminal got)."""
        leader, follower = pty.openpty()
        self.addCleanup(os.close, leader)
        done = run([str(self.tools / "bash"), str(SCRIPT), "pair", "--web", *args], stdout=follower,
                              stderr=subprocess.PIPE, env={**self.env, "FAKE_STATE": "running", **env},
                              stdin=subprocess.DEVNULL, timeout=TIMEOUT, text=True)
        os.close(follower)
        out = b""
        try:
            while chunk := os.read(leader, 4096):
                out += chunk
        except OSError:  # the terminal closed
            pass
        return done, out.decode().replace("\r\n", "\n")

    def pair_address(self):
        (call,) = [c for c in self.calls("exec") if "pair --address" in " ".join(c)]
        return call[-1]

    def test_the_link_opens_the_hubs_page_with_the_boxs_link_after_the_hash(self):
        done, out = self.web("18001")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(out, "http://localhost:18001/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3DSECRETCODE\n")
        self.assertEqual(self.pair_address(), "127.0.0.1:19001")
        self.assertIn("ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18001:127.0.0.1:6768 "
                      "-L 127.0.0.1:19001:192.0.2.10:6768 hub\n", done.stderr)
        self.assertIn("Do not save or send it", done.stderr)
        self.assertNotIn("SECRET", done.stderr)

    def test_the_link_is_encoded_as_orca_encodes_it(self):
        link = "orca://pair?code=a+b/c=&d%e'(x)!~*_.-#"
        done, out = self.web("18001", FAKE_LINK=link)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(out.split("#pairing=", 1)[1], quote(link, safe="-_.!~*'()") + "\n")

    def test_an_address_the_browser_reaches_directly_needs_only_the_page_forward(self):
        done, _ = self.web("18002", "--address", "192.0.2.10:6768", "--hub", "demo@hub.example.com",
                           "--hub-port", "7001")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.pair_address(), "192.0.2.10:6768")
        self.assertIn("  ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18002:127.0.0.1:7001 demo@hub.example.com\n",
                      done.stderr)

    def test_a_loopback_address_is_forwarded_where_the_browser_dials_it(self):
        for address, listen in (("[::1]:20001", "[::1]:20001"), ("127.0.0.2:20001", "127.0.0.2:20001"),
                                ("localhost:20001", "127.0.0.1:20001")):
            with self.subTest(address):
                done, _ = self.web("18001", "--address", address, FAKE_PAIRING="2001:db8::10")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn(f"-L {listen}:[2001:db8::10]:6768 hub\n", done.stderr)

    def test_a_host_name_starting_with_127_is_not_loopback(self):
        for address in ("127.example.com:20001", "127.0.0.1.example.com:20001"):
            with self.subTest(address):
                done, _ = self.web("18001", "--address", address)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn(f"-L {address.split(':')[0]}:", done.stderr)

    def test_the_boxs_port_comes_from_port_or_box_port(self):
        done, _ = self.web("18001", "--port", "7000")
        self.assertIn("-L 127.0.0.1:19001:192.0.2.10:7000 hub\n", done.stderr)
        done, _ = self.web("18001", BOX_PORT="7001")
        self.assertIn("-L 127.0.0.1:19001:192.0.2.10:7001 hub\n", done.stderr)

    def test_a_bad_pairing_address_from_the_box_prints_no_ssh_line_and_no_link(self):
        for bad in ("orchard;id", "192.0.2.10:6768", ""):
            with self.subTest(bad):
                done, out = self.web("18001", FAKE_PAIRING=bad)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn("BOX_PAIRING_ADDRESS", done.stderr)
                self.assertNotIn("ssh -N", done.stderr)
                self.assertEqual(out, "")
        self.assertEqual([c for c in self.calls("exec") if "pair --address" in " ".join(c)], [])  # no link minted

    def test_only_the_default_address_needs_room_above_local_port(self):
        done, _ = self.web("65000", "--address", "192.0.2.10:6768")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_it_refuses_to_write_the_link_to_a_file_or_pipe(self):
        done = self.box("pair", "--web", "18001", state="running")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("terminal", done.stderr)
        self.assertNotIn("SECRET", done.stdout + done.stderr)
        self.assertEqual(self.calls("exec"), [])

    def test_a_box_that_makes_no_link_says_why_and_prints_none(self):
        done, out = self.web("18001", FAKE_PAIR_FAIL="1")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("Pairing is unavailable", done.stderr)
        self.assertEqual(out, "")

    def test_bad_values_are_refused_before_the_engine(self):
        for args in (("--web", "0"), ("--web", "x"), ("--web", "64536"), ("--web", "18001", "--address", "192.0.2.10"),
                     ("--web", "18001", "--address", "bad host:80"), ("--web", "18001", "--address", "::1:80"),
                     ("--web", "18001", "--address", "192.0.2.10:0"), ("--web", "18001", "--hub", "-oProxyCommand=id"),
                     ("--address", "bad host"), ("--address", "192.0.2.10:0"), ("--address", "[::1]"),
                     ("--hub", "hub"), ("--port", "7000")):
            with self.subTest(args):
                done = self.box("pair", *args, state="running")
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertEqual(done.stdout, "")
        self.assertEqual(self.calls(), [])


class TunnelTest(BoxCase):
    def line(self, *args, **kw):
        return self.ok("tunnel", *args, **kw).stdout

    def test_it_prints_one_ssh_line_with_a_page_and_a_server_forward(self):
        self.assertEqual(self.line("orchard.example.com", "18001"),
                         "ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18001:127.0.0.1:6768 "
                         "-L 127.0.0.1:19001:orchard.example.com:6768 hub\n")

    def test_the_next_steps_pair_the_box_for_its_local_port_and_name_the_page(self):
        done = self.ok("tunnel", "192.0.2.10", "18002")
        self.assertIn("orca-server pair --address 127.0.0.1:19002", done.stderr)
        self.assertIn("http://localhost:18002/web-index.html", done.stderr)

    def test_the_hub_and_both_orca_ports_can_be_given(self):
        line = self.line("192.0.2.10", "18001", "--hub", "demo@hub.example.com", "--hub-port", "7001", "--port", "7000")
        self.assertIn("-L 127.0.0.1:18001:127.0.0.1:7001 ", line)
        self.assertIn("-L 127.0.0.1:19001:192.0.2.10:7000 demo@hub.example.com\n", line)
        self.assertIn(":192.0.2.10:7000 ", self.line("192.0.2.10", "18001", BOX_PORT="7000"))

    def test_an_ipv6_box_is_bracketed(self):
        self.assertIn(":[2001:db8::10]:6768 ", self.line("2001:db8::10", "18001"))

    def test_it_needs_no_engine(self):
        (self.bin / "docker").unlink()
        self.line("orchard.example.com", "18001")
        self.assertEqual(self.calls(), [])

    def test_bad_values_are_refused(self):
        for args in (("orchard.example.com",), ("orchard;id", "18001"), ("orchard.example.com", "0"),
                     ("orchard.example.com", "x"), ("orchard.example.com", "64536"),
                     ("orchard.example.com", "18001", "--hub", "-oProxyCommand=id"),
                     ("orchard.example.com", "18001", "--hub", "a b"),
                     ("orchard.example.com", "18001", "--hub-port", "70000")):
            with self.subTest(args):
                done = self.box("tunnel", *args)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertEqual(done.stdout, "")


# A podman that answers `info` and `version` the way $FAKE_ROOTLESS and $FAKE_PODMAN say.
PODMAN = ENGINE.replace('if argv[:2] == ["container", "inspect"]:', """if argv[:1] == ["info"]:
    print(os.environ.get("FAKE_ROOTLESS", "true"))
elif argv[:1] == ["version"]:
    print(os.environ.get("FAKE_PODMAN", "5.2.1"))
elif argv[:2] == ["container", "inspect"]:""", 1)


class DeskPortTest(BoxCase):
    engines = ()

    def setUp(self):
        super().setUp()
        self.fake("podman", PODMAN)

    def test_run_gets_pasta_forwarding_one_loopback_port(self):
        self.ok("up", "--bind", "192.0.2.10", "--desk-port", "16768")
        run = self.calls("run")[0]
        self.assertEqual(after(run, "--network"), ["pasta:-T,16768"])
        self.assertEqual(after(run, "-p"), ["192.0.2.10:6768:6768"])

    def test_without_it_nothing_changes(self):
        self.ok("up", "--bind", "192.0.2.10")
        self.assertNotIn("--network", self.calls("run")[0])
        self.assertNotIn("Network=", self.ok("quadlet", "--bind", "192.0.2.10").stdout)

    def test_the_quadlet_unit_has_the_network_line(self):
        done = self.ok("quadlet", "--bind", "192.0.2.10", "--desk-port", "16768")
        self.assertIn("Network=pasta:-T,16768", done.stdout.splitlines())

    def test_a_unit_in_place_is_told_to_be_written_again_with_it(self):
        unit = self.home / ".config" / "containers" / "systemd"
        unit.mkdir(parents=True)
        (unit / "bosun-box.container").write_text("")
        done = self.ok("up", "--bind", "192.0.2.10", "--desk-port", "16768")
        self.assertIn("NOT applied: --bind --desk-port", done.stdout)
        self.assertIn("quadlet --bind 192.0.2.10 --desk-port 16768 > ", done.stdout)

    def test_docker_rootful_old_podman_and_clashes_are_refused(self):
        self.fake("docker", ENGINE)
        for args, env, why in (
                (("--engine", "docker", "up"), {}, "docker"),
                (("up",), {"FAKE_ROOTLESS": "false"}, "rootless"),
                (("quadlet",), {"FAKE_ROOTLESS": "false"}, "rootless"),
                (("up",), {"FAKE_PODMAN": "4.3.1"}, "4.4"),
                (("up",), {"FAKE_PODMAN": ""}, "4.4")):
            with self.subTest(args, **env):
                done = self.box(*args, "--bind", "192.0.2.10", "--desk-port", "16768", **env)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn(why, done.stderr)
                self.assertEqual(self.calls("run"), [])
        for port in ("0", "x", "70000", "6768"):
            with self.subTest(port=port):
                done = self.box("up", "--bind", "192.0.2.10", "--desk-port", port)
                self.assertEqual(done.returncode, 2, done.stderr)

    def test_podman_5_and_4_4_pass(self):
        for version in ("4.4.0", "4.9.4", "5.0.0", "5.2.1-dev"):
            with self.subTest(version):
                self.ok("quadlet", "--bind", "192.0.2.10", "--desk-port", "16768", FAKE_PODMAN=version)

    def test_other_commands_do_not_take_it(self):
        done = self.box("logins", "--desk-port", "16768")
        self.assertEqual(done.returncode, 2, done.stderr)


class DeskTunnelTest(BoxCase):
    def unit(self, *args, **kw):
        return self.ok("desk-tunnel", "demo@boxhost.example.invalid", "--desk-port", "16768", *args, **kw).stdout

    def test_the_unit_forwards_the_boxs_loopback_to_the_desktops_orca(self):
        text = self.unit()
        exec_start = text.split("ExecStart=")[1].split("\nRestart")[0].replace("\\\n", "")
        for word in ("ssh -N", "ControlPath=none", "ControlMaster=no", "ExitOnForwardFailure=yes", "BatchMode=yes",
                     "ServerAliveInterval=30", "-R 127.0.0.1:16768:127.0.0.1:6768 demo@boxhost.example.invalid"):
            self.assertIn(word, exec_start)
        for line in ("Restart=always", "WantedBy=default.target"):
            self.assertIn(line, text.splitlines())

    def test_it_never_listens_beyond_loopback(self):
        text = self.unit("--port", "7000")
        self.assertNotIn("GatewayPorts", text)
        self.assertIn("-R 127.0.0.1:16768:127.0.0.1:7000 ", text)
        self.assertEqual(text.count("-R "), 1)

    def test_an_ipv6_box_is_not_bracketed_for_ssh(self):
        for target in ("2001:db8::1", "demo@2001:db8::1"):
            with self.subTest(target):
                text = self.ok("desk-tunnel", target, "--desk-port", "16768").stdout
                self.assertIn(f"-R 127.0.0.1:16768:127.0.0.1:6768 {target}\n", text)
                self.assertNotIn("[2001", text)
        self.assertEqual(self.box("desk-tunnel", "a b@2001:db8::1", "--desk-port", "16768").returncode, 2)

    def test_ssh_is_found_through_env_not_systemds_fixed_path(self):
        self.assertIn("ExecStart=/usr/bin/env ssh -N ", self.unit())

    def test_the_ports_are_on_two_machines_so_only_the_boxs_own_refuses_a_clash(self):
        self.ok("desk-tunnel", "boxhost", "--desk-port", "7000", "--port", "7000")
        self.ok("desk-tunnel", "boxhost", "--desk-port", "6768", "--port", "7000")

    def test_it_says_the_box_hosts_sshd_decides_the_bind(self):
        done = self.ok("desk-tunnel", "boxhost", "--desk-port", "16768")
        self.assertIn("GatewayPorts no", done.stderr)
        self.assertNotIn("GatewayPorts", done.stdout)

    def test_the_unit_is_named_for_the_box(self):
        self.assertIn("bosun-desk-orchard.service", self.ok(
            "--name", "orchard", "desk-tunnel", "boxhost", "--desk-port", "16768").stdout)

    def test_it_needs_no_engine(self):
        self.unit()
        self.assertEqual(self.calls(), [])

    def test_bad_values_are_refused(self):
        for args in (("boxhost",), ("boxhost", "--desk-port", "0"), ("-oProxyCommand=id", "--desk-port", "16768"),
                     ("a b", "--desk-port", "16768"),
                     ("boxhost", "--desk-port", "16768", "--hub", "x"), (" ", "--desk-port", "16768")):
            with self.subTest(args):
                done = self.box("desk-tunnel", *args)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertEqual(done.stdout, "")


# What `box native` leaves: bosun in the share, the programs in ~/.local/bin, a unit. These fakes log their call.
NATIVE_SERVER = f"""#!/bin/sh
echo "orca-server $* addr=$BOX_PAIRING_ADDRESS path=${{PATH%%:*}}" >> "$FAKE_LOG"
case $* in
    "pair devices") echo "device d1  laptop  {LINK}" ;;
    "pair --address"*) [ -z "$FAKE_PAIR_FAIL" ] || exit 1; [ -z "$FAKE_PAIR_KILL" ] || kill -9 $PPID; echo "{LINK}" ;;
    status) echo "server up" ;;
esac
"""


class NativeCommandsTest(BoxCase):
    engines = ("docker",)
    UNIT = ("[Service]\nExecStart=/x/kit/serve.sh --bind 192.0.2.10 --port 6768 "
            "--pairing-address 198.51.100.7 --refuse-public\n")

    def setUp(self):
        super().setUp()
        share = self.home / ".local" / "share" / "bosun-box"
        (share / "bosun" / "bin").mkdir(parents=True)
        (share / "bosun" / "bin" / "bosun").write_text('#!/bin/sh\necho "bosun $*" >> "$FAKE_LOG"\n')
        (share / "bosun" / "bin" / "bosun").chmod(0o755)
        self.local = self.home / ".local" / "bin"
        self.local.mkdir(parents=True)
        for name, text in (("orca-server", NATIVE_SERVER), ("bosun", '#!/bin/sh\necho "bosun $*" >> "$FAKE_LOG"\n'),
                           ("gh", "#!/bin/sh\nexit 0\n"), ("claude", "#!/bin/sh\nexit 0\n")):
            (self.local / name).write_text(text)
            (self.local / name).chmod(0o755)
        self.unit = self.home / ".config" / "systemd" / "user" / "bosun-box.service"
        self.unit.parent.mkdir(parents=True)
        self.unit.write_text(self.UNIT)
        self.fake("systemctl", '#!/bin/sh\n[ "$FAKE_UNIT" != down ]\n')

    def log_text(self):
        return self.log.read_text() if self.log.exists() else ""

    def test_shell_runs_in_the_install(self):
        done = self.ok("shell", "sh", "-c", "echo $PATH; echo $BOX_PAIRING_ADDRESS")
        self.assertTrue(done.stdout.startswith(f"{self.local}:"), done.stdout)
        self.assertIn("198.51.100.7", done.stdout)
        self.assertEqual(self.calls("exec"), [])

    def test_shell_and_pair_see_the_units_environment(self):
        (self.home / ".config" / "bosun-box.env").write_text(
            "# a comment\n; another\nNODE_EXTRA_CA_CERTS=/ca/internal.pem\nMODEL_URL = \"https://m.example.invalid\"\n"
            "QUOTED='single'\nEMPTY=\"\"\nnot a setting\nDISABLE_AUTOUPDATER=0\n$(touch PWNED)\n")
        done = self.ok("shell", "sh", "-c",
                       'echo "$NODE_EXTRA_CA_CERTS|$MODEL_URL|$QUOTED|[$EMPTY]|$DISABLE_AUTOUPDATER|$CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"')
        self.assertEqual(done.stdout.strip(), "/ca/internal.pem|https://m.example.invalid|single|[]|0|1")
        self.assertFalse((self.tmp / "PWNED").exists())
        self.assertFalse((self.home / "PWNED").exists())
        self.assertNotIn("internal.pem", done.stderr)

    def test_the_server_for_pair_gets_the_units_environment_too(self):
        (self.home / ".config" / "bosun-box.env").write_text("SEEN_BY_SERVER=yes\n")
        self.local.joinpath("orca-server").write_text(NATIVE_SERVER.replace(
            "addr=", "seen=$SEEN_BY_SERVER addr="))
        done, _ = self.pair()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("seen=yes addr=198.51.100.7", self.log_text())

    def test_without_the_file_the_commands_still_run(self):
        done = self.ok("shell", "sh", "-c", 'echo "$DISABLE_AUTOUPDATER"')
        self.assertEqual(done.stdout.strip(), "1")

    def test_a_bad_engine_is_refused_in_native_mode_too(self):
        for args in (("--engine", "bogus", "shell", "echo", "hi"), ("--engine", "bogus", "status")):
            done = self.box(*args)
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertIn("--engine is podman or docker", done.stderr)
            self.assertNotIn("hi", done.stdout)

    def test_a_failed_pair_leaves_the_offered_address_unknown(self):
        offered = self.home / ".local" / "state" / "bosun-box" / "offered"
        done, _ = self.pair("--address", "127.0.0.1:35029")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(offered.read_text().strip(), "127.0.0.1:35029")
        done, _ = self.pair("--address", "198.51.100.7", FAKE_PAIR_FAIL="1")  # the address the next pair uses
        self.assertNotEqual(done.returncode, 0)
        self.assertNotEqual(offered.read_text().strip(), "127.0.0.1:35029")
        done, _ = self.pair()  # what the failed pair left is unknown, so the plain one replaces it
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.pair_calls()[-1], "orca-server pair --address 198.51.100.7 --rotate")
        self.assertEqual(offered.read_text().strip(), "198.51.100.7")

    def test_a_pair_that_cannot_record_the_offered_address_is_refused(self):
        state = self.home / ".local" / "state"
        state.mkdir(parents=True)
        state.chmod(0o500)  # the state dir cannot be written
        self.addCleanup(state.chmod, 0o700)
        if os.access(state, os.W_OK):
            self.skipTest("this user writes to a read-only folder")
        done, out = self.pair("--address", "127.0.0.1:35029")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("could not be recorded", done.stderr)
        self.assertEqual(self.pair_calls(), [])  # no server asked for a link
        self.assertNotIn("pairing", out)

    def test_an_interrupted_pair_leaves_the_offered_address_unknown(self):
        done, _ = self.pair()
        self.assertEqual(done.returncode, 0, done.stderr)
        done, _ = self.pair(FAKE_PAIR_KILL="1")  # the pair is killed outright
        self.assertNotEqual(done.returncode, 0)
        done, _ = self.pair()
        self.assertEqual(self.pair_calls()[-1], "orca-server pair --address 198.51.100.7 --rotate")

    def test_loopback_forms_are_called_out(self):
        for address, loopback in (("LOCALHOST:35029", True), ("localhost.:35029", True), ("[0:0:0:0:0:0:0:1]:35029", True),
                                  ("[0::1]:35029", True), ("[::0:1]:35029", True), ("[0::0:1]:35029", True),
                                  ("[::ffff:7f00:1]:35029", True), ("[::ffff:7f12:3456]:35029", True),
                                  ("[::ffff:8000:1]:35029", False), ("[1::1]:35029", False), ("[::ffff:127.0.0.1]:35029", True), ("127.0.0.2:35029", True),
                                  ("[0:0:0:0:0:ffff:127.0.0.1]:35029", True), ("[0::ffff:127.0.0.1]:35029", True),
                                  ("[::ffff:0:127.0.0.1]:35029", False), ("[::127.0.0.1]:35029", False),
                                  ("[::ffff:127.1.2.3]:35029", True), ("[::ffff:128.0.0.1]:35029", False),
                                  ("127.example.com:35029", False), ("[::10]:35029", False),
                                  ("[::ffff:128.0.0.1]:35029", False), ("[::2]:35029", False)):
            with self.subTest(address):
                done, _ = self.pair("--address", address)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual("loopback" in done.stderr, loopback, done.stderr)

    def test_status_reports_the_install_and_asks_its_server(self):
        done = self.ok("status")
        out = done.stdout + done.stderr
        self.assertIn("native install", out)
        self.assertIn("server up", out)
        self.assertIn("device d1", out)
        self.assertIn("bosun doctor", self.log_text())
        self.assertNotIn("SECRET", out)
        self.assertNotIn('"exec"', self.log_text())

    def test_status_of_a_stopped_unit_says_how_to_start_it(self):
        done = self.box("status", FAKE_UNIT="down")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("systemctl --user start bosun-box", done.stdout)

    def pair(self, *args, **env):
        """`box pair ...` with stdout on a terminal: (result, what the terminal got)."""
        leader, follower = pty.openpty()
        self.addCleanup(os.close, leader)
        done = run([str(self.tools / "bash"), str(SCRIPT), "pair", *args], stdout=follower, stderr=subprocess.PIPE,
                   env={**self.env, **env}, stdin=subprocess.DEVNULL, timeout=TIMEOUT, text=True)
        os.close(follower)
        try:
            return done, os.read(leader, 4096).decode()
        except OSError:  # the terminal got nothing and closed
            return done, ""

    def pair_calls(self):
        return [line.split(" addr=")[0] for line in self.log_text().splitlines() if line.startswith("orca-server pair --")]

    def test_pair_uses_the_units_pairing_address(self):
        done, out = self.pair()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(LINK, out)
        self.assertIn("pair --address 198.51.100.7 addr=198.51.100.7", self.log_text())

    def test_pair_uses_a_stored_forward_and_says_it_is_loopback(self):
        self.unit.write_text(self.UNIT.replace("198.51.100.7", "127.0.0.1:35029"))
        done, out = self.pair()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(LINK, out)
        self.assertEqual(self.pair_calls(), ["orca-server pair --address 127.0.0.1:35029"])
        self.assertIn("loopback", done.stderr)
        self.assertNotIn("SECRET", done.stderr)

    def test_another_address_replaces_the_unused_link_and_the_next_plain_pair_does_too(self):
        for args in (("--address", "127.0.0.1:35029"), ("--address", "127.0.0.1:35029"), (), ()):
            done, out = self.pair(*args)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(LINK, out)
        self.assertEqual(self.pair_calls(), [
            "orca-server pair --address 127.0.0.1:35029 --rotate",
            "orca-server pair --address 127.0.0.1:35029 --rotate",  # the server may have restarted since
            "orca-server pair --address 198.51.100.7 --rotate",  # the unused link was for 127.0.0.1:35029
            "orca-server pair --address 198.51.100.7"])

    def test_box_pairing_address_asks_for_another_address(self):
        done, _ = self.pair(BOX_PAIRING_ADDRESS="box.example.invalid:7000")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.pair_calls(), ["orca-server pair --address box.example.invalid:7000 --rotate"])

    def test_pair_with_an_address_needs_none_in_the_unit(self):
        self.unit.write_text("[Service]\n")
        done, _ = self.pair("--address", "192.0.2.10:7000")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.pair_calls(), ["orca-server pair --address 192.0.2.10:7000 --rotate"])

    def test_pair_without_a_known_address_says_what_to_run(self):
        self.unit.write_text("[Service]\n")
        leader, follower = pty.openpty()
        self.addCleanup(os.close, leader)
        done = run([str(self.tools / "bash"), str(SCRIPT), "pair"], stdout=follower, stderr=subprocess.PIPE,
                   env=self.env, stdin=subprocess.DEVNULL, timeout=TIMEOUT, text=True)
        os.close(follower)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("native install", done.stderr)
        self.assertIn("pass --address HOST:PORT", done.stderr)

    def test_pair_of_a_stopped_unit_says_it_is_native(self):
        done = self.box("pair", FAKE_UNIT="down")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("native install", done.stderr)
        self.assertNotIn("up` command", done.stderr)

    def test_a_container_of_that_name_wins(self):
        self.ok("shell", "true", state="running")
        self.assertEqual(len(self.calls("exec")), 1)

    def test_without_an_install_a_missing_container_still_says_to_create_it(self):
        (self.home / ".local" / "share" / "bosun-box" / "bosun" / "bin" / "bosun").unlink()
        done = self.box("shell")
        self.assertIn("create it with your `up` command", done.stderr)

    def test_it_needs_no_engine(self):
        (self.bin / "docker").unlink()
        done = self.ok("shell", "true")
        self.assertEqual(done.returncode, 0)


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
        for command in ("orca-server status", "orca-server pair devices"):
            self.assertTrue(any(command in c for c in inside), command)
        self.assertTrue(any(c.endswith("bosun doctor") for c in inside))

    def test_status_notes_when_more_than_a_few_devices_are_paired(self):
        for paired, noted in ((3, False), (4, True)):
            done = self.ok("status", state="running", FAKE_DEVICES=str(paired))
            self.assertEqual(f"{paired} paired devices and links" in done.stdout, noted, done.stdout)
            if noted:
                self.assertIn("pair revoke <id>", done.stdout)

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

    def test_shell_passes_piped_input_to_the_box(self):
        self.ok("shell", "cat", state="running")
        self.assertEqual(self.calls("exec"), [["exec", "-i", "bosun-box", "cat"]])

    def test_trust_runs_the_agent_in_the_folder(self):
        self.ok("trust", "orchard", state="running")
        (call,) = self.calls("exec")
        self.assertEqual(call, ["exec", "-it", "-w", "/home/box/projects/orchard", "bosun-box", "claude"])

    def test_project_and_trust_follow_a_custom_home_or_project_root(self):
        done = self.ok("project", "demo", state="running", BOX_HOME="/home/orchard")
        self.assertEqual(self.inside(), ["init", "demo", "/home/orchard/projects/demo", "DEM"])
        self.assertIn("trust /home/orchard/projects/demo", done.stdout)
        self.log.unlink()
        self.ok("trust", "demo", state="running", BOX_HOME="/home/orchard")
        (call,) = self.calls("exec")
        self.assertEqual(call, ["exec", "-it", "-w", "/home/orchard/projects/demo", "bosun-box", "claude"])
        self.log.unlink()
        self.ok("project", "https://git.example.invalid/acme/orchard.git", state="running",
                BOX_HOME="/home/orchard", BOX_PROJECTS="/home/orchard/work")
        self.assertEqual(self.inside(), [
            "clone", "https://git.example.invalid/acme/orchard.git", "/home/orchard/work/orchard", "ORC"])
        self.log.unlink()
        self.ok("trust", "orchard", state="running", BOX_HOME="/home/orchard",
                BOX_PROJECTS="/home/orchard/work")
        (call,) = self.calls("exec")
        self.assertEqual(call, [
            "exec", "-it", "-w", "/home/orchard/work/orchard", "bosun-box", "claude"])


class ServeTest(BoxCase):
    def serve(self, program):
        self.fake(program, "#!/bin/sh\n"
                  f'echo "args: $*"\necho "Pair: {LINK} now"\n'
                  'echo "Web: http://192.0.2.10:6768/web#pairing=SECRETCODE" >&2\n'
                  'echo "Listening on ws://0.0.0.0:6768"\n')
        self.fake("bosun", f'#!/bin/sh\necho "$*" >> "{self.tmp}/bosun-calls"\n')
        return run([str(self.tools / "bash"), str(BOX / "serve.sh"), "--bind", "0.0.0.0"],
                              env=self.env, capture_output=True, text=True, timeout=TIMEOUT)

    def test_the_servers_output_carries_no_pairing_link(self):
        done = self.serve("orca-server")
        self.assertEqual(done.returncode, 0, done.stderr)
        out = done.stdout + done.stderr
        self.assertIn("args: serve --bind 0.0.0.0", out)
        self.assertIn("Listening on ws://0.0.0.0:6768", out)
        self.assertNotIn("SECRET", out)
        self.assertEqual((self.tmp / "bosun-calls").read_text(), "install\n")

    def test_an_older_box_with_only_orca_ide_still_starts_the_server(self):
        done = self.serve("orca-ide")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("args: serve --bind 0.0.0.0", done.stdout + done.stderr)

    def native_claude(self):
        version = self.home / ".local" / "share" / "claude" / "versions" / "1.0.0"
        link = self.home / ".local" / "bin" / "claude"
        for folder in (version.parent, link.parent):
            folder.mkdir(parents=True, exist_ok=True)
        version.write_text("")
        link.symlink_to(version)
        return link

    def test_in_an_image_an_old_native_claude_on_the_volume_no_longer_shadows_the_images(self):
        link = self.native_claude()
        self.fake("claude", "#!/bin/sh\n")
        self.env["BOX_IMAGE_CLAUDE"] = str(self.bin / "claude")
        self.assertEqual(self.serve("orca-server").returncode, 0)
        self.assertFalse(link.is_symlink())

    def test_a_claude_that_is_the_users_own_is_left_alone(self):
        link = self.native_claude()
        self.fake("claude", "#!/bin/sh\n")
        image_claude = str(self.bin / "claude")
        # Without a container nothing names an image's claude; an image without one removes nothing.
        for env in ({}, {"BOX_IMAGE_CLAUDE": str(self.tmp / "absent")}):
            with self.subTest(env=env):
                self.env.pop("BOX_IMAGE_CLAUDE", None)
                self.env.update(env)
                (self.bin / "orca-server").unlink(missing_ok=True)
                self.assertEqual(self.serve("orca-server").returncode, 0)
                self.assertTrue(link.is_symlink())
        link.unlink()
        link.symlink_to(image_claude)  # not the native installer's
        self.env["BOX_IMAGE_CLAUDE"] = image_claude
        self.assertEqual(self.serve("orca-server").returncode, 0)
        self.assertTrue(link.is_symlink())


CURL = f"""#!{sys.executable}
import os, shutil, sys
url, out = sys.argv[-1], sys.argv[sys.argv.index("-o") + 1]
with open(os.environ["FAKE_LOG"] + ".urls", "a") as f:
    f.write(url + "\\n")
name = url.rsplit("/", 1)[1]
shutil.copy(os.path.join(os.environ["FIXTURES"], name), out)
"""

NODE = b'#!/bin/sh\necho v24.22.3\n'
CLAUDE = b'#!/bin/sh\necho claude\n'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def tarball(path, files):
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            tar.addfile(info, io.BytesIO(data))


def sums(folder, listing, *names):
    (folder / listing).write_text("".join(f"{sha((folder / n).read_bytes())}  {n}\n" for n in names))


class BundleCase(BoxCase):
    """Upstream downloads as small fixtures behind a fake curl; bosun from a local repo."""

    def setUp(self):
        super().setUp()
        self.fake("curl", CURL)
        fx = self.fx = self.tmp / "fixtures"
        fx.mkdir()
        top = "orca-server-1.4.308-linux-x64"
        tarball(fx / "orca-server-linux-x64.tar.gz", {
            f"{top}/VERSION": b"orca 1.4.308\nnode 24.22.3\n",
            f"{top}/bin/orca-ide": b"#!/bin/sh\necho orca\n",
            f"{top}/runtimes/node-{sha(NODE)}/bin/node": NODE})
        sums(fx, "orca-server-sha256sums.txt", "orca-server-linux-x64.tar.gz")
        tarball(fx / "node-v24.22.3-linux-x64.tar.gz", {"node-v24.22.3-linux-x64/bin/node": NODE,
                                                       "node-v24.22.3-linux-x64/bin/npm": b"npm"})
        sums(fx, "SHASUMS256.txt", "node-v24.22.3-linux-x64.tar.gz")
        tarball(fx / "beads_1.4.0_linux_amd64.tar.gz", {"bd": b"#!/bin/sh\necho bd\n"})
        sums(fx, "checksums.txt", "beads_1.4.0_linux_amd64.tar.gz")
        tarball(fx / "gh_2.107.0_linux_amd64.tar.gz", {"gh_2.107.0_linux_amd64/bin/gh": b"#!/bin/sh\necho gh\n"})
        sums(fx, "gh_2.107.0_checksums.txt", "gh_2.107.0_linux_amd64.tar.gz")
        (fx / "latest").write_text("9.9.9")
        (fx / "claude").write_bytes(CLAUDE)
        (fx / "manifest.json").write_text(json.dumps(
            {"version": "9.9.9", "platforms": {"linux-arm64": {"checksum": "0" * 64},
                                               "linux-x64": {"binary": "claude", "checksum": sha(CLAUDE)}}},
            indent=2))
        self.env["FIXTURES"] = str(fx)
        self.repo = self.tmp / "bosun-repo"
        (self.repo / "bin").mkdir(parents=True)
        (self.repo / "bin" / "bosun").write_text('#!/bin/sh\necho "bosun $*"\n')
        (self.repo / "bin" / "bosun").chmod(0o755)
        for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        self.dir = self.tmp / "bundle"

    def bundle(self, *args):
        return self.box("bundle", str(self.dir), "--bosun-repo", str(self.repo), *args)

    def made(self, *args):
        done = self.bundle(*args)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done


class BundleTest(BundleCase):
    def test_the_folder_has_everything_with_checksums_and_a_manifest(self):
        done = self.made()
        names = sorted(p.name for p in self.dir.iterdir())
        for name in ("SHA256SUMS", "SHASUMS256.txt", "base.tar", "beads_1.4.0_linux_amd64.tar.gz",
                     "bosun.tar.gz", "ca", "claude", "gh_2.107.0_linux_amd64.tar.gz", "kit", "manifest.txt",
                     "node-v24.22.3-linux-x64.tar.gz", "orca-server-linux-x64.tar.gz",
                     "orca-server-sha256sums.txt"):
            self.assertIn(name, names)
        manifest = (self.dir / "manifest.txt").read_text()
        head = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
        for line in ("orca 1.4.308", "node 24.22.3", "bd 1.4.0", "gh 2.107.0", "claude 9.9.9", f"bosun {head}"):
            self.assertIn(line, manifest.splitlines())
        check = subprocess.run(["sha256sum", "-c", "--quiet", "SHA256SUMS"], cwd=self.dir, capture_output=True)
        self.assertEqual(check.returncode, 0, check.stdout)
        self.assertIn("  kit/box\n", (self.dir / "SHA256SUMS").read_text())
        self.assertIn("  kit/versions.env\n", (self.dir / "SHA256SUMS").read_text())
        self.assertTrue((self.dir / "kit" / "versions.env").exists())
        self.assertTrue(os.access(self.dir / "kit" / "box", os.X_OK))
        self.assertIn(sha((self.dir / "SHA256SUMS").read_bytes()), done.stdout)
        with tarfile.open(self.dir / "bosun.tar.gz") as tar:
            self.assertIn("bosun/bin/bosun", tar.getnames())
        (build,), (save,) = self.calls("build"), self.calls("save")
        self.assertTrue(after(build, "-f")[0].endswith("Dockerfile.base"))
        self.assertEqual(save[-1], after(build, "-t")[0])
        urls = (self.tmp / "log.urls").read_text()
        self.assertIn("https://nodejs.org/dist/v24.22.3/node-v24.22.3-linux-x64.tar.gz", urls)

    def test_a_download_that_does_not_match_its_checksum_stops_the_bundle(self):
        for name in ("orca-server-linux-x64.tar.gz", "node-v24.22.3-linux-x64.tar.gz",
                     "beads_1.4.0_linux_amd64.tar.gz", "gh_2.107.0_linux_amd64.tar.gz", "claude"):
            with self.subTest(name):
                good = (self.fx / name).read_bytes()
                (self.fx / name).write_bytes(good + b"x")
                done = self.bundle("--no-image")
                self.assertNotEqual(done.returncode, 0)
                self.assertFalse((self.dir / "SHA256SUMS").exists())
                (self.fx / name).write_bytes(good)
                shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_node_that_is_not_the_one_orca_carries_is_refused(self):
        tarball(self.fx / "node-v24.22.3-linux-x64.tar.gz", {"node-v24.22.3-linux-x64/bin/node": b"other"})
        sums(self.fx, "SHASUMS256.txt", "node-v24.22.3-linux-x64.tar.gz")
        done = self.bundle("--no-image")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("Orca", done.stderr)

    def test_a_failed_bundle_can_be_run_again(self):
        good = (self.fx / "claude").read_bytes()
        (self.fx / "claude").write_bytes(b"bad")
        self.assertNotEqual(self.bundle("--no-image").returncode, 0)
        self.assertEqual(list(self.dir.iterdir()), [])
        (self.fx / "claude").write_bytes(good)
        self.made("--no-image")

    def test_the_next_steps_check_the_folder_before_running_anything_in_it(self):
        out = self.made().stdout
        check = f"(cd {self.dir} && sha256sum -c SHA256SUMS)"
        self.assertIn(check, out)
        self.assertLess(out.index(check), out.index("kit/box up"))

    def test_a_folder_with_things_in_it_is_left_alone(self):
        self.dir.mkdir()
        (self.dir / "mine").write_text("keep")
        self.assertNotEqual(self.bundle().returncode, 0)
        self.assertEqual([p.name for p in self.dir.iterdir()], ["mine"])


class FromTest(BundleCase):
    """`bundle --from`: the files were downloaded by other means, under their upstream names."""

    def setUp(self):
        super().setUp()
        self.src = self.tmp / "src"
        shutil.copytree(self.fx, self.src)
        (self.src / "base.tar").write_text("base image")
        subprocess.run(["git", "-C", str(self.repo), "bundle", "create", str(self.src / "bosun.bundle"), "--all"],
                       check=True, capture_output=True)

    def from_src(self, *args, **env):
        shutil.rmtree(self.dir, ignore_errors=True)
        self.log.unlink(missing_ok=True)
        (self.tmp / "log.urls").unlink(missing_ok=True)
        return self.box("bundle", str(self.dir), "--from", str(self.src), *args, **env)

    def refused(self, name, url, *args):
        done = self.from_src(*args)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn(name, done.stderr)
        self.assertIn(url, done.stderr)
        self.assertFalse((self.dir / "SHA256SUMS").exists())

    def urls(self):
        claude = "https://downloads.claude.ai/claude-code-releases"
        orca = "https://github.com/stablyai/orca/releases/download/v1.4.308"
        node = "https://nodejs.org/dist/v24.22.3"
        bd = "https://github.com/gastownhall/beads/releases/download/v1.4.0"
        gh = "https://github.com/cli/cli/releases/download/v2.107.0"
        return {"orca-server-linux-x64.tar.gz": f"{orca}/orca-server-linux-x64.tar.gz",
                "orca-server-sha256sums.txt": f"{orca}/orca-server-sha256sums.txt",
                "node-v24.22.3-linux-x64.tar.gz": f"{node}/node-v24.22.3-linux-x64.tar.gz",
                "SHASUMS256.txt": f"{node}/SHASUMS256.txt",
                "beads_1.4.0_linux_amd64.tar.gz": f"{bd}/beads_1.4.0_linux_amd64.tar.gz",
                "checksums.txt": f"{bd}/checksums.txt",
                "gh_2.107.0_linux_amd64.tar.gz": f"{gh}/gh_2.107.0_linux_amd64.tar.gz",
                "gh_2.107.0_checksums.txt": f"{gh}/gh_2.107.0_checksums.txt",
                "latest": f"{claude}/latest",
                "manifest.json": f"{claude}/9.9.9/manifest.json",
                "claude": f"{claude}/9.9.9/linux-x64/claude"}

    def test_a_complete_folder_gives_the_same_bundle_as_a_download(self):
        self.made()
        online = [(self.dir / n).read_text() for n in ("manifest.txt", "SHA256SUMS")]
        done = self.from_src()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([(self.dir / n).read_text() for n in ("manifest.txt", "SHA256SUMS")], online)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.tmp / "log.urls").exists())

    def test_a_missing_file_is_named_with_its_address(self):
        for name, url in self.urls().items():
            with self.subTest(name):
                good = (self.src / name).read_bytes()
                (self.src / name).unlink()
                self.refused(name, url)
                (self.src / name).write_bytes(good)

    def test_a_file_that_does_not_match_its_checksum_is_named_with_its_address(self):
        for name in ("orca-server-linux-x64.tar.gz", "node-v24.22.3-linux-x64.tar.gz",
                     "beads_1.4.0_linux_amd64.tar.gz", "gh_2.107.0_linux_amd64.tar.gz", "claude"):
            with self.subTest(name):
                good = (self.src / name).read_bytes()
                (self.src / name).write_bytes(good + b"x")
                self.refused(name, self.urls()[name])
                (self.src / name).write_bytes(good)

    def test_the_node_identity_check_runs_on_the_folder_too(self):
        tarball(self.src / "node-v24.22.3-linux-x64.tar.gz", {"node-v24.22.3-linux-x64/bin/node": b"other"})
        sums(self.src, "SHASUMS256.txt", "node-v24.22.3-linux-x64.tar.gz")
        self.refused("node-v24.22.3-linux-x64.tar.gz", self.urls()["node-v24.22.3-linux-x64.tar.gz"])

    def test_files_of_another_version_are_refused(self):
        claude = self.urls()["manifest.json"].replace("9.9.9", "9.9.8")
        self.refused("manifest.json", claude, "--claude-version", "9.9.8")
        url = self.urls()["orca-server-linux-x64.tar.gz"].replace("1.4.308", "1.4.309")
        self.refused("orca-server-linux-x64.tar.gz", url, "--orca-version", "1.4.309")

    def test_a_missing_bosun_bundle_says_how_to_make_one(self):
        (self.src / "bosun.bundle").unlink()
        self.refused("bosun.bundle", "git bundle create bosun.bundle")

    def test_without_a_base_tar_the_engine_makes_one(self):
        (self.src / "base.tar").unlink()
        done = self.from_src()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.calls("save")), 1)
        self.assertEqual(after(self.calls("build")[0], "--platform"), ["linux/amd64"])
        (self.bin / "docker").unlink()
        done = self.from_src()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("base-image none", (self.dir / "manifest.txt").read_text())
        self.assertIn("no base image", done.stdout)
        self.assertNotIn("up --offline <", done.stdout)

    def test_from_takes_no_other_bosun(self):
        done = self.from_src("--bosun-repo", str(self.repo))
        self.assertEqual(done.returncode, 2, done.stderr)

    def test_list_urls_names_what_a_download_fetches_and_runs_nothing(self):
        done = self.ok("bundle", "--list-urls")
        listed = dict(line.split() for line in done.stdout.splitlines() if not line.startswith("#"))
        expected = {n: u.replace("9.9.9", "<CLAUDE>") for n, u in self.urls().items()}
        self.assertEqual(listed, expected)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.tmp / "log.urls").exists())
        self.assertIn("bosun.bundle", done.stdout)

        pinned = self.ok("bundle", "--list-urls", "--claude-version", "9.9.9")
        self.assertIn("--from <that folder> --claude-version 9.9.9", pinned.stdout)
        listed = [line.split()[1] for line in pinned.stdout.splitlines() if not line.startswith("#")]
        self.made("--claude-version", "9.9.9", "--no-image")
        self.assertEqual(sorted(listed), sorted((self.tmp / "log.urls").read_text().splitlines()))

    def test_list_urls_repeats_the_bosun_ref(self):
        out = self.ok("bundle", "--list-urls", "--bosun-ref", "v9").stdout
        self.assertIn("--from <that folder> --bosun-ref v9", out)

    def test_list_urls_shows_custom_versions_and_the_bosun_repo_in_its_clone_hint(self):
        out = self.ok("bundle", "--list-urls", "--orca-version", "1.4.309", "--bd-version", "1.5.0",
                      "--gh-version", "2.108.0", "--claude-version", "9.9.9", "--bosun-ref", "v9",
                      "--bosun-repo", "https://git.example.invalid/bosun.git").stdout
        self.assertIn("--from <that folder> --orca-version 1.4.309 --bd-version 1.5.0 "
                      "--gh-version 2.108.0 --claude-version 9.9.9 --bosun-ref v9", out)
        self.assertIn("git clone https://git.example.invalid/bosun.git", out)
        self.assertIn("beads_1.5.0_linux_amd64.tar.gz", out)
        self.assertIn("gh_2.108.0_linux_amd64.tar.gz", out)
        self.assertIn("/9.9.9/linux-x64/claude", out)
        self.assertNotIn("24.22.3", out)

    def test_the_clone_hint_names_the_folder_whatever_the_repository_is_called(self):
        repo = "https://git.example.invalid/orchard.git"
        out = self.ok("bundle", "--list-urls", "--bosun-repo", repo).stdout
        self.assertIn(f"git clone {repo} bosun && git -C bosun bundle create", out)

    def test_list_urls_does_not_guess_the_node_of_another_orca(self):
        out = self.ok("bundle", "--list-urls", "--orca-version", "1.4.309").stdout
        self.assertIn("node-v<NODE>-linux-x64.tar.gz", out)
        self.assertNotIn("24.22.3", out)


class OfflineUpTest(BundleCase):
    def up(self, *args, **env):
        self.log.unlink(missing_ok=True)
        return self.box("up", "--offline", str(self.dir), "--bind", "192.0.2.10", *args, **env)

    def test_it_loads_the_base_and_builds_from_the_folder_without_a_network(self):
        self.made()
        done = self.up()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls("load"), [["load", "-i", f"{self.dir}/base.tar"]])
        (build,), (run,) = self.calls("build"), self.calls("run")
        self.assertEqual(after(build, "--network"), ["none"])
        self.assertEqual(after(build, "-f"), [f"{self.dir}/kit/Dockerfile.offline"])
        self.assertEqual(build[-1], str(self.dir))
        self.assertEqual(after(build, "--build-arg"), [
            "BOX_USER=box", "BOX_GROUP=box", "BOX_HOME=/home/box", "BOX_PROJECTS=/home/box/projects"])
        self.assertEqual(after(run, "-p"), ["192.0.2.10:6768:6768"])

    def test_a_custom_identity_reaches_the_offline_build_and_mount(self):
        self.made()
        done = self.up(BOX_USER="orchard", BOX_GROUP="team", BOX_HOME="/home/orchard")
        self.assertEqual(done.returncode, 0, done.stderr)
        (build,), (run,) = self.calls("build"), self.calls("run")
        self.assertEqual(after(build, "--build-arg"), [
            "BOX_USER=orchard", "BOX_GROUP=team", "BOX_HOME=/home/orchard",
            "BOX_PROJECTS=/home/orchard/projects"])
        self.assertEqual(after(run, "-v"), ["bosun-box-home:/home/orchard:Z"])

    def test_a_custom_port_bind_and_pairing_address_reach_an_offline_run(self):
        self.made()
        self.log.unlink(missing_ok=True)
        done = self.box("up", "--offline", str(self.dir), BOX_BIND="192.0.2.20",
                        BOX_PORT="7000", BOX_PAIRING_ADDRESS="box.example.invalid")
        self.assertEqual(done.returncode, 0, done.stderr)
        (build,), (run,) = self.calls("build"), self.calls("run")
        self.assertEqual(after(run, "-p"), ["192.0.2.20:7000:7000"])
        self.assertEqual(after(run, "-e"), ["BOX_PAIRING_ADDRESS=box.example.invalid"])
        image = after(build, "-t")[0]
        self.assertEqual(run[run.index(image) + 1:], [
            "box-serve", "--bind", "0.0.0.0", "--port", "7000",
            "--pairing-address", "box.example.invalid", "--refuse-public"])

    def test_a_changed_missing_or_unlisted_file_stops_before_the_engine(self):
        self.made()
        listing = (self.dir / "SHA256SUMS").read_text()

        def changed():
            (self.dir / "bosun.tar.gz").write_bytes(b"tampered")

        def unlisted():
            (self.dir / "SHA256SUMS").write_text(
                "".join(l for l in listing.splitlines(True) if not l.endswith("  claude\n")))

        def missing():
            (self.dir / "base.tar").unlink()

        saved = (self.dir / "bosun.tar.gz").read_bytes()
        for spoil in (changed, unlisted, missing):
            with self.subTest(spoil.__name__):
                spoil()
                done = self.up()
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(self.calls("load") + self.calls("build"), [])
                (self.dir / "bosun.tar.gz").write_bytes(saved)
                (self.dir / "SHA256SUMS").write_text(listing)

    def test_a_file_nobody_listed_stops_before_the_engine(self):
        self.made()
        for name in ("kit/extra.sh", "node-v0.0.0-linux-x64.tar.gz", ".hidden"):
            with self.subTest(name):
                (self.dir / name).write_text("added")
                done = self.up()
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(name, done.stderr)
                self.assertEqual(self.calls("load") + self.calls("build"), [])
                (self.dir / name).unlink()

    def test_it_names_the_certificates_it_will_trust(self):
        self.made()
        self.assertNotIn("certificate", self.up().stdout)
        (self.dir / "ca" / "extra.crt").write_text("pem")
        done = self.up()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("ca/extra.crt", done.stdout)

    def test_offline_takes_no_versions(self):
        for flag, value in (("--orca-version", "1.4.400"), ("--bd-version", "1.5.0"),
                            ("--gh-version", "2.108.0"), ("--claude-version", "9.9.9"),
                            ("--bosun-ref", "v1"), ("--bosun-repo", "https://git.example.invalid/bosun.git")):
            with self.subTest(flag):
                done = self.box("up", "--offline", str(self.tmp), "--bind", "192.0.2.10", flag, value)
                self.assertEqual(done.returncode, 2)
                self.assertIn(flag, done.stderr)


class NativeTest(BundleCase):
    engines = ()

    def native(self, *args, **env):
        return self.box("native", str(self.dir), *args, **env)

    def setUp(self):
        super().setUp()
        (self.tools / "python3").symlink_to(sys.executable)
        self.made("--no-image")
        self.local = self.home / ".local" / "bin"

    def test_it_installs_from_the_folder_and_writes_a_user_unit(self):
        done = self.native("--bind", "192.0.2.10")
        self.assertEqual(done.returncode, 0, done.stderr)
        for program in ("orca-server", "bosun", "bd", "gh", "claude", "node", "npm"):
            self.assertTrue((self.local / program).exists(), program)
        self.assertFalse((self.local / "orca-ide").exists())
        unit = (self.home / ".config" / "systemd" / "user" / "bosun-box.service").read_text()
        self.assertIn("/.local/share/bosun-box/kit/serve.sh --bind 192.0.2.10 --port 6768 "
                      "--pairing-address 192.0.2.10 --refuse-public", unit)
        self.assertIn("KillMode=process", unit)
        self.assertTrue((self.home / ".local" / "share" / "bosun-box" / "kit" / "serve.sh").exists())
        self.assertIn('orchestrator = "orca"', (self.home / ".config" / "bosun" / "config.toml").read_text())
        self.assertIn("enable-linger", done.stdout)
        self.assertEqual(self.native("--bind", "192.0.2.10").returncode, 0)  # again: an update

    def test_the_hosts_own_node_is_used_and_compared(self):
        self.fake("node", NODE.decode())
        done = self.native()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.local / "node").exists())
        self.assertIn("same binary", done.stdout)
        self.fake("node", "#!/bin/sh\necho v18.0.0\n")
        self.assertIn("v18.0.0", self.native().stdout)

    def test_a_custom_port_bind_and_pairing_address_reach_the_unit(self):
        done = self.native("--bind", "192.0.2.20", "--port", "7000",
                           "--pairing-address", "box.example.invalid")
        self.assertEqual(done.returncode, 0, done.stderr)
        unit = (self.home / ".config" / "systemd" / "user" / "bosun-box.service").read_text()
        self.assertIn("/.local/share/bosun-box/kit/serve.sh --bind 192.0.2.20 --port 7000 "
                      "--pairing-address box.example.invalid --refuse-public", unit)
        self.assertIn("port 7000", done.stdout)
        done = self.native(BOX_BIND="2001:db8::10", BOX_PORT="7001",
                           BOX_PAIRING_ADDRESS="box.example.invalid")
        self.assertEqual(done.returncode, 0, done.stderr)
        unit = (self.home / ".config" / "systemd" / "user" / "bosun-box.service").read_text()
        self.assertIn("/.local/share/bosun-box/kit/serve.sh --bind 2001:db8::10 --port 7001 "
                      "--pairing-address box.example.invalid --refuse-public", unit)
        self.assertIn("port 7001", done.stdout)

    def test_a_pairing_address_with_a_port_is_stored_for_a_forward(self):
        for address in ("127.0.0.1:35029", "[2001:db8::7]:35029", "box.example.invalid:7000"):
            with self.subTest(address):
                done = self.native("--bind", "192.0.2.10", "--pairing-address", address)
                self.assertEqual(done.returncode, 0, done.stderr)
                unit = (self.home / ".config" / "systemd" / "user" / "bosun-box.service").read_text()
                self.assertIn(f"--port 6768 --pairing-address {address} --refuse-public", unit)
                self.assertEqual("forwarded to this host's port 6768" in done.stderr, address.startswith("127."))
                self.assertNotIn("cannot dial", done.stderr)

    def test_a_loopback_pairing_address_without_a_port_is_called_out(self):
        for args in (("--bind", "127.0.0.1"), ("--bind", "192.0.2.10", "--pairing-address", "localhost")):
            with self.subTest(args):
                done = self.native(*args)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("cannot dial it", done.stderr)
                self.assertIn("--pairing-address HOST:PORT", done.stderr)
        self.assertNotIn("loopback", self.native("--bind", "192.0.2.10").stderr)

    def test_a_pairing_address_needs_the_unit_that_stores_it(self):
        done = self.native("--pairing-address", "127.0.0.1:35029")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("--bind", done.stderr)

    def test_an_invalid_port_or_address_is_refused_before_installing(self):
        for args, env, word in (
                (("--bind", "192.0.2.10"), {"BOX_PORT": "0"}, "port"),
                ((), {"BOX_BIND": "not-an-address"}, "bind"),
                (("--bind", "192.0.2.10"), {"BOX_PAIRING_ADDRESS": "bad host"}, "pairing"),
                (("--bind", "192.0.2.10", "--pairing-address", "box.example.invalid:0"), {}, "pairing"),
                (("--bind", "192.0.2.10", "--pairing-address", "[::1]"), {}, "pairing"),
                (("--bind", "192.0.2.10", "--pairing-address", "192.0.2.10:"), {}, "pairing"),
                (("--bind", "192.0.2.10", "--pairing-address", "[2001:db8::7]:"), {}, "pairing"),
                (("--bind", "192.0.2.10", "--pairing-address", "box.example.invalid:"), {}, "pairing")):
            with self.subTest(env=env):
                done = self.native(*args, **env)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn(word, done.stderr)
        self.assertFalse(self.local.exists())

    def test_your_own_files_are_kept(self):
        self.local.mkdir(parents=True)
        (self.local / "claude").write_text("mine")
        (self.home / ".config" / "bosun").mkdir(parents=True)
        (self.home / ".config" / "bosun" / "config.toml").write_text("mine")
        done = self.native()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.local / "claude").read_text(), "mine")
        self.assertEqual((self.home / ".config" / "bosun" / "config.toml").read_text(), "mine")

    def old_python(self):
        (self.tools / "python3").unlink()
        (self.tools / "python3").write_text("#!/bin/sh\nexit 1\n")
        (self.tools / "python3").chmod(0o755)
        self.fake("python3.11", "#!/bin/sh\nexit 0\n")

    def test_a_newer_python_is_linked_when_the_hosts_is_old(self):
        self.old_python()
        done = self.native()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(os.readlink(self.local / "python3"), str(self.bin / "python3.11"))
        self.assertEqual(self.native().returncode, 0)

    def test_your_own_python3_is_never_replaced(self):
        self.old_python()
        self.local.mkdir(parents=True)
        own = self.local / "python3"
        own.write_text("#!/bin/sh\nexit 1\n")
        own.chmod(0o755)
        done = self.native()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn(str(own), done.stderr)
        self.assertFalse(own.is_symlink())
        own.write_text("#!/bin/sh\nexit 0\n")
        self.assertEqual(self.native().returncode, 0)
        self.assertFalse(own.is_symlink())

    def test_a_changed_file_installs_nothing(self):
        (self.dir / "claude").write_bytes(b"tampered")
        self.assertNotEqual(self.native().returncode, 0)
        self.assertFalse(self.local.exists())

    def test_home_and_xdg_paths_match_the_installed_files_and_unit(self):
        custom_home = self.tmp / "custom-home"
        data = self.tmp / "data-home"
        config = self.tmp / "config-home"
        custom_home.mkdir()
        done = self.native("--bind", "192.0.2.10", HOME=str(custom_home),
                           XDG_DATA_HOME=str(data), XDG_CONFIG_HOME=str(config))
        self.assertEqual(done.returncode, 0, done.stderr)
        local = custom_home / ".local" / "bin"
        share = data / "bosun-box"
        for program in ("orca-server", "bosun", "bd", "gh", "claude", "node", "npm"):
            self.assertTrue((local / program).exists(), program)
        self.assertTrue((share / "kit" / "serve.sh").exists())
        self.assertIn('orchestrator = "orca"', (config / "bosun" / "config.toml").read_text())
        unit = (config / "systemd" / "user" / "bosun-box.service").read_text()
        self.assertIn(f"ExecStart={share}/kit/serve.sh --bind 192.0.2.10 --port 6768 "
                      "--pairing-address 192.0.2.10 --refuse-public", unit)
        self.assertIn(f"Environment=PATH={local}:/usr/local/bin:/usr/bin:/bin", unit)
        self.assertIn(f"EnvironmentFile=-{config}/bosun-box.env", unit)
        self.assertNotIn("%h/", unit)
        self.assertFalse((self.home / ".local").exists())
        self.assertFalse((self.home / ".config").exists())

    def test_relative_xdg_values_are_ignored(self):
        done = self.native("--bind", "192.0.2.10", XDG_DATA_HOME="relative/data",
                           XDG_CONFIG_HOME="relative/config")
        self.assertEqual(done.returncode, 0, done.stderr)
        share = self.home / ".local" / "share" / "bosun-box"
        self.assertTrue((share / "kit" / "serve.sh").exists())
        unit = (self.home / ".config" / "systemd" / "user" / "bosun-box.service").read_text()
        self.assertIn(f"ExecStart={share}/kit/serve.sh", unit)
        self.assertIn(f"EnvironmentFile=-{self.home}/.config/bosun-box.env", unit)

    def test_paths_with_spaces_and_percent_are_escaped_in_the_unit(self):
        home = self.tmp / "home dir"
        data = self.tmp / "data%dir"
        config = self.tmp / "config %dir"
        home.mkdir()
        done = self.native("--bind", "192.0.2.10", HOME=str(home),
                           XDG_DATA_HOME=str(data), XDG_CONFIG_HOME=str(config))
        self.assertEqual(done.returncode, 0, done.stderr)
        local = home / ".local" / "bin"
        share = data / "bosun-box"
        unit = (config / "systemd" / "user" / "bosun-box.service").read_text()

        def escaped(path):
            return str(path).replace("%", "%%").replace(" ", r"\x20")

        self.assertIn(f"ExecStart={escaped(share / 'kit' / 'serve.sh')} --bind 192.0.2.10 "
                      "--port 6768 --pairing-address 192.0.2.10 --refuse-public", unit)
        self.assertIn(f"Environment=PATH={escaped(local)}:/usr/local/bin:/usr/bin:/bin", unit)
        self.assertIn(f"EnvironmentFile=-{str(config).replace('%', '%%')}/bosun-box.env", unit)

    def test_resolved_paths_with_quotes_or_backslashes_are_refused(self):
        for variable in ("HOME", "XDG_DATA_HOME"):
            for bad in ('quote"dir', "apos'dir", r"back\slash"):
                with self.subTest(variable=variable, bad=bad):
                    path = self.tmp / variable.lower() / bad
                    path.mkdir(parents=True)
                    done = self.native("--bind", "192.0.2.10", **{variable: str(path)})
                    self.assertNotEqual(done.returncode, 0)
                    self.assertIn("quote or backslash", done.stderr)
                    self.assertFalse((path / ".local").exists())
                    self.assertFalse((self.home / ".local").exists())
                    self.assertEqual(list(self.tmp.rglob("bosun-box.service")), [])

    def test_root_is_refused_with_a_clear_message(self):
        real_id = shutil.which("id")
        self.fake("id", f'#!/bin/sh\nif [ "$1" = -u ]; then echo 0; exit 0; fi\nexec {real_id} "$@"\n')
        done = self.native("--bind", "192.0.2.10")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("root", done.stderr)
        self.assertFalse(self.local.exists())
        self.assertFalse((self.home / ".config").exists())

    def test_the_login_shell_path_is_checked_for_the_bin_dir(self):
        (self.home / ".bash_profile").write_text("export PATH=/usr/bin:/bin\n")
        done = self.native()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(str(self.local), done.stderr)
        self.assertIn("not on the login shell's PATH", done.stderr)
        (self.home / ".bash_profile").write_text(
            f'export PATH="{self.home}/.local/bin:/usr/bin:/bin"\n')
        done = self.native()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("not on the login shell's PATH", done.stderr + done.stdout)


class DefaultsTest(BundleCase):
    """Changing one default in versions.env reaches --list-urls, the online build and the manifest."""

    def changed_kit(self):
        kit = self.tmp / "kit"
        shutil.copytree(BOX, kit)
        changes = {"ORCA_VERSION": "1.4.400", "NODE_VERSION": "24.23.0", "BD_VERSION": "1.5.0",
                   "GH_VERSION": "2.108.0", "CLAUDE_VERSION": "9.9.9",
                   "BOSUN_REPO": "https://git.example.invalid/bosun.git"}
        lines = []
        for line in (kit / "versions.env").read_text().splitlines():
            if not line or line.startswith("#"):
                continue
            key, value = line.split("=", 1)
            lines.append(f"{key}={changes.get(key, value)}")
        (kit / "versions.env").write_text("\n".join(lines) + "\n")
        orca, node = changes["ORCA_VERSION"], changes["NODE_VERSION"]
        top = f"orca-server-{orca}-linux-x64"
        tarball(self.fx / "orca-server-linux-x64.tar.gz", {
            f"{top}/VERSION": f"orca {orca}\nnode {node}\n".encode(),
            f"{top}/bin/orca-ide": b"#!/bin/sh\necho orca\n",
            f"{top}/runtimes/node-{sha(NODE)}/bin/node": NODE})
        sums(self.fx, "orca-server-sha256sums.txt", "orca-server-linux-x64.tar.gz")
        tarball(self.fx / f"node-v{node}-linux-x64.tar.gz",
                {f"node-v{node}-linux-x64/bin/node": NODE,
                 f"node-v{node}-linux-x64/bin/npm": b"npm"})
        sums(self.fx, "SHASUMS256.txt", f"node-v{node}-linux-x64.tar.gz")
        tarball(self.fx / "beads_1.5.0_linux_amd64.tar.gz", {"bd": b"#!/bin/sh\necho bd\n"})
        sums(self.fx, "checksums.txt", "beads_1.5.0_linux_amd64.tar.gz")
        tarball(self.fx / "gh_2.108.0_linux_amd64.tar.gz",
                {"gh_2.108.0_linux_amd64/bin/gh": b"#!/bin/sh\necho gh\n"})
        sums(self.fx, "gh_2.108.0_checksums.txt", "gh_2.108.0_linux_amd64.tar.gz")
        return kit

    def run_kit(self, script, *args, **env):
        return run([str(self.tools / "bash"), str(script), *args], text=True,
                              capture_output=True, env={**self.env, **env},
                              stdin=subprocess.DEVNULL, timeout=TIMEOUT)

    def test_one_default_file_feeds_list_urls_build_args_and_manifest(self):
        kit = self.changed_kit()
        script = kit / "box"
        done = self.run_kit(script, "bundle", "--list-urls")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("v1.4.400/orca-server-linux-x64.tar.gz", done.stdout)
        self.assertIn("node-v24.23.0-linux-x64.tar.gz", done.stdout)
        self.assertIn("beads_1.5.0_linux_amd64.tar.gz", done.stdout)
        self.assertIn("gh_2.108.0_linux_amd64.tar.gz", done.stdout)
        self.assertIn("/9.9.9/linux-x64/claude", done.stdout)
        self.assertIn("git clone https://git.example.invalid/bosun.git", done.stdout)
        self.assertNotIn("--from <that folder> --bd-version", done.stdout)

        done = self.run_kit(script, "up", "--bind", "192.0.2.10")
        self.assertEqual(done.returncode, 0, done.stderr)
        (build,), = self.calls("build"),
        build_args = after(build, "--build-arg")
        for arg in ("ORCA_VERSION=1.4.400", "BD_VERSION=1.5.0", "GH_VERSION=2.108.0",
                    "CLAUDE_VERSION=9.9.9", "BOSUN_REPO=https://git.example.invalid/bosun.git"):
            self.assertIn(arg, build_args)

        out = self.tmp / "changed-bundle"
        done = self.run_kit(script, "bundle", str(out), "--bosun-repo", str(self.repo), "--no-image")
        self.assertEqual(done.returncode, 0, done.stderr)
        manifest = (out / "manifest.txt").read_text().splitlines()
        for line in ("orca 1.4.400", "node 24.23.0", "bd 1.5.0", "gh 2.108.0", "claude 9.9.9"):
            self.assertIn(line, manifest)


def unit_section(text, name):
    """The lines of one [section] of a unit file, comments left out."""
    body = text.split(f"[{name}]\n", 1)[1].split("\n[", 1)[0]
    return [line for line in body.splitlines() if line and not line.startswith("#")]


class TimerTest(BoxCase):
    engines = ("docker", "podman")

    def units(self):
        return self.home / ".config" / "systemd" / "user"

    def test_it_prints_the_units_for_the_configured_engine_and_name_and_writes_nothing(self):
        out = self.ok("--engine", "docker", "--name", "orchard", "timer").stdout
        self.assertIn(f"ExecStart={self.bin}/docker exec orchard timeout 1h bosun ratchet tick\n", out)
        self.assertIn("After=orchard.service", out)
        self.assertIn(f"# {self.units()}/orchard-ratchet-tick.service\n", out)
        self.assertIn(f"# {self.units()}/orchard-ratchet-tick.timer\n", out)
        self.assertNotIn("%h", out)
        self.assertFalse((self.home / ".config").exists())
        self.assertEqual(self.calls(), [])

    def test_install_writes_both_units_and_says_how_to_start_them(self):
        config = self.tmp / "config-home"
        done = self.ok("timer", "--install", XDG_CONFIG_HOME=str(config), BOX_NAME="demo", BOX_ENGINE="docker")
        units = config / "systemd" / "user"
        self.assertIn(f"ExecStart={self.bin}/docker exec demo ", (units / "demo-ratchet-tick.service").read_text())
        timer = (units / "demo-ratchet-tick.timer").read_text()
        contrib = (ROOT / "contrib" / "systemd" / "bosun-ratchet-tick.timer").read_text()
        for section in ("Timer", "Install"):
            self.assertEqual(unit_section(timer, section), unit_section(contrib, section))
        self.assertIn("systemctl --user daemon-reload && systemctl --user enable --now demo-ratchet-tick.timer",
                      done.stdout)
        self.assertIn("enable-linger", done.stdout)
        self.assertEqual(self.calls(), [])  # it starts nothing and needs no running box

    def test_as_root_the_units_are_the_systems(self):
        real_id = shutil.which("id")
        self.fake("id", f'#!/bin/sh\nif [ "$1" = -u ]; then echo 0; exit 0; fi\nexec {real_id} "$@"\n')
        done = self.ok("timer")
        self.assertIn("# /etc/systemd/system/bosun-box-ratchet-tick.service\n", done.stdout)
        self.assertIn("systemctl daemon-reload && systemctl enable --now bosun-box-ratchet-tick.timer", done.stderr)
        self.assertNotIn("--user", done.stderr)
        self.assertNotIn("enable-linger", done.stderr)

    def test_a_name_no_unit_can_carry_is_refused(self):
        for name in ("or chard", "a/b", "-x", "a%b"):
            with self.subTest(name):
                self.assertEqual(self.box("--name", name, "timer", "--install").returncode, 2)
        self.assertFalse((self.home / ".config").exists())

    def test_the_options_belong_to_timer(self):
        for args in (("status", "--install"), ("status", "--native"), ("timer", "--bind", "192.0.2.10")):
            with self.subTest(args):
                self.assertEqual(self.box(*args).returncode, 2)


class NativeTimerTest(BundleCase):
    engines = ()

    def native(self, **env):
        (self.tools / "python3").symlink_to(sys.executable)
        self.made("--no-image")
        done = self.box("native", str(self.dir), **env)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_it_runs_the_installed_bosun_with_the_box_units_path_and_environment(self):
        env = {"HOME": str(self.tmp / "home dir"), "XDG_DATA_HOME": str(self.tmp / "data%dir"),
               "XDG_CONFIG_HOME": str(self.tmp / "config-home"), "XDG_STATE_HOME": str(self.tmp / "state home")}
        Path(env["HOME"]).mkdir()
        self.native(**env)
        self.ok("--name", "orchard", "timer", "--native", "--install", **env)
        service = (Path(env["XDG_CONFIG_HOME"]) / "systemd" / "user" / "orchard-ratchet-tick.service").read_text()

        def escaped(path):
            return str(path).replace("%", "%%").replace(" ", r"\x20")

        share = Path(env["XDG_DATA_HOME"]) / "bosun-box"
        local = Path(env["HOME"]) / ".local" / "bin"
        self.assertTrue((share / "bosun" / "bin" / "bosun").exists())
        self.assertIn(f"ExecStart={escaped(share / 'bosun' / 'bin' / 'bosun')} ratchet tick\n", service)
        self.assertIn(f"Environment=PATH={escaped(local)}:/usr/local/bin:/usr/bin:/bin\n", service)
        self.assertIn(f"EnvironmentFile=-{env['XDG_CONFIG_HOME']}/bosun-box.env\n", service)
        for variable in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
            self.assertIn(f"Environment={variable}={escaped(env[variable])}\n", service)

    def test_default_paths_set_no_xdg_variable(self):
        self.native()
        out = self.ok("timer", "--native", XDG_STATE_HOME="relative/state").stdout
        self.assertIn(f"ExecStart={self.home}/.local/share/bosun-box/bosun/bin/bosun ratchet tick\n", out)
        self.assertNotIn("Environment=XDG_", out)

    def test_without_a_native_install_it_is_refused(self):
        done = self.box("timer", "--native", "--install")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("box native", done.stderr)
        self.assertFalse((self.home / ".config").exists())


class LoginShellTest(BoxCase):
    def test_a_login_shell_on_the_box_path_ends(self):
        # `box native` runs `bash -lc`: the host's /etc/profile then runs on this PATH. Fedora's PackageKit
        # command_not_found_handle calls gettext, and without gettext here that call recursed, forking without end.
        done = run([str(self.tools / "bash"), "-lc", "true"], env=self.env, stdin=subprocess.DEVNULL,
                   capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])


class ToolPathTest(unittest.TestCase):
    def test_a_wrapper_that_needs_the_next_binary_on_path_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            wrap, real = Path(tmp, "wrap"), Path(tmp, "real")
            wrap.mkdir()
            real.mkdir()
            guard = wrap / "rm"
            guard.write_text("#!/bin/sh\n# Stand-in for rm, first on PATH: runs the next rm on PATH.\n")
            guard.chmod(0o755)
            (real / "rm").write_bytes(b"\x7fELF")
            (real / "rm").chmod(0o755)
            self.assertEqual(tool_path("rm", f"{wrap}{os.pathsep}{real}"), str(real / "rm"))
            self.assertEqual(tool_path("rm", str(real)), str(real / "rm"))
            self.assertIsNone(tool_path("nope", str(real)))


class GuideTest(unittest.TestCase):
    def setUp(self):
        self.guide = (BOX / "README.md").read_text()

    def test_the_tick_timer_is_one_copyable_step_in_each_mode(self):
        guide = self.guide[self.guide.index("## The ratchet's tick timer"):]
        guide = guide[:guide.index("\n## ", 3)]
        for text in ("./box timer --install", "systemctl --user enable --now bosun-box-ratchet-tick.timer",
                     "kit/box timer --native --install"):
            self.assertIn(text, guide)
        ratchet = (ROOT / "docs" / "ratchet.md").read_text()
        self.assertIn("box timer --install", ratchet)

    def test_no_command_starts_a_server_that_would_print_a_pairing_link(self):
        lines = [l for l in self.guide.splitlines() if "--reclaim-stale-lock" in l]
        self.assertTrue(lines)
        for line in lines:
            self.assertNotIn("orca-ide serve", line)
            self.assertIn("--no-pairing --reclaim-stale-lock", line)

    def test_the_base_image_is_built_for_the_targets_architecture(self):
        for line in self.guide.splitlines():
            if " build " in line and "Dockerfile.base" in line:
                self.assertIn("--platform linux/amd64", line)

    def test_the_folder_is_checked_before_anything_in_it_runs(self):
        check = "(cd ~/box-bundle && sha256sum -c SHA256SUMS)"
        air = self.guide[self.guide.index("## Air-gapped"):]
        self.assertLess(air.index(check), air.index("kit/box up --offline"))
        self.assertIn("(cd new-bundle && sha256sum -c SHA256SUMS)", air)

    def test_the_bundle_needs_no_file_outside_itself_to_follow_the_guide(self):
        self.assertNotIn("](../README.md#a-first-lane)", self.guide[self.guide.index("## Air-gapped"):])

    def test_the_browser_pairing_guide_says_how_to_keep_and_revoke_a_pairing(self):
        safe = self.guide[self.guide.index("### Keep browser pairings safe"):]
        safe = safe[:safe.index("\n### ")]
        for text in ("--grant-desktop-control", "plain http", "pair revoke <id>", "--refuse-public"):
            self.assertIn(text, safe)
        for path in (ROOT / "adapters" / "orca" / "README.md", ROOT / "docs" / "how-it-works.md"):
            self.assertIn("box/README.md#keep-browser-pairings-safe", path.read_text())

    def test_the_report_and_pitfall_lists(self):
        unsent = self.guide[self.guide.index("**Do not send**"):self.guide.index("## Pitfalls")]
        self.assertIn("bosun-box.env", unsent)
        pitfalls = self.guide[self.guide.index("## Pitfalls"):self.guide.index("## Upgrade")]
        self.assertIn('gates = ["clean-checkout", "lane-cap"]', pitfalls)
        self.assertIn('hooks = ["ledger"]', pitfalls)

    def test_the_firewall_manual_unit_and_offline_requirement_use_placeholders(self):
        firewall = self.guide[self.guide.index("## The firewall"):self.guide.index("## Keep it running")]
        self.assertNotIn("6768", firewall)
        self.assertIn("<port>", firewall)
        manual = self.guide[self.guide.index("## Without a container"):self.guide.index("## Air-gapped")]
        self.assertNotIn("192.0.2.10", manual)
        self.assertNotIn("6768", manual)
        self.assertIn("--bind <bind-address> --port <port> --pairing-address <pairing-address>", manual)
        air = self.guide[self.guide.index("## Air-gapped"):]
        requirement = next(l for l in air.splitlines() if l.startswith("| A route from your desktop"))
        self.assertNotIn("6768", requirement)
        self.assertNotIn("192.0.2.10", requirement)
        for name in ("BOX_PORT", "BOX_BIND", "BOX_PAIRING_ADDRESS"):
            self.assertIn(name, self.guide)

    def test_the_manual_native_section_uses_placeholders_and_the_bundled_layout(self):
        manual = self.guide[self.guide.index("## Without a container"):self.guide.index("## Air-gapped")]
        for fixed in ("useradd box", "ssh box@", "~/bosun", "~/orca-server", "%h/"):
            self.assertNotIn(fixed, manual)
        for text in ("<user>", "<host>", "<data-dir>/kit/serve.sh", "<data-dir>/bosun",
                     "<bin-dir>", "<config-dir>/systemd/user/bosun-box.service",
                     "EnvironmentFile=-<config-dir>/bosun-box.env",
                     "Environment=PATH=<bin-dir>:/usr/local/bin:/usr/bin:/bin"):
            self.assertIn(text, manual)
        air = self.guide[self.guide.index("### Without a container, air-gapped"):]
        for word in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "refuses root", "login shell's PATH"):
            self.assertIn(word, air)
        self.assertNotIn("~/.local/share/bosun-box", air)
        self.assertNotIn("~/.config/bosun-box.env", air)
        self.assertIn("systemd does not expand", manual)
        for path in ("/home/demo/.local/bin", "/home/demo/.local/share/bosun-box", "/home/demo/.config"):
            self.assertIn(path, manual)


class DefaultsPinTest(unittest.TestCase):
    def test_versions_env_is_the_only_place_with_default_pins(self):
        defaults = dict(line.split("=", 1) for line in (BOX / "versions.env").read_text().splitlines()
                        if line and not line.startswith("#"))
        self.assertEqual(defaults, {
            "ORCA_VERSION": "1.4.308", "NODE_VERSION": "24.22.3", "BD_VERSION": "1.4.0",
            "GH_VERSION": "2.107.0", "CLAUDE_VERSION": "latest", "BOSUN_REF": "main",
            "BOSUN_REPO": "https://github.com/osterbergsimon/bosun.git"})
        for name in ("box", "offline.sh", "Dockerfile", "Dockerfile.offline", "README.md"):
            text = (BOX / name).read_text()
            for pin in (value for value in defaults.values() if re.fullmatch(r"[0-9.]+", value)):
                self.assertNotIn(pin, text, f"{name} repeats {pin}")
            self.assertNotIn("claude_version=latest", text, name)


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
        self.assertIn('sha256sum -c --ignore-missing "gh_${GH_VERSION}_checksums.txt"', text)
        self.assertIn("https://downloads.claude.ai/claude-code-releases/$claude", text)
        self.assertIn("DISABLE_AUTOUPDATER=1", text)
        # It would turn off Remote Control, among other things; an online box needs only the line above.
        self.assertNotIn("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", text)
        self.assertIn("BOX_IMAGE_CLAUDE=/usr/local/bin/claude", text)
        self.assertNotIn("cli.github.com/packages", text)
        self.assertNotIn("claude.ai/install.sh", text)
        for arg in ("ARG ORCA_VERSION\n", "ARG BD_VERSION\n", "ARG GH_VERSION\n",
                    "ARG CLAUDE_VERSION\n", "ARG BOSUN_REPO\n", "ARG BOSUN_REF\n"):
            self.assertIn(arg, text)
        self.assertNotIn("ARG ORCA_VERSION=", text)
        self.assertNotIn("ARG BD_VERSION=", text)
        self.assertIn("ln -s /opt/orca-server/bin/orca-ide /usr/local/bin/orca-server", text)
        self.assertNotIn("/usr/local/bin/orca-ide", text)
        self.assertIn("\nUSER ${BOX_USER}\n", text)
        for arg in ("ARG BOX_USER=box", "ARG BOX_GROUP=box", "ARG BOX_HOME=/home/box",
                    "ARG BOX_PROJECTS=/home/box/projects", "WORKDIR ${BOX_HOME}",
                    "PATH=${BOX_HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin",
                    "COPY --chown=${BOX_USER}:${BOX_GROUP}"):
            self.assertIn(arg, text)

    def test_the_offline_image_takes_the_same_identity_build_args(self):
        offline = (BOX / "Dockerfile.offline").read_text()
        self.assertIn("ln -s /opt/orca-server/bin/orca-ide /usr/local/bin/orca-server", offline)
        self.assertNotIn("/usr/local/bin/orca-ide", offline)
        self.assertIn("BOX_IMAGE_CLAUDE=/usr/local/bin/claude", offline)
        for arg in ("ARG BOX_USER=box", "ARG BOX_GROUP=box", "ARG BOX_HOME=/home/box",
                    "ARG BOX_PROJECTS=/home/box/projects", "USER ${BOX_USER}", "WORKDIR ${BOX_HOME}",
                    "PATH=${BOX_HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin",
                    "COPY --chown=${BOX_USER}:${BOX_GROUP}"):
            self.assertIn(arg, offline)

    def test_gh_stays_at_the_path_a_kept_volumes_git_config_names(self):
        # `gh auth setup-git` wrote `/usr/bin/gh` (older online image) or `/usr/local/bin/gh`
        # (older bundle image) into ~/.gitconfig, and either volume may move to either image.
        for name in ("Dockerfile", "Dockerfile.offline"):
            self.assertIn("ln -s /usr/local/bin/gh /usr/bin/gh", (BOX / name).read_text(), name)

    def test_the_offline_image_fetches_nothing_and_has_the_online_packages(self):
        offline = (BOX / "Dockerfile.offline").read_text()
        for word in ("curl ", "apt-get", "http://", "https://", "git fetch", "ADD "):
            self.assertNotIn(word, offline)
        online, base = (BOX / "Dockerfile").read_text(), (BOX / "Dockerfile.base").read_text()
        packages = "ca-certificates curl git python3 tmux procps less openssh-client"
        self.assertIn(packages, online)
        self.assertIn(packages, base)


FAKE_IDENTITY_TOOL = """#!/bin/sh
name=${0##*/}
case "$name" in
  getent)
    case "$1" in
      group) [ "${FAKE_HAS_GROUP:-}" = 1 ] && [ "$2" = "$FAKE_GROUP_STORED" ] ;;
      passwd)
        [ "${FAKE_HAS_USER:-}" = 1 ] && [ "$2" = "$FAKE_USER_STORED" ] || exit 2
        printf '%s:x:1000:1000::%s:/bin/bash\\n' "$2" "$FAKE_HOME_STORED" ;;
      *) exit 2 ;;
    esac ;;
  id)
    [ "${FAKE_HAS_USER:-}" = 1 ] && [ "$2" = "$FAKE_USER_STORED" ] || exit 2
    case "$1" in
      -u) ;;
      -gn) printf '%s\\n' "$FAKE_PRIMARY_GROUP" ;;
      *) exit 2 ;;
    esac ;;
  cut)
    exec REAL_CUT "$@" ;;
  *)
    printf '%s %s\\n' "$name" "$*" >> "$FAKE_LOG" ;;
esac
"""


def identity_run(text):
    """The Dockerfile RUN shell script that creates or checks the box user and group."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("RUN set -eu; \\"):
            parts, j = [], i
            while True:
                parts.append(lines[j].removesuffix("\\"))
                if not lines[j].endswith("\\"):
                    break
                j += 1
            script = "\n".join(parts)
            return script.removeprefix("RUN ")
    raise AssertionError("no user setup RUN in Dockerfile")


class IdentityBuildTest(unittest.TestCase):
    """Run the Dockerfiles' user setup against a fake base image account database."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        cut = shutil.which("cut")
        tool = FAKE_IDENTITY_TOOL.replace("REAL_CUT", cut)
        for name in ("getent", "id", "groupadd", "useradd", "mkdir", "chown", "cut"):
            path = self.bin / name
            path.write_text(tool)
            path.chmod(0o755)
        self.log = self.tmp / "log"

    def run_script(self, text, **env):
        base = {"PATH": str(self.bin), "FAKE_LOG": str(self.log), "FAKE_HAS_GROUP": "0",
                "FAKE_HAS_USER": "0", "FAKE_GROUP_STORED": "", "FAKE_USER_STORED": "",
                "FAKE_HOME_STORED": "", "FAKE_PRIMARY_GROUP": "", "BOX_USER": "orchard",
                "BOX_GROUP": "team", "BOX_HOME": "/home/orchard",
                "BOX_PROJECTS": "/home/orchard/projects"}
        base.update(env)
        self.log.unlink(missing_ok=True)
        done = run([shutil.which("bash"), "-c", identity_run(text)], env=base,
                              capture_output=True, text=True, timeout=TIMEOUT)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return done, calls

    def test_new_user_and_group_are_created_with_the_build_args(self):
        for name in ("Dockerfile", "Dockerfile.offline"):
            with self.subTest(name):
                done, calls = self.run_script((BOX / name).read_text())
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("groupadd team", calls)
                self.assertIn("useradd -m -d /home/orchard -s /bin/bash -g team orchard", calls)
                self.assertIn("mkdir -p /home/orchard /home/orchard/projects", calls)
                self.assertIn("chown orchard:team /home/orchard /home/orchard/projects", calls)

    def test_an_existing_group_is_reused(self):
        for name in ("Dockerfile", "Dockerfile.offline"):
            with self.subTest(name):
                done, calls = self.run_script((BOX / name).read_text(), FAKE_HAS_GROUP="1",
                                              FAKE_GROUP_STORED="team")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertFalse(any(c.startswith("groupadd ") for c in calls))
                self.assertTrue(any(c.startswith("useradd ") for c in calls))

    def test_an_existing_user_with_matching_home_and_group_is_reused(self):
        for name in ("Dockerfile", "Dockerfile.offline"):
            with self.subTest(name):
                done, calls = self.run_script(
                    (BOX / name).read_text(), FAKE_HAS_GROUP="1", FAKE_GROUP_STORED="team",
                    FAKE_HAS_USER="1", FAKE_USER_STORED="orchard", FAKE_HOME_STORED="/home/orchard",
                    FAKE_PRIMARY_GROUP="team")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertFalse(any(c.startswith(("groupadd ", "useradd ")) for c in calls))
                self.assertIn("chown orchard:team /home/orchard /home/orchard/projects", calls)

    def test_an_existing_user_with_a_different_home_or_group_is_refused_clearly(self):
        for name in ("Dockerfile", "Dockerfile.offline"):
            for env, variable in (({"FAKE_HOME_STORED": "/old/home"}, "BOX_HOME=/old/home"),
                                  ({"FAKE_HOME_STORED": "/home/orchard",
                                    "FAKE_PRIMARY_GROUP": "other"}, "BOX_GROUP=other")):
                with self.subTest(dockerfile=name, variable=variable):
                    base = {"FAKE_HAS_GROUP": "1", "FAKE_GROUP_STORED": "team",
                            "FAKE_HAS_USER": "1", "FAKE_USER_STORED": "orchard"}
                    done, calls = self.run_script((BOX / name).read_text(), **base, **env)
                    self.assertNotEqual(done.returncode, 0)
                    self.assertIn(variable, done.stderr)
                    self.assertFalse(any(c.startswith("useradd ") for c in calls))


if __name__ == "__main__":
    unittest.main()
