"""bosun ratchet on|off|status|cycle|drained, and the state machine under it (src/bosun/ratchet.py)."""

import dataclasses
import hashlib
import json
import os
import re
import subprocess
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
sys.path.insert(0, str(TESTS))

from bosun import cli, ratchet, ratchet_summary  # noqa: E402
from bosun.cli import ratchet as ratchet_cli  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import Queue  # noqa: E402
from bosun.ratchet import RatchetError  # noqa: E402
from bosun.state import StateStore  # noqa: E402
from test_cli import CliCase, git  # noqa: E402
from ghfake import write_gh  # noqa: E402
import bosun_clifake  # noqa: E402
from support import T0, TZ, fresh  # noqa: E402



def walk_to_merge(st, item="faster status"):
    st = ratchet.step(st, T0, "scout", lane="orc-scout")
    st = ratchet.step(st, T0, "build", item=item, lane="orc-build")
    st = ratchet.step(st, T0, "review", lane="orc-build-r1", pr=7)
    return ratchet.step(st, T0, "merge")


class MachineTest(unittest.TestCase):
    def test_start_is_on_with_an_away_branch_and_an_idle_cycle(self):
        st = fresh(3)
        self.assertEqual(ratchet.check(st), st)
        self.assertEqual((st["phase"], st["git"]["branch"], st["cycle"]["phase"]), ("on", "away/2026-12-11", "idle"))
        self.assertEqual(st["caps"]["max_items"], 3)

    def test_check_refuses_other_versions_and_shapes(self):
        for bad in ({}, {**fresh(), "v": 2}, {**fresh(), "phase": "wrapped"}, {**fresh(), "merges": None}, []):
            with self.assertRaises(RatchetError):
                ratchet.check(bad)

    def test_a_file_from_before_sync_reads_as_never_synced_and_unblocked(self):
        st = fresh()
        old = {k: v for k, v in st.items() if k not in ("syncs", "blocked")}
        self.assertEqual(ratchet.check(old), old)
        self.assertIsNone(ratchet.why_no_new_cycle(old))
        new, data = ratchet.synced(old, T0, "a" * 40, "b" * 40)
        self.assertEqual((new["syncs"], new["merges"], data["outcome"]), ([{"from": "a" * 40, "sha": "b" * 40,
                                                                             "at": ratchet.stamp(T0)}], [], "merged"))
        blocked, _ = ratchet.sync_blocked(new, T0, "red", "check failed", "c" * 40)
        self.assertIsNone(ratchet.why_no_new_cycle(blocked))  # a block holds no cycle back
        self.assertEqual(ratchet.step(blocked, T0, "scout")["cycle"]["phase"], "scout")
        self.assertIn("sync red: cycles go on unsynced", ratchet.describe(blocked))
        cleared, _ = ratchet.synced(blocked, T0, "d" * 40, None)  # a later clean sync clears it
        self.assertIsNone(cleared["blocked"])
        with self.assertRaises(RatchetError):
            ratchet.check({**st, "syncs": {}})

    def test_coordinator_only_states_record_kind_and_bosun_id_only(self):
        st = fresh()
        self.assertEqual(ratchet.check({k: v for k, v in st.items() if k != "reports"})["v"], 1)  # old file reads empty
        one = ratchet.record_report(st, T0, "scouts-empty")
        self.assertEqual(ratchet.reports_of(one), [{"kind": "scouts-empty", "at": ratchet.stamp(T0)}])
        (notice,) = ratchet.owner_of(one)["pending"]
        self.assertEqual(notice["kind"], "scouts-empty")
        self.assertIn("both scout passes came up empty", notice["text"])
        again = ratchet.record_report(one, T0 + timedelta(minutes=15), "scouts-empty")
        self.assertEqual(again, one)  # the same state again queues nothing
        self.assertEqual(len(ratchet.owner_of(again)["pending"]), 1)
        asked = ratchet.record_report(one, T0 + timedelta(minutes=15), "parked-ask", "orchard-abc.1")
        self.assertEqual(ratchet.reports_of(asked),
                         [{"kind": "scouts-empty", "at": ratchet.stamp(T0)}, {"kind": "parked-ask", "issue": "orchard-abc.1"}])
        self.assertEqual([n["kind"] for n in ratchet.owner_of(asked)["pending"]], ["scouts-empty", "parked-ask"])
        self.assertIn("an item was parked with a question for the owner", ratchet.owner_of(asked)["pending"][1]["text"])
        self.assertIn("issue orchard-abc.1", ratchet.owner_of(asked)["pending"][1]["text"])
        self.assertEqual(ratchet.record_report(asked, T0 + timedelta(minutes=30), "parked-ask", "orchard-abc.1"), asked)
        with self.assertRaises(RatchetError):
            ratchet.record_report(st, T0, "parked-ask", "private /home/owner/README.md")
        with self.assertRaises(RatchetError):
            ratchet.record_report(st, T0, "parked-ask")
        with self.assertRaises(RatchetError):
            ratchet.record_report(st, T0, "scouts-empty", "orchard-abc.1")
        for bad in ([{"kind": "unknown"}], [{"kind": "parked-ask"}], "nope"):
            with self.assertRaises(RatchetError):
                ratchet.check({**st, "reports": bad})

    def test_until_takes_a_time_of_day_or_an_iso_time(self):
        self.assertEqual(ratchet.parse_until("07:30", T0), datetime(2026, 12, 12, 7, 30, tzinfo=TZ))
        self.assertEqual(ratchet.parse_until("23:15", T0), datetime(2026, 12, 11, 23, 15, tzinfo=TZ))
        self.assertEqual(ratchet.parse_until("2026-12-12T08:00:00+01:00", T0),
                         datetime(2026, 12, 12, 8, 0, tzinfo=TZ))
        for bad in ("25:00", "tomorrow", "2026-12-01T00:00:00+01:00", "0d", "3x", "d", "99999999w", "9999999999999999999d"):
            with self.assertRaises(RatchetError):
                ratchet.parse_until(bad, T0)

    def test_until_takes_a_relative_duration_or_none(self):
        self.assertEqual(ratchet.parse_until("12h", T0), T0 + timedelta(hours=12))
        self.assertEqual(ratchet.parse_until("3d", T0), T0 + timedelta(days=3))
        self.assertEqual(ratchet.parse_until("2W", T0), T0 + timedelta(weeks=2))
        self.assertIsNone(ratchet.parse_until("none", T0))

    def test_max_items_takes_a_count_or_none(self):
        self.assertEqual(ratchet.parse_max_items("4"), 4)
        self.assertIsNone(ratchet.parse_max_items("none"))
        for bad in ("0", "-1", "many"):
            with self.assertRaises(RatchetError):
                ratchet.parse_max_items(bad)

    def test_end_time_drains_on_the_first_read_after_it(self):
        st = fresh(end=T0 + timedelta(hours=1))
        same, moved = ratchet.settle(st, T0 + timedelta(minutes=59))
        self.assertFalse(moved)
        self.assertEqual(same["phase"], "on")
        later, moved = ratchet.settle(st, T0 + timedelta(hours=1))
        self.assertTrue(moved)
        self.assertEqual(later["phase"], "draining")
        self.assertEqual(later["period"]["ended"], ratchet.stamp(T0 + timedelta(hours=1)))

    def test_a_full_cycle_counts_one_merge(self):
        st = walk_to_merge(fresh())
        self.assertEqual((st["cycle"]["lane"], st["cycle"]["reviewer"], st["cycle"]["round"]),
                         ("orc-build", "orc-build-r1", 1))
        st, data = ratchet.close(st, T0 + timedelta(minutes=30), "merged", sha="def4567")
        self.assertEqual(st["cycle"]["phase"], "idle")
        self.assertEqual(st["cycle"]["last_outcome"], "merged")
        self.assertEqual(st["merges"], [{"pr": 7, "item": "faster status", "sha": "def4567",
                                         "at": ratchet.stamp(T0 + timedelta(minutes=30))}])
        self.assertEqual((data["outcome"], data["rounds"], data["lane_minutes"]), ("merged", 1, 30))

    def test_max_items_refuses_a_new_scout_once_reached(self):
        st, _ = ratchet.close(walk_to_merge(fresh(max_items=1)), T0, "merged", sha="def4567")
        self.assertIn("--max-items 1 reached", ratchet.cap_reached(st))
        with self.assertRaisesRegex(RatchetError, "max-items 1 reached"):
            ratchet.step(st, T0, "scout")
        with self.assertRaisesRegex(RatchetError, "max-items 1 reached"):
            ratchet.step(st, T0, "build", item="another")

    def test_a_draining_period_starts_no_new_lane_but_lands_the_running_one(self):
        st = ratchet.step(ratchet.step(fresh(), T0, "scout"), T0, "build", item="x")
        st = ratchet.drain(st, T0)
        with self.assertRaisesRegex(RatchetError, "draining"):
            ratchet.step(ratchet.step(st, T0, "idle"), T0, "scout")
        st = ratchet.step(ratchet.step(st, T0, "review", pr=8), T0, "merge")
        st, _ = ratchet.close(st, T0, "merged", sha="abcdef1")
        self.assertEqual(len(st["merges"]), 1)

    def test_phases_go_in_order(self):
        st = fresh()
        with self.assertRaisesRegex(RatchetError, "at idle; next is scout, build, idle, not review"):
            ratchet.step(st, T0, "review")
        st = ratchet.step(st, T0, "scout")
        with self.assertRaisesRegex(RatchetError, "needs the --item"):
            ratchet.step(st, T0, "build")

    def test_a_new_lane_gets_a_deadline_and_a_fix_round_keeps_it(self):
        st = ratchet.step(fresh(), T0, "scout", budget_min=60)
        self.assertEqual(st["cycle"]["deadline"], ratchet.stamp(T0 + timedelta(minutes=60)))
        later = T0 + timedelta(minutes=10)
        st = ratchet.step(st, later, "build", item="x", lane="orc-b")
        self.assertEqual(st["cycle"]["deadline"], ratchet.stamp(later + timedelta(minutes=240)))
        st = ratchet.step(st, later, "review", lane="orc-b-r1")
        st = ratchet.step(st, T0 + timedelta(hours=2), "build")
        self.assertEqual(st["cycle"]["deadline"], ratchet.stamp(later + timedelta(minutes=240)))
        self.assertEqual(st["cycle"]["lane"], "orc-b")

    def test_two_review_rounds_then_park(self):
        st = ratchet.step(ratchet.step(fresh(), T0, "build", item="x"), T0, "review")
        st = ratchet.step(ratchet.step(st, T0, "build"), T0, "review")
        self.assertEqual(st["cycle"]["round"], 2)
        st = ratchet.step(st, T0, "build")
        with self.assertRaisesRegex(RatchetError, "park it"):
            ratchet.step(st, T0, "review")
        with self.assertRaisesRegex(RatchetError, "needs --findings"):
            ratchet.close(st, T0, "parked")
        with self.assertRaisesRegex(RatchetError, "at most 4000"):
            ratchet.close(st, T0, "parked", findings="x" * 4001)
        st, data = ratchet.close(st, T0, "parked", findings="tests flaky on CI")
        self.assertEqual((st["cycle"]["phase"], st["merges"], data["findings"]), ("idle", [], "tests flaky on CI"))

    def test_merged_needs_the_merge_phase_a_sha_and_a_pr(self):
        st = ratchet.step(ratchet.step(fresh(), T0, "build", item="x"), T0, "review", pr=9)
        with self.assertRaisesRegex(RatchetError, "only a merge closes as merged"):
            ratchet.close(st, T0, "merged", sha="abcdef1")
        st = ratchet.step(st, T0, "merge")
        with self.assertRaisesRegex(RatchetError, "needs --sha"):
            ratchet.close(st, T0, "merged")

    def test_drain_needs_off_or_a_cap_and_an_idle_cycle(self):
        st = fresh(max_items=1)
        with self.assertRaisesRegex(RatchetError, "run `bosun ratchet off`"):
            ratchet.may_drain(st)
        busy = ratchet.drain(ratchet.step(st, T0, "scout"), T0)
        with self.assertRaisesRegex(RatchetError, "a cycle is at scout"):
            ratchet.may_drain(busy)
        ratchet.may_drain(ratchet.drain(st, T0))
        capped, _ = ratchet.close(walk_to_merge(st), T0, "merged", sha="abcdef1")
        ratchet.may_drain(capped)  # on, but at its cap

    def test_continue_changes_only_what_is_given(self):
        st = ratchet.change_caps(fresh(max_items=1), T0, "keep", 5, None, None)
        self.assertEqual((st["caps"]["max_items"], st["period"]["end"]), (5, None))
        kept = ratchet.change_caps(st, T0, "keep", "keep", "f", None)
        self.assertEqual(kept["caps"]["max_items"], 5)
        self.assertIsNone(ratchet.change_caps(st, T0, "keep", None, None, None)["caps"]["max_items"])
        with self.assertRaisesRegex(RatchetError, "draining"):
            ratchet.change_caps(ratchet.drain(st, T0), T0, "keep", 6, None, None)


