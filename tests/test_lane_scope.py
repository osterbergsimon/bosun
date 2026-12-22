"""The lane-scope extension (extensions/lane-scope): a Wrapper that runs a lane in its own systemd slice.

Every test puts a fake `systemd-run` and `systemctl` on PATH; the real ones are never reached."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from support import TESTS

import bosun_clifake
from bosun import pipeline
from bosun.errors import PortError
from bosun.model import AgentStatus, LaneRequest, LaunchSpec, Workspace
from bosun.ports import Wrapper
from test_cli import CliCase

EXT = TESTS.parent / "extensions" / "lane-scope"
sys.path.insert(0, str(EXT))

import bosun_lane_scope  # noqa: E402

# Both log their arguments to one file. A file beside them named `no-bus`, `old`, `no-scope` or `stuck` makes
# them act so. Like the real one with --scope, systemd-run becomes the command after `--`.
FAKE = """#!{python}
import json, os, sys
from pathlib import Path
here, name, args = Path(__file__).parent, Path(__file__).name, sys.argv[1:]
with open(here / "calls", "a") as f:
    f.write(json.dumps([name, *args]) + "\\n")
is_ = lambda what: (here / what).exists()
if name == "systemd-run" and is_("old") and "--expand-environment=no" in args:
    sys.exit("unrecognized option '--expand-environment=no'")
if "--version" in args:
    sys.exit()
if is_("no-bus"):
    sys.exit("Failed to connect to user scope bus")
if name == "systemctl":
    sys.exit("Job canceled" if is_("stuck") and "stop" in args else 0)
if is_("no-scope"):
    sys.exit("Failed to start transient scope unit")
