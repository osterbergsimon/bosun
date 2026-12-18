import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.builtin.beads import BeadsTracker  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import Issue, Queue  # noqa: E402
from bosun.ports import Tracker  # noqa: E402

ISSUE = {"id": "x-1", "title": "T", "description": "body", "status": "open", "labels": ["a", "lane:old"]}


class Fake:
    def __init__(self, out="[]", code=0, err=""):
        self.calls, self.out, self.code, self.err = [], out, code, err

    def __call__(self, argv, cwd):
        self.calls.append((tuple(argv), cwd))
        return self.code, self.out, self.err


class Script:
    """A fake bd answering by subcommand: {name: rows}; `show` answers by id; `fail` names commands that
    fail once, with `err`."""

    def __init__(self, fail=(), err="issue not claimable: status deferred", **out):
        self.calls, self.fail, self.err, self.out = [], list(fail), err, out

    def __call__(self, argv, cwd):
        self.calls.append(tuple(argv[2:]))
        name = argv[2]
        if name in self.fail:
            self.fail.remove(name)
            return 1, "", self.err
        rows = self.out.get(name, [])
        if name == "show":
            rows = [r for r in rows if r["id"] == argv[3]]
        return 0, json.dumps(rows), ""


def row(id, status="open", priority=2, **more):
    return {"id": id, "title": id.upper(), "status": status, "priority": priority, "labels": ["queued"], **more}


PAST, FUTURE = "2020-01-01T00:00:00Z", "2999-01-01T00:00:00Z"


class QueueTest(unittest.TestCase):
    def queue(self, **out):
        self.bd = Script(**out)
        return BeadsTracker("/repo", runner=self.bd).queue()

    @staticmethod
    def ids(part):
        return [i.id for i in part]

    def test_ready_in_progress_and_waiting(self):
        q = self.queue(ready=[row("q-1", priority=1), row("q-2", priority=3)],
                       list=[row("q-5", "deferred", defer_until=FUTURE), row("q-2", priority=3),
                             row("q-4", priority=2), row("q-1", priority=1), row("q-3", "in_progress"),
                             row("q-6", "blocked", 0), row("q-7", "deferred")])
        self.assertEqual(self.ids(q.ready), ["q-1", "q-2"])
        self.assertEqual(self.ids(q.in_progress), ["q-3"])
        self.assertEqual(self.ids(q.waiting), ["q-6", "q-5", "q-4", "q-7"])  # by priority
        self.assertEqual(self.bd.calls, [  # nothing lapsed: `blocked` is not asked
            ("ready", "--label", "queued", "--limit", "0"),
            ("list", "--label", "queued", "--status", "open,in_progress,blocked,deferred", "--limit", "0")])

    def test_a_passed_not_before_is_ready_unless_blocked(self):
        q = self.queue(ready=[row("q-1", priority=1), row("q-2", priority=3)],
                       list=[row("q-3", "deferred", 2, defer_until=PAST), row("q-4", "deferred", 0, defer_until=PAST)],
                       blocked=[{"id": "q-4"}])
        self.assertEqual(self.ids(q.ready), ["q-1", "q-3", "q-2"])
        self.assertEqual(self.ids(q.waiting), ["q-4"])

    def test_a_passed_not_before_under_a_deferred_parent_waits(self):
        lapsed = lambda id, parent: row(id, "deferred", defer_until=PAST, parent=parent)  # noqa: E731
        q = self.queue(ready=[], list=[lapsed("q-1", "p-1"), lapsed("q-2", "p-2"), lapsed("q-3", "p-3"),
                                       lapsed("q-4", "p-4")],
                       show=[row("p-1", "deferred", defer_until=FUTURE), row("p-2", "deferred"),
                             row("p-3", "deferred", defer_until=PAST), row("p-4")])
        self.assertEqual(self.ids(q.ready), ["q-3", "q-4"])
        self.assertEqual(self.ids(q.waiting), ["q-1", "q-2"])

    def test_on_done_is_read_and_defaults_to_stop_and_ask(self):
        metadata = [{"on_done": "merge"}, {"on_done": "stop-and-ask"}, {"on_done": "Merge"}, {"on_done": True},
                    {"other": "merge"}, None, "merge"]
        q = self.queue(ready=[row(f"q-{n}", metadata=m) for n, m in enumerate(metadata)])
        self.assertEqual([i.on_done for i in q.ready], ["merge"] + ["stop-and-ask"] * 6)
        self.assertEqual(q.ready[0].metadata, {"on_done": "merge"})
        self.assertEqual(q.ready[5].metadata, {})

    def test_empty(self):
        self.assertEqual(self.queue(ready=None, list=None), Queue())

    def test_claim_lifts_a_passed_deferral(self):
        bd = Script(fail=["update"], show=[row("q-1", "deferred", defer_until=PAST)])
        BeadsTracker("/repo", runner=bd).claim("q-1", "L1")
        claim = ("update", "q-1", "--claim", "--add-label", "lane:L1")
        self.assertEqual(bd.calls, [claim, ("show", "q-1"), ("undefer", "q-1"), claim])

    def test_claim_writes_nothing_to_an_issue_someone_else_holds(self):
        bd = Script(fail=["update"], err="issue already claimed by someone-else",
                    show=[row("q-1", "deferred", defer_until=PAST, assignee="someone-else")])
        with self.assertRaises(PortError):
            BeadsTracker("/repo", runner=bd).claim("q-1", "L1")
        self.assertEqual([c[0] for c in bd.calls], ["update"])

    def test_claim_does_not_lift_a_deferral_under_a_deferred_parent(self):
        bd = Script(fail=["update"], show=[row("q-1", "deferred", defer_until=PAST, parent="p-1"),
                                           row("p-1", "deferred", defer_until=FUTURE)])
        with self.assertRaises(PortError):
            BeadsTracker("/repo", runner=bd).claim("q-1", "L1")
        self.assertNotIn(("undefer", "q-1"), bd.calls)

    def test_claim_leaves_any_other_refusal_alone(self):
        for issue in (row("q-1", "deferred", defer_until=FUTURE), row("q-1", "deferred"), row("q-1", "in_progress")):
            with self.subTest(issue=issue):
                bd = Script(fail=["update"], show=[issue])
                with self.assertRaises(PortError):
                    BeadsTracker("/repo", runner=bd).claim("q-1", "L1")
                self.assertNotIn(("undefer", "q-1"), bd.calls)