class DenyHitsTest(unittest.TestCase):
    def assert_denies(self, glob, *paths):
        self.assertEqual(ratchet.deny_hits(paths, [glob]), list(paths))

    def test_a_folder_name_denies_what_is_under_it(self):
        self.assert_denies(".github", ".github/workflows/ci.yml")

    def test_a_trailing_slash_denies_what_is_under_the_folder(self):
        self.assert_denies(".github/", ".github/workflows/ci.yml")
        self.assert_denies("secrets/", "secrets/key.txt", "secrets/a/b")

    def test_a_leading_dot_slash_or_slash_is_the_repo_root(self):
        self.assert_denies("./deploy.toml", "deploy.toml")
        self.assert_denies("/deploy.toml", "deploy.toml")

    def test_a_leading_double_star_also_matches_at_the_root(self):
        self.assert_denies("**/.env", ".env", "app/.env")

    def test_a_double_star_folder_also_matches_no_folder(self):
        self.assert_denies("src/**/x.py", "src/x.py", "src/a/b/x.py")
        self.assert_denies("src/**/gen/**/x.py", "src/gen/a/x.py", "src/a/gen/x.py")

    def test_a_folder_name_does_not_deny_a_longer_name(self):
        self.assertEqual(ratchet.deny_hits([".github-notes.md"], [".github"]), [])
        self.assertEqual(ratchet.deny_hits(["mysecrets/a"], ["secrets/"]), [])


