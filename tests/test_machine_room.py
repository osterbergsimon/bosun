"""The machine-room extension (extensions/machine-room): a Gate on the machine's available memory.

Every meminfo and settings file here is a temporary one; the machine's own are never read."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import TESTS

import bosun_clifake
from bosun.cli import core
from bosun.config import ConfigError
from bosun.model import Decision, LaneRequest
from bosun.ports import Gate
from bosun.registry import Registry
from test_cli import CliCase, git

EXT = TESTS.parent / "extensions" / "machine-room"
sys.path.insert(0, str(EXT))

import bosun_machine_room  # noqa: E402

GIB = 1024 * 1024  # in the kB that meminfo counts


def meminfo(path, available_gib):
    path.write_text(f"MemTotal:       {64 * GIB} kB\nMemFree:        {1 * GIB} kB\n"
                    f"MemAvailable:   {int(available_gib * GIB)} kB\n")


def request(role="builder"):
    return LaneRequest(project="orchard", issue="orchard-abc.1", role=role, tier="standard", lane_id="abc-1")


class GateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bosun-room-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.meminfo = self.tmp / "meminfo"
        self.settings = self.tmp / "bosun" / "machine-room.toml"
        self.settings.parent.mkdir()
        for patcher in (mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmp)}),
                        mock.patch.object(bosun_machine_room, "MEMINFO", self.meminfo)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.gate = bosun_machine_room.MachineRoomGate()

    def check(self, available_gib, role="builder"):
        meminfo(self.meminfo, available_gib)
        return self.gate.check(request(role))

    def test_it_is_a_gate(self):
        self.assertIsInstance(self.gate, Gate)

    def test_the_default_floor_is_6_gib(self):
        self.assertEqual(self.check(6).decision, Decision.ALLOW)
        self.assertEqual(self.check(5.9).decision, Decision.DEFER)

    def test_the_reason_names_both_figures(self):
        verdict = self.check(4.25)
        self.assertEqual(verdict.reason, "machine-room: 4.25 GiB of memory available, under the floor of 6.00 GiB")
        self.assertEqual(verdict.retry_after, 300)

    def test_a_figure_just_under_the_floor_does_not_read_as_the_floor(self):
        self.assertIn("5.99 GiB of memory available", self.check(5.999).reason)

    def test_reviewers_are_not_exempt(self):
        for role in ("reviewer", "design-reviewer", "scout", "debugger"):
            self.assertEqual(self.check(1, role).decision, Decision.DEFER, role)

    def test_the_floor_is_a_machine_setting(self):
        self.settings.write_text("floor_gib = 2.5\n")
        self.assertEqual(self.check(3).decision, Decision.ALLOW)
        self.assertEqual(self.check(2).decision, Decision.DEFER)

    def test_wrong_settings_are_a_configuration_error(self):
        for body in ('floor_gib = "6"', "floor_gib = 0", "floor_gib = -1", "floor_gib = true", "floor_gib = inf",
                     "floor_gib = nan", "floor = 6", "floor_gib ="):
            self.settings.write_text(body + "\n")
            with self.subTest(body), self.assertRaisesRegex(ConfigError, "machine-room.toml"):
                self.check(64)

    def profile(self, text):
        self.settings.with_name("machine.toml").write_text(text)

    def test_the_active_profile_sets_the_floor(self):
        self.profile("[profiles.gaming]\nroom_floor_gib = 12\n")
        self.assertEqual(self.check(12).decision, Decision.ALLOW)
        self.assertEqual(self.check(8).reason, "machine-room: 8.00 GiB of memory available, under the floor of "
                                               "12.00 GiB (profile gaming)")
        self.profile("[profiles.day]\nlanes_max = 1\n")  # no floor of its own
        self.assertEqual(self.check(8).decision, Decision.ALLOW)

    def test_a_profile_only_raises_the_floor(self):
        self.profile("[profiles.night]\nroom_floor_gib = 4\n")
        self.assertEqual(self.check(5).reason, "machine-room: 5.00 GiB of memory available, under the floor of 6.00 GiB")
        self.settings.write_text("floor_gib = 3\n")
        self.assertEqual(self.check(3.5).decision, Decision.DEFER)

    def test_doctor_can_ask_for_the_configured_floor(self):
        self.assertEqual(self.gate.configured(), {"room_floor_gib": 6})
        self.settings.write_text("floor_gib = 8\n")
        self.assertEqual(self.gate.configured(), {"room_floor_gib": 8})

    def test_no_meminfo_is_a_configuration_error(self):
        with self.assertRaisesRegex(ConfigError, "machine-room.*meminfo.*gates"):
            self.gate.check(request())

    def test_meminfo_without_the_figure_is_a_configuration_error(self):
        self.meminfo.write_text("MemTotal: 100 kB\n")
        with self.assertRaisesRegex(ConfigError, "MemAvailable"):
            self.gate.check(request())

    def test_the_factory_takes_no_options(self):
        # so a project's [gate.machine-room] can neither move the floor nor name another meminfo
        reg = Registry()
        reg.load_extension("bosun_machine_room", EXT)
        self.assertIsInstance(core.create(reg, "Gate", "machine-room", {"tiers": {}, "repo": self.tmp}),
                              bosun_machine_room.MachineRoomGate)
        for option in ("floor_gib", "meminfo"):
            with self.subTest(option), self.assertRaisesRegex(ConfigError, "machine-room.*takes no arguments"):
                core.create(reg, "Gate", "machine-room", {}, {option: 1})


class LaneOpenTest(CliCase):
    def setUp(self):
        super().setUp()
        cfg = self.tmp / "config" / "bosun" / "config.toml"
        text = "\n".join(l for l in cfg.read_text().splitlines() if not l.startswith("gates"))
        text = 'gates = ["machine-room"]\n' + text.replace(
            "[extensions]", f'[extensions]\nmachine-room = {{ module = "bosun_machine_room", path = "{EXT}" }}')
        cfg.write_text(text + "\n[gate.machine-room]\nrequired = true\n")
        self.init_project()
        self.meminfo = self.tmp / "meminfo"
        patcher = mock.patch.object(bosun_machine_room, "MEMINFO", self.meminfo)
        patcher.start()
        self.addCleanup(patcher.stop)

    def open_lane(self):
        return self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder")

    def test_a_lane_without_room_is_deferred(self):
        meminfo(self.meminfo, 1)
        rc, _, err = self.open_lane()
        self.assertEqual(rc, core.EXIT_DEFERRED, err)
        self.assertIn("1.00 GiB of memory available, under the floor of 6.00 GiB", err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])

    def test_no_meminfo_is_a_clean_error_and_opens_nothing(self):
        rc, out, err = self.open_lane()
        self.assertEqual((rc, out), (core.EXIT_ERROR, ""), err)
        self.assertIn("machine-room", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])

    def test_a_profiles_lower_floor_is_without_effect_and_doctor_says_so(self):
        meminfo(self.meminfo, 5)
        (self.tmp / "config" / "bosun" / "machine.toml").write_text("[profiles.night]\nroom_floor_gib = 4\n")
        rc, _, err = self.open_lane()
        self.assertEqual(rc, core.EXIT_DEFERRED, err)
        self.assertIn("under the floor of 6.00 GiB", err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])
        _, out, _ = self.run_cli("doctor")
        self.assertIn("  note: profiles.night.room_floor_gib 4 has no effect on the configured 6.0\n", out)

    def test_a_project_file_cannot_move_the_floor(self):
        meminfo(self.meminfo, 1)
        toml = self.repo / ".bosun" / "project.toml"
        toml.write_text(toml.read_text() + "\n[gate.machine-room]\nfloor_gib = 0.5\n")
        git("commit", "-q", "-am", "loosen", cwd=self.repo)
        git("push", "-q", cwd=self.repo)
        rc, out, err = self.open_lane()
        self.assertEqual((rc, out), (core.EXIT_ERROR, ""), err)
        self.assertIn("Gate 'machine-room': MachineRoomGate() takes no arguments", err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])


if __name__ == "__main__":
    unittest.main()
