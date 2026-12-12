"""The Herdr render recipe and check-fixture.sh start Herdr from a clean environment.

A lane's shell carries HC_* and HERDR_* variables that point at the owner's core and window (hc follows
HC_SOCKET). These tests run the README recipe and check-fixture.sh with fake Xvfb, herdr-app and hc that
record the environment they were started with, from a shell full of such variables, and check none got
through. Nothing real is started.
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HERDR = ROOT / "adapters" / "herdr"

# What a lane's shell may carry: the owner's core, window and session.
LEAKS = {
    "HC_SOCKET": "/run/user/1000/herdr-core/default.sock",
    "HC_SESSION": "default",
    "HC_TERMINAL_SOCKET": "/run/user/1000/herdr-core/default.sock",
    "HC_TERMINAL_ID": "t5",
    "HC_SCOPE": "1-abc",
    "HERDR_API": "/home/someone/.config/herdr-app/herdr-app.sock",
    "HERDR_CORE_DIRS": "/home/someone/.local/bin",
    "HERDR_APP_ID": "owner",
    "WAYLAND_DISPLAY": "wayland-0",
    "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
    "XDG_RUNTIME_DIR": "/run/user/1000",
}


def recipe():
    readme = (HERDR / "README.md").read_text()
    part = readme[readme.index("**A real window:**"):]
    return re.search(r"```sh\n(.*?)```", part, re.S).group(1)


def fake(bindir, name, log, body):
    p = bindir / name
    p.write_text(f'#!/bin/sh\nenv > "{log}/{name}.$$"\n{body}\n')
    p.chmod(0o755)


def recorded(log):
    out = {}
    for f in sorted(log.iterdir()):
        env = dict(l.split("=", 1) for l in f.read_text().splitlines() if "=" in l)
        out.setdefault(f.name.split(".")[0], []).append(env)
    return out


class Sandbox:
    def __enter__(self):
        self.dir = Path(tempfile.mkdtemp())
        self.bin, self.log = self.dir / "bin", self.dir / "log"
        self.bin.mkdir()
        self.log.mkdir()
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.dir, ignore_errors=True)

    def env(self):
        return {**os.environ, **LEAKS, "PATH": f"{self.bin}:{os.environ['PATH']}"}


class CleanEnvironmentTest(unittest.TestCase):
    def assert_clean(self, env, who):
        leaked = sorted(k for k in env if (k.startswith(("HC_", "HERDR_")) and k != "HERDR_APP_HOME")
                        or k in ("WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS"))
        self.assertEqual(leaked, [], f"{who} was started with {leaked}")
        self.assertNotEqual(env.get("HOME"), os.environ.get("HOME"), f"{who} got the caller's HOME")
        self.assertNotEqual(env.get("XDG_RUNTIME_DIR"), LEAKS["XDG_RUNTIME_DIR"], f"{who} got the caller's runtime dir")

    def test_render_recipe_starts_herdr_from_a_clean_environment(self):
        with Sandbox() as sb:
            work = sb.dir / "work"
            (work / "adapters/herdr/mods/bosun-sidebar").mkdir(parents=True)
            (work / "adapters/herdr/layouts").mkdir(parents=True)
            (work / "adapters/herdr/layouts/bosun.json").write_text("{}")
            fake(sb.bin, "Xvfb", sb.log, "echo 99 >&3\nexec sleep 30")
            # the window saves its pid: the recipe's `kill $app` must stop it, not a shell around it
            fake(sb.bin, "herdr-app", sb.log, f'[ $# -eq 0 ] && {{ echo $$ > "{sb.dir}/window.pid"; exec sleep 30; }}\nexit 0')
            fake(sb.bin, "hc", sb.log, "exit 0")
            # as a script file: there a shell function started with `&` is not exec'd, so `$!` is a shell
            (sb.dir / "recipe.sh").write_text(recipe())
            r = subprocess.run(["sh", str(sb.dir / "recipe.sh")], cwd=work, env=sb.env(),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            window = int((sb.dir / "window.pid").read_text())
            try:
                os.kill(window, 15)
                alive = True
            except ProcessLookupError:
                alive = False
            self.assertFalse(alive, "kill $app did not stop the window")
            seen = recorded(sb.log)
            self.assertIn("herdr-app", seen)
            self.assertIn("hc", seen)
            for who in ("herdr-app", "hc"):
                for env in seen[who]:
                    self.assert_clean(env, who)
                    self.assertEqual(env.get("DISPLAY"), ":99", f"{who} is not on the virtual display")

    def test_check_fixture_starts_herdr_app_from_a_clean_environment(self):
        with Sandbox() as sb:
            fake(sb.bin, "herdr-app", sb.log, "exit 1")
            subprocess.run(["sh", str(HERDR / "tests" / "check-fixture.sh")], env=sb.env(),
                           capture_output=True, text=True, timeout=60)
            seen = recorded(sb.log)
            self.assertIn("herdr-app", seen)
            for env in seen["herdr-app"]:
                self.assert_clean(env, "herdr-app")


if __name__ == "__main__":
    unittest.main()
