import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun import fsutil, state  # noqa: E402
from bosun.model import Event, LaneHandle, LaneRequest, Policy, Workspace  # noqa: E402
from bosun.state import LaneRecord, StateStore, record_from_dict, record_to_dict  # noqa: E402


def record(lane_id="DEMO-1", project="demo", **kw):
    parent = LaneHandle("COORD", "pane:1", None)
    req = LaneRequest(project, "bosun-1", "builder", "standard", lane_id, Path("/tmp/brief.md"), parent)
    base = dict(request=req, workspace=Workspace(Path("/w/x"), "b", "main", "box", True),
                handle=LaneHandle(lane_id, "pane:2", "box"), phase="started", times={"requested": 1.0})
    base.update(kw)
    return LaneRecord(**base)


class Base(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.addCleanup(self._d.cleanup)
        self.root = Path(self._d.name) / "st"
        self.store = StateStore(self.root)


class LaneTest(Base):
    def test_round_trip(self):
        r = record()
        self.store.write_lane(r)
        self.assertEqual(self.store.read_lane("demo", "DEMO-1"), r)

    def test_round_trip_minimal(self):
        r = LaneRecord(LaneRequest("demo", "i", "scout", "swift", "L1"))
        self.store.write_lane(r)
        self.assertEqual(self.store.read_lane("demo", "L1"), r)

    def test_round_trip_review_checkout(self):
        q = LaneRequest("demo", "i", "reviewer", "standard", "L2", workspace="commit", commit="a" * 40)
        ws = Workspace(Path("/w/L2"), "", "main", created=True, mode="commit", commit="a" * 40)
        r = LaneRecord(q, ws)
        self.store.write_lane(r)
        self.assertEqual(self.store.read_lane("demo", "L2"), r)

    def test_round_trip_ratchet_lane_base(self):
        q = LaneRequest("demo", "i", "builder", "deep", "L3", base="away/2026-12-11")
        r = LaneRecord(q, Workspace(Path("/w/L3"), "b", "away/2026-12-11", created=True))
        self.store.write_lane(r)
        self.assertEqual(self.store.read_lane("demo", "L3").request.base, "away/2026-12-11")
        self.assertEqual(self.store.read_lane("demo", "L3"), r)

    def test_round_trip_model_override(self):
        q = LaneRequest("demo", "i", "builder", "swift", "L4", model="claude:opus")
        r = LaneRecord(q, Workspace(Path("/w/L4"), "b", "main", created=True))
        self.store.write_lane(r)
        self.assertEqual(self.store.read_lane("demo", "L4").request.model, "claude:opus")
        self.assertEqual(self.store.read_lane("demo", "L4"), r)

    def test_round_trip_remote_report(self):
        r = record(phase="reported", times={"requested": 1.0, "reported": 2.0},
                   remote_report={"digest": "ab" * 32, "result": {"status": "done"}})
        self.store.write_lane(r)
        self.assertEqual(self.store.read_lane("demo", "DEMO-1"), r)
        self.assertEqual(self.store.update_phase("demo", "DEMO-1", "started").remote_report, r.remote_report)
        d = record_to_dict(record())
        del d["remote_report"]  # a record from before it
        self.assertIsNone(record_from_dict(d).remote_report)

    def test_round_trip_orchestrator_and_workspace_provider(self):
        r = record(orchestrator="orca", workspace_provider="orca-worktree")
        self.store.write_lane(r)
        self.assertEqual(self.store.read_lane("demo", "DEMO-1"), r)
        d = record_to_dict(r)
        del d["orchestrator"], d["workspace_provider"]  # a record from before them: the machine's
        self.assertEqual((record_from_dict(d).orchestrator, record_from_dict(d).workspace_provider), ("", ""))

    def test_round_trip_environment(self):
        r = record(environment="box")
        self.store.write_lane(r)
        self.assertEqual(self.store.read_lane("demo", "DEMO-1"), r)
        d = record_to_dict(r)
        del d["environment"]  # a record from before it: the adapter's default
        self.assertEqual(record_from_dict(d).environment, "")

    def test_round_trip_policy(self):
        for web in ("*", "none", ("docs.example.com", "*.example.org")):
            pol = Policy(write=("{lane}", "{tmp}"), read_deny=("~/.ssh/**",), web=web, web_deny=("example.com",),
                         bash_allow=("bosun *",), bash_deny=("git commit *",), net_commands=False)
            req = LaneRequest("demo", "i", "reviewer", "swift", "L1", policy=pol)
            r = LaneRecord(req)
            self.store.write_lane(r)
            back = self.store.read_lane("demo", "L1")
            self.assertEqual(back.request.policy, pol)
            self.assertEqual(back, r)

    def test_record_from_before_policy_reads_as_default_policy(self):
        d = record_to_dict(record())
        del d["request"]["policy"]
        self.assertEqual(record_from_dict(d).request.policy, Policy())

    def test_record_from_before_workspace_modes_reads_as_branch(self):
        d = record_to_dict(record())
        del d["request"]["workspace"], d["request"]["commit"], d["workspace"]["mode"], d["workspace"]["commit"]
        r = record_from_dict(d)
        self.assertEqual((r.request.workspace, r.request.commit), ("branch", None))
        self.assertEqual((r.workspace.mode, r.workspace.commit), ("branch", None))

    def test_list_per_project(self):
        self.store.write_lane(record("A-2"))
        self.store.write_lane(record("A-1"))
        self.store.write_lane(record("B-1", project="other"))
        self.assertEqual([r.request.lane_id for r in self.store.list_lanes("demo")], ["A-1", "A-2"])
        self.assertEqual(self.store.list_lanes("none"), [])

    def test_update_phase(self):
        self.store.write_lane(record())
        new = self.store.update_phase("demo", "DEMO-1", "reported", at=5.0)
        self.assertEqual(new.phase, "reported")
        self.assertEqual(self.store.read_lane("demo", "DEMO-1").times, {"requested": 1.0, "reported": 5.0})
        with self.assertRaises(ValueError):
            self.store.update_phase("demo", "DEMO-1", "bogus")
        with self.assertRaises(FileNotFoundError):
            self.store.update_phase("demo", "NOPE", "closed")

    def test_a_change_between_another_writers_read_and_write_is_not_lost(self):  # bosun-mpu m2
        self.store.write_lane(record())
        real_write = self.store.write_lane
        done, threads = [], []

        def send():
            self.store.update_lane("demo", "DEMO-1", lambda r: LaneRecord(
                r.request, r.workspace, r.handle, r.phase, {**r.times, "sent": 7.0}, r.outcome))
            done.append(1)

        def write_after_a_send_tried_to_get_in(rec):
            if done or getattr(write_after_a_send_tried_to_get_in, "busy", False):
                return real_write(rec)  # the send's own write
            write_after_a_send_tried_to_get_in.busy = True
            t = threading.Thread(target=send)
            t.start()
            t.join(0.3)
            self.assertEqual(done, [], "the send got in between the read and the write")
            threads.append(t)
            real_write(rec)

        with mock.patch.object(self.store, "write_lane", write_after_a_send_tried_to_get_in):
            self.store.update_phase("demo", "DEMO-1", "reported", at=5.0)
        threads[0].join(5)
        self.assertEqual(done, [1])
        self.assertEqual(self.store.read_lane("demo", "DEMO-1").times,
                         {"requested": 1.0, "reported": 5.0, "sent": 7.0})

    def test_an_unknown_lane_leaves_no_lock_file_or_folder(self):  # bosun-mpu review n1
        with self.assertRaises(FileNotFoundError):
            self.store.update_phase("ghost", "NOPE", "closed")
        self.assertFalse((self.root / "ghost").exists())

    def test_a_mount_without_flock_updates_unlocked(self):  # bosun-mpu review m3
        import errno
        self.store.write_lane(record())
        with mock.patch.object(fsutil.fcntl, "flock", side_effect=OSError(errno.ENOLCK, "no locks")):
            self.store.update_phase("demo", "DEMO-1", "reported", at=5.0)
        self.assertEqual(self.store.read_lane("demo", "DEMO-1").phase, "reported")
        with mock.patch.object(fsutil.fcntl, "flock", side_effect=OSError(errno.EIO, "io")):
            with self.assertRaises(OSError):
                self.store.update_phase("demo", "DEMO-1", "started")

    def test_update_lane_none_leaves_the_record(self):
        self.store.write_lane(record())
        rec, written = self.store.update_lane("demo", "DEMO-1", lambda r: None)
        self.assertFalse(written)
        self.assertEqual(rec, record())
        self.assertEqual([p.name for p in (self.root / "demo" / "lanes").glob("*.json")], ["DEMO-1.json"])
        self.assertEqual(len(self.store.list_lanes("demo")), 1)

    def test_failed_write_leaves_old_file_and_no_temp(self):
        self.store.write_lane(record())
        with mock.patch("bosun.state.os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                self.store.write_lane(record(phase="closed"))
        d = self.root / "demo" / "lanes"
        self.assertEqual([p.name for p in d.iterdir()], ["DEMO-1.json"])
        self.assertEqual(self.store.read_lane("demo", "DEMO-1").phase, "started")

    def test_failed_first_write_leaves_nothing(self):
        with mock.patch("bosun.state.json.dumps", side_effect=ValueError("x")):
            with self.assertRaises(ValueError):
                self.store.write_lane(record())
        self.assertEqual(list((self.root / "demo" / "lanes").glob("*")) if (self.root / "demo" / "lanes").exists() else [], [])

    def test_names_validated(self):
        for bad in ("", "..", "a/b", "../x", ".hidden", "a\\b", "a..b"):
            with self.assertRaises(ValueError, msg=bad):
                self.store.read_lane("demo", bad)
            with self.assertRaises(ValueError, msg=bad):
                self.store.list_lanes(bad)
            with self.assertRaises(ValueError, msg=bad):
                self.store.get_ratchet(bad)
        with self.assertRaises(ValueError):
            self.store.write_lane(record("../evil"))
        self.assertFalse(self.root.exists())


class RatchetTest(Base):
    def test_get_put(self):
        self.assertEqual(self.store.get_ratchet("demo"), {})
        self.store.put_ratchet("demo", {"on": True, "n": [1, 2]})
        self.assertEqual(self.store.get_ratchet("demo"), {"on": True, "n": [1, 2]})
        self.assertEqual(self.store.get_ratchet("other"), {})


class EventTest(Base):
    def test_append_and_read_from_offset(self):
        self.assertEqual(list(self.store.read_events()), [])
        e1 = Event("lane.requested", "L1", 1.0, {"issue": "x"})
        e2 = Event("ratchet.on", None, 2.0)
        self.store.append_event(e1)
        self.store.append_event(e2)
        got = list(self.store.read_events())
        self.assertEqual([g[0] for g in got], [e1, e2])
        self.assertEqual(got[-1][1], self.store.events_path.stat().st_size)
        self.assertEqual([g[0] for g in self.store.read_events(got[0][1])], [e2])
        self.assertEqual(list(self.store.read_events(got[-1][1])), [])
        self.assertEqual(len(self.store.events_path.read_text().splitlines()), 2)

    def test_partial_trailing_line_is_left_for_later(self):
        self.store.append_event(Event("ratchet.on", None, 1.0))
        with open(self.store.events_path, "ab") as f:
            f.write(b'{"kind":"ratchet.off"')
        got = list(self.store.read_events())
        self.assertEqual(len(got), 1)

    def test_concurrent_appenders_do_not_interleave(self):
        big = {"pad": "x" * 5000}

        def work(i):
            for j in range(25):
                self.store.append_event(Event("lane.started", f"L{i}", float(j), big))

        ts = [threading.Thread(target=work, args=(i,)) for i in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        lines = self.store.events_path.read_text().splitlines()
        self.assertEqual(len(lines), 100)
        for ln in lines:
            json.loads(ln)


class RootTest(unittest.TestCase):
    def test_default_root_honours_xdg(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/x/state"}):
            self.assertEqual(state.default_root(), Path("/x/state/bosun"))
            self.assertEqual(StateStore().root, Path("/x/state/bosun"))
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("pathlib.Path.home", return_value=Path("/h")):
            self.assertEqual(state.default_root(), Path("/h/.local/state/bosun"))


if __name__ == "__main__":
    unittest.main()
