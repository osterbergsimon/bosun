"""bosun ratchet tick: the watchdog a systemd timer runs (bosun-7qc.4), and its decisions in ratchet.py."""

import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
sys.path.insert(0, str(TESTS))

from bosun import ratchet  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import AgentStatus  # noqa: E402
from bosun.state import StateStore  # noqa: E402
from test_cli import CliCase  # noqa: E402
import bosun_clifake  # noqa: E402  (test_cli puts it on the path)

TZ = timezone(timedelta(hours=1))
T0 = datetime(2026, 12, 11, 22, 0, tzinfo=TZ)
END = "Read bosun ratchet status and follow bosun-ratchet."


def fresh(**kw):
    return ratchet.start(T0, "main", "abc1234", kw.get("end"), kw.get("max_items"))


def after(st, at, coord, pending=()):
    """One tick's decision, recorded: (due kinds, the new state)."""
    due, clear = ratchet.tick_due(st, at, coord, pending)
    return due, ratchet.tick_record(st, at, due, clear)


class TickMachineTest(unittest.TestCase):
    def test_a_gone_coordinator_is_started_with_backoff_45_90_180(self):
        st = fresh()
        waits = []
        at = T0
        for _ in range(4):
            due, st = after(st, at, "gone")
            self.assertEqual(due, ["start"])
            next_at = ratchet.parse_time(st["tick"]["sent"]["start"]["next_at"])
            waits.append(int((next_at - at).total_seconds() // 60))
            self.assertEqual(after(st, next_at - timedelta(minutes=1), "gone")[0], [])  # not before
            at = next_at
        self.assertEqual(waits, [45, 90, 180, 180])
        self.assertEqual(st["tick"]["sent"]["start"]["count"], 4)
        self.assertEqual(st["tick"]["last"], ratchet.stamp(at - timedelta(minutes=180)))

    def test_a_working_coordinator_is_left_alone_and_its_backoff_restarts(self):
        st = fresh()
        _, st = after(st, T0, "idle", ["x"])
        self.assertEqual(st["tick"]["sent"]["nudge"]["count"], 1)
        due, st = after(st, T0 + timedelta(minutes=15), "working", ["x"])
        self.assertEqual(due, [])
        self.assertIsNone(st["tick"]["sent"]["nudge"])
        self.assertEqual(after(st, T0 + timedelta(minutes=30), "idle", ["x"])[0], ["nudge"])

    def test_an_idle_coordinator_is_nudged_only_with_work_pending(self):
        self.assertEqual(after(fresh(), T0, "idle")[0], [])
        self.assertEqual(after(fresh(), T0, "idle", ["lane a has a report"])[0], ["nudge"])

    def test_a_lane_past_its_deadline_is_its_own_kind_and_kept_while_it_works(self):
        st = ratchet.step(fresh(), T0, "scout", lane="orc-scout", budget_min=60)
        late = T0 + timedelta(minutes=61)
        self.assertIn("past its deadline", ratchet.past_deadline(st, late))
        self.assertIsNone(ratchet.past_deadline(st, T0 + timedelta(minutes=59)))
        due, st = after(st, late, "idle")
        self.assertEqual(due, ["deadline"])
        _, st = after(st, late + timedelta(minutes=15), "working")
        self.assertEqual(st["tick"]["sent"]["deadline"]["count"], 1)  # still late: not forgotten
        self.assertEqual(after(st, late + timedelta(minutes=30), "idle")[0], [])
        self.assertEqual(after(st, late + timedelta(minutes=45), "idle")[0], ["deadline"])

    def test_a_blocked_coordinator_is_reported_never_nudged(self):
        self.assertEqual(after(fresh(), T0, "blocked", ["x"])[0], ["blocked"])
        self.assertEqual(after(fresh(), T0, "blocked")[0], [])

    def test_an_orchestrator_that_cannot_be_asked_forgets_nothing(self):
        _, st = after(fresh(), T0, "idle", ["x"])
        due, st = after(st, T0 + timedelta(minutes=15), "unreachable", ["x"])
        self.assertEqual(due, ["unreachable"])
        self.assertEqual(st["tick"]["sent"]["nudge"]["count"], 1)

    def test_a_malformed_tick_reads_as_no_record(self):
        st = {**fresh(), "tick": {"last": 3, "sent": {"start": {"count": "x"}, "nudge": []}}}
        self.assertEqual(ratchet.tick_of(st), {"last": None, "sent": {k: None for k in ratchet.TICK_KINDS}})
        self.assertEqual(after(st, T0, "gone")[0], ["start"])
        ratchet.check(after(st, T0, "gone")[1])  # still a readable state

    def test_what_the_ratchet_has_pending(self):
        st = fresh()
        self.assertEqual(ratchet.tick_pending(st, [], None), ["the cycle is idle: start the next one"])
        self.assertEqual(ratchet.tick_pending(st, [], "the owner's queue comes first: x is ready"), [])
        capped = {**fresh(max_items=1), "merges": [{"pr": 1}]}
        self.assertEqual(ratchet.tick_pending(capped, [], None), [])
        self.assertIn("wrap it up with `bosun ratchet drained`", ratchet.tick_pending(ratchet.drain(st, T0), [], None)[0])
        running = ratchet.step(st, T0, "scout", lane="orc-scout")
        self.assertEqual(ratchet.tick_pending(running, ["orc-scout"], None), [])
        self.assertEqual(ratchet.tick_pending(running, [], None),
                         ["the cycle is at scout (no item yet) but its lane orc-scout is not open"])
        draining = ratchet.tick_pending(ratchet.drain(running, T0), ["orc-scout"], None)
        self.assertEqual(draining, ["the period is draining: land or close the running scout (no item yet), "
                                    "then `bosun ratchet drained`"])


class TickCliTest(CliCase):
    def setUp(self):
        super().setUp()
        self.init_project()
        (self.fakebin / "gh").write_text("#!/bin/sh\ncase \"$1 $2\" in\n"
                                         "'pr create') echo https://github.com/example/orchard/pull/50;;\n"
                                         "*) echo '[]';;\nesac\n")
        self.clock = T0
        patcher = mock.patch.object(ratchet, "now", lambda: self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = StateStore()

    def tick(self, rc=0):
        code, out, err = self.run_cli("ratchet", "tick")
        self.assertEqual(code, rc, f"tick -> {code}\nstdout: {out}\nstderr: {err}")
        return out, err

    def ticks(self):
        return [dict(e.data) for e, _ in self.store.read_events() if e.kind == "ratchet.tick"]

    def coord_handle(self):
        coord = self.store.get_coordinator("orchard")
        return next(s.handle for s in bosun_clifake.ORCH.list() if s.handle.address == coord["address"])

    def set_coord(self, status):
        bosun_clifake.ORCH.set_status(self.coord_handle(), status)

    def sent(self):
        return bosun_clifake.ORCH.sent(self.coord_handle())

    def later(self, minutes):
        self.clock += timedelta(minutes=minutes)

    def test_off_does_nothing(self):
        out, _ = self.tick()
        self.assertEqual(out, "")
        self.assertEqual(bosun_clifake.ORCH.list(), [])
        self.assertEqual(self.ticks(), [])

    def test_no_coordinator_is_started_and_told_to_follow_the_ratchet(self):
        self.ok("ratchet", "on")
        out, _ = self.tick()
        self.assertIn("orchard: no coordinator is recorded; starting it", out)
        self.assertEqual(self.store.get_coordinator("orchard")["lane_id"], "orchard-coord")
        (text,) = self.sent()
        self.assertTrue(text.startswith("bosun ratchet tick started you: no coordinator is recorded."), text)
        self.assertIn("Pending: the cycle is idle: start the next one.", text)
        self.assertTrue(text.endswith(END), text)
        self.assertEqual(self.store.get_ratchet("orchard")["tick"]["sent"]["start"]["count"], 1)
        (ev,) = self.ticks()
        self.assertEqual((ev["action"], ev["ok"], ev["count"], ev["project"]), ("start", True, 1, "orchard"))
        self.later(15)
        out, _ = self.tick()  # working now: left alone, and the start backoff restarts
        self.assertIn("orchard: coordinator working; nothing to do", out)
        self.assertEqual(len(bosun_clifake.ORCH.list()), 1)
        self.assertIsNone(self.store.get_ratchet("orchard")["tick"]["sent"]["start"])

    def test_an_exited_coordinator_is_restarted_once_per_backoff(self):
        self.ok("ratchet", "on")
        self.ok("coordinator", "start", "orchard", "--tier", "standard")
        self.set_coord(AgentStatus.EXITED)
        self.tick()
        coord = self.store.get_coordinator("orchard")
        self.assertEqual((coord["address"], coord["tier"]), ("h2", "standard"))  # the same tier again
        self.set_coord(AgentStatus.EXITED)  # it crashed again before the next tick saw it
        self.later(15)
        self.tick()
        self.assertEqual(len(bosun_clifake.ORCH.list()), 2)  # within the backoff: not started again
        self.later(30)
        self.tick()
        self.assertEqual(len(bosun_clifake.ORCH.list()), 3)
        self.assertEqual([e["count"] for e in self.ticks()], [1, 2])

    def test_a_coordinator_the_orchestrator_does_not_list_is_gone(self):
        self.ok("ratchet", "on")
        self.ok("coordinator", "start", "orchard")
        coord = self.store.get_coordinator("orchard")
        self.store.put_coordinator("orchard", {**coord, "address": "h99"})  # a reboot: that terminal is gone
        out, _ = self.tick()
        self.assertIn("coordinator orchard-coord at h99 is unknown; starting it", out)
        self.assertEqual(self.store.get_coordinator("orchard")["address"], "h2")

    def test_an_orchestrator_that_cannot_be_asked_starts_and_sends_nothing(self):
        self.ok("ratchet", "on")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.IDLE)
        with mock.patch.object(bosun_clifake.ORCH, "list", side_effect=PortError("server down")):
            _, err = self.tick(rc=1)
            self.assertIn("the orchestrator could not be asked (server down); nothing started, nothing sent", err)
            self.later(15)
            _, err = self.tick(rc=1)  # still non-zero; recorded once per backoff
            self.assertIn("recorded earlier", err)
        self.assertEqual(len(bosun_clifake.ORCH.list()), 1)
        self.assertEqual(self.sent(), [])
        self.assertEqual([(e["action"], e["ok"]) for e in self.ticks()], [("unreachable", False)])

    def test_an_idle_coordinator_with_work_pending_is_nudged_under_the_backoff(self):
        self.ok("ratchet", "on")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.IDLE)
        self.tick()
        self.assertEqual(self.sent(), ["bosun ratchet tick: you are idle with work pending: the cycle is idle: "
                                       f"start the next one. {END}"])
        self.later(15)
        out, _ = self.tick()
        self.assertIn("nudged recently", out)
        self.assertEqual(len(self.sent()), 1)
        self.later(30)
        self.tick()
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual([(e["action"], e["count"]) for e in self.ticks()], [("nudge", 1), ("nudge", 2)])

    def test_a_working_coordinator_is_left_alone_even_past_the_deadline(self):
        self.ok("ratchet", "on")
        self.ok("coordinator", "start", "orchard")
        self.ok("ratchet", "cycle", "--phase", "scout", "--lane", "orc-scout", "--budget-min", "30")
        self.later(31)
        self.tick()
        self.assertEqual(self.sent(), [])
        self.set_coord(AgentStatus.DONE)
        self.tick()
        (text,) = self.sent()
        self.assertIn("the cycle is at scout (no item yet) but its lane orc-scout is not open", text)
        self.assertIn("the cycle's scout lane orc-scout is past its deadline", text)
        self.assertEqual({e["action"] for e in self.ticks()}, {"nudge"})

    def test_the_end_passed_drains_and_the_coordinator_is_told_to_wrap_up(self):
        self.ok("ratchet", "on", "--until", "23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.IDLE)
        self.later(61)
        self.tick()
        st = self.store.get_ratchet("orchard")
        self.assertEqual(st["phase"], "draining")
        kinds = [e.kind for e, _ in self.store.read_events() if e.kind.startswith("ratchet.")]
        self.assertEqual(kinds, ["ratchet.on", "ratchet.off", "ratchet.tick"])
        (text,) = self.sent()
        self.assertIn("the period is draining: wrap it up with `bosun ratchet drained`", text)

    def test_a_blocked_coordinator_is_reported_and_not_typed_to(self):
        self.ok("ratchet", "on")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.BLOCKED)
        _, err = self.tick(rc=1)
        self.assertIn("is blocked (waiting at a prompt), with work pending", err)
        self.assertEqual(self.sent(), [])
        self.assertEqual([e["action"] for e in self.ticks()], ["blocked"])

    def test_a_lane_report_is_pending_work(self):
        self.ok("ratchet", "on", "--max-items", "1")
        st = self.store.get_ratchet("orchard")
        self.store.put_ratchet("orchard", {**st, "merges": [{"pr": 1, "item": "x", "sha": "abc1234", "at": st["period"]["started"]}]})
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.IDLE)
        self.tick()
        self.assertEqual(self.sent(), [])  # at its cap, nothing pending
        os.environ["BOSUN_LANE"] = "orchard-coord"
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        del os.environ["BOSUN_LANE"]
        rec = self.store.list_lanes("orchard")[0]
        report = Path(rec.workspace.path) / ".bosun" / "lanes" / rec.request.lane_id / "report.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("## Result\nstatus: done\nsummary: built it\n")
        self.tick()
        (text,) = self.sent()
        self.assertIn(f"lane {rec.request.lane_id} has a report not answered yet", text)

    def test_an_unreadable_state_is_reported_and_left_as_it_is(self):
        path = self.tmp / "state" / "bosun" / "orchard" / "ratchet.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        _, err = self.tick(rc=1)
        self.assertIn("orchard: ratchet.json is unreadable", err)
        self.assertEqual(path.read_text(), "{not json")
        self.assertEqual(bosun_clifake.ORCH.list(), [])

    def test_a_lane_never_runs_the_tick(self):
        self.ok("ratchet", "on")
        os.environ["BOSUN_LANE"] = "abc-1"
        try:
            _, err = self.tick(rc=1)
        finally:
            del os.environ["BOSUN_LANE"]
        self.assertIn("lanes never run the ratchet tick", err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])

    def test_the_unit_files_run_the_tick_every_15_minutes(self):
        unit = TESTS.parent / "contrib" / "systemd"
        service = (unit / "bosun-ratchet-tick.service").read_text()
        timer = (unit / "bosun-ratchet-tick.timer").read_text()
        self.assertRegex(service, r"(?m)^ExecStart=.*bosun ratchet tick$")
        self.assertRegex(service, r"(?m)^Type=oneshot$")
        self.assertRegex(timer, r"(?m)^OnUnitActiveSec=15min$")
        self.assertRegex(timer, r"(?m)^Persistent=true$|^OnBootSec=")


if __name__ == "__main__":
    unittest.main()