class PrefixTest(unittest.TestCase):
    def tracker(self, **out):
        self.bd = Script(**out)
        return BeadsTracker("/repo", runner=self.bd)

    def test_reads_the_prefix(self):
        t = self.tracker(config={"key": "issue_prefix", "value": "bsn"})
        self.assertEqual(t.issue_prefix(), "bsn")
        self.assertEqual(self.bd.calls, [("config", "get", "issue_prefix")])

    def test_no_database_is_none(self):
        bd = Fake(code=1, err="Error: no beads database found")
        self.assertIsNone(BeadsTracker("/repo", runner=bd).issue_prefix())

    def test_other_failures_raise(self):
        with self.assertRaises(PortError):
            BeadsTracker("/repo", runner=Fake(code=1, err="dolt is down")).issue_prefix()

    def test_empty_database_is_renamed(self):
        t = self.tracker()
        self.assertTrue(t.set_issue_prefix("bsn"))
        self.assertEqual(self.bd.calls, [("list", "--all", "--limit", "0"), ("rename-prefix", "bsn-")])

    def test_database_with_issues_is_left_alone(self):
        t = self.tracker(list=[row("x-1")])
        self.assertFalse(t.set_issue_prefix("bsn"))
        self.assertEqual(self.bd.calls, [("list", "--all", "--limit", "0")])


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

    def test_close_counts_an_already_closed_issue_as_closed(self):
        bd = Script(fail=["close"], err="issue is already closed", show=[row("x-1", "closed")])
        self.tracker(bd).close("x-1", "merged")
        self.assertEqual(bd.calls, [("close", "x-1", "--reason", "merged"), ("show", "x-1")])

    def test_close_refusal_on_an_open_issue_raises(self):
        bd = Script(fail=["close"], err="blocked by open issues", show=[row("x-1", "open")])
        with self.assertRaises(PortError):
            self.tracker(bd).close("x-1", "merged")

    def test_error_summarised(self):
        with self.assertRaises(PortError) as cm:
            self.tracker(Fake(code=1, err="Error:\n  no issue\n" + "x" * 1000)).close("x-1", "r")
        self.assertIn("bd close failed", cm.exception.reason)
        self.assertLess(len(cm.exception.reason), 400)

    def test_bad_json(self):
        with self.assertRaises(PortError):
            self.tracker(Fake("not json")).ready()


class DoctorProbeTest(unittest.TestCase):
    def test_check_reads_one_issue(self):
        fake = Fake("[]")
        BeadsTracker("/r", fake).check()
        self.assertEqual(fake.calls[0][0][1:], ("--json", "list", "--limit", "1"))

    def test_check_gives_the_first_error_line(self):
        err = "Error: no beads database found\nHint: run 'bd init'\n"
        with self.assertRaises(PortError) as cm:
            BeadsTracker("/r", Fake("", 1, err)).check()
        self.assertEqual(cm.exception.reason, "bd list failed (1): Error: no beads database found")

    def test_the_default_probe_is_time_bounded(self):
        import subprocess
        from unittest import mock
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("bd", 30)) as run:
            with self.assertRaises(PortError) as cm:
                BeadsTracker("/r").check()
            self.assertIsNone(BeadsTracker("/r").backup_problem())
        self.assertIn("timed out", cm.exception.reason)
        self.assertEqual(run.call_args.kwargs["timeout"], 30.0)

    def test_no_dolt_remote_is_a_backup_problem(self):
        self.assertIn("no backup remote", BeadsTracker("/r", Fake("[]")).backup_problem())

    def test_a_dolt_remote_is_no_problem_and_a_failing_bd_says_nothing(self):
        self.assertIsNone(BeadsTracker("/r", Fake('[{"name": "origin", "url": "x"}]')).backup_problem())
        self.assertIsNone(BeadsTracker("/r", Fake("", 1, "boom")).backup_problem())


if __name__ == "__main__":
    unittest.main()
