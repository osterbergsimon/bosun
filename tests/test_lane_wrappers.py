"""A lane keeps the wrappers it was opened with: `lane close` and `lane restart` use those, not the ones
configured now. Through the CLI, on the headless orchestrator, with the test extension's logging wrappers."""

from __future__ import annotations

import json
import unittest
from unittest import mock

import support  # noqa: F401 - puts src/ and the test extensions on sys.path

import bosun_clifake
from bosun.model import AgentStatus
from bosun.state import StateStore
from test_cli import CliCase


class LaneWrappersTest(CliCase):
    def setUp(self):
        super().setUp()
        self.config = self.tmp / "config" / "bosun" / "config.toml"
        self.machine = self.config.read_text()
        self.use("wrap-a")
        self.init_project()

    def use(self, *wrappers):
        """The machine config's wrappers from now on."""
        self.config.write_text(f"wrappers = {json.dumps(list(wrappers))}\n" + self.machine)

    def open_lane(self):
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        bosun_clifake.WRAP_LOG.clear()

    def test_the_lane_records_the_wrappers_it_was_opened_with(self):
        self.use("wrap-a", "wrap-b")
        self.open_lane()
        self.assertEqual(StateStore().read_lane("orchard", "abc-1").wrappers, ("wrap-a", "wrap-b"))

    def test_close_tears_down_the_recorded_wrappers_after_the_config_dropped_them(self):
        self.open_lane()
        self.use()
        self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertEqual(bosun_clifake.WRAP_LOG, ["wrap-a.teardown"])

    def test_close_leaves_alone_a_wrapper_added_to_the_config_since(self):
        self.open_lane()
        self.use("wrap-a", "wrap-b")
        self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertEqual(bosun_clifake.WRAP_LOG, ["wrap-a.teardown"])

    def test_restart_prepares_and_unwinds_the_recorded_wrappers(self):
        self.open_lane()
        self.use("wrap-b")
        orch = bosun_clifake.ORCH
        orch._status[orch.list()[0].handle.address] = AgentStatus.EXITED
        self.ok("lane", "restart", "abc-1")
        self.assertEqual(bosun_clifake.WRAP_LOG, ["wrap-a.prepare"])
        self.assertEqual(StateStore().read_lane("orchard", "abc-1").wrappers, ("wrap-a",))
        bosun_clifake.WRAP_LOG.clear()
        self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertEqual(bosun_clifake.WRAP_LOG, ["wrap-a.teardown"])

    def test_a_recorded_wrapper_no_longer_registered_is_warned_about_and_the_close_goes_on(self):
        self.use("wrap-b", "wrap-a")
        self.open_lane()
        self.use()
        with mock.patch.object(bosun_clifake, "WRAPPERS", ("wrap-a",)):
            rc, _, err = self.run_cli("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertEqual(rc, 0, err)
        self.assertIn("wrap-b", err)
        self.assertIn("abc-1", err)
        self.assertEqual(bosun_clifake.WRAP_LOG, ["wrap-a.teardown"])
        self.assertEqual(StateStore().read_lane("orchard", "abc-1").phase, "closed")

    def test_a_lane_recorded_before_the_wrapper_list_uses_the_current_config(self):
        self.open_lane()
        path = StateStore().root / "orchard" / "lanes" / "abc-1.json"
        data = json.loads(path.read_text())
        data.pop("wrappers", None)
        path.write_text(json.dumps(data))
        self.assertIsNone(StateStore().read_lane("orchard", "abc-1").wrappers)
        self.use("wrap-b")
        self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertEqual(bosun_clifake.WRAP_LOG, ["wrap-b.teardown"])


if __name__ == "__main__":
    unittest.main()
