"""bosun-fzf: a lane on another machine whose harness reports no turn end (OpenCode) still has its report
picked up: `scan_remote` polls the report file there, through the orchestrator's `read_file`. The other
machine is the headless orchestrator's `machine_files`; nothing is opened."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bosun import reports  # noqa: E402
from bosun.config import ConfigError  # noqa: E402
from bosun.builtin.headless import HeadlessOrchestrator  # noqa: E402
from bosun.state import StateStore  # noqa: E402
from test_state import record  # noqa: E402
from bosun.model import Workspace  # noqa: E402

PATH = "/h/wt/.bosun/lanes/L1/report.md"
DONE = "## Result\nstatus: done\nsummary: built it\n"


class Poll(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.store = StateStore(Path(d.name) / "st")
        self.orch = HeadlessOrchestrator()
        self.orch.machine_files = {}
        self.store.write_lane(record("L1", workspace=Workspace(Path("/h/wt"), "b", "main", "box", True)))

    def scan(self, polled=None, deadline=None):
        return reports.scan_remote(self.store, ["demo"], lambda rec: self.orch, deadline, polled)

    def test_a_report_there_is_news_with_no_turn_end(self):
        self.assertIsNone(self.scan())  # no report yet
        self.orch.machine_files[("box", PATH)] = DONE
        event = self.scan()
        self.assertEqual((event.kind, event.lane_id), ("lane.reported", "L1"))
        self.assertEqual(event.data["result"]["status"], "done")
        self.assertEqual(self.store.read_lane("demo", "L1").phase, "reported")
        self.assertIsNone(self.scan())  # once

    def test_a_rewritten_unchanged_report_is_not_news_but_a_different_one_is(self):
        self.orch.machine_files[("box", PATH)] = DONE
        self.assertIsNotNone(self.scan())
        self.orch.machine_files[("box", PATH)] = DONE
        self.assertIsNone(self.scan())
        self.orch.machine_files[("box", PATH)] = DONE.replace("built", "fixed")
        self.assertIn("fixed", self.scan().data["result"]["summary"])

    def test_one_read_per_interval(self):
        reads = []
        read = self.orch.read_file
        self.orch.read_file = lambda m, p: (reads.append(p), read(m, p))[1]
        polled = {}
        self.assertIsNone(self.scan(polled))
        self.assertIsNone(self.scan(polled))
        self.assertEqual(len(reads), 1)
        with mock.patch.object(reports, "REMOTE_POLL_AFTER", 0.0):
            self.assertIsNone(self.scan(polled))
        self.assertEqual(len(reads), 2)

    def test_an_unreadable_machine_is_no_event_and_is_not_read_again_at_once(self):
        reads = []

        def unreachable(machine, path):
            reads.append(path)
            raise reports.PortError("unavailable")
        self.orch.read_file = unreachable
        polled = {}
        self.assertIsNone(self.scan(polled))
        self.assertIsNone(self.scan(polled))  # polled just now: within REMOTE_POLL_AFTER
        self.assertEqual(len(reads), 1)

    def test_an_orchestrator_that_cannot_be_built_is_a_failed_read_not_a_crash(self):
        def gone(rec):
            raise ConfigError("orchestrator gone")
        self.assertIsNone(reports.scan_remote(self.store, ["demo"], gone))
        self.assertIn("failed", self.store.read_lane("demo", "L1").times)

    def test_a_failed_read_ends_the_reads_on_that_machine_for_the_scan(self):
        self.store.write_lane(record("L2", workspace=Workspace(Path("/h/wt2"), "b", "main", "box", True)))
        reads = []

        def unreachable(machine, path):
            reads.append(path)
            raise reports.PortError("unavailable")
        self.orch.read_file = unreachable
        self.assertIsNone(self.scan())
        self.assertEqual(len(reads), 1)  # one machine, one failed read

    def test_a_lane_that_always_fails_does_not_starve_a_younger_one(self):
        self.store.write_lane(record("L2", workspace=Workspace(Path("/h/wt2"), "b", "main", "box", True),
                                     times={"requested": 2.0}))
        l2 = "/h/wt2/.bosun/lanes/L2/report.md"
        self.orch.machine_files[("box", l2)] = DONE
        read = self.orch.read_file

        def only_l1_fails(machine, path):
            if path == PATH:
                raise reports.PortError("unreadable")
            return read(machine, path)
        self.orch.read_file = only_l1_fails
        with mock.patch.object(reports, "REMOTE_RETRY_AFTER", 0.0):
            events = [self.scan() for _ in range(4)]
        self.assertEqual([e.lane_id for e in events if e], ["L2"])

    def test_no_read_after_the_deadline(self):
        self.orch.machine_files[("box", PATH)] = DONE
        self.assertIsNone(self.scan(deadline=0.0))


if __name__ == "__main__":
    unittest.main()
