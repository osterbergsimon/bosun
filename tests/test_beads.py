import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.builtin.beads import BeadsTracker  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import Issue  # noqa: E402
from bosun.ports import Tracker  # noqa: E402

ISSUE = {"id": "x-1", "title": "T", "description": "body", "status": "open", "labels": ["a", "lane:old"]}


class Fake:
    def __init__(self, out="[]", code=0, err=""):
        self.calls, self.out, self.code, self.err = [], out, code, err

    def __call__(self, argv, cwd):
        self.calls.append((tuple(argv), cwd))
        return self.code, self.out, self.err


class BeadsTest(unittest.TestCase):
    def tracker(self, fake):
        return BeadsTracker("/repo", runner=fake)

    def test_is_tracker(self):
        self.assertIsInstance(self.tracker(Fake()), Tracker)

    def test_ready_parses(self):
        f = Fake(json.dumps([ISSUE]))
        self.assertEqual(self.tracker(f).ready(), [Issue("x-1", "T", "body", ("a", "lane:old"), "open")])
        self.assertEqual(f.calls[0], (("bd", "--json", "ready", "--limit", "0"), Path("/repo")))

    def test_get_unwraps_list(self):
        f = Fake(json.dumps([ISSUE]))
        self.assertEqual(self.tracker(f).get("x-1").title, "T")
        self.assertEqual(f.calls[0][0], ("bd", "--json", "show", "x-1"))

    def test_get_empty(self):
        with self.assertRaises(PortError):
            self.tracker(Fake("[]")).get("x-9")

    def test_claim(self):
        f = Fake()
        self.tracker(f).claim("x-1", "L1")
        self.assertEqual(f.calls[0][0], ("bd", "--json", "update", "x-1", "--claim", "--add-label", "lane:L1"))

    def test_release_removes_lane_labels(self):
        f = Fake(json.dumps([ISSUE]))
        self.tracker(f).release("x-1")
        argv = f.calls[1][0]
        self.assertIn("open", argv)
        self.assertEqual(argv[argv.index("--remove-label") + 1], "lane:old")

    def test_drop_claim_removes_only_that_lanes_label(self):
        f = Fake()
        self.tracker(f).drop_claim("x-1", "L1")
        self.assertEqual([c[0] for c in f.calls], [("bd", "--json", "update", "x-1", "--remove-label", "lane:L1")])

    def test_close_and_comment(self):
        f = Fake()
        t = self.tracker(f)
        t.close("x-1", "done")
        t.comment("x-1", "hi")
        self.assertEqual(f.calls[0][0], ("bd", "--json", "close", "x-1", "--reason", "done"))
        self.assertEqual(f.calls[1][0], ("bd", "--json", "comments", "add", "x-1", "hi"))

    def test_error_summarised(self):
        with self.assertRaises(PortError) as cm:
            self.tracker(Fake(code=1, err="Error:\n  no issue\n" + "x" * 1000)).close("x-1", "r")
        self.assertIn("bd close failed", cm.exception.reason)
        self.assertLess(len(cm.exception.reason), 400)

    def test_bad_json(self):
        with self.assertRaises(PortError):
            self.tracker(Fake("not json")).ready()


if __name__ == "__main__":
    unittest.main()
