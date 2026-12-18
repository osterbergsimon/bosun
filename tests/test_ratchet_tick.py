"""bosun ratchet tick: the watchdog a systemd timer runs (bosun-7qc.4), and its decisions in ratchet.py."""

import json
import os
import signal
import sys
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
sys.path.insert(0, str(TESTS))

from bosun import cli as bosun_cli  # noqa: E402
from bosun import ratchet  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import AgentStatus  # noqa: E402
from bosun.state import StateStore  # noqa: E402
from test_cli import CliCase, git  # noqa: E402
from ghfake import write_gh  # noqa: E402
import bosun_clifake  # noqa: E402
from support import T0, TZ, fresh  # noqa: E402

END = "Read bosun ratchet status and follow bosun-ratchet."


def after(st, at, coord, pending=()):
    """One tick's decision, recorded: (due kinds, the new state)."""
    due, clear, about = ratchet.tick_due(st, at, coord, pending)
    return due, ratchet.tick_record(st, at, due, clear, about)


class TickMachineTest(unittest.TestCase):
    def test_a_gone_coordinator_is_started_with_backoff_45_90_180(self):
        st = fresh()
        waits = []
        at = T0
        for _ in range(3):
            due, st = after(st, at, "gone")
            self.assertEqual(due, ["start"])
            next_at = ratchet.parse_time(st["tick"]["sent"]["start"]["next_at"])
            waits.append(int((next_at - at).total_seconds() // 60))
            self.assertEqual(after(st, next_at - timedelta(minutes=1), "gone")[0], [])  # not before
            at = next_at
        self.assertEqual(waits, [45, 90, 180])
        self.assertEqual(st["tick"]["sent"]["start"]["count"], 3)
        self.assertEqual(st["tick"]["last"], ratchet.stamp(at - timedelta(minutes=180)))
        self.assertEqual(after(st, at, "gone")[0], [])  # the fourth start: the crash-loop breaker holds it

    def test_working_between_nudges_keeps_the_backoff_for_the_same_pending_work(self):
        st, nudges = fresh(), []
        for i in range(24):  # six hours, idle and working on alternate ticks, the same work pending
            at = T0 + timedelta(minutes=15 * i)
            due, st = after(st, at, "idle" if i % 2 == 0 else "working", ["the cycle is idle: start the next one"])
            nudges += [int((at - T0).total_seconds() // 60)] if due else []
        self.assertEqual(nudges, [0, 60, 150, 330])  # due at 45, 135, 315: the next idle tick after each

    def test_the_crash_loop_breaker_stops_starts_and_resets_after_a_full_window(self):
        st, at = fresh(), T0
        for _ in range(3):
            due, st = after(st, at, "gone")
            self.assertEqual(due, ["start"])
            at += timedelta(minutes=15)
            due, st = after(st, at, "working")
            self.assertEqual(due, [])
            at += timedelta(minutes=15)
        self.assertEqual(len(st["tick"]["starts"]), 3)
        due, st = after(st, at, "gone")
        self.assertEqual(due, [])  # the fourth start is refused: the coordinator keeps dying
        due, st = after(st, T0 + timedelta(hours=5, minutes=59), "gone")
        self.assertEqual(due, [])  # still three starts inside the window
        due, st = after(st, T0 + timedelta(hours=6), "gone")
        self.assertEqual(due, ["start"])  # the first start left the window: a full window resets the count
        self.assertEqual(len(st["tick"]["starts"]), 3)

    def test_new_pending_work_restarts_the_backoff_and_none_forgets_it(self):
        _, st = after(fresh(), T0, "idle", ["x"])
        self.assertEqual(after(st, T0 + timedelta(minutes=15), "idle", ["x"])[0], [])
        self.assertEqual(after(st, T0 + timedelta(minutes=15), "idle", ["x", "y"])[0], ["nudge"])
        _, st = after(st, T0 + timedelta(minutes=15), "working", [])
        self.assertIsNone(st["tick"]["sent"]["nudge"])
        self.assertEqual(after(st, T0 + timedelta(minutes=30), "idle", ["x"])[0], ["nudge"])

    def test_a_coordinator_seen_alive_forgets_the_start_backoff(self):
        _, st = after(fresh(), T0, "gone")
        _, st = after(st, T0 + timedelta(minutes=15), "working")
        self.assertIsNone(st["tick"]["sent"]["start"])
        self.assertEqual(after(st, T0 + timedelta(minutes=30), "gone")[0], ["start"])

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

    def test_a_blocked_or_unknown_coordinator_is_reported_never_nudged(self):
        self.assertEqual(after(fresh(), T0, "blocked", ["x"])[0], ["blocked"])
        self.assertEqual(after(fresh(), T0, "blocked")[0], [])
        self.assertEqual(after(fresh(), T0, "unknown", ["x"])[0], ["unknown"])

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

    def test_empty_scouts_hold_the_next_cycle_until_the_focus_changes(self):
        st = ratchet.record_report(fresh(), T0, "scouts-empty")
        self.assertEqual(ratchet.tick_pending(st, [], None, T0), [])
        same = ratchet.change_caps(st, T0, "keep", 3, None, None)  # another cap does not void it
        self.assertEqual(ratchet.tick_pending(same, [], None, T0), [])
        new = ratchet.change_caps(st, T0, "keep", "keep", "new focus", None)
        self.assertEqual(ratchet.tick_pending(new, [], None, T0), ["the cycle is idle: start the next one"])

    def test_empty_scouts_stop_counting_once_the_integration_branch_moves(self):
        """bosun-7qc.59 m4 and review M1: no cycle, so no sync, runs while the hold stands; a tip other than the
        integration sha the away branch last met ends it. That sha is `git.met` (set at `on`, moved by every
        sync, merged or current) or a recorded block's `from`; unknown (an older file): time alone."""
        st = ratchet.record_report({**fresh(), "git": {**fresh()["git"], "met": "s" * 40, "start_sha": "x" * 40}},
                                   T0, "scouts-empty")
        start = ["the cycle is idle: start the next one"]
        at = T0 + timedelta(hours=1)
        self.assertEqual(ratchet.tick_pending(st, [], None, at, integration_tip="s" * 40), [])  # not moved
        self.assertEqual(ratchet.tick_pending(st, [], None, at), [])  # unknown tip: still held
        self.assertEqual(ratchet.tick_pending(st, [], None, at, integration_tip="m" * 40), start)
        old = ratchet.record_report(fresh(), T0, "scouts-empty")  # no `met` recorded: time alone
        self.assertEqual(ratchet.tick_pending(old, [], None, at, integration_tip="m" * 40), [])
        merged, _ = ratchet.synced(st, T0 - timedelta(hours=1), "a" * 40, "b" * 40)
        self.assertEqual(merged["git"]["met"], "a" * 40)
        self.assertEqual(ratchet.tick_pending(merged, [], None, at, integration_tip="a" * 40), [])
        self.assertEqual(ratchet.tick_pending(merged, [], None, at, integration_tip="m" * 40), start)
        current, _ = ratchet.synced(st, T0 - timedelta(hours=1), "c" * 40, None)  # nothing to take, still met
        self.assertEqual(current["git"]["met"], "c" * 40)
        self.assertEqual(ratchet.tick_pending(current, [], None, at, integration_tip="c" * 40), [])
        blocked, _ = ratchet.sync_blocked(merged, T0, "conflict", "x", "d" * 40)  # blocked on d: d is no move
        self.assertEqual(ratchet.tick_pending(blocked, [], None, at, integration_tip="d" * 40), [])
        self.assertEqual(len(ratchet.tick_pending(blocked, [], None, at, integration_tip="m" * 40)), 1)

    def test_a_deferred_lane_open_keeps_its_cycle_and_the_tick_nudges_it(self):
        """bosun-7qc.59 review M2: a gate that defers `lane open` leaves the cycle at its step with its item and
        no lane; the tick nudges it to open again, and its deadline parks it in the end."""
        st = ratchet.step(fresh(), T0, "build", item="faster start", budget_min=60)
        (line,) = ratchet.tick_pending(st, [], None, T0 + timedelta(minutes=1))
        self.assertIn("the cycle is at build (faster start) but no lane is recorded", line)
        self.assertIn("open it again", line)
        due, _ = after(st, T0 + timedelta(minutes=1), "idle", [line])
        self.assertIn("nudge", due)
        self.assertIsNotNone(ratchet.past_deadline(st, T0 + timedelta(minutes=61)))

    def test_the_tick_reads_the_integration_tip_only_while_empty_scouts_hold(self):
        from bosun import away
        from bosun.cli import tick
        st = ratchet.record_report(fresh(), ratchet.now(), "scouts-empty")
        with mock.patch.object(away, "away_tip", return_value="m" * 40) as read:
            self.assertIsNone(tick.integration_tip("orchard", Path("."), fresh()))  # no hold: no fetch
            read.assert_not_called()
            self.assertEqual(tick.integration_tip("orchard", Path("."), st), "m" * 40)
            read.assert_called_once_with(Path("."), st["git"]["integration"])
        with mock.patch.object(away, "away_tip", side_effect=away.AwayError("git fetch failed: offline")), \
                mock.patch("sys.stderr") as err:
            self.assertIsNone(tick.integration_tip("orchard", Path("."), st))  # unreadable: the hold stands
        self.assertIn("orchard: cannot read", "".join(c.args[0] for c in err.write.call_args_list))

    def test_empty_scouts_stop_counting_after_a_sync_took_in_commits_or_24_hours(self):
        st = ratchet.record_report(fresh(), T0, "scouts-empty")
        later = T0 + timedelta(hours=23, minutes=59)
        self.assertEqual(ratchet.tick_pending(st, [], None, later), [])
        start = ["the cycle is idle: start the next one"]
        self.assertEqual(ratchet.tick_pending(st, [], None, T0 + timedelta(hours=24)), start)
        synced, _ = ratchet.synced(st, T0 + timedelta(hours=1), "a" * 40, "b" * 40)
        self.assertEqual(ratchet.tick_pending(synced, [], None, T0 + timedelta(hours=1)), start)
        current, _ = ratchet.synced(st, T0 + timedelta(hours=1), "a" * 40, None)  # nothing taken in: still held
        self.assertEqual(ratchet.tick_pending(current, [], None, T0 + timedelta(hours=1)), [])
        before = {**st, "syncs": [{"from": "a", "sha": "b", "at": ratchet.stamp(T0 - timedelta(hours=1))}]}
        self.assertEqual(ratchet.tick_pending(before, [], None, T0), [])  # a sync before the report does not count

    def test_empty_scouts_never_drain_and_a_fresh_report_after_expiry_notifies_again(self):
        st = ratchet.record_report(fresh(), T0, "scouts-empty")
        again = ratchet.record_report(st, T0 + timedelta(hours=2), "scouts-empty")
        self.assertEqual(again, st)  # still holding: nothing new
        late = T0 + timedelta(hours=25)
        self.assertEqual(ratchet.tick_stalled(st), None)
        self.assertEqual(st["phase"], "on")
        second = ratchet.record_report(st, late, "scouts-empty")
        self.assertEqual(ratchet.reports_of(second), [{"kind": "scouts-empty", "at": ratchet.stamp(late)}])
        self.assertEqual([n["kind"] for n in ratchet.owner_of(second)["pending"]], ["scouts-empty", "scouts-empty"])
        self.assertEqual(ratchet.tick_pending(second, [], None, late), [])
        old = {**fresh(), "reports": [{"kind": "scouts-empty"}]}  # a file from before has no time: holds nothing
        self.assertEqual(ratchet.check(old), old)
        self.assertEqual(ratchet.tick_pending(old, [], None, T0), ["the cycle is idle: start the next one"])

    def test_a_sync_block_is_no_reason_to_idle_the_tick(self):
        blocked = {**fresh(), "blocked": {"outcome": "conflict", "reason": "x", "from": "a", "at": "y"}}
        (line,) = ratchet.tick_pending(blocked, [], None, T0)
        self.assertIn("a sync conflict is recorded: run `bosun ratchet sync` again, then start the next one", line)

    def test_what_the_ratchet_has_pending(self):
        st = fresh()
        self.assertEqual(ratchet.tick_pending(st, [], None, T0), ["the cycle is idle: start the next one"])
        self.assertEqual(ratchet.tick_pending(st, [], "the owner's queue comes first: x is ready", T0), [])
        capped = {**fresh(max_items=1), "merges": [{"pr": 1}]}
        self.assertEqual(ratchet.tick_pending(capped, [], None, T0),
                         ["the period is at its --max-items cap: wrap it up with `bosun ratchet drained`"])
        self.assertIn("wrap it up with `bosun ratchet drained`", ratchet.tick_pending(ratchet.drain(st, T0), [], None, T0)[0])
        stuck = {**ratchet.drain(st, T0), "blocked": {"outcome": "conflict", "reason": "README.md", "from": "x", "at": "y"}}
        self.assertEqual(ratchet.tick_pending(stuck, [], None, T0),
                         ["the period is draining, but a sync conflict blocks the wrap-up (README.md): run "
                          "`bosun ratchet drained` again (it syncs first); the owner has the notice"])
        running = ratchet.step(st, T0, "scout", lane="orc-scout")
        self.assertEqual(ratchet.tick_pending(running, ["orc-scout"], None, T0), [])
        self.assertEqual(ratchet.tick_pending(running, [], None, T0),
                         ["the cycle is at scout (no item yet) but its lane orc-scout is not open"])
        # Draining with the cycle's lane open and at work: nothing yet (its report will be).
        self.assertEqual(ratchet.tick_pending(ratchet.drain(running, T0), ["orc-scout"], None, T0), [])
        self.assertEqual(ratchet.tick_pending(ratchet.drain(running, T0), [], None, T0),
                         ["the cycle is at scout (no item yet) but its lane orc-scout is not open"])

    def test_owner_notices_are_queued_once_per_state_and_use_only_bosun_fields(self):
        blocked = {"outcome": "conflict", "reason": "private /home/owner/README.md", "from": "abc1234",
                   "at": ratchet.stamp(T0)}
        st = {**fresh(), "blocked": blocked}
        one = ratchet.tick_owner_observe(st, T0, "working", False, ratchet.tick_stalled(st))
        (notice,) = ratchet.owner_of(one)["pending"]
        self.assertEqual(notice["kind"], "sync")
        self.assertIn("sync blocked (conflict)", notice["text"])
        self.assertIn("phase on (cycle idle)", notice["text"])
        self.assertIn("no PR", notice["text"])
        self.assertIn("items 0/-", notice["text"])
        self.assertIn(ratchet.stamp(T0), notice["text"])
        self.assertNotIn("private", notice["text"])
        self.assertNotIn("README", notice["text"])
        again = ratchet.tick_owner_observe(one, T0 + timedelta(minutes=15), "working", False,
                                           ratchet.tick_stalled(one))
        self.assertEqual(ratchet.owner_of(again)["pending"], [notice])
        cleared = ratchet.tick_owner_observe({**again, "blocked": None}, T0 + timedelta(minutes=30),
                                             "working", False, None)
        self.assertEqual(ratchet.owner_of(cleared)["sync"], "")
        reblocked = ratchet.tick_owner_observe({**cleared, "blocked": blocked}, T0 + timedelta(minutes=45),
                                               "working", False, None)
        self.assertEqual(len(ratchet.owner_of(reblocked)["pending"]), 2)

    def test_a_stalled_wrap_up_is_announced_after_two_ticks_running(self):
        st = ratchet.drain(fresh(), T0)
        one = ratchet.tick_owner_observe(st, T0, "idle", False, ratchet.tick_stalled(st))
        self.assertEqual(ratchet.owner_of(one)["pending"], [])
        two = ratchet.tick_owner_observe(one, T0 + timedelta(minutes=15), "idle", False, ratchet.tick_stalled(one))
        (notice,) = ratchet.owner_of(two)["pending"]
        self.assertEqual(notice["kind"], "wrap-up")
        self.assertIn("wrap-up stalled: draining", notice["text"])
        self.assertIn("two ticks", notice["text"])
        three = ratchet.tick_owner_observe(two, T0 + timedelta(minutes=30), "idle", False, ratchet.tick_stalled(two))
        self.assertEqual(ratchet.owner_of(three)["pending"], [notice])
        reset = ratchet.tick_owner_observe(three, T0 + timedelta(minutes=45), "idle", False, None)
        self.assertEqual(ratchet.owner_of(reset)["wrap"], {"count": 0, "announced": False})

    def test_a_malformed_owner_record_reads_as_empty(self):
        st = {**fresh(), "tick": {"owner": {"sync": 3, "coord": [], "wrap": {"count": "x"},
                                            "pending": [{"kind": "x"}, "bad"], "drained": {"text": 1},
                                            "stall": 3}}}
        self.assertEqual(ratchet.owner_of(st), {
            "sync": "", "coord": "", "wrap": {"count": 0, "announced": False}, "pending": [], "drained": None,
            "stall": "", "digest": ""})

    def test_no_progress_notice_after_twelve_hours_once_per_stall_and_again_after_progress(self):
        st = ratchet.step(fresh(), T0, "scout", lane="orc-scout", budget_min=30)
        before = ratchet.tick_owner_observe(st, T0 + timedelta(hours=11, minutes=59), "working", False, None)
        self.assertEqual(ratchet.owner_of(before)["pending"], [])
        one = ratchet.tick_owner_observe(before, T0 + timedelta(hours=12), "working", False, None)
        (notice,) = ratchet.owner_of(one)["pending"]
        self.assertEqual(notice["kind"], "no-progress")
        self.assertIn(f"no progress since {ratchet.stamp(T0)}; 0 nudges sent", notice["text"])
        self.assertIn("phase on (cycle scout)", notice["text"])
        two = ratchet.tick_owner_observe(one, T0 + timedelta(hours=12, minutes=15), "working", False, None)
        self.assertEqual(ratchet.owner_of(two)["pending"], [notice])  # the same stall: no second notice
        moved = ratchet.step(two, T0 + timedelta(hours=12, minutes=15), "build", item="x", lane="orc-b1")
        later = ratchet.tick_owner_observe(moved, T0 + timedelta(hours=24, minutes=15), "working", False, None)
        self.assertEqual([n["kind"] for n in ratchet.owner_of(later)["pending"]], ["no-progress", "no-progress"])

    def test_daily_digest_is_queued_once_on_the_first_tick_at_or_after_the_hour(self):
        st = fresh()
        before = datetime(2026, 12, 12, 7, 59, tzinfo=TZ)
        self.assertEqual(ratchet.tick_digest(st, before, (8, 0)), st)
        one = ratchet.tick_digest(st, before + timedelta(minutes=1), (8, 0))
        self.assertEqual(ratchet.owner_of(one)["digest"], "2026-12-12")
        (notice,) = ratchet.owner_of(one)["pending"]
        self.assertEqual(notice["kind"], "digest")
        self.assertTrue(notice["text"].startswith("bosun ratchet digest: last 24h:"))
        self.assertEqual(ratchet.tick_digest(one, before + timedelta(minutes=16), (8, 0)), one)
        next_day = ratchet.tick_digest(one, before + timedelta(days=1, minutes=1), (8, 0))
        self.assertEqual(ratchet.owner_of(next_day)["digest"], "2026-12-13")
        (newest,) = ratchet.owner_of(next_day)["pending"]  # an unposted digest is replaced, never stacked
        self.assertEqual(newest["kind"], "digest")
        self.assertIn("2026-12-13", newest["text"])

    def test_an_unposted_digest_is_replaced_by_the_newest_and_other_notices_stay(self):
        st = fresh()
        st = ratchet.tick_owner_set(st, {**ratchet.owner_of(st), "pending": [{"kind": "sync", "text": "s"}]})
        at = datetime(2026, 12, 12, 8, 0, tzinfo=TZ)
        for days in range(4):  # an outage: nothing posts for four mornings
            st = ratchet.tick_digest(st, at + timedelta(days=days), (8, 0))
        pending = ratchet.owner_of(st)["pending"]
        self.assertEqual([n["kind"] for n in pending], ["sync", "digest"])
        self.assertIn("at 2026-12-15", pending[1]["text"])

    def test_parked_closes_older_than_the_digest_window_are_dropped(self):
        st = fresh()
        for n in range(5):
            at = T0 + timedelta(hours=30 * n)
            st = ratchet.step(st, at, "build", item=f"i{n}")
            st, _ = ratchet.close(st, at, "parked", findings="f")
        self.assertEqual([p["item"] for p in st["parks"]], ["i4"])
        st = ratchet.step(st, T0 + timedelta(hours=130), "build", item="i5")
        st, _ = ratchet.close(st, T0 + timedelta(hours=130), "parked", findings="f")
        self.assertEqual([p["item"] for p in st["parks"]], ["i4", "i5"])  # inside 24 hours: kept
        junk = {**st, "parks": ["x", {"at": "nope"}, *st["parks"]]}
        step = ratchet.step(junk, T0 + timedelta(hours=131), "build", item="i6")
        kept, _ = ratchet.close(step, T0 + timedelta(hours=131), "parked", findings="f")
        self.assertEqual([p["item"] for p in kept["parks"]], ["i4", "i5", "i6"])

    def test_a_capped_period_with_a_sync_block_says_the_block_holds_the_wrap_up(self):
        capped = {**fresh(max_items=1), "merges": [{"pr": 1}],
                  "blocked": {"outcome": "conflict", "reason": "a.py", "from": "a" * 40, "at": ratchet.stamp(T0)}}
        (line,) = ratchet.tick_pending(capped, [], None, T0)
        self.assertIn("at its --max-items cap", line)
        self.assertIn("a sync conflict blocks the wrap-up", line)
        self.assertIn("run `bosun ratchet drained` again (it syncs first); the owner has the notice", line)

    def test_old_state_without_parks_reads_empty_and_a_parked_close_records_it(self):
        st = fresh()
        old = {k: v for k, v in st.items() if k != "parks"}
        self.assertEqual(ratchet.check(old), old)
        parked, _ = ratchet.close(ratchet.step(old, T0, "build", item="x"), T0, "parked", findings="f")
        self.assertEqual(parked["parks"], [{"item": "x", "pr": None, "at": ratchet.stamp(T0)}])
        with self.assertRaises(ratchet.RatchetError):
            ratchet.check({**old, "parks": {}})

    def test_digest_hour_must_be_a_time_of_day(self):
        self.assertEqual(ratchet.parse_digest_hour("06:30"), (6, 30))
        for bad in ("8", "24:00", "08:60", "x"):
            with self.assertRaises(ratchet.RatchetError):
                ratchet.parse_digest_hour(bad)

    def test_digest_text_counts_the_last_24_hours_from_bosun_fields_only(self):
        end = datetime(2026, 12, 12, 12, 0, tzinfo=TZ)
        st = fresh(end=end)
        st = ratchet.step(st, T0, "scout", lane="s")
        st = ratchet.step(st, T0, "build", item="secret item", lane="b")
        st = ratchet.step(st, T0, "review", lane="r", pr=7)
        st = ratchet.step(st, T0, "merge")
        st, _ = ratchet.close(st, T0, "merged", sha="abcdef1", pr=7)
        st = ratchet.step(st, T0, "build", item="private parked item", lane="b2")
        st, _ = ratchet.close(st, T0, "parked", findings="private /home/owner/x")
        st, _ = ratchet.synced(st, T0, "a" * 40, "b" * 40)
        st = ratchet.tick_record(st, T0, ["start", "nudge", "deadline"], [], {})
        st["merges"][0]["checks"] = [{"command": "a", "result": "pass", "seconds": 40.5}, {"command": "b"}]
        st["syncs"][0]["checks"] = [{"command": "a", "result": "pass", "seconds": 20}]
        old = ratchet.stamp(T0 - timedelta(hours=25))
        st = {**st,
              "merges": [*st["merges"], {"pr": 1, "item": "old", "sha": "1111111", "at": old,
                                       "checks": [{"command": "a", "result": "pass", "seconds": 999}]}],
              "parks": [*st["parks"], {"item": "old parked", "pr": None, "at": old}],
              "syncs": [*st["syncs"], {"from": "a" * 40, "sha": "c" * 40, "at": old}]}
        st["tick"]["actions"] = [{"kind": "start", "at": old}, *st["tick"]["actions"]]
        at = datetime(2026, 12, 12, 8, 0, tzinfo=TZ)
        text = ratchet.tick_digest_text(st, at)
        self.assertIn("1 merged, 1 parked, 1 syncs, 2 nudges sent, 1 starts sent", text)
        self.assertIn("checks took 60s;", text)
        self.assertIn("phase on (cycle idle)", text)
        self.assertIn(f"next deadline {ratchet.stamp(end)}", text)
        self.assertIn("items 2/-", text)
        self.assertIn("no PR", text)
        self.assertNotIn("secret", text)
        self.assertNotIn("private", text)
        self.assertNotIn("old", text)

    def test_next_deadline_is_the_earlier_of_the_cycle_and_period(self):
        st = ratchet.step(fresh(end=T0 + timedelta(hours=5)), T0, "scout", lane="s", budget_min=60)
        self.assertEqual(ratchet.next_deadline(st), ratchet.stamp(T0 + timedelta(minutes=60)))
        st2 = ratchet.step(fresh(end=T0 + timedelta(minutes=30)), T0, "scout", lane="s", budget_min=60)
        self.assertEqual(ratchet.next_deadline(st2), ratchet.stamp(T0 + timedelta(minutes=30)))
        self.assertEqual(ratchet.next_deadline(fresh()), "none")

    def test_no_progress_notice_counts_nudges_and_only_applies_while_on(self):
        st = fresh()
        _, st = after(st, T0, "idle", ["x"])
        _, st = after(st, T0 + timedelta(hours=12), "idle", ["x"])
        one = ratchet.tick_owner_observe(st, T0 + timedelta(hours=12), "idle", True, None)
        (notice,) = ratchet.owner_of(one)["pending"]
        self.assertIn("; 2 nudges sent", notice["text"])
        draining = ratchet.drain(st, T0)
        off = ratchet.tick_owner_observe(draining, T0 + timedelta(hours=13), "working", False, None)
        self.assertEqual(ratchet.owner_of(off)["pending"], [])


class TickCliTest(CliCase):
    def setUp(self):
        super().setUp()
        self.init_project("--check", "true")
        write_gh(self.fakebin)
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

    def comments(self):
        return [line for line in self.gh_log() if line.startswith("pr comment")
                and "bosun ratchet notice:" in line]

    def digests(self):
        return [line for line in self.gh_log() if line.startswith("pr comment")
                and "bosun ratchet digest:" in line]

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
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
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

    def refuses(self):
        spec = bosun_clifake.ORCH.spec(self.coord_handle())
        argv = list(spec.argv)
        settings = json.loads(argv[argv.index("--settings") + 1]) if "--settings" in argv else {}
        return settings.get("permissions", {}).get("denyInsteadOfPrompting") is True

    def test_an_idle_coordinator_started_before_the_period_is_restarted_so_it_refuses(self):
        """bosun-7qc.58 M1: the owner types /ratchet on into the coordinator they already run."""
        self.ok("coordinator", "start", "orchard")
        self.assertFalse(self.refuses())
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.set_coord(AgentStatus.WORKING)  # still in its /ratchet on turn: never cut off
        out, _ = self.tick()
        self.assertIn("orchard: coordinator working; nothing to do", out)
        self.assertEqual(len(bosun_clifake.ORCH.list()), 1)
        self.set_coord(AgentStatus.IDLE)
        self.later(15)
        out, _ = self.tick()
        self.assertIn("orchard: coordinator orchard-coord was started without the ratchet's no-prompt "
                      "setting; starting it", out)
        old, new = bosun_clifake.ORCH.list()
        self.assertEqual(old.status, AgentStatus.EXITED)  # stopped first
        self.assertEqual(self.store.get_coordinator("orchard")["address"], new.handle.address)
        self.assertTrue(self.refuses())
        self.assertTrue(self.store.get_coordinator("orchard")["unattended"])
        (text,) = self.sent()
        self.assertTrue(text.endswith(END), text)
        self.set_coord(AgentStatus.IDLE)
        self.later(15)
        self.tick()
        self.assertEqual(len(bosun_clifake.ORCH.list()), 2)  # it has the setting: never restarted for it

    def started_before_the_period(self, status, *on_args):
        self.ok("coordinator", "start", "orchard")
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", *on_args)
        self.set_coord(status)

    def test_a_blocked_coordinator_started_before_the_period_is_restarted_so_it_refuses(self):
        """Its first turn stopped at a prompt: nothing left to cut off but the stuck step."""
        self.started_before_the_period(AgentStatus.BLOCKED)
        out, err = self.tick()
        self.assertIn("orchard: coordinator orchard-coord was started without the ratchet's no-prompt "
                      "setting; starting it", out)
        self.assertNotIn("stopped", out)  # one line per project
        self.assertNotIn("blocked", err)
        old, new = bosun_clifake.ORCH.list()
        self.assertEqual(old.status, AgentStatus.EXITED)
        self.assertTrue(self.refuses())
        stopped = [e for e, _ in self.store.read_events() if e.kind == "coordinator.stopped"]
        self.assertEqual([(e.lane_id, e.data["address"]) for e in stopped], [("orchard-coord", old.handle.address)])

    def test_a_blocked_coordinator_started_with_the_setting_is_left_at_its_prompt(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.BLOCKED)
        _, err = self.tick(rc=1)
        self.assertIn("coordinator orchard-coord is blocked (waiting at a prompt)", err)
        self.assertEqual(len(bosun_clifake.ORCH.list()), 1)

    def test_during_draining_it_is_restarted_too(self):
        self.started_before_the_period(AgentStatus.IDLE)
        self.ok("ratchet", "off")
        self.tick()
        self.assertEqual(len(bosun_clifake.ORCH.list()), 2)
        self.assertTrue(self.refuses())

    def test_within_a_start_backoff_it_is_not_stopped(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.tick()  # starts one: the start backoff runs until it is seen working
        coord = self.store.get_coordinator("orchard")
        self.store.put_coordinator("orchard", {**coord, "unattended": False})
        self.set_coord(AgentStatus.IDLE)
        self.later(15)
        out, _ = self.tick()
        self.assertNotIn("starting it", out)
        self.assertEqual(len(bosun_clifake.ORCH.list()), 1)
        self.assertEqual(bosun_clifake.ORCH.list()[0].status, AgentStatus.IDLE)

    def test_a_failed_stop_keeps_the_record_starts_nothing_and_is_tried_again(self):
        self.started_before_the_period(AgentStatus.IDLE)
        coord = self.store.get_coordinator("orchard")
        with mock.patch.object(bosun_clifake.ORCH, "stop", side_effect=PortError("server down")):
            _, err = self.tick()
        self.assertIn("orchard: could not stop coordinator orchard-coord to start it with the ratchet's "
                      "no-prompt setting (server down); the next tick tries again", err)
        self.assertEqual(self.store.get_coordinator("orchard"), coord)
        self.assertEqual(len(bosun_clifake.ORCH.list()), 1)
        self.later(15)
        out, _ = self.tick()
        self.assertIn("starting it", out)
        self.assertEqual(len(bosun_clifake.ORCH.list()), 2)

    def test_an_attached_session_is_never_started_beside_and_is_replaced_in_a_period(self):
        """bosun-c36: an attached coordinator (a terminal bosun did not spawn, so never listed) is unknown, not
        gone; with the ratchet on, the No prompts restart closes it and starts the ratchet's own."""
        self.ok("coordinator", "start", "orchard")
        bosun_clifake.ORCH.set_status(self.coord_handle(), AgentStatus.EXITED)
        with mock.patch.object(type(bosun_clifake.ORCH), "caller_address", create=True, new=lambda o: "term_new"):
            self.ok("coordinator", "attach", "orchard")
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        with mock.patch.object(bosun_clifake.ORCH, "stop", side_effect=PortError("server down")):
            _, err = self.tick(rc=1)  # unknown with work pending: could not act
        self.assertIn("could not stop coordinator orchard-coord", err)
        self.assertIn("at term_new is an attached session the orchestrator does not list", err)
        self.assertEqual(self.store.get_coordinator("orchard")["address"], "term_new")
        self.assertEqual(len(bosun_clifake.ORCH.list()), 1)  # never one beside it
        self.later(15)
        closed = []
        with mock.patch.object(bosun_clifake.ORCH, "stop", side_effect=lambda h: closed.append(h.address)):
            out, _ = self.tick()
        self.assertEqual(closed, ["term_new"])
        self.assertIn("was started without the ratchet's no-prompt setting; starting it", out)
        coord = self.store.get_coordinator("orchard")
        self.assertEqual((coord["address"], coord.get("attached"), coord["unattended"]), ("h2", None, True))

    def test_an_attached_session_listed_without_a_status_waits_for_its_turn_to_end(self):
        """bosun-3yx m1: an attached terminal the orchestrator lists, but with an unknown status (mid-turn, as
        far as bosun knows), is never closed for the restart; once it reads idle it is."""
        from bosun.model import LaneHandle, LaneStatus
        self.ok("coordinator", "start", "orchard")
        bosun_clifake.ORCH.set_status(self.coord_handle(), AgentStatus.EXITED)
        with mock.patch.object(type(bosun_clifake.ORCH), "caller_address", create=True, new=lambda o: "term_new"):
            self.ok("coordinator", "attach", "orchard")
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        real = bosun_clifake.ORCH.list
        status = [AgentStatus.UNKNOWN]
        listed = lambda: [*real(), LaneStatus(LaneHandle("", "term_new"), status[0])]  # noqa: E731
        closed = []
        with mock.patch.object(bosun_clifake.ORCH, "list", side_effect=listed), \
                mock.patch.object(bosun_clifake.ORCH, "stop", side_effect=lambda h: closed.append(h.address)):
            _, err = self.tick(rc=1)
            self.assertEqual(closed, [])
            self.assertIn("at term_new is listed but its status is unknown", err)
            self.assertEqual(self.store.get_coordinator("orchard")["address"], "term_new")
            status[0] = AgentStatus.IDLE
            self.later(15)
            out, _ = self.tick()
        self.assertEqual(closed, ["term_new"])
        self.assertIn("was started without the ratchet's no-prompt setting; starting it", out)

    def test_a_coordinator_on_a_harness_that_cannot_refuse_is_not_restarted_for_it(self):
        from bosun.builtin.claude import ClaudeHarness
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        with mock.patch.object(ClaudeHarness, "unattended", None):
            self.ok("coordinator", "start", "orchard")
        self.assertIsNone(self.store.get_coordinator("orchard")["unattended"])
        self.set_coord(AgentStatus.IDLE)
        self.tick()
        self.assertEqual(len(bosun_clifake.ORCH.list()), 1)

    def test_an_exited_coordinator_is_restarted_once_per_backoff(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard", "--tier", "standard")
        self.set_coord(AgentStatus.EXITED)
        self.tick()
        coord = self.store.get_coordinator("orchard")
        self.assertEqual((coord["address"], coord["tier"]), ("h2", "standard"))  # the same tier again
        self.set_coord(AgentStatus.EXITED)  # it crashed again before the next tick saw it
        self.later(15)
        _, err = self.tick(rc=1)  # could not act: it waits out the backoff
        self.assertIn("not started again before 2026-12-11T22:45:00+01:00", err)
        self.assertEqual(len(bosun_clifake.ORCH.list()), 2)  # within the backoff: not started again
        self.later(30)
        self.tick()
        self.assertEqual(len(bosun_clifake.ORCH.list()), 3)
        self.assertEqual([e["count"] for e in self.ticks()], [1, 2])

    def test_a_coordinator_the_orchestrator_does_not_list_is_gone(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        coord = self.store.get_coordinator("orchard")
        self.store.put_coordinator("orchard", {**coord, "address": "h99"})  # a reboot: that terminal is gone
        out, _ = self.tick()
        self.assertIn("coordinator orchard-coord at h99 is not listed; starting it", out)
        self.assertEqual(self.store.get_coordinator("orchard")["address"], "h2")

    def test_a_crash_looping_coordinator_is_started_three_times_then_not_again_with_one_notice(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        for i in range(3):
            out, _ = self.tick()
            self.assertIn("starting it", out)
            self.assertEqual(len(bosun_clifake.ORCH.list()), i + 1)
            self.set_coord(AgentStatus.WORKING)
            self.later(15)
            out, _ = self.tick()  # alive: the start backoff resets, the rolling start count does not
            self.assertIn("nothing to do", out)
            self.set_coord(AgentStatus.EXITED)
            self.later(15)
        out, err = self.tick(rc=1)  # fourth gone tick: nothing started, one notice, exit 1
        self.assertEqual(len(bosun_clifake.ORCH.list()), 3)
        self.assertNotIn("starting it", out)
        self.assertIn("coordinator keeps dying (3 starts in 6h)", err)
        (comment,) = self.comments()
        self.assertIn("bosun ratchet notice: the coordinator keeps dying", comment)
        self.assertIn("coordinator keeps dying", comment)
        self.assertIn("PR #50", comment)
        self.assertEqual(len(self.store.get_ratchet("orchard")["tick"]["starts"]), 3)
        self.later(15)
        _, err = self.tick(rc=1)  # same state: still nothing started, no second notice
        self.assertIn("coordinator keeps dying", err)
        self.assertEqual(len(bosun_clifake.ORCH.list()), 3)
        self.assertEqual(len(self.comments()), 1)

    def test_an_orchestrator_that_cannot_be_asked_starts_and_sends_nothing(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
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
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.IDLE)
        self.tick()
        self.assertEqual(self.sent(), ["bosun ratchet tick: you are idle with work pending: the cycle is idle: "
                                       f"start the next one. {END}"])
        self.later(15)
        out, _ = self.tick()
        self.assertIn("the next nudge at 2026-12-11T22:45:00+01:00 at the earliest (backoff)", out)
        self.assertEqual(len(self.sent()), 1)
        self.later(30)
        self.tick()
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual([(e["action"], e["count"]) for e in self.ticks()], [("nudge", 1), ("nudge", 2)])

    def test_a_working_coordinator_is_left_alone_even_past_the_deadline(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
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
        self.assertEqual([e["action"] for e in self.ticks()], ["nudge", "deadline"])  # one message, both recorded

    def test_a_working_coordinator_past_its_deadline_with_no_progress_gets_one_notice(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.WORKING)
        self.ok("ratchet", "cycle", "--phase", "scout", "--lane", "orc-scout", "--budget-min", "30")
        self.later(12 * 60)
        out, _ = self.tick()
        self.assertIn("orchard: coordinator working; nothing to do", out)
        (comment,) = self.comments()
        self.assertIn(f"no progress since {ratchet.stamp(T0)}; 0 nudges sent", comment)
        self.assertIn("phase on (cycle scout)", comment)
        self.assertIn("PR #50", comment)
        self.later(15)
        self.tick()
        self.assertEqual(len(self.comments()), 1)  # the same stall: no second notice

    def test_no_progress_notice_reports_nudges_sent_and_another_stall_after_a_cycle_step(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.IDLE)
        self.tick()  # idle cycle pending: one nudge
        self.later(12 * 60)
        self.tick()  # a second nudge, and the no-progress notice
        (comment,) = self.comments()
        self.assertIn(f"no progress since {ratchet.stamp(T0)}; 2 nudges sent", comment)
        self.ok("ratchet", "cycle", "--phase", "scout", "--lane", "orc-scout", "--budget-min", "30")
        self.later(12 * 60)
        self.tick()
        self.assertEqual(len(self.comments()), 2)  # a new stall after the cycle step
        self.assertIn("no progress since", self.comments()[-1])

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

    def test_a_listed_coordinator_of_unknown_status_is_reported_never_started_beside(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.UNKNOWN)
        _, err = self.tick(rc=1)
        self.assertIn("is listed but its status is unknown", err)
        self.later(15)
        _, err = self.tick(rc=1)
        self.assertIn("recorded earlier", err)
        self.assertEqual(len(bosun_clifake.ORCH.list()), 1)
        self.assertEqual(self.sent(), [])
        self.assertEqual([e["action"] for e in self.ticks()], ["unknown"])

    def test_draining_mid_cycle_with_the_lane_at_work_nudges_nothing(self):
        self.ok("ratchet", "on", "--until", "23:00")
        self.ok("coordinator", "start", "orchard")
        os.environ["BOSUN_LANE"] = "orchard-coord"
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        del os.environ["BOSUN_LANE"]
        lane = self.store.list_lanes("orchard")[0].request.lane_id
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "orchard-abc.2", "--lane", lane)
        self.set_coord(AgentStatus.IDLE)
        for minutes in (61, 45, 90):
            self.later(minutes)
            self.tick()
        self.assertEqual(self.store.get_ratchet("orchard")["phase"], "draining")
        self.assertEqual(self.sent(), [])

    def test_a_blocked_coordinator_is_reported_and_not_typed_to(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.BLOCKED)
        _, err = self.tick(rc=1)
        self.assertIn("is blocked (waiting at a prompt), with work pending", err)
        self.assertEqual(self.sent(), [])
        self.assertEqual([e["action"] for e in self.ticks()], ["blocked"])

    def test_a_lane_report_is_pending_work(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "1")
        st = self.store.get_ratchet("orchard")
        self.store.put_ratchet("orchard", {**st, "merges": [{"pr": 1, "item": "x", "sha": "abc1234", "at": st["period"]["started"]}]})
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.IDLE)
        self.tick()
        self.assertEqual(len(self.sent()), 1)  # at its cap: told to wrap up
        self.assertIn("--max-items cap: wrap it up with `bosun ratchet drained`", self.sent()[0])
        os.environ["BOSUN_LANE"] = "orchard-coord"
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        del os.environ["BOSUN_LANE"]
        rec = self.store.list_lanes("orchard")[0]
        report = Path(rec.workspace.path) / ".bosun" / "lanes" / rec.request.lane_id / "report.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("## Result\nstatus: blocked\nsummary: a question\n")
        self.tick()  # a blocked report is the coordinator's to answer or park: pending too
        self.assertEqual(len(self.sent()), 2)
        self.assertIn(f"lane {rec.request.lane_id} has a report not answered yet", self.sent()[1])

    def test_a_coordinator_start_waits_for_one_already_starting(self):
        import fcntl
        import threading
        lock = self.tmp / "state" / "bosun" / "orchard" / ".coordinator.json.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT)  # another start, in another process, holds it
        fcntl.flock(fd, fcntl.LOCK_EX)
        result = []
        t = threading.Thread(target=lambda: result.append(self.run_cli("coordinator", "start", "orchard")))
        t.start()
        t.join(0.5)
        self.assertTrue(t.is_alive())  # waits: no spawn while the other start runs
        self.assertEqual(bosun_clifake.ORCH.list(), [])
        os.close(fd)
        t.join(10)
        self.assertEqual(result[0][0], 0)
        self.assertIn("waiting for orchard's coordinator lock", result[0][2])
        self.assertEqual(len(bosun_clifake.ORCH.list()), 1)

    def test_an_unreadable_state_is_reported_and_left_as_it_is(self):
        path = self.tmp / "state" / "bosun" / "orchard" / "ratchet.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        _, err = self.tick(rc=1)
        self.assertIn("orchard: ratchet.json is unreadable", err)
        self.assertEqual(path.read_text(), "{not json")
        self.assertEqual(bosun_clifake.ORCH.list(), [])

    def test_a_lane_never_runs_the_tick(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        os.environ["BOSUN_LANE"] = "abc-1"
        try:
            _, err = self.tick(rc=1)
        finally:
            del os.environ["BOSUN_LANE"]
        self.assertIn("lanes never run the ratchet tick", err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])

    def test_a_sync_block_is_announced_once_and_again_after_it_clears(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        blocked = {"outcome": "conflict", "reason": "a lane wrote /home/owner/x", "from": "abc1234",
                   "at": ratchet.stamp(T0)}
        st = self.store.get_ratchet("orchard")
        self.store.put_ratchet("orchard", {**st, "blocked": blocked})
        self.tick()
        (comment,) = self.comments()
        self.assertIn("sync blocked (conflict)", comment)
        self.assertIn("phase on (cycle idle)", comment)
        self.assertIn("items 0/-", comment)
        self.assertIn("PR #50", comment)
        self.assertNotIn("/home/owner", comment)
        self.tick()
        self.assertEqual(len(self.comments()), 1)
        self.store.put_ratchet("orchard", {**self.store.get_ratchet("orchard"), "blocked": None})
        self.tick()
        self.assertEqual(len(self.comments()), 1)
        self.store.put_ratchet("orchard", {**self.store.get_ratchet("orchard"), "blocked": blocked})
        self.tick()
        self.assertEqual(len(self.comments()), 2)

    def test_a_failed_owner_notice_is_retried_on_a_later_tick_and_exits_1(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        blocked = {"outcome": "red", "reason": "x", "from": "abc1234", "at": ratchet.stamp(T0)}
        self.store.put_ratchet("orchard", {**self.store.get_ratchet("orchard"), "blocked": blocked})
        (self.fakebin / "gh-fail").write_text("")
        _, err = self.tick(rc=1)
        self.assertIn("posting the owner notice on PR #50 failed", err)
        self.assertEqual([p["kind"] for p in ratchet.owner_of(self.store.get_ratchet("orchard"))["pending"]],
                         ["sync", "digest"])
        self.later(15)
        _, err = self.tick(rc=1)
        self.assertIn("posting the owner notice on PR #50 failed", err)
        self.assertEqual([p["kind"] for p in ratchet.owner_of(self.store.get_ratchet("orchard"))["pending"]],
                         ["sync", "digest"])
        (self.fakebin / "gh-fail").unlink()
        self.later(15)
        self.tick()
        self.assertEqual(ratchet.owner_of(self.store.get_ratchet("orchard"))["pending"], [])
        self.assertEqual(len(self.comments()), 3)  # two failed attempts, then the post that worked
        self.later(15)
        self.tick()
        self.assertEqual(len(self.comments()), 3)  # nothing new while the state is unchanged

    def test_coordinator_failure_and_recovery_are_each_announced_once(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.BLOCKED)
        _, err = self.tick(rc=1)
        self.assertIn("is blocked", err)
        (comment,) = self.comments()
        self.assertIn("coordinator blocked", comment)
        self.assertIn("the tick could not start or reach it", comment)
        self.later(15)
        self.tick(rc=1)  # same state, within the backoff: no second comment
        self.assertEqual(len(self.comments()), 1)
        self.set_coord(AgentStatus.WORKING)
        self.later(15)
        self.tick()
        self.assertEqual(len(self.comments()), 2)
        self.assertIn("coordinator running again", self.comments()[-1])
        self.set_coord(AgentStatus.UNKNOWN)
        self.tick(rc=1)
        self.assertEqual(len(self.comments()), 3)
        self.assertIn("coordinator unknown", self.comments()[-1])

    def test_an_unreachable_orchestrator_is_announced_once(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.IDLE)
        with mock.patch.object(bosun_clifake.ORCH, "list", side_effect=PortError("server down")):
            _, err = self.tick(rc=1)
            self.assertIn("nothing started, nothing sent", err)
            (comment,) = self.comments()
            self.assertIn("orchestrator unreachable", comment)
            self.later(15)
            self.tick(rc=1)
            self.assertEqual(len(self.comments()), 1)

    def test_a_failed_coordinator_start_is_announced_and_recovery_when_a_later_start_holds(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        with mock.patch.object(bosun_cli.coordinator, "cmd_coordinator_start", side_effect=bosun_cli.CliError("no tier")):
            _, err = self.tick(rc=1)
        self.assertIn("could not start the coordinator", err)
        (comment,) = self.comments()
        self.assertIn("coordinator start failed", comment)
        self.later(15)
        self.tick(rc=1)  # the start backoff is still waiting: no second comment
        self.assertEqual(len(self.comments()), 1)
        self.later(30)  # 45 minutes: the start is due and holds
        self.tick()
        self.assertEqual(len(self.comments()), 2)
        self.assertIn("coordinator running again", self.comments()[-1])

    def test_a_draining_idle_period_is_announced_only_on_the_second_tick(self):
        self.ok("ratchet", "on", "--until", "23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.IDLE)
        self.later(61)
        self.tick()
        self.assertEqual(self.comments(), [])
        self.later(15)
        self.tick()
        (comment,) = self.comments()
        self.assertIn("wrap-up stalled: draining", comment)
        self.assertIn("phase draining", comment)
        self.assertIn("two ticks", comment)
        self.later(15)
        self.tick()
        self.assertEqual(len(self.comments()), 1)

    def test_a_capped_idle_period_is_announced_after_two_ticks_and_resets_when_the_cap_rises(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "1")
        self.ok("coordinator", "start", "orchard")
        st = self.store.get_ratchet("orchard")
        merged = {"pr": 7, "item": "secret lane title", "sha": "abc1234", "at": ratchet.stamp(T0)}
        self.store.put_ratchet("orchard", {**st, "merges": [merged]})
        self.tick()
        self.assertEqual(self.comments(), [])
        self.tick()
        (comment,) = self.comments()
        self.assertIn("wrap-up stalled: at its cap", comment)
        self.assertIn("items 1/1", comment)
        self.assertNotIn("secret lane title", comment)
        self.ok("ratchet", "on", "--continue", "--max-items", "2")
        self.tick()  # no longer at a cap: the two-tick count resets
        self.assertEqual(len(self.comments()), 1)
        self.ok("ratchet", "on", "--continue", "--max-items", "1")
        self.tick()
        self.assertEqual(len(self.comments()), 1)
        self.tick()
        self.assertEqual(len(self.comments()), 2)

    def test_drained_posts_one_wrap_up_comment_and_the_tick_retries_a_failed_post(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "off")
        (self.fakebin / "gh-comment-fail").write_text("")
        rc, out, err = self.run_cli("ratchet", "drained")
        self.assertEqual(rc, 1, f"drained -> {rc}\nstdout: {out}\nstderr: {err}")
        self.assertIn("wrap-up notice", err)
        st = self.store.get_ratchet("orchard")
        self.assertNotEqual(st, {})
        owner = ratchet.owner_of(st)
        self.assertIsNotNone(owner["drained"])
        self.assertEqual(len(owner["pending"]), 1)
        kinds = [e.kind for e, _ in self.store.read_events()]
        self.assertNotIn("ratchet.drained", kinds)
        (self.fakebin / "gh-comment-fail").unlink()
        out, _ = self.tick()
        self.assertIn("drained", out)
        self.assertEqual(self.store.get_ratchet("orchard"), {})
        kinds = [e.kind for e, _ in self.store.read_events()]
        self.assertEqual(kinds.count("ratchet.drained"), 1)
        attempts = self.comments()
        self.assertEqual(len(attempts), 2)
        self.assertIn("period wrapped up", attempts[-1])
        self.assertIn("PR #50", attempts[-1])
        self.tick()  # off now: nothing more
        self.assertEqual(len(self.comments()), 2)

    def test_an_at_cap_drained_whose_notice_fails_drains_and_never_wedges_a_tick(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "1")
        st = self.store.get_ratchet("orchard")
        merged = {"pr": 7, "item": "x", "sha": "abc1234", "at": ratchet.stamp(T0)}
        self.store.put_ratchet("orchard", {**st, "merges": [merged]})
        (self.fakebin / "gh-comment-fail").write_text("")
        rc, out, err = self.run_cli("ratchet", "drained")
        self.assertEqual(rc, 1, f"drained -> {rc}\nstdout: {out}\nstderr: {err}")
        self.assertEqual(self.store.get_ratchet("orchard")["phase"], "draining")  # as its error says
        (self.fakebin / "gh-comment-fail").unlink()
        rc, out, err = self.run_cli("ratchet", "on", "--continue", "--max-items", "2")
        self.assertEqual(rc, 1, f"on --continue -> {rc}\nstdout: {out}\nstderr: {err}")  # draining: refused
        out, _ = self.tick()
        self.assertIn("drained", out)
        self.assertEqual(self.store.get_ratchet("orchard"), {})

    def test_a_drained_marker_the_period_cannot_finish_on_warns_once_named(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        st = self.store.get_ratchet("orchard")
        owner = {**ratchet.owner_of(st), "drained": {"text": "t"}}  # as a state the old `drained` left
        self.store.put_ratchet("orchard", ratchet.tick_owner_set(st, owner))  # on below its caps: refused
        _, err = self.tick(rc=1)
        self.assertIn("orchard: the ratchet is on and below its caps", err)
        self.assertNotIn("orchard: orchard:", err)

    def test_coordinator_scouts_empty_notice_posts_once_is_retried_and_is_validated(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        for argv in (("ratchet", "cycle", "--scouts-empty"),
                     ("ratchet", "cycle", "--phase", "scout", "--scouts-empty"),
                     ("ratchet", "cycle", "--phase", "idle", "--blocked", "--scouts-empty"),
                     ("ratchet", "cycle", "--phase", "idle", "--ask", "orchard-abc.1")):
            rc, out, err = self.run_cli(*argv)
            self.assertEqual(rc, 1, f"bosun {' '.join(argv)} -> {rc}\nstdout: {out}\nstderr: {err}")
        self.assertIn("--scouts-empty goes with --phase idle", self.run_cli("ratchet", "cycle", "--scouts-empty")[2])
        self.assertIn("--ask goes with --close parked", self.run_cli("ratchet", "cycle", "--phase", "idle", "--ask", "x")[2])
        self.assertEqual(self.comments(), [])
        (self.fakebin / "gh-comment-fail").write_text("")
        rc, out, err = self.run_cli("ratchet", "cycle", "--phase", "idle", "--scouts-empty")
        self.assertEqual(rc, 1, f"cycle -> {rc}\nstdout: {out}\nstderr: {err}")
        self.assertIn("posting the owner notice on PR #50 failed", err)
        st = self.store.get_ratchet("orchard")
        self.assertEqual(st["cycle"]["phase"], "idle")
        self.assertEqual([r["kind"] for r in st["reports"]], ["scouts-empty"])
        self.assertIn("at", st["reports"][0])
        self.assertEqual(len(ratchet.owner_of(st)["pending"]), 1)
        self.assertIn("both scout passes came up empty", ratchet.owner_of(st)["pending"][0]["text"])
        (self.fakebin / "gh-comment-fail").unlink()
        out, _ = self.tick()
        self.assertEqual(self.store.get_ratchet("orchard")["tick"]["last"], ratchet.stamp(T0))
        self.assertEqual(ratchet.owner_of(self.store.get_ratchet("orchard"))["pending"], [])
        attempts = self.comments()
        self.assertEqual(len(attempts), 2)  # the failed cycle attempt, then the tick's retry
        self.assertIn("both scout passes came up empty", attempts[-1])
        self.assertIn("PR #50", attempts[-1])
        self.ok("ratchet", "cycle", "--phase", "idle", "--scouts-empty")
        self.assertEqual(len(self.comments()), 2)  # the same state recorded again posts nothing more
        self.assertEqual([r["kind"] for r in self.store.get_ratchet("orchard")["reports"]], ["scouts-empty"])

    def test_coordinator_parked_ask_notice_carries_only_kind_and_issue_id(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "faster status", "--lane", "orc-b1")
        before = self.store.get_ratchet("orchard")
        for bad in ("private /home/owner/README.md", "", "a\nb"):
            rc, out, err = self.run_cli("ratchet", "cycle", "--close", "parked", "--findings", "x", "--ask", bad)
            self.assertEqual(rc, 1, f"ask {bad!r} -> {rc}\nstdout: {out}\nstderr: {err}")
            self.assertIn("--ask needs the item's bosun issue id", err)
            self.assertEqual(self.store.get_ratchet("orchard"), before)  # refused: nothing changed
        out = self.ok("ratchet", "cycle", "--close", "parked",
                      "--findings", "private /home/owner/README.md", "--ask", "orchard-abc.1")
        self.assertIn("cycle idle", out)
        st = self.store.get_ratchet("orchard")
        self.assertEqual(st["reports"], [{"kind": "parked-ask", "issue": "orchard-abc.1"}])
        self.assertEqual(ratchet.owner_of(st)["pending"], [])
        (comment,) = self.comments()
        self.assertIn("an item was parked with a question for the owner", comment)
        self.assertIn("issue orchard-abc.1", comment)
        self.assertIn("PR #50", comment)
        self.assertNotIn("private", comment)
        self.assertNotIn("README", comment)

    def test_an_identical_sync_block_recorded_again_posts_no_second_comment(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        blocked = {"outcome": "conflict", "reason": "r", "from": "abc1234", "at": ratchet.stamp(T0)}
        self.store.put_ratchet("orchard", {**self.store.get_ratchet("orchard"), "blocked": blocked})
        self.tick()
        self.assertEqual(len(self.comments()), 1)
        self.later(45)
        again = {**blocked, "at": ratchet.stamp(self.clock)}  # `sync` failed the same way again
        self.store.put_ratchet("orchard", {**self.store.get_ratchet("orchard"), "blocked": again})
        self.tick()
        self.assertEqual(len(self.comments()), 1)
        moved = {**again, "from": "def5678"}  # a new integration head blocked: a new state
        self.store.put_ratchet("orchard", {**self.store.get_ratchet("orchard"), "blocked": moved})
        self.tick()
        self.assertEqual(len(self.comments()), 2)

    def test_two_runners_flushing_at_once_post_a_notice_once(self):
        import threading
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        blocked = {"outcome": "red", "reason": "r", "from": "abc1234", "at": ratchet.stamp(T0)}
        st = ratchet.tick_owner_observe({**self.store.get_ratchet("orchard"), "blocked": blocked}, T0, "working",
                                        False, None)
        self.store.put_ratchet("orchard", {**st, "git": {**st["git"], "pr": 50}})
        repo = Path(self.store.root)  # gh is patched below: the folder is never used
        posts, other = [], []
        real = bosun_cli.run_tool

        def run_tool(argv, cwd, timeout=120):
            if argv[:3] == ["gh", "pr", "comment"]:
                posts.append(argv)
                if not other:  # the first post: a second runner flushes while it is in flight
                    t = threading.Thread(target=lambda: other.append(
                        bosun_cli.flush_owner_notices("orchard", repo, self.store)))
                    other.append(t)
                    t.start()
                    t.join(0.5)
                return 0, ""
            return real(argv, cwd, timeout)

        with mock.patch.object(bosun_cli.core, "run_tool", run_tool):
            self.assertTrue(bosun_cli.flush_owner_notices("orchard", repo, self.store))
            other[0].join(10)
        self.assertEqual(len(posts), 1)
        self.assertEqual(ratchet.owner_of(self.store.get_ratchet("orchard"))["pending"], [])

    def test_daily_digest_posts_once_on_the_first_tick_after_the_hour_and_again_next_day(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.WORKING)
        self.clock = datetime(2026, 12, 12, 7, 45, tzinfo=TZ)
        self.tick()
        self.later(10)
        self.tick()
        self.assertEqual(self.digests(), [])
        self.later(5)  # the set hour: 08:00
        self.tick()
        (digest,) = self.digests()
        self.assertIn("bosun ratchet digest: last 24h:", digest)
        self.assertIn("phase on (cycle idle)", digest)
        self.assertIn("PR #50", digest)
        self.later(15)
        self.tick()
        self.assertEqual(len(self.digests()), 1)
        self.later(24 * 60)
        self.tick()
        self.assertEqual(len(self.digests()), 2)

    def test_digest_hour_is_configurable_and_validated(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.WORKING)
        self.clock = datetime(2026, 12, 12, 8, 30, tzinfo=TZ)
        self.tick()  # default 08:00: due
        self.assertEqual(len(self.digests()), 1)
        self.later(24 * 60)
        self.run_cli("ratchet", "tick", "--digest-hour", "09:00")
        self.assertEqual(len(self.digests()), 1)  # 08:30 next day is before 09:00
        self.later(30)  # 09:00
        self.run_cli("ratchet", "tick", "--digest-hour", "09:00")
        self.assertEqual(len(self.digests()), 2)
        rc, out, err = self.run_cli("ratchet", "tick", "--digest-hour", "25:00")
        self.assertEqual(rc, 1)
        self.assertIn("not a time of day", err)

    def test_a_failed_digest_post_stays_pending_and_retries_without_a_second_digest(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "orchard")
        self.set_coord(AgentStatus.WORKING)
        self.clock = datetime(2026, 12, 12, 8, 0, tzinfo=TZ)
        (self.fakebin / "gh-comment-fail").write_text("")
        _, err = self.tick(rc=1)
        self.assertIn("posting the digest on PR #50 failed", err)
        self.assertEqual(ratchet.owner_of(self.store.get_ratchet("orchard"))["digest"], "2026-12-12")
        self.assertEqual(len(self.digests()), 1)  # the failed attempt
        (self.fakebin / "gh-comment-fail").unlink()
        self.later(15)
        self.tick()
        self.assertEqual(len(self.digests()), 2)  # the retry
        self.later(15)
        self.tick()
        self.assertEqual(len(self.digests()), 2)  # the same day: no second digest

    def test_a_hung_project_times_out_and_the_projects_after_it_are_still_ticked(self):
        alpha = self.tmp / "alpha"
        alpha.mkdir()
        git("init", "-q", "-b", "main", cwd=alpha)
        (alpha / "README.md").write_text("alpha\n")
        git("add", ".", cwd=alpha)
        git("commit", "-q", "-m", "init", cwd=alpha)
        self.ok("project", "init", "--key", "ALP", "--name", "alpha", cwd=alpha)
        self.store.put_ratchet("alpha", ratchet.start(T0, "main", "abc1234", None, None))
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("coordinator", "start", "alpha")
        self.ok("coordinator", "start", "orchard")
        real_list = bosun_clifake.ORCH.list
        calls = []

        def hang_first():
            calls.append(1)
            if len(calls) == 1:  # alpha's headless orchestrator hangs in list()
                time.sleep(60)
            return real_list()

        with mock.patch.object(ratchet, "TICK_PROJECT_TIMEOUT", 0.2), \
                mock.patch.object(bosun_clifake.ORCH, "list", hang_first):
            out, err = self.tick(rc=1)
        self.assertIn("alpha: the tick timed out after 0.2s", err)
        self.assertIn("orchard: coordinator working; nothing to do", out, f"out={out!r} err={err!r}")
        (event,) = self.ticks()
        self.assertEqual((event["project"], event["action"], event["ok"]), ("alpha", "timeout", False))
        self.assertEqual(event["reason"], "the tick timed out after 0.2s")
        self.assertEqual(self.store.get_ratchet("orchard")["tick"]["last"], ratchet.stamp(T0))
        rc, out, err = self.run_cli("ratchet", "tick", "--digest-hour", "23:00")  # handler restored, lock free
        self.assertEqual(rc, 0, f"tick -> {rc}\nstdout: {out}\nstderr: {err}")
        self.assertIn("alpha: coordinator working; nothing to do", out)
        self.assertIn("orchard: coordinator working; nothing to do", out)

    def test_a_timeout_inside_coordinator_spawn_still_records_it_and_the_next_tick_starts_no_second(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        real_spawn = bosun_clifake.ORCH.spawn
        hung = []

        def spawn_then_hang(spec):
            handle = real_spawn(spec)  # the terminal exists before spawn returns
            if not hung:
                hung.append(1)
                time.sleep(0.4)
            return handle

        with mock.patch.object(ratchet, "TICK_PROJECT_TIMEOUT", 0.2), \
                mock.patch.object(bosun_clifake.ORCH, "spawn", spawn_then_hang):
            rc, out, err = self.run_cli("ratchet", "tick", "--digest-hour", "23:00")
        self.assertEqual(rc, 1, f"tick -> {rc}\nstdout: {out}\nstderr: {err}")
        self.assertIn("orchard: the tick timed out after 0.2s", err)
        self.assertEqual(self.store.get_coordinator("orchard")["lane_id"], "orchard-coord")
        self.assertEqual([s.handle.address for s in bosun_clifake.ORCH.list()], ["h1"])
        self.later(46)
        rc, out, err = self.run_cli("ratchet", "tick", "--digest-hour", "23:00")
        self.assertEqual(rc, 0, f"tick -> {rc}\nstdout: {out}\nstderr: {err}")
        self.assertEqual([s.handle.address for s in bosun_clifake.ORCH.list()], ["h1"])
        self.assertIn("orchard: coordinator working; nothing to do", out)

    def test_a_hang_before_the_spawn_is_cut_by_the_project_limit(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        real_spawn = bosun_clifake.ORCH.spawn
        calls = []

        def counting_spawn(spec):
            calls.append(1)
            return real_spawn(spec)

        with mock.patch.object(ratchet, "TICK_PROJECT_TIMEOUT", 0.2), \
                mock.patch.object(bosun_cli.coordinator, "trust_problem", lambda *a, **k: time.sleep(3)), \
                mock.patch.object(bosun_clifake.ORCH, "spawn", counting_spawn):
            began = time.monotonic()
            rc, out, err = self.run_cli("ratchet", "tick", "--digest-hour", "23:00")
        self.assertEqual(rc, 1, f"tick -> {rc}\nstdout: {out}\nstderr: {err}")
        self.assertLess(time.monotonic() - began, 2.5)
        self.assertIn("orchard: the tick timed out after 0.2s", err)
        self.assertEqual(calls, [])  # cut before the spawn: no terminal made
        self.assertIsNone(self.store.get_coordinator("orchard"))

    def test_a_limit_passed_in_a_spawn_that_then_fails_still_cuts_the_tick(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")

        def slow_failing_spawn(spec):
            time.sleep(0.4)
            raise PortError("spawn failed")

        with mock.patch.object(ratchet, "TICK_PROJECT_TIMEOUT", 0.2), \
                mock.patch.object(bosun_clifake.ORCH, "spawn", slow_failing_spawn), \
                mock.patch.object(bosun_cli.tick, "flush_owner_notices", lambda *a, **k: time.sleep(3)):
            began = time.monotonic()
            rc, out, err = self.run_cli("ratchet", "tick", "--digest-hour", "23:00")
        self.assertEqual(rc, 1, f"tick -> {rc}\nstdout: {out}\nstderr: {err}")
        self.assertLess(time.monotonic() - began, 2.5)
        reason = "the tick timed out after 0.2s (the coordinator start had failed: spawn failed)"
        self.assertIn(f"orchard: {reason}", err)
        self.assertEqual([e["reason"] for e in self.ticks()], [reason])
        self.ok("coordinator", "start", "orchard")  # no expiry left over to cut a start outside a tick

    def test_an_interrupt_in_a_spawn_past_the_limit_stops_the_tick_and_is_not_a_timeout(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")

        def slow_interrupted_spawn(spec):
            time.sleep(0.4)
            raise KeyboardInterrupt

        with mock.patch.object(ratchet, "TICK_PROJECT_TIMEOUT", 0.2), \
                mock.patch.object(bosun_clifake.ORCH, "spawn", slow_interrupted_spawn):
            rc, out, err = self.run_cli("ratchet", "tick", "--digest-hour", "23:00")
        self.assertEqual(rc, 130, f"tick -> {rc}\nstdout: {out}\nstderr: {err}")
        self.assertNotIn("timed out", err)
        self.ok("coordinator", "start", "orchard")  # no expiry left over to cut a start outside a tick

    def test_the_tick_leaves_sigalrm_unblocked_for_the_processes_a_start_runs(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        real_spawn = bosun_clifake.ORCH.spawn
        masks = []

        def spawn_and_look(spec):
            masks.append(signal.pthread_sigmask(signal.SIG_BLOCK, set()))
            return real_spawn(spec)

        with mock.patch.object(bosun_clifake.ORCH, "spawn", spawn_and_look):
            rc, out, err = self.run_cli("ratchet", "tick", "--digest-hour", "23:00")
        self.assertEqual(rc, 0, f"tick -> {rc}\nstdout: {out}\nstderr: {err}")
        self.assertEqual(len(masks), 1)
        self.assertNotIn(signal.SIGALRM, masks[0])

    def test_the_unit_files_run_the_tick_every_15_minutes(self):
        unit = TESTS.parent / "contrib" / "systemd"
        service = (unit / "bosun-ratchet-tick.service").read_text()
        timer = (unit / "bosun-ratchet-tick.timer").read_text()
        self.assertRegex(service, r"(?m)^ExecStart=.*bosun ratchet tick$")
        self.assertRegex(service, r"(?m)^Type=oneshot$")
        self.assertRegex(service, r"(?m)^TimeoutStartSec=1h$")
        self.assertRegex(timer, r"(?m)^OnUnitActiveSec=15min$")
        self.assertRegex(timer, r"(?m)^Persistent=true$|^OnBootSec=")


if __name__ == "__main__":
    unittest.main()