class StoreTest(unittest.TestCase):
    def test_update_ratchet_writes_deletes_and_leaves_alone(self):
        import tempfile
        from bosun.state import DELETE
        store = StateStore(tempfile.mkdtemp(prefix="bosun-ratchet-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(store.root)])
        self.assertEqual(store.update_ratchet("demo", lambda old: ({"v": 1, "seen": old}, "w")), "w")
        self.assertEqual(store.get_ratchet("demo"), {"v": 1, "seen": {}})
        self.assertEqual(store.update_ratchet("demo", lambda old: (None, old["v"])), 1)
        store.update_ratchet("demo", lambda old: (DELETE, None))
        self.assertEqual(store.get_ratchet("demo"), {})
        self.assertEqual([p.name for p in (store.root / "demo").iterdir()], [".ratchet.json.lock"])

    def test_a_held_lock_says_it_waits(self):
        import contextlib
        import fcntl
        import io
        import os
        import tempfile
        import threading
        store = StateStore(tempfile.mkdtemp(prefix="bosun-ratchet-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(store.root)])
        (store.root / "demo").mkdir()
        fd = os.open(store.root / "demo" / ".ratchet.json.lock", os.O_WRONLY | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            t = threading.Thread(target=store.update_ratchet, args=("demo", lambda old: ({"v": 1}, None)))
            t.start()
            t.join(0.5)
            self.assertTrue(t.is_alive())  # waits
            os.close(fd)
            t.join(5)
        self.assertIn("waiting for demo's ratchet lock", err.getvalue())
        self.assertEqual(store.get_ratchet("demo"), {"v": 1})


class RatchetCliTest(CliCase):
    def setUp(self):
        super().setUp()
        self.init_project("--check", "true")
        # gh: `pr create` answers with a PR url, `pr view` returns the stored body, and calls are logged.
        write_gh(self.fakebin)
        self.clock = T0
        patcher = mock.patch.object(ratchet, "now", lambda: self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = StateStore()

    def refused(self, *argv):
        rc, out, err = self.run_cli(*argv)
        self.assertEqual(rc, 1, f"bosun {' '.join(argv)} -> {rc}\nstdout: {out}\nstderr: {err}")
        return err

    def events(self):
        return [(e.kind, dict(e.data)) for e, _ in self.store.read_events() if e.kind.startswith("ratchet.")]

    def remote_branch(self, branch):
        return subprocess.run(["git", "ls-remote", "--heads", "origin", branch], cwd=self.repo,
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_on_cuts_the_away_branch_opens_the_draft_pr_and_records_it(self):
        main = self.head()
        out = self.ok("ratchet", "on", "--max-items", "2", "--until", "07:00", "--focus", "speed")
        self.assertIn("orchard: on · away/2026-12-11 · PR #50 · items 0/2 · until 2026-12-12T07:00:00+01:00", out)
        st = self.store.get_ratchet("orchard")
        self.assertEqual((st["git"]["branch"], st["git"]["integration"], st["git"]["pr"]),
                         ("away/2026-12-11", "main", 50))
        self.assertEqual(st["owner"]["focus"], "speed")
        start = st["git"]["start_sha"]
        self.assertIn(start, self.remote_branch("away/2026-12-11"))
        git("fetch", "-q", "origin", cwd=self.repo)
        log = subprocess.run(["git", "log", "--format=%P %s", "-1", start], cwd=self.repo,
                             capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(log, f"{main} away: start 2026-12-11")
        self.assertEqual(self.head(), main)  # the main checkout is not touched
        create = [c for c in self.gh_log() if c.startswith("pr create")]
        self.assertEqual(len(create), 1)
        self.assertIn("--draft --base main --head away/2026-12-11 --title away: 2026-12-11 (orchard)", create[0])
        self.assertEqual(self.events(), [("ratchet.on", {"project": "orchard", "branch": "away/2026-12-11",
                                                         "pr": 50, "end": "2026-12-12T07:00:00+01:00",
                                                         "max_items": 2, "continued": False})])

    def test_the_empty_scouts_hold_stands_while_main_never_moves(self):
        """bosun-7qc.59 review M1: the hold compares main's tip with the integration sha the away branch met
        (at `on`, the start commit's parent), never with the start commit itself."""
        from bosun import away
        main = self.head()
        self.ok("ratchet", "on", "--until", "07:00")
        st = self.store.get_ratchet("orchard")
        self.assertEqual(st["git"]["met"], main)
        tip = away.away_tip(self.repo, "main")
        self.assertEqual(tip, main)
        at = ratchet.now()
        held = ratchet.record_report(st, at, "scouts-empty")
        later = at + timedelta(minutes=5)
        self.assertTrue(ratchet.scouts_empty_holds(held, later, tip))
        self.assertEqual(ratchet.tick_pending(held, [], None, later, tip), [])
        self.assertFalse(ratchet.scouts_empty_holds(held, later, "f" * 40))  # main moved
        self.assertFalse(ratchet.scouts_empty_holds(held, at + timedelta(hours=24), tip))  # the 24-hour path

    def test_on_without_until_is_refused_and_changes_nothing(self):
        err = self.refused("ratchet", "on")
        self.assertIn("needs --until", err)
        self.assertIn("3d", err)
        self.assertIn("none", err)
        self.assertEqual(self.store.get_ratchet("orchard"), {})
        self.assertEqual(self.remote_branch("away/2026-12-11"), "")

    def test_on_takes_a_duration_and_continue_switches_end_and_cap_both_ways(self):
        self.ok("ratchet", "on", "--until", "3d", "--max-items", "2")
        st = self.store.get_ratchet("orchard")
        self.assertEqual(st["period"]["end"], ratchet.stamp(T0 + timedelta(days=3)))
        self.ok("ratchet", "on", "--continue", "--until", "none", "--max-items", "none")
        st = self.store.get_ratchet("orchard")
        self.assertEqual((st["period"]["end"], st["caps"]["max_items"]), (None, None))
        self.assertIn("items 0/- · until off", self.ok("ratchet", "status"))
        self.ok("ratchet", "on", "--continue", "--until", "2w")
        self.assertIsNotNone(self.store.get_ratchet("orchard")["period"]["end"])
        self.assertIsNone(self.store.get_ratchet("orchard")["caps"]["max_items"])
        self.assertIn("--max-items", self.refused("ratchet", "on", "--continue", "--max-items", "lots"))

    def test_on_until_none_starts_a_period_with_no_end(self):
        self.ok("ratchet", "on", "--until", "none")
        st = self.store.get_ratchet("orchard")
        self.assertEqual((st["phase"], st["period"]["end"], st["caps"]["max_items"]), ("on", None, None))

    def test_on_continue_needs_no_until_and_keeps_the_end(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        end = self.store.get_ratchet("orchard")["period"]["end"]
        self.ok("ratchet", "on", "--continue", "--max-items", "3")
        self.assertEqual(self.store.get_ratchet("orchard")["period"]["end"], end)

    def test_on_refuses_a_project_with_no_checks_and_changes_nothing(self):
        toml = self.repo / ".bosun" / "project.toml"
        toml.write_text("".join(l for l in toml.read_text().splitlines(True) if not l.startswith("checks")))
        err = self.refused("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertIn("names no checks", err)
        self.assertIn("checks = [", err)
        self.assertEqual(self.store.get_ratchet("orchard"), {})
        self.assertEqual(self.remote_branch("away/2026-12-11"), "")
        self.assertEqual([c for c in self.gh_log() if c.startswith("pr create")], [])

    def test_on_warns_about_a_check_not_on_path_and_still_starts(self):
        toml = self.repo / ".bosun" / "project.toml"
        toml.write_text(toml.read_text().replace('checks = ["true"]', 'checks = ["true", "no-such-tool-556 --x", "./nope.sh"]'))
        self.assertIn("no-such-tool-556", toml.read_text())
        self.beat(1)
        rc, _, err = self.run_cli("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("check `no-such-tool-556 --x` is not found on PATH", err)
        self.assertIn("check `./nope.sh` is not found on PATH", err)
        self.assertNotIn("check `true`", err)
        self.assertNotEqual(self.store.get_ratchet("orchard"), {})

    def away_toml(self, replace=None, extra=""):
        toml = self.repo / ".bosun" / "project.toml"
        text = toml.read_text()
        if replace:
            text = text.replace('checks = ["true"]', replace)
        toml.write_text(text + extra)
        self.beat(1)

    def test_on_warns_about_an_away_check_not_on_path(self):
        self.away_toml(extra='away_checks = ["no-such-tool-1yo"]\n')
        rc, _, err = self.run_cli("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("check `no-such-tool-1yo` is not found on PATH; every away merge and drop would fail it", err)

    def test_on_says_a_missing_check_fails_only_syncs_when_away_checks_gate_the_merges(self):
        self.away_toml('checks = ["no-such-tool-1yo2"]', 'away_checks = ["true"]\n')
        rc, _, err = self.run_cli("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("check `no-such-tool-1yo2` is not found on PATH; every sync would fail it", err)

    def test_on_refuses_an_empty_away_checks(self):
        self.away_toml(extra="away_checks = []\n")
        rc, _, err = self.run_cli("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertNotEqual(rc, 0)
        self.assertIn("away_checks must name at least one", err)
        self.assertEqual(self.store.get_ratchet("orchard"), {})

    def claude_json(self, trusted):
        home = Path(os.environ["HOME"])
        home.mkdir(parents=True, exist_ok=True)
        (home / ".claude.json").write_text(json.dumps(
            {"projects": {str(self.repo): {"hasTrustDialogAccepted": trusted}}}))

    def test_on_refuses_an_untrusted_checkout_and_changes_nothing(self):
        self.claude_json(False)
        err = self.refused("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertIn("has not trusted", err)
        self.assertEqual(self.store.get_ratchet("orchard"), {})
        self.assertEqual(self.remote_branch("away/2026-12-11"), "")
        self.claude_json(True)
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")

    def beat(self, ago_min):
        ratchet_cli.write_heartbeat(self.store, self.clock - timedelta(minutes=ago_min))

    def test_on_warns_when_no_tick_ran_yet(self):
        rc, _, err = self.run_cli("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("no `bosun ratchet tick` has run on this machine", err)
        self.assertIn("none recorded", err)

    def test_on_warns_when_the_last_tick_is_older_than_30_minutes(self):
        self.beat(31)
        rc, _, err = self.run_cli("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("last ran 31 min ago", err)

    def test_on_is_quiet_after_a_recent_tick(self):
        self.beat(29)
        rc, _, err = self.run_cli("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("tick", err)

    def test_on_warns_when_gh_is_not_signed_in_and_still_starts(self):
        self.beat(1)
        (self.fakebin / "gh").write_text("#!/bin/sh\n[ \"$1\" = auth ] && { echo 'You are not logged in' >&2; exit 1; }\n"
                                         "echo https://example.test/o/r/pull/50\n")
        rc, _, err = self.run_cli("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("gh auth status failed", err)
        self.assertIn("You are not logged in", err)
        self.assertNotEqual(self.store.get_ratchet("orchard"), {})

    def test_on_continue_does_not_recheck(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.claude_json(False)
        self.ok("ratchet", "on", "--continue", "--max-items", "3")

    def test_the_tick_writes_the_heartbeat_even_with_every_ratchet_off(self):
        self.assertIsNone(ratchet_cli.heartbeat_age(self.store, self.clock))
        self.ok("ratchet", "tick")
        self.assertEqual(ratchet_cli.heartbeat_age(self.store, self.clock + timedelta(minutes=5)),
                         timedelta(minutes=5))

    def test_a_failing_heartbeat_write_does_not_fail_the_tick(self):
        with mock.patch.object(ratchet_cli, "atomic_write", side_effect=OSError("read-only")):
            rc, _, err = self.run_cli("ratchet", "tick")
        self.assertEqual(rc, 0, err)
        self.assertIn("the tick heartbeat could not be written (read-only)", err)

    def test_on_twice_is_refused_and_continue_changes_the_caps(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "1")
        self.assertIn("already on for orchard on away/2026-12-11; change its caps with `on --continue`",
                      self.refused("ratchet", "on", "--until", "2027-12-31T23:00"))
        out = self.ok("ratchet", "on", "--continue", "--max-items", "4")
        self.assertIn("items 0/4", out)
        self.assertEqual(len([c for c in self.gh_log() if c.startswith("pr create")]), 1)
        self.assertEqual([d["continued"] for k, d in self.events()], [False, True])

    def test_on_over_a_draining_period_points_at_the_wrap_up_not_continue(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "off")
        err = self.refused("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertIn("draining", err)
        self.assertIn("`bosun ratchet drained`", err)
        self.assertNotIn("--continue", err)

    def test_on_refuses_bad_caps_before_touching_git(self):
        self.assertIn("--max-items must be 1 or more", self.refused("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "0"))
        self.assertIn("not a time of day", self.refused("ratchet", "on", "--until", "24:00"))
        self.assertEqual(self.remote_branch("away/2026-12-11"), "")
        self.assertEqual(self.store.get_ratchet("orchard"), {})

    def test_on_refuses_an_away_branch_that_is_already_on_origin(self):
        git("push", "-q", "origin", "HEAD:refs/heads/away/2026-12-11", cwd=self.repo)
        self.assertIn("origin already has away/2026-12-11", self.refused("ratchet", "on", "--until", "2027-12-31T23:00"))
        self.assertEqual(self.store.get_ratchet("orchard"), {})

    def test_on_without_gh_still_starts_and_drained_opens_the_pr(self):
        (self.fakebin / "gh-fail").write_text("")
        rc, out, err = self.run_cli("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("no draft summary PR yet", err)
        self.assertIsNone(self.store.get_ratchet("orchard")["git"]["pr"])
        self.ok("ratchet", "off")
        self.assertIn("could not open the draft summary PR", self.refused("ratchet", "drained"))
        self.assertNotEqual(self.store.get_ratchet("orchard"), {})  # nothing changed
        (self.fakebin / "gh-fail").unlink()
        self.assertIn("ready for the owner", self.ok("ratchet", "drained"))

    def test_on_is_refused_from_a_lane(self):
        with mock.patch.dict("os.environ", {"BOSUN_LANE": "abc-1"}):
            self.assertIn("lanes never run the ratchet", self.refused("ratchet", "on", "--until", "2027-12-31T23:00"))

    def test_status_shows_off_then_on(self):
        self.assertEqual(self.ok("ratchet", "status"), "orchard: off\n")
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "3")
        self.assertIn("orchard: on · away/2026-12-11 · PR #50 · items 0/3 · until 2027-12-31T23:00:00",
                      self.ok("ratchet", "status"))
        rows = json.loads(self.ok("ratchet", "status", "--json"))
        self.assertEqual((rows[0]["project"], rows[0]["phase"], rows[0]["caps"]), ("orchard", "on", {"max_items": 3}))
        shown = self.status()["projects"][0]["ratchet"]
        self.assertEqual((shown["on"], shown["phase"]), (True, "idle"))
        self.assertTrue(shown["until"].startswith("2027-12-31T23:00:00"))  # the local offset varies

    def test_status_says_an_unreadable_state_and_on_never_overwrites_it(self):
        path = self.store.root / "orchard" / "ratchet.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        rc, out, _ = self.run_cli("ratchet", "status")
        self.assertEqual(rc, 1)
        self.assertIn("orchard: unreadable:", out)
        self.assertIn("unreadable", self.refused("ratchet", "on", "--until", "2027-12-31T23:00"))
        self.assertIn("unreadable", self.refused("ratchet", "off"))
        self.assertIn("unreadable", self.refused("ratchet", "cycle"))
        path.write_text(json.dumps({"v": 9}))
        self.assertIn("version 9", self.refused("ratchet", "on", "--until", "2027-12-31T23:00"))
        self.assertEqual(path.read_text(), json.dumps({"v": 9}))
        self.assertIsNone(self.status()["projects"][0]["ratchet"])

    def test_a_falsy_json_value_is_unreadable_not_off(self):
        path = self.store.root / "orchard" / "ratchet.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        for text in ("{}", "null", "[]", "false", '""', "0"):
            with self.subTest(text=text):
                path.write_text(text)
                rc, out, _ = self.run_cli("ratchet", "status")
                self.assertEqual(rc, 1)
                self.assertIn("orchard: unreadable:", out)
                self.assertIn("unreadable", self.refused("ratchet", "on", "--until", "2027-12-31T23:00"))
                self.assertIn("unreadable", self.refused("ratchet", "off"))
                self.assertEqual(path.read_text(), text)
                self.assertFalse(cli.tick_project("orchard", Path("."), self.store, mock.Mock()))
                self.assertIn("unreadable", self.refused("ratchet", "land", "--pr", "50", "--head", "a" * 40))

    def test_the_end_time_drains_on_the_next_read(self):
        self.ok("ratchet", "on", "--until", "23:00")
        self.clock = T0 + timedelta(hours=1)
        self.assertEqual(self.status()["projects"][0]["ratchet"]["phase"], "draining")  # shown, not written
        self.assertEqual(self.store.get_ratchet("orchard")["phase"], "on")
        self.assertIn("orchard: draining", self.ok("ratchet", "status"))
        self.assertEqual(self.store.get_ratchet("orchard")["phase"], "draining")
        self.assertIn(("ratchet.off", {"project": "orchard", "reason": "end", "branch": "away/2026-12-11"}),
                      self.events())
        self.assertIn("draining", self.refused("ratchet", "cycle", "--phase", "scout"))

    def test_off_drains_and_drained_closes_with_the_summary(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertIn("the ratchet is on and below its caps", self.refused("ratchet", "drained"))
        self.assertIn("orchard: draining", self.ok("ratchet", "off"))
        self.assertIn("orchard: draining", self.ok("ratchet", "off"))  # again: no change, no event
        summary = self.tmp / "summary.md"
        summary.write_text("Two items landed.\n")
        out = self.ok("ratchet", "drained", "--summary-file", str(summary))
        self.assertIn("orchard: drained; 0 item(s); PR #50 (away/2026-12-11 into main) ready for the owner", out)
        log = "\n".join(self.gh_log())
        self.assertIn("api --method PATCH repos/{owner}/{repo}/pulls/50", log)
        body = (self.fakebin / "pr-body.txt").read_text()
        self.assertIn("The ratchet's work on orchard", body)
        self.assertIn("Two items landed.", body)
        self.assertIn("pr ready 50", log)
        comments = [c for c in self.gh_log() if c.startswith("pr comment")]
        self.assertEqual(len(comments), 1)
        self.assertIn("bosun ratchet notice: the period wrapped up", comments[0])
        self.assertIn("PR #50", comments[0])
        self.assertEqual(self.store.get_ratchet("orchard"), {})
        self.assertEqual(self.ok("ratchet", "status"), "orchard: off\n")
        self.assertEqual([k for k, _ in self.events()], ["ratchet.on", "ratchet.off", "ratchet.drained"])
        self.assertIn("already off", self.ok("ratchet", "off"))
        self.assertIn("the ratchet is off for orchard", self.refused("ratchet", "drained"))

    def test_cycle_records_each_step_and_max_items_stops_the_next(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "1")
        self.ok("ratchet", "cycle", "--phase", "scout", "--lane", "orc-s1")
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "faster status", "--lane", "orc-b1")
        self.ok("ratchet", "cycle", "--phase", "review", "--lane", "orc-b1-r1", "--pr", "61")
        self.ok("ratchet", "cycle", "--phase", "merge")
        cycle = json.loads(self.ok("ratchet", "cycle"))
        self.assertEqual((cycle["phase"], cycle["item"], cycle["pr"], cycle["round"]), ("merge", "faster status", 61, 1))
        self.clock = T0 + timedelta(minutes=45)
        out = self.ok("ratchet", "cycle", "--close", "merged", "--sha", "abcdef1234")
        self.assertIn("items 1/1", out)
        self.assertIn("no new cycle (--max-items 1 reached (1 merged)); wrap up with `bosun ratchet drained`", out)
        closed = [d for k, d in self.events() if k == "ratchet.cycle" and "outcome" in d]
        self.assertEqual(closed, [{"project": "orchard", "outcome": "merged", "item": "faster status", "pr": 61,
                                   "rounds": 1, "lane": "orc-b1", "lane_minutes": 45, "sha": "abcdef1234"}])
        self.assertIn("max-items 1 reached", self.refused("ratchet", "cycle", "--phase", "scout"))
        self.assertEqual(self.store.get_ratchet("orchard")["cycle"]["phase"], "idle")
        self.assertIn("drained; 1 item(s); PR #50", self.ok("ratchet", "drained"))  # at its cap: no `off` needed

    def test_cycle_refusals_are_one_line_and_change_nothing(self):
        self.assertIn("the ratchet is off for orchard", self.refused("ratchet", "cycle", "--phase", "scout"))
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        before = self.store.get_ratchet("orchard")
        self.assertIn("next is scout, build, idle, not merge", self.refused("ratchet", "cycle", "--phase", "merge"))
        self.assertIn("no cycle to close", self.refused("ratchet", "cycle", "--close", "parked", "--findings", "x"))
        self.assertIn("give --phase or --close", self.refused("ratchet", "cycle", "--phase", "idle", "--close", "parked"))
        self.assertEqual(self.store.get_ratchet("orchard"), before)

    def stateful_gh(self):
        """gh as GitHub is: `pr create` makes PR #50 once (no url when create-no-url is there); `pr list`
        finds it; the body lives in pr-body.txt and `pr edit` and `gh api` fail with their markers."""
        write_gh(self.fakebin)

    def test_drained_keeps_the_pr_gh_made_when_the_body_edit_fails(self):
        self.stateful_gh()
        (self.fakebin / "create-no-url").write_text("")
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")  # gh made PR #50 but said nothing useful: found by `pr list`
        self.assertEqual(self.store.get_ratchet("orchard")["git"]["pr"], 50)
        self.store.update_ratchet("orchard", lambda st: ({**st, "git": {**st["git"], "pr": None}}, None))
        self.ok("ratchet", "off")
        summary = self.tmp / "s.md"
        summary.write_text("done\n")
        (self.fakebin / "api-fail").write_text("")
        (self.fakebin / "edit-fail").write_text("")
        err = self.refused("ratchet", "drained", "--summary-file", str(summary))
        self.assertIn("writing the summary into PR #50 failed (gh: edit failed); still draining", err)
        self.assertEqual(self.store.get_ratchet("orchard")["git"]["pr"], 50)  # known now
        self.assertNotIn("pr ready 50", self.gh_log())
        (self.fakebin / "api-fail").unlink()
        (self.fakebin / "edit-fail").unlink()
        self.assertIn("PR #50 (away/2026-12-11 into main) ready for the owner",
                      self.ok("ratchet", "drained", "--summary-file", str(summary)))
        self.assertIn("pr ready 50", self.gh_log())
        self.assertEqual(self.store.get_ratchet("orchard"), {})

    def test_a_bad_time_in_the_state_is_unreadable_not_a_crash(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.store.update_ratchet("orchard", lambda st: ({**st, "period": {**st["period"], "end": "tomorrow"}}, None))
        rc, out, err = self.run_cli("status", "--json")
        self.assertEqual(rc, 0, err)
        self.assertIsNone(json.loads(out)["projects"][0]["ratchet"])
        self.assertIn("period.end 'tomorrow'", err)
        rc, out, _ = self.run_cli("ratchet", "status")
        self.assertEqual(rc, 1)
        self.assertIn("unreadable", out)

    def test_a_lanes_read_shows_the_lazy_end_without_writing_it(self):
        self.ok("ratchet", "on", "--until", "23:00")
        self.clock = T0 + timedelta(hours=2)
        with mock.patch.dict("os.environ", {"BOSUN_LANE": "abc-1"}):
            self.assertIn("orchard: draining", self.ok("ratchet", "status"))
            self.assertEqual(json.loads(self.ok("ratchet", "cycle"))["phase"], "idle")
        self.assertEqual(self.store.get_ratchet("orchard")["phase"], "on")
        self.assertEqual([k for k, _ in self.events()], ["ratchet.on"])
        self.assertIn("orchard: draining", self.ok("ratchet", "status"))  # not a lane: written
        self.assertEqual(self.store.get_ratchet("orchard")["phase"], "draining")

    def test_on_names_a_start_commit_left_by_an_on_that_did_not_finish(self):
        tree = subprocess.run(["git", "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "away: start 2026-12-11"],
                              cwd=self.repo, capture_output=True, text=True, check=True).stdout.strip()
        git("push", "-q", "origin", f"{tree}:refs/heads/away/2026-12-11", cwd=self.repo)
        err = self.refused("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertIn("holding only the start commit of an `on` that did not finish", err)
        self.assertIn("git push origin --delete away/2026-12-11", err)

    def test_drained_waits_for_the_running_cycle(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "x")
        self.ok("ratchet", "off")
        self.assertIn("a cycle is at build (x)", self.refused("ratchet", "drained"))
        self.ok("ratchet", "cycle", "--close", "parked", "--findings", "ran out of time")
        self.ok("ratchet", "drained")


    def add_merge(self, pr=61, item="faster status", sha="abcdef1234567890", issue="orchard-abc.1"):
        def change(st):
            merge = {"pr": pr, "item": item, "sha": sha, "at": ratchet.stamp(T0)}
            if issue:
                merge["issue"] = issue
            return {**st, "merges": [*st["merges"], merge]}, None
        self.store.update_ratchet("orchard", change)

    def region_content(self, body, name):
        state, m = ratchet_summary._find_region(body, name)
        self.assertEqual(state, "ok", body)
        return m.group(2)

    def test_on_creates_marked_generated_regions_with_counts(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "2")
        body = self.pr_body()
        self.assertIn("The ratchet's work on orchard", body)
        self.assertIn("<!-- bosun:away-summary digest=", body)
        self.assertIn("<!-- /bosun:away-summary -->", body)
        self.assertIn("<!-- bosun:away-items digest=", body)
        self.assertIn("<!-- /bosun:away-items -->", body)
        self.assertIn("items 0/2", self.region_content(body, "away-items"))
        self.assertIn("- nothing merged yet", self.region_content(body, "away-items"))
        digest = re.search(r"<!-- bosun:away-items digest=([0-9a-f]{64}) -->", body).group(1)
        self.assertEqual(digest, hashlib.sha256(self.region_content(body, "away-items").encode()).hexdigest())

    def test_drained_refreshes_the_regions_keeps_outside_text_and_the_summary(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "3")
        self.add_merge()
        body = self.pr_body()
        (self.fakebin / "pr-body.txt").write_text(body + "\nOwner note outside the markers.\n")
        self.ok("ratchet", "off")
        summary = self.tmp / "summary.md"
        summary.write_text("Two weeks, one item landed.\n")
        self.ok("ratchet", "drained", "--summary-file", str(summary))
        after = self.pr_body()
        self.assertIn("Owner note outside the markers.", after)
        self.assertEqual(self.region_content(after, "away-summary"), "Two weeks, one item landed.")
        items = self.region_content(after, "away-items")
        self.assertIn("items 1/3", items)
        self.assertIn("#61 faster status", items)
        self.assertIn("`abcdef123456`", items)
        self.assertIn("issue orchard-abc.1", items)
        self.assertIn("api --method PATCH repos/{owner}/{repo}/pulls/50", "\n".join(self.gh_log()))
        self.assertNotIn("pr edit", "\n".join(self.gh_log()))

    def test_a_hand_edited_items_region_is_left_alone_and_warns(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.add_merge()
        body = self.pr_body()
        state, m = ratchet_summary._find_region(body, "away-items")
        self.assertEqual(state, "ok")
        edited = body[:m.start(2)] + "- #61 edited by a human" + body[m.end(2):]
        (self.fakebin / "pr-body.txt").write_text(edited)
        self.ok("ratchet", "off")
        summary = self.tmp / "summary.md"
        summary.write_text("Summary from the coordinator.\n")
        rc, out, err = self.run_cli("ratchet", "drained", "--summary-file", str(summary))
        self.assertEqual(rc, 0, err)
        self.assertIn("away-items region was edited by hand; left as it is", err)
        after = self.pr_body()
        self.assertEqual(self.region_content(after, "away-items"), "- #61 edited by a human")
        self.assertEqual(self.region_content(after, "away-summary"), "Summary from the coordinator.")

    def test_a_hand_edited_summary_region_is_left_alone_and_warns_even_without_a_new_summary(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        body = self.pr_body()
        state, m = ratchet_summary._find_region(body, "away-summary")
        edited = body[:m.start(2)] + "my own summary" + body[m.end(2):]
        (self.fakebin / "pr-body.txt").write_text(edited)
        self.add_merge()
        self.ok("ratchet", "off")
        rc, out, err = self.run_cli("ratchet", "drained")
        self.assertEqual(rc, 0, err)
        self.assertIn("away-summary region was edited by hand; left as it is", err)
        self.assertEqual(self.region_content(self.pr_body(), "away-summary"), "my own summary")

    def test_the_summary_region_is_shortened_to_8000_characters_and_never_fails(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "off")
        summary = self.tmp / "summary.md"
        summary.write_text("x" * 9000)
        out = self.ok("ratchet", "drained", "--summary-file", str(summary))
        self.assertIn("drained", out)
        body = self.pr_body()
        content = self.region_content(body, "away-summary")
        self.assertLessEqual(len(content), 8000)
        self.assertIn("shortened to fit", content)
        self.assertLessEqual(len(body), 60000)

    def test_body_writes_fall_back_from_gh_api_to_pr_edit(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        body = self.pr_body()
        self.assertIn("away-items", body)
        (self.fakebin / "api-fail").write_text("")
        self.add_merge()
        self.ok("ratchet", "off")
        summary = self.tmp / "summary.md"
        summary.write_text("Fallback summary.\n")
        self.ok("ratchet", "drained", "--summary-file", str(summary))
        log = "\n".join(self.gh_log())
        self.assertIn("api --method PATCH", log)
        self.assertIn("pr edit 50 --body ", log)
        self.assertIn("Fallback summary.", self.region_content(self.pr_body(), "away-summary"))

    def test_a_long_owner_note_outside_the_markers_is_counted_in_the_body_limit(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.add_merge()
        note = "owner note " + "x" * 58000
        (self.fakebin / "pr-body.txt").write_text(self.pr_body() + "\n" + note + "\n")
        self.ok("ratchet", "off")
        self.assertIn("drained", self.ok("ratchet", "drained"))
        after = self.pr_body()
        self.assertLessEqual(len(after), ratchet_summary.BODY_MAX)
        self.assertIn("x" * 1000, after)
        items = self.region_content(after, "away-items")
        self.assertIn("items 1/-", items)
        self.assertIn("#61 faster status", items)

    def test_item_line_survives_damaged_checks_and_fences_backticks(self):
        base = {"pr": 1, "item": "x", "sha": "a" * 40}
        for bad in ("bad", ["bad"], 5, [None]):
            self.assertNotIn("checks", ratchet_summary._item_line({**base, "checks": bad}))
        line = ratchet_summary._item_line(
            {**base, "checks": [{"command": "pytest `x`\n -q", "result": "pass", "seconds": 12.4}]})
        self.assertIn("checks: `` pytest `x` -q `` pass 12s", line)

    def test_close_stores_the_items_paths_sorted_and_without_them_stores_none(self):
        st = walk_to_merge(fresh())
        st, _ = ratchet.close(st, T0, "merged", sha="def4567", paths=["b.py", "a.py", "b.py"])
        self.assertEqual(st["merges"][0]["paths"], ["a.py", "b.py"])
        st = walk_to_merge(fresh())
        st, _ = ratchet.close(st, T0, "merged", sha="def4567")
        self.assertNotIn("paths", st["merges"][0])

    def test_an_item_sharing_files_with_earlier_items_names_them(self):
        merges = [{"pr": 12, "item": "a", "sha": "a" * 40, "paths": ["x.py", "y.py"]},
                  {"pr": 13, "item": "b", "sha": "b" * 40, "paths": ["z.py"]},
                  {"pr": 14, "item": "c", "sha": "c" * 40, "paths": ["y.py", "z.py"]}]
        lines = ratchet_summary._items_region_content({**fresh(), "merges": merges}, 10000).splitlines()
        item_lines = [ln for ln in lines if ln.startswith("- #")]
        self.assertNotIn("shares files", item_lines[0])
        self.assertNotIn("shares files", item_lines[1])
        self.assertIn("shares files with #12, #13", item_lines[2])

    def test_old_merges_without_paths_render_and_never_flag(self):
        merges = [{"pr": 1, "item": "a", "sha": "a" * 40}, {"pr": 2, "item": "b", "sha": "b" * 40, "paths": ["x"]},
                  {"pr": 3, "item": "c", "sha": "c" * 40, "paths": "damaged"}]
        text = ratchet_summary._items_region_content({**fresh(), "merges": merges}, 10000)
        self.assertNotIn("shares files", text)
        self.assertIn("#3 c", text)

    def test_the_overlap_is_found_even_when_earlier_items_are_shortened_away(self):
        merges = [{"pr": i, "item": "item " + "x" * 200, "sha": "a" * 40, "paths": ["same.py"]} for i in range(1, 60)]
        text = ratchet_summary._items_region_content({**fresh(), "merges": merges}, 3000)
        self.assertIn("earlier item(s) not shown", text)
        self.assertIn("shares files with #", text.splitlines()[-1])

    def test_crlf_body_is_normalised_before_markers_and_digest(self):
        st = fresh(max_items=3)
        st = {**st, "merges": [{"pr": 41, "item": "faster status", "sha": "abcdef123456", "at": ratchet.stamp(T0)}]}
        body = ratchet_summary.summary_body("orchard", st)
        crlf = body.replace("\n", "\r\n")
        state, m = ratchet_summary._find_region(crlf, "away-items")
        self.assertEqual(state, "ok")
        new_items = ratchet_summary._items_region_content({**st, "merges": []}, 10000)
        new, status = ratchet_summary._refresh_region(crlf, "away-items", new_items)
        self.assertEqual(status, "updated")
        self.assertNotIn("\r\n", new)
        self.assertEqual(ratchet_summary._find_region(new, "away-items")[0], "ok")

    def test_a_summary_containing_a_marker_is_escaped_not_read_as_edited(self):
        summary = "hello\n<!-- /bosun:away-summary -->\nmore"
        body = ratchet_summary.summary_body("orchard", fresh(), summary)
        new, status = ratchet_summary._refresh_region(
            body, "away-summary", ratchet_summary._summary_region_content(summary))
        self.assertEqual(status, "same")

    def test_body_content_is_shortened_to_the_60000_limit_with_the_newest_items(self):
        st = fresh(max_items=2000)
        st = {**st, "merges": [{"pr": i, "item": "item " + str(i) + " " + "x" * 300,
                                "sha": f"{i:040x}", "at": ratchet.stamp(T0)} for i in range(1000)]}
        body = ratchet_summary.summary_body("orchard", st, "s" * 9000)
        self.assertLessEqual(len(body), ratchet_summary.BODY_MAX)
        self.assertIn("earlier item(s) not shown", body)
        self.assertIn("#999", body)
        self.assertNotIn("#0 ", body)
        self.assertLessEqual(len(ratchet_summary._summary_region_content("s" * 9000)),
                             ratchet_summary.SUMMARY_MAX)


class QueueCliTest(CliCase):
    """bosun-7qc.15: the owner's queue in status, and ahead of the ratchet."""

    def setUp(self):
        super().setUp()
        self.init_project("--check", "true")
        self.queue = Queue()
        self.store = StateStore()

    def queueing(self, **parts):
        """Give the fake tracker a queue() with these issue ids in each part."""
        issues = bosun_clifake.FakeTracker.issues
        self.queue = Queue(**{part: tuple(issues[i] for i in ids) for part, ids in parts.items()})
        patcher = mock.patch.object(bosun_clifake.FakeTracker, "queue", lambda tracker: self.queue, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def refused(self, phase="scout", *more):
        rc, out, err = self.run_cli("ratchet", "cycle", "--phase", phase, *more)
        self.assertEqual(rc, 1, f"stdout: {out}\nstderr: {err}")
        return err

    def phase(self):
        return self.store.get_ratchet("orchard")["cycle"]["phase"]

    def test_status_shows_the_queue_with_on_done(self):
        issues = bosun_clifake.FakeTracker.issues
        issues["orchard-abc.2"] = dataclasses.replace(issues["orchard-abc.2"], metadata={"on_done": "merge"})
        self.queueing(ready=["orchard-abc.2"], waiting=["orchard-abc.3"])
        self.assertEqual(self.status()["projects"][0]["queue"], {
            "ready": [{"id": "orchard-abc.2", "title": "Second thing", "priority": 2, "type": "task",
                       "on_done": "merge", "lane_work": True}],
            "in_progress": [],
            "waiting": [{"id": "orchard-abc.3", "title": "Crash on empty file", "priority": 0, "type": "bug",
                         "on_done": "stop-and-ask", "lane_work": True}]})
        out = self.ok("status")
        self.assertIn("  queued  orchard-abc.2  ready  on_done=merge  Second thing", out)
        self.assertIn("  queued  orchard-abc.3  waiting  on_done=stop-and-ask  Crash on empty file", out)

    def test_a_tracker_without_a_queue_has_an_empty_one(self):
        self.assertFalse(hasattr(bosun_clifake.FakeTracker, "queue"))
        self.assertEqual(self.status()["projects"][0]["queue"], {"ready": [], "in_progress": [], "waiting": []})
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "cycle", "--phase", "scout")

    def test_an_unreadable_queue_keeps_the_ready_list_and_warns_without_holding_the_ratchet(self):
        def broken(tracker):
            raise PortError("bd list failed")
        patcher = mock.patch.object(bosun_clifake.FakeTracker, "queue", broken, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        rc, out, err = self.run_cli("status", "--json")
        self.assertEqual(rc, 0)
        self.assertIn("queue: bd list failed", err)
        self.assertEqual(json.loads(out)["projects"][0]["ready_count"], 3)
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        rc, _, err = self.run_cli("ratchet", "cycle", "--phase", "scout")  # warns, holds nothing
        self.assertEqual(rc, 0, err)
        self.assertIn("cannot read the owner's queue (bd list failed)", err)
        self.assertEqual(self.phase(), "scout")

    def test_an_unreadable_queue_is_recorded_once_and_the_summary_says_so(self):
        def broken(tracker):
            raise PortError("bd list failed")
        patcher = mock.patch.object(bosun_clifake.FakeTracker, "queue", broken, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertIsNone(self.store.get_ratchet("orchard").get("queue_unreadable"))
        _, _, err = self.run_cli("ratchet", "cycle", "--phase", "scout")
        self.assertIn("cannot read the owner's queue (bd list failed)", err)
        first = self.store.get_ratchet("orchard")["queue_unreadable"]
        self.assertTrue(first["at"])
        _, _, again = self.run_cli("ratchet", "cycle", "--phase", "scout")
        self.assertNotIn("cannot read the owner's queue", again)  # warned once per period
        self.assertEqual(self.store.get_ratchet("orchard")["queue_unreadable"], first)
        body = ratchet_summary.summary_body("orchard", self.store.get_ratchet("orchard"), held=[])
        self.assertIn("Held back for the owner", body)
        self.assertIn(f"could not be read at {first['at']}", body)

    def test_a_queued_epic_or_decision_is_shown_and_holds_nothing(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.queueing(ready=["orchard-abc.5"], waiting=["orchard-abc.4"])  # before the fake's claim drops the type
        self.ok("lane", "open", "orchard-abc.4", "--role", "builder")  # even with a lane on it
        queue = self.status()["projects"][0]["queue"]
        self.assertEqual([(i["id"], i["lane_work"]) for i in (*queue["ready"], *queue["waiting"])],
                         [("orchard-abc.5", False), ("orchard-abc.4", False)])
        self.assertIn("Pick a parser  (not lane work)", self.ok("status"))
        self.ok("ratchet", "cycle", "--phase", "scout")

    def blocked_item(self):
        """An item in its lane recorded as blocked, then an item of the owner's queue ready."""
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        lane = self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet").split()[0]
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "blocked item", "--lane", lane)
        self.ok("ratchet", "cycle", "--phase", "review", "--lane", "r-1", "--pr", "61")
        self.ok("ratchet", "cycle", "--phase", "idle", "--blocked")
        self.queueing(ready=["orchard-abc.2"])
        return lane

    def cycle(self):
        return self.store.get_ratchet("orchard")["cycle"]

    def test_the_fix_item_and_the_way_back_are_not_held_by_the_queue(self):
        lane = self.blocked_item()
        self.assertEqual(self.cycle()["blocked_item"], {"item": "blocked item", "lane": lane, "fix": False})
        self.assertIn("orchard-abc.2 is ready", self.refused("scout"))
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "fix item")
        self.ok("ratchet", "cycle", "--phase", "build", "--lane", "f-1")
        self.ok("ratchet", "cycle", "--phase", "review", "--lane", "r-2", "--pr", "62")
        self.ok("ratchet", "cycle", "--phase", "merge")
        self.ok("ratchet", "cycle", "--close", "merged", "--sha", "abcdef1234")
        self.assertIn("orchard-abc.2 is ready", self.refused("build", "--item", "another"))  # one fix item only
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "blocked item", "--lane", lane)
        self.assertNotIn("blocked_item", self.cycle())
        self.ok("ratchet", "cycle", "--phase", "idle")
        self.assertIn("orchard-abc.2 is ready", self.refused("build", "--item", "blocked item", "--lane", lane))

    def test_a_dropped_fix_still_lets_the_blocked_item_back(self):
        lane = self.blocked_item()
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "fix item")
        self.ok("ratchet", "cycle", "--phase", "idle")
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "blocked item", "--lane", lane)

    def test_a_closed_blocked_lane_exempts_nothing(self):
        lane = self.blocked_item()
        self.ok("lane", "close", lane, "--outcome", "abandoned", "--force")
        for more in (["--item", "fix item"], ["--item", "blocked item", "--lane", lane]):
            self.assertIn("orchard-abc.2 is ready", self.refused("build", *more))

    def test_idle_without_a_recorded_block_exempts_nothing(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        lane = self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet").split()[0]
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "x", "--lane", lane)
        self.ok("ratchet", "cycle", "--phase", "idle")
        self.queueing(ready=["orchard-abc.2"])
        self.assertIn("orchard-abc.2 is ready", self.refused("build", "--item", "x", "--lane", lane))
        self.assertIn("--blocked goes with --phase idle", self.refused("idle", "--blocked"))  # no item at idle
        rc, _, err = self.run_cli("ratchet", "cycle", "--blocked")
        self.assertEqual(rc, 1)
        self.assertIn("--blocked goes with --phase idle", err)

    def test_a_ready_item_holds_back_a_new_cycle(self):
        self.queueing(ready=["orchard-abc.2"])
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        for phase in (["scout"], ["build", "--item", "x"]):
            self.assertIn("no new cycle: the owner's queue comes first: orchard-abc.2 is ready",
                          self.refused(*phase))
        self.assertEqual(self.phase(), "idle")
        self.queueing()
        self.ok("ratchet", "cycle", "--phase", "scout")

    def test_a_queued_item_whose_lane_has_reported_holds_nothing(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        self.queueing(in_progress=["orchard-abc.2"])
        self.assertIn("has an open lane (abc-2)", self.refused())
        self.store.update_lane("orchard", "abc-2", lambda r: dataclasses.replace(r, phase="reported"))
        self.ok("ratchet", "cycle", "--phase", "scout")

    def test_a_queued_item_with_a_waiting_label_holds_nothing(self):
        issues = bosun_clifake.FakeTracker.issues
        issues["orchard-abc.2"] = dataclasses.replace(issues["orchard-abc.2"], labels=("queued", "waiting"))
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.queueing(ready=["orchard-abc.2"])
        self.ok("ratchet", "cycle", "--phase", "scout")

    def test_the_summary_lists_the_items_held_back_for_the_owner(self):
        from bosun.cli.status import queue_held_back
        issues = bosun_clifake.FakeTracker.issues
        issues["orchard-abc.2"] = dataclasses.replace(issues["orchard-abc.2"], labels=("queued", "waiting"))
        self.queueing(ready=["orchard-abc.2"], waiting=["orchard-abc.3"])
        held = queue_held_back(self.store, "orchard", bosun_clifake.FakeTracker())
        self.assertEqual([i.id for i in held], ["orchard-abc.2"])
        body = ratchet_summary.summary_body("orchard", fresh(), held=held)
        self.assertIn("Held back for the owner", body)
        self.assertIn("orchard-abc.2", body)
        self.assertNotIn("orchard-abc.3", body)
        self.assertNotIn("Held back", ratchet_summary.summary_body("orchard", fresh()))

    def test_an_item_in_a_lane_holds_back_a_new_cycle_until_the_lane_closes(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        for part in ("in_progress", "waiting"):
            self.queueing(**{part: ["orchard-abc.2"]})
            self.assertIn("orchard-abc.2 has an open lane (abc-2)", self.refused())
        self.ok("lane", "close", "abc-2", "--outcome", "abandoned", "--force")
        self.ok("ratchet", "cycle", "--phase", "scout")

    def test_a_queued_item_without_a_lane_that_cannot_start_holds_nothing_back(self):
        self.queueing(in_progress=["orchard-abc.2"], waiting=["orchard-abc.3"])
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "cycle", "--phase", "scout")

    def test_the_queue_never_stops_a_running_cycle(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "cycle", "--phase", "scout", "--lane", "s-1")
        self.queueing(ready=["orchard-abc.2"])
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "faster status")
        self.ok("ratchet", "cycle", "--phase", "review", "--lane", "r-1", "--pr", "61")
        self.ok("ratchet", "cycle", "--phase", "build")  # a fix round


if __name__ == "__main__":
    unittest.main()
