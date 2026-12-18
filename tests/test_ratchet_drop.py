"""bosun ratchet drop <item>: revert one item's squash commit on the away branch, gated on the project's
checks, pushed as a compare-and-swap, recorded (the slot freed), its issue reopened; during a period and
after the wrap-up until the summary PR lands (bosun-7qc.52)."""

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
sys.path.insert(0, str(TESTS))

from bosun import away, ratchet, ratchet_summary  # noqa: E402
from bosun.state import StateStore  # noqa: E402
import test_away_merge as tam  # noqa: E402  (a module: its test class is not collected here again)
from test_away_merge import BRANCH, Killed, out_of  # noqa: E402
from test_cli import CliCase, git  # noqa: E402
import bosun_clifake  # noqa: E402,I001
from support import T0, fresh  # noqa: E402


class DropTest(CliCase):
    # The away merge's fixtures, without running its tests a second time.
    project = tam.AwayMergeTest.project
    set_pr = tam.AwayMergeTest.set_pr
    away_tip = tam.AwayMergeTest.away_tip
    events = tam.AwayMergeTest.events

    def setUp(self):
        super().setUp()
        tam.write_gh(self.fakebin)
        for patcher in (mock.patch.object(ratchet, "now", lambda: T0),
                        mock.patch.object(tam.scan, "machine_names", lambda: dict(tam.MACHINE_NAMES))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.store = StateStore()

    def item(self, n, files, title=None):
        """Build, review and away-merge issue orchard-abc.<n> in lane abc-<n> as PR #4<n>: the squash sha."""
        lane, pr = f"abc-{n}", 40 + n
        self.ok("lane", "open", f"orchard-abc.{n}", "--role", "builder", "--ratchet")
        self.ok("ratchet", "cycle", "--phase", "build", "--item", title or f"item {n}", "--lane", lane)
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / lane
        for name, text in files.items():
            (ws / name).write_text(text)
        git("add", ".", cwd=ws)
        git("commit", "-q", "-m", title or f"item {n}", cwd=ws)
        branch = out_of("rev-parse", "--abbrev-ref", "HEAD", cwd=ws)
        git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=ws)
        self.ok("ratchet", "cycle", "--phase", "review", "--lane", f"{lane}-r1", "--pr", str(pr))
        head = out_of("rev-parse", "HEAD", cwd=ws)
        self.set_pr(head, number=pr)
        self.ok("lane", "merge", lane, "--head", head)
        return self.away_tip()

    def period(self, *files, max_items="3", **project):
        """A period with one merged item per mapping in `files`: their squash shas."""
        self.project(**project)
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", max_items)
        return [self.item(n, f) for n, f in enumerate(files, 1)]

    def st(self):
        return self.store.get_ratchet("orchard")

    def tracked(self, path):
        git("fetch", "-q", "origin", cwd=self.repo)
        return subprocess.run(["git", "cat-file", "-e", f"origin/{BRANCH}:{path}"], cwd=self.repo,
                              capture_output=True).returncode == 0

    def drops(self):
        return [d for d in self.events("ratchet.cycle") if d.get("outcome") == "dropped"]

    def issue(self, n):
        return bosun_clifake.FakeTracker.issues[f"orchard-abc.{n}"].status

    def refused(self, *argv):
        tip = self.away_tip()
        rc, out, err = self.run_cli("ratchet", "drop", *argv)
        self.assertEqual((rc, out), (1, ""), err)
        self.assertEqual(self.away_tip(), tip)  # nothing pushed
        return err

    # -- during a period
    def test_drop_runs_away_checks_and_records_the_profile(self):
        red = "python3 -c 'import sys; sys.exit(1)'"
        self.period({"one.txt": "1\n"}, checks=("true", red), away_checks=("true",))
        out = self.ok("ratchet", "drop", "41")
        self.assertIn("reverted as", out)
        self.assertEqual([c["profile"] for c in self.st()["merges"][0]["dropped"]["checks"]], ["away_checks"])

    def test_drop_reverts_the_item_records_it_frees_a_slot_and_reopens_its_issue(self):
        first, second = self.period({"one.txt": "1\n"}, {"two.txt": "2\n"}, max_items="2")
        self.assertIn("--max-items 2 reached", ratchet.why_no_new_cycle(self.st()))
        self.assertEqual(self.issue(1), "closed")
        out = self.ok("ratchet", "drop", "41")
        tip = self.away_tip()
        self.assertEqual(out_of("rev-parse", f"{tip}^", cwd=self.repo), second)  # one revert, on top
        self.assertIn(f"This reverts commit {first}", out_of("log", "-1", "--format=%B", tip, cwd=self.repo))
        self.assertFalse(self.tracked("one.txt"))
        self.assertTrue(self.tracked("two.txt"))
        m = self.st()["merges"][0]
        self.assertEqual(m["dropped"]["revert"], tip)
        self.assertEqual(m["dropped"]["checks"][0]["result"], "pass")
        self.assertNotIn("dropped", self.st()["merges"][1])
        self.assertIsNone(ratchet.why_no_new_cycle(self.st()))  # the slot is free again
        self.assertIn("items 1/2", ratchet.describe(self.st()))
        self.assertIn(f"orchard: dropped #41 'item 1' ({first[:7]}) from {BRANCH}: reverted as {tip[:7]} "
                      "(checks passed; items 1/2)", out)
        self.assertEqual(self.issue(1), "open")
        self.assertEqual(self.issue(2), "closed")
        drop = self.drops()
        self.assertEqual([(d["pr"], d["sha"], d["revert"], d["issue"], d["branch"]) for d in drop],
                         [(41, first, tip, "orchard-abc.1", BRANCH)])
        body = self.pr_body()
        self.assertIn("items 1/2", body)
        self.assertIn(f"dropped: reverted as `{tip[:12]}`", body)

    def test_drop_takes_the_squash_sha_too(self):
        first, _ = self.period({"one.txt": "1\n"}, {"two.txt": "2\n"})
        self.ok("ratchet", "drop", first[:9])
        self.assertTrue(self.st()["merges"][0]["dropped"])

    def test_an_unknown_item_is_refused(self):
        self.period({"one.txt": "1\n"})
        self.assertIn("no item #77 in this period", self.refused("77"))
        self.assertIn("no item deadbee", self.refused("deadbee"))

    def test_a_revert_that_conflicts_is_refused_naming_the_overlapping_items(self):
        self.period({"shared.txt": "one\n"}, {"shared.txt": "two\n"}, {"other.txt": "x\n"})
        err = self.refused("41")
        self.assertIn("reverting #41", err)
        self.assertIn("conflicts with later items that share its files: #42; nothing changed", err)
        self.assertNotIn("#43", err)
        self.assertNotIn("dropped", self.st()["merges"][0])
        self.assertEqual(self.issue(1), "closed")
        self.assertEqual(self.drops(), [])

    def test_a_clean_drop_warns_of_later_items_sharing_its_files(self):
        self.period({"shared.txt": "a\nb\nc\nd\ne\nf\ng\nh\n"}, {"shared.txt": "A\nb\nc\nd\ne\nf\ng\nh\n"},
                    {"shared.txt": "A\nb\nc\nd\ne\nf\ng\nH\n"})
        # PR #43 edits a line far from #42's: the revert is clean, but #43 may lean on it.
        rc, _, err = self.run_cli("ratchet", "drop", "42")
        self.assertEqual(rc, 0, err)
        self.assertIn("later items share its files: #43; check they still stand", err)
        self.assertIn("shares files with #43 after it", self.pr_body())

    def test_a_red_check_refuses_and_pushes_nothing(self):
        self.period({"one.txt": "1\n"})
        failed = away.CheckRun("check `t` failed (exit 1)", ({"command": "t", "result": "fail", "log": "x"},))
        with mock.patch.object(away, "run_checks", return_value=failed):
            err = self.refused("41")
        self.assertIn("check `t` failed (exit 1); nothing pushed", err)
        self.assertNotIn("dropped", self.st()["merges"][0])

    def test_an_item_already_dropped_is_not_reverted_twice(self):
        self.period({"one.txt": "1\n"})
        self.ok("ratchet", "drop", "41")
        tip = self.away_tip()
        out = self.ok("ratchet", "drop", "41")
        self.assertIn(f"#41 is already dropped from {BRANCH} (reverted as {tip[:7]})", out)
        self.assertEqual(self.away_tip(), tip)
        self.assertEqual(len(self.drops()), 1)

    def test_a_drop_killed_after_its_push_records_on_the_rerun_without_reverting_again(self):
        self.period({"one.txt": "1\n"})
        with mock.patch.object(StateStore, "put_ratchet", side_effect=Killed), self.assertRaises(Killed):
            self.run_cli("ratchet", "drop", "41")
        pushed = self.away_tip()
        self.assertNotIn("dropped", self.st()["merges"][0])
        out = self.ok("ratchet", "drop", "41")
        self.assertIn("already on origin; recorded", out)
        self.assertEqual(self.away_tip(), pushed)  # no second revert
        self.assertEqual(self.st()["merges"][0]["dropped"]["revert"], pushed)
        self.assertEqual(self.issue(1), "open")

    def test_a_drop_killed_after_its_record_reopens_the_issue_on_the_rerun(self):
        self.period({"one.txt": "1\n"})
        with mock.patch.object(away, "refresh_summary", side_effect=Killed), self.assertRaises(Killed):
            self.run_cli("ratchet", "drop", "41")
        self.assertEqual(self.issue(1), "closed")
        tip = self.away_tip()
        self.ok("ratchet", "drop", "41")
        self.assertEqual((self.away_tip(), self.issue(1)), (tip, "open"))

    def test_a_revert_the_owner_pushed_by_hand_is_recorded_not_repeated(self):
        first, = self.period({"one.txt": "1\n"})
        git("fetch", "-q", "origin", cwd=self.repo)
        git("checkout", "-q", "--detach", f"origin/{BRANCH}", cwd=self.repo)
        git("revert", "--no-edit", first, cwd=self.repo)
        git("push", "-q", "--no-verify", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=self.repo)
        git("checkout", "-q", "main", cwd=self.repo)
        by_hand = self.away_tip()
        self.ok("ratchet", "drop", "41")
        self.assertEqual(self.away_tip(), by_hand)
        self.assertEqual(self.st()["merges"][0]["dropped"]["revert"], by_hand)

    def test_a_drop_is_refused_from_a_lane(self):
        self.period({"one.txt": "1\n"})
        with mock.patch.dict("os.environ", {"BOSUN_LANE": "abc-9"}):
            self.assertIn("lanes never run the ratchet", self.refused("41"))

    # -- after the wrap-up, until the summary PR lands
    def wrap_up(self):
        self.ok("ratchet", "off")
        self.set_pr(self.away_tip(), base="main", number=50, headRefName=BRANCH)
        self.ok("ratchet", "drained")
        self.assertFalse(self.st())

    def test_after_drained_drop_reverts_records_and_prints_the_new_head(self):
        first, second = self.period({"one.txt": "1\n"}, {"two.txt": "2\n"})
        self.wrap_up()
        out = self.ok("ratchet", "drop", "42")
        tip = self.away_tip()
        self.assertEqual(out_of("rev-parse", f"{tip}^", cwd=self.repo), second)
        self.assertFalse(self.tracked("two.txt"))
        self.assertIn(f"dropped #42 'item 2' ({second[:7]}) from {BRANCH}: reverted as {tip[:7]} "
                      "(checks passed; items 1/3)", out)
        self.assertIn("PR #50 (away/2026-12-11 into main) ready for the owner at", out)
        self.assertEqual(self.issue(2), "open")
        self.assertEqual([d["revert"] for d in self.drops()], [tip])
        self.assertIn(f"dropped: reverted as `{tip[:12]}`", self.pr_body())
        self.assertIn("items 1/3", self.pr_body())
        # Again: the record is the events; nothing is reverted twice.
        self.assertIn("is already dropped", self.ok("ratchet", "drop", "42"))
        self.assertEqual(self.away_tip(), tip)
        self.ok("ratchet", "drop", "41")  # and the other one still can be
        self.assertFalse(self.tracked("one.txt"))
        self.assertIn("items 0/3", self.pr_body())

    def test_after_drained_a_drop_killed_after_its_push_records_on_the_rerun(self):
        self.period({"one.txt": "1\n"})
        self.wrap_up()
        real = away.emit_drop

        with mock.patch.object(away, "emit_drop", side_effect=Killed), self.assertRaises(Killed):
            self.run_cli("ratchet", "drop", "41")
        pushed = self.away_tip()
        self.assertEqual(self.drops(), [])
        with mock.patch.object(away, "emit_drop", real):
            self.ok("ratchet", "drop", "41")
        self.assertEqual(self.away_tip(), pushed)
        self.assertEqual([d["revert"] for d in self.drops()], [pushed])

    def test_after_the_summary_pr_landed_drop_is_refused(self):
        self.period({"one.txt": "1\n"})
        self.wrap_up()
        self.set_pr(self.away_tip(), base="main", number=50, headRefName=BRANCH, state="MERGED")
        self.assertIn("the summary PR #50 is MERGED, not open; nothing changed", self.refused("41"))

    def test_with_the_ratchet_off_and_nothing_wrapped_up_drop_is_refused(self):
        self.project()
        rc, _, err = self.run_cli("ratchet", "drop", "41")
        self.assertEqual(rc, 1)
        self.assertIn("no period to drop from", err)