cmd = args[args.index("--") + 1:]
os.execvp(cmd[0], cmd)
"""


def fake_systemd(folder):
    for name in ("systemd-run", "systemctl"):
        (folder / name).write_text(FAKE.format(python=sys.executable))
        (folder / name).chmod(0o755)


def calls(folder):
    log = folder / "calls"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def option(argv, name):
    """The value of `--name=value` in argv."""
    return next(a.partition("=")[2] for a in argv if a.startswith(f"--{name}="))


class WrapperTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bosun-scope-")
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name)
        for name in ("env", "true"):
            (self.bin / name).symlink_to(shutil.which(name))
        fake_systemd(self.bin)
        patcher = mock.patch.dict(os.environ, {"PATH": str(self.bin), "XDG_RUNTIME_DIR": "/run/user/7"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.spec = LaunchSpec(argv=("agent", "--say", "$HOME ${x}"), cwd=self.bin, name="abc-1",
                               env={"K": "v"}, task="go")

    def wrap(self, lane="abc-1", project="orchard", machine=None):
        """(the wrapped spec, the wrapper, what it said)."""
        wrapper = bosun_lane_scope.LaneScope(project)
        request = LaneRequest(project=project, issue="orchard-abc.1", role="builder", tier="standard", lane_id=lane,
                              machine=machine)
        ws = Workspace(path=self.bin, branch="b", base="main", machine=machine)
        spec = replace(self.spec, machine=machine)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            wrapper.prepare(request, ws)
            spec = wrapper.wrap(spec, request, ws)
        return spec, wrapper, err.getvalue()

    def assertUnchanged(self, why, **kwargs):
        spec, _, said = self.wrap(**kwargs)
        self.assertEqual(spec.argv, self.spec.argv)
        self.assertEqual(said.count("bosun: warning: lane-scope: no scope for lane abc-1 "), 1, said)
        self.assertEqual(said.count("\n"), 1, said)
        self.assertIn(why, said)

    def test_it_is_a_wrapper(self):
        self.assertIsInstance(bosun_lane_scope.LaneScope("orchard"), Wrapper)

    def test_the_agent_starts_in_a_scope_in_the_lanes_slice(self):
        spec, _, said = self.wrap()
        cut = spec.argv.index("--")
        head = spec.argv[:cut]
        self.assertEqual(spec.argv[cut + 1:], self.spec.argv)
        # nothing but argv changes: env would be refused on a persona template launch
        self.assertEqual(replace(spec, argv=self.spec.argv), self.spec)
        self.assertEqual(head[:3], ("env", "XDG_RUNTIME_DIR=/run/user/7", "systemd-run"))
        for flag in ("--user", "--scope", "--collect", "--quiet", "--expand-environment=no", "OOMPolicy=continue"):
            self.assertIn(flag, head)
        self.assertEqual(option(head, "unit"), "bosun-orchard-abc:1.scope")
        self.assertEqual(option(head, "slice"), "bosun-orchard-abc:1.slice")
        self.assertFalse([a for a in head if a.startswith(("Memory", "CPU"))])
        self.assertEqual(said, "")

    def test_an_older_systemd_is_not_given_the_options_it_lacks(self):
        (self.bin / "old").touch()
        spec, _, said = self.wrap()
        self.assertIn("systemd-run", spec.argv)
        self.assertNotIn("--expand-environment=no", spec.argv)
        self.assertNotIn("OOMPolicy=continue", spec.argv)
        self.assertEqual(said, "")

    def test_no_lanes_slice_holds_another_lanes(self):
        # systemd reads `-` in a slice's name as nesting: a-b.slice lies in a.slice and stops with it
        names = [("orchard", "8dc"), ("orchard", "8dc-2"), ("orchard-8dc", "2"), ("orchard", "8dc.2"),
                 ("orchard", "8dc_2")]
        slices = [option(self.wrap(lane, project)[0].argv, "slice").removesuffix(".slice")
                  for project, lane in names]
        self.assertEqual(len(set(slices)), len(names))
        for one in slices:
            self.assertFalse([s for s in slices if s.startswith(one + "-")], one)

    def test_what_an_earlier_run_left_is_stopped_before_the_same_name_is_used_again(self):
        first, second = self.wrap()[0], self.wrap()[0]
        self.assertEqual(first.argv, second.argv)
        names = [c[0] + ("-probe" if any("probe" in a for a in c) else "") for c in calls(self.bin)
                 if "--version" not in c]
        self.assertEqual(names, ["systemctl", "systemd-run-probe"] * 2)

    def test_teardown_stops_the_slice(self):
        spec, _, _ = self.wrap()
        (self.bin / "calls").unlink()
        bosun_lane_scope.LaneScope("orchard").teardown("abc-1")  # a close is another process than the open
        self.assertEqual(calls(self.bin), [["systemctl", "--user", "stop", option(spec.argv, "slice")]])

    def test_a_slice_that_does_not_stop_is_an_error(self):
        (self.bin / "stuck").touch()
        with self.assertRaisesRegex(PortError, "bosun-orchard-abc:1.slice.*Job canceled"):
            bosun_lane_scope.LaneScope("orchard").teardown("abc-1")

    def test_a_stop_that_hangs_is_an_error(self):
        with mock.patch.object(bosun_lane_scope.subprocess, "run",
                               side_effect=[subprocess.TimeoutExpired("systemctl", 1),
                                            subprocess.CompletedProcess([], 0, "", "")]):
            with self.assertRaisesRegex(PortError, "bosun-orchard-abc:1.slice"):
                bosun_lane_scope.LaneScope("orchard").teardown("abc-1")

    def test_no_user_manager_leaves_the_launch_unchanged(self):
        (self.bin / "no-bus").touch()
        self.assertUnchanged("Failed to connect to user scope bus")

    def test_no_systemd_leaves_the_launch_unchanged(self):
        for name in ("systemd-run", "systemctl"):
            (self.bin / name).unlink()
        self.assertUnchanged("systemctl")

    def test_a_scope_that_cannot_start_leaves_the_launch_unchanged(self):
        (self.bin / "no-scope").touch()
        self.assertUnchanged("Failed to start transient scope unit")

    def test_an_earlier_run_that_does_not_stop_leaves_the_launch_unchanged(self):
        (self.bin / "stuck").touch()
        self.assertUnchanged("Job canceled")

    def test_a_lane_on_another_machine_is_left_alone(self):
        self.assertUnchanged("it runs on box1", machine="box1")
        self.assertEqual(calls(self.bin), [])

    def test_teardown_without_a_user_manager_says_so_once_and_does_not_fail(self):
        (self.bin / "no-bus").touch()
        _, wrapper, _ = self.wrap()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            wrapper.teardown("abc-1")  # the unwind of the open that already said it
            self.assertEqual(err.getvalue(), "")
            bosun_lane_scope.LaneScope("orchard").teardown("abc-1")
        self.assertEqual(err.getvalue().count("bosun: warning: lane-scope: no scope for lane abc-1 "), 1)


class LaneTest(CliCase):
    """Through the CLI, on the headless orchestrator."""

    SLICE = "bosun-orchard-abc:1.slice"

    def setUp(self):
        super().setUp()
        cfg = self.tmp / "config" / "bosun" / "config.toml"
        cfg.write_text('wrappers = ["lane-scope"]\n' + cfg.read_text().replace(
            "[extensions]", f'[extensions]\nlane-scope = {{ module = "bosun_lane_scope", path = "{EXT}" }}'))
        fake_systemd(self.fakebin)
        self.init_project()

    def open_lane(self):
        return self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder")

    def stops(self):
        return calls(self.fakebin).count(["systemctl", "--user", "stop", self.SLICE])

    def launched(self):
        return [spec.argv for spec in bosun_clifake.ORCH._specs.values()]

    def test_open_restart_and_close(self):
        rc, _, err = self.open_lane()
        self.assertEqual((rc, "lane-scope" in err), (0, False), err)
        self.assertEqual(option(self.launched()[0], "slice"), self.SLICE)
        address = bosun_clifake.ORCH.list()[0].handle.address
        bosun_clifake.ORCH._status[address] = AgentStatus.EXITED
        self.ok("lane", "restart", "abc-1")
        first, second = self.launched()
        self.assertEqual(option(first, "unit"), option(second, "unit"))
        before = self.stops()
        self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertEqual(self.stops(), before + 1)

    def test_a_restart_that_was_taken_over_does_not_stop_the_newer_agents_slice(self):
        self.open_lane()
        orch = bosun_clifake.ORCH
        orch._status[orch.list()[0].handle.address] = AgentStatus.EXITED
        spawn, newer = orch.spawn, []

        def slow(spec):  # this restart outlives its claim, and another one takes it over
            if not newer:
                newer.append(None)
                with mock.patch.object(pipeline, "RESTART_CLAIM", 0):
                    newer[0] = self.run_cli("lane", "restart", "abc-1")
                (self.fakebin / "calls").unlink()
            return spawn(spec)

        with mock.patch.object(orch, "spawn", side_effect=slow):
            rc, _, err = self.run_cli("lane", "restart", "abc-1")
        self.assertEqual(newer[0][0], 0, newer[0])
        self.assertNotEqual(rc, 0)
        self.assertIn("restarted it meanwhile", err)
        self.assertEqual(self.stops(), 0)

    def test_a_failed_open_stops_the_slice(self):
        with mock.patch.object(bosun_clifake.ORCH, "spawn", side_effect=PortError("no terminal")):
            rc, _, err = self.open_lane()
        self.assertNotEqual(rc, 0)
        self.assertIn("no terminal", err)
        self.assertEqual(calls(self.fakebin)[-1], ["systemctl", "--user", "stop", self.SLICE])

    def test_without_a_user_manager_the_lane_opens(self):
        (self.fakebin / "no-bus").touch()
        rc, _, err = self.open_lane()
        self.assertEqual(rc, 0, err)
        self.assertEqual(err.count("lane-scope"), 1, err)
        self.assertNotIn("systemd-run", self.launched()[0])


if __name__ == "__main__":
    unittest.main()
