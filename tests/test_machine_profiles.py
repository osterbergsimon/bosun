"""machine.toml profiles: the core (bosun.machine) and contrib/heavy/heavy choose the same profile.

Both are run against every case of tests/fixtures/machine_profiles.json, so the two readers of the one
rule set cannot drift.
"""

import datetime
import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from bosun import machine  # noqa: E402
from bosun.config import ConfigError  # noqa: E402
from bosun.model import TIERS  # noqa: E402

CASES = json.loads((ROOT / "tests" / "fixtures" / "machine_profiles.json").read_text())["cases"]


def load_heavy():
    loader = importlib.machinery.SourceFileLoader("heavy", str(ROOT / "contrib" / "heavy" / "heavy"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("heavy", loader))
    loader.exec_module(module)
    return module


heavy = load_heavy()


class Case:
    """One case laid out in a temporary folder that is also HOME."""

    def __init__(self, test, case):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = Path(tmp.name) / "machine.toml"
        if case["toml"] is not None:
            self.path.write_text(case["toml"].replace("{dir}", self.dir))
        for name in case.get("files", ()):
            (Path(tmp.name) / name).touch()
        hour, minute = map(int, case["now"].split(":"))
        self.now = datetime.datetime(2026, 12, 27, hour, minute)
        env = mock.patch.dict(os.environ, {"HOME": self.dir})
        env.start()
        test.addCleanup(env.stop)

    def text(self, value):
        return value.replace("{dir}", self.dir)


class SharedCasesTest(unittest.TestCase):
    def test_the_core_chooses_as_the_table_says(self):
        for case in CASES:
            with self.subTest(case["case"]):
                where = Case(self, case)
                if "error" in case:
                    with self.assertRaises(ConfigError) as caught:
                        machine.active_profile(where.path, where.now)
                    self.assertIn(str(where.path), str(caught.exception))
                    self.assertIn(case["error"], str(caught.exception))
                    continue
                chosen = machine.active_profile(where.path, where.now)
                self.assertEqual((chosen.name, chosen.why), (case["profile"], where.text(case["why"])))
                limits = {k: v for k, v in chosen.values.items() if k.startswith(("lanes_", "room_"))}
                self.assertEqual(limits, case.get("limits", {}))

    def test_heavy_chooses_as_the_table_says(self):
        for case in CASES:
            with self.subTest(case["case"]):
                where = Case(self, case)
                if "error" in case:
                    with self.assertRaises(ValueError) as caught:
                        heavy.read_profile(where.path, where.now)
                    self.assertIn(str(where.path), str(caught.exception))
                    self.assertIn(case["error"], str(caught.exception))
                    continue
                name, why, slots, slot_mem = heavy.read_profile(where.path, where.now)
                self.assertEqual((name, why), (case["profile"], where.text(case["why"])))
                self.assertEqual(slots, case["slots"])
                self.assertEqual(slot_mem, heavy.size(case["slot_mem"]))


class TiersTest(unittest.TestCase):
    def test_heavy_knows_the_cores_tiers(self):
        self.assertEqual(heavy.TIERS, TIERS)


class AllProfilesTest(unittest.TestCase):
    def test_every_profile_in_file_order_with_why_only_where_it_holds(self):
        where = Case(self, {"toml": '[profiles.night]\nhours = "22-07"\n[profiles.day]\nlanes_max = 1\n', "now": "12:00"})
        self.assertEqual([(p.name, p.why) for p in machine.all_profiles(where.path, where.now)],
                         [("night", None), ("day", "no condition")])


class PathTest(unittest.TestCase):
    def test_both_read_machine_toml_beside_bosuns_config_or_the_named_file(self):
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/cfg"}):
            os.environ.pop(machine.ENV, None)
            self.assertEqual(machine.machine_path(), Path("/cfg/bosun/machine.toml"))
            self.assertEqual(heavy.machine_path(), Path("/cfg/bosun/machine.toml"))
        with mock.patch.dict(os.environ, {machine.ENV: "/elsewhere/m.toml"}):
            self.assertEqual(machine.machine_path(), Path("/elsewhere/m.toml"))
            self.assertEqual(heavy.machine_path(), Path("/elsewhere/m.toml"))


if __name__ == "__main__":
    unittest.main()