class DropStateTest(unittest.TestCase):
    def two_merged(self):
        st = fresh(2)
        st["merges"] = [{"pr": 41, "item": "a", "sha": "a" * 40, "at": "x", "paths": ["f.txt"]},
                        {"pr": 42, "item": "b", "sha": "b" * 40, "at": "x", "paths": ["f.txt", "g.txt"]}]
        return st

    def test_a_dropped_item_does_not_count_toward_the_cap(self):
        st = self.two_merged()
        self.assertIsNotNone(ratchet.cap_reached(st))
        new, data = ratchet.dropped(st, T0, 0, "c" * 40, ())
        self.assertIsNone(ratchet.cap_reached(new))
        self.assertEqual(ratchet.counted(new), 1)
        self.assertEqual((data["pr"], data["sha"], data["revert"]), (41, "a" * 40, "c" * 40))
        with self.assertRaises(ratchet.RatchetError):
            ratchet.dropped(new, T0, 0, "d" * 40, ())

    def test_find_merge_by_pr_or_sha_prefix(self):
        merges = self.two_merged()["merges"]
        self.assertEqual(ratchet.find_merge(merges, "#42"), 1)
        self.assertEqual(ratchet.find_merge(merges, "aaaaaaa"), 0)
        for bad in ("43", "abc", "cccccccc"):
            with self.assertRaises(ratchet.RatchetError):
                ratchet.find_merge(merges, bad)

    def test_the_items_region_shows_a_drop_and_the_later_items_sharing_its_files(self):
        st, _ = ratchet.dropped(self.two_merged(), T0, 0, "c" * 40, ())
        body = ratchet_summary.summary_body("orchard", st)
        self.assertIn("items 1/2", body)
        self.assertIn(f"- #41 a (`{'a' * 12}`) dropped: reverted as `{'c' * 12}`; shares files with #42 after it",
                      body)
        self.assertNotIn("bosun ratchet drop` and a push", body)
        self.assertIn("`bosun ratchet drop <pr>`", body)


if __name__ == "__main__":
    unittest.main()
