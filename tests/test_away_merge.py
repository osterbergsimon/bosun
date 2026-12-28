"""bosun lane merge for a ratchet lane: into the away branch, gated on the project's own local checks, counted
under the ratchet lock; and ordinary lanes refused when their head carries away commits."""

import dataclasses
import fcntl
import io
import json
import re
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
sys.path.insert(0, str(TESTS))

from bosun import away, cli, ratchet, ratchet_summary, scan  # noqa: E402
from bosun.config import ConfigError, load_config  # noqa: E402
from bosun.state import StateStore  # noqa: E402
from test_cli import CliCase, git  # noqa: E402
from ghfake import write_gh  # noqa: E402
from support import settings_of  # noqa: E402
from bosun.model import AgentStatus  # noqa: E402
import bosun_clifake  # noqa: E402,I001
from test_ratchet import T0  # noqa: E402

BRANCH = "away/2026-12-11"
MACHINE_NAMES = {"quillon": scan.USER_NAME, "marlowe-box": scan.HOST_NAME, "marlowe": scan.HOST_NAME}
TOKEN = "ghp_" + "Q7w8E9r0" * 5  # built here, so no token-shaped text sits in the repo
HOME_DIR = "/ho" + "me/quentin/work"  # built here too, so the scan of this file's added lines finds nothing
LAN_IP_7 = "192.168." + "7.4"
LAN_IP_OLD = "10." + "1.2.3"
LAN_IP_BODY = "172." + "16.0.9"
LAN_IP_9 = "10." + "9.9.9"
KEY_BLOCK = "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nabc\n"
# Fails when the checked-out tree has a file `red`: so it also proves the checks run on the merged tree.
GREEN_UNLESS_RED = "python3 -c \"import pathlib, sys; sys.exit(1 if pathlib.Path('red').exists() else 0)\""


class Killed(BaseException):
    """The process dies here: a reboot, a kill, the systemd backstop."""


def out_of(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


class AwayMergeTest(CliCase):
    def setUp(self):
        super().setUp()
        write_gh(self.fakebin)
        patcher = mock.patch.object(ratchet, "now", lambda: T0)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Made-up names for this machine, so the names scan never depends on the machine the tests run on.
        patcher = mock.patch.object(scan, "machine_names", lambda: dict(MACHINE_NAMES))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = StateStore()

    # -- setup helpers
    def project(self, checks=(GREEN_UNLESS_RED,), timeout=None, away_checks=None, reuse=False, away_ci=None):
        self.ok("project", "init", "--key", "ORC")
        toml = self.repo / ".bosun" / "project.toml"
        extra = ""
        if checks is not None:
            extra += "checks = [" + ", ".join(json.dumps(c) for c in checks) + "]\n"
        if away_checks is not None:
            extra += "away_checks = [" + ", ".join(json.dumps(c) for c in away_checks) + "]\n"
        if timeout is not None:
            extra += f"checks_timeout = {timeout}\n"
        if reuse:
            extra += "reuse_checks = true\n"
        if away_ci is not None:
            extra += f'away_ci = "{away_ci}"\n'
        toml.write_text(toml.read_text() + extra)
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "bosun", cwd=self.repo)
        git("push", "-q", cwd=self.repo)

    def ratchet_lane(self, *on_args, files=None, item="faster status", no_verify=False):
        """A period, a ratchet build lane abc-1 with one commit pushed, its cycle at review: the head sha.
        no_verify: push past the lane's push scan, as a lane that skips its hook would, so a test of the
        away merge's own scan gets text the push scan would have refused."""
        self.ok("ratchet", "on", *(on_args if "--until" in on_args else ("--until", "2027-12-31T23:00", *on_args)))
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet")
        self.ok("ratchet", "cycle", "--phase", "build", "--item", item, "--lane", "abc-1")
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        for name, text in (files or {"feature.txt": "fast\n"}).items():
            (ws / name).parent.mkdir(parents=True, exist_ok=True)
            (ws / name).write_text(text)
        git("add", ".", cwd=ws)
        git("commit", "-q", "-m", "faster status", cwd=ws)
        self.branch = out_of("rev-parse", "--abbrev-ref", "HEAD", cwd=ws)
        git("push", "-q", *(["--no-verify"] if no_verify else []), "origin", f"HEAD:refs/heads/{self.branch}",
            cwd=ws)
        self.ok("ratchet", "cycle", "--phase", "review", "--lane", "abc-1-r1", "--pr", "41")
        self.ws = ws
        return out_of("rev-parse", "HEAD", cwd=ws)

    def set_pr(self, sha, base=BRANCH, **over):
        pr = {"number": 41, "state": "OPEN", "headRefOid": sha, "isDraft": False, "mergeable": "MERGEABLE",
              "mergeStateStatus": "CLEAN", "baseRefName": base,
              "statusCheckRollup": [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
        pr.update(over)
        (self.fakebin / "pr-view.json").write_text(json.dumps(pr))

    def away_tip(self):
        return out_of("ls-remote", "--heads", "origin", BRANCH, cwd=self.repo).split()[0]

    def refused(self, lane, sha):
        tip = self.away_tip()
        rc, out, err = self.run_cli("lane", "merge", lane, "--head", sha)
        self.assertEqual((rc, out), (1, ""), err)
        self.assertEqual(err.count("\n"), 1, err)
        self.assertEqual(self.away_tip(), tip)  # nothing merged
        self.assertNotIn("pr merge", (self.fakebin / "gh.log").read_text())
        return err

    def merges(self):
        return self.store.get_ratchet("orchard")["merges"]

    def assert_untouched(self):
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.store.get_ratchet("orchard")["cycle"]["phase"], "review")
        self.assertTrue(self.ws.exists())
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["phase"], "started")

    # -- tests
    def test_a_ratchet_lane_is_cut_from_the_away_branch(self):
        self.project()
        self.ratchet_lane()
        start = self.store.get_ratchet("orchard")["git"]["start_sha"]
        self.assertEqual(out_of("rev-parse", "HEAD^", cwd=self.ws), start)
        self.assertEqual(self.store.read_lane("orchard", "abc-1").workspace.base, BRANCH)

    def test_ratchet_lane_open_needs_a_period_and_a_branch_role(self):
        self.project()
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet")
        self.assertEqual(rc, 1)
        self.assertIn("the ratchet is off for orchard", err)
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "scout", "--ratchet")
        self.assertEqual(rc, 1)
        self.assertIn("--ratchet is for a lane on a new branch", err)

    def test_the_merge_names_each_check_with_its_result_and_log(self):
        self.project(checks=("true", "python3 -c pass"))
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        out = self.ok("lane", "merge", "abc-1", "--head", sha, "--json")
        data = json.loads(out)
        log = str(self.store.root / "orchard" / "checks" / "abc-1.log")
        want = [{"command": "true", "result": "pass", "log": log, "profile": "checks"},
                {"command": "python3 -c pass", "result": "pass", "log": log, "profile": "checks"}]
        for c in data["checks"]:
            self.assertIsInstance(c.pop("seconds"), float)
        self.assertEqual(data["checks"], want)
        merge = self.store.get_ratchet("orchard")["merges"][0]
        self.assertEqual([c.pop("seconds") >= 0 for c in merge["checks"]], [True, True])
        self.assertEqual(merge["checks"], want)
        closes = [d for d in self.events("ratchet.cycle") if d.get("outcome") == "merged"]
        self.assertEqual([{k: v for k, v in c.items() if k != "seconds"} for c in closes[0]["checks"]], want)
        body = ratchet_summary.summary_body("orchard", self.store.get_ratchet("orchard"))
        self.assertRegex(body, r"checks \(`checks`\): `true` pass \d+s, `python3 -c pass` pass \d+s")

    def test_a_red_merge_and_a_red_sync_name_every_check_that_ran(self):
        red = "python3 -c 'import sys; sys.exit(1)'"
        self.project(checks=("true", red, "echo never"))
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        rc, _, err = self.run_cli("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(rc, 1)
        self.assertRegex(err, re.escape("checks: `true` pass ") + r"\d+s, " + re.escape(f"`{red}` fail ") + r"\d+s")
        self.assertNotIn("echo never", err)

    def test_a_red_sync_block_names_every_check_that_ran(self):
        red = "python3 -c 'import sys; sys.exit(1)'"
        self.project(checks=("true", red))
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "1")
        self.main_moves()
        rc, _, err = self.run_cli("ratchet", "sync")
        self.assertEqual(rc, 1)
        self.assertRegex(err, re.escape("checks: `true` pass ") + r"\d+s, " + re.escape(f"`{red}` fail ") + r"\d+s")
        self.assertRegex(self.store.get_ratchet("orchard")["blocked"]["reason"], r"checks: `true` pass \d+s")

    def test_away_checks_gate_the_item_merge_and_the_sync_keeps_the_full_checks(self):
        red = "python3 -c 'import sys; sys.exit(1)'"
        self.project(checks=("true", red), away_checks=("true",))
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertRegex(out, r"checks: `true` pass \d+s; log ")
        self.assertIn("; profile away_checks", out)
        merge = self.store.get_ratchet("orchard")["merges"][0]
        self.assertEqual([c["profile"] for c in merge["checks"]], ["away_checks"])
        self.assertEqual([c["command"] for c in merge["checks"]], ["true"])
        body = ratchet_summary.summary_body("orchard", self.store.get_ratchet("orchard"))
        self.assertRegex(body, r"checks \(`away_checks`\): `true` pass \d+s")
        self.main_moves()
        rc, _, err = self.run_cli("ratchet", "sync")
        self.assertEqual(rc, 1)
        self.assertRegex(err, re.escape("checks: `true` pass ") + r"\d+s, " + re.escape(f"`{red}` fail ") + r"\d+s")
        self.assertNotIn("profile away_checks", err)

    def test_the_merge_line_names_the_checks(self):
        self.project(checks=("true",))
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertIn("checks passed; CI green)", out)
        self.assertRegex(out, r"checks: `true` pass \d+s; log ")

    def test_the_sync_names_each_check_with_its_result_and_log(self):
        self.project(checks=("true",))
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "1")
        self.main_moves()
        out = self.ok("ratchet", "sync")
        log = str(self.store.root / "orchard" / "checks" / "sync.log")
        self.assertRegex(out, r"checks: `true` pass \d+s; log " + re.escape(log) + "; profile checks")
        want = [{"command": "true", "result": "pass", "log": log, "profile": "checks"}]
        strip = lambda cs: [{k: v for k, v in c.items() if k != "seconds"} for c in cs]
        self.assertEqual(strip(self.store.get_ratchet("orchard")["syncs"][0]["checks"]), want)
        self.assertEqual(strip(self.events("ratchet.sync")[-1]["checks"]), want)

    # -- bosun ratchet checks: one bosun-run check per tree, shared by the review and the merge
    def counting(self):
        """A check that passes unless the tree has `red`, and counts each run in a file outside the tree."""
        self.runs = self.tmp / "runs"
        return ("python3 -c \"import pathlib, sys; open(%r, 'a').write('x'); "
                "sys.exit(1 if pathlib.Path('red').exists() else 0)\"" % str(self.runs))

    def run_count(self):
        return len(self.runs.read_text()) if self.runs.exists() else 0

    def test_a_merge_after_a_matching_recorded_pass_reuses_it_and_runs_nothing(self):
        self.project(checks=(self.counting(),), reuse=True)
        sha = self.ratchet_lane("--max-items", "3")
        out = self.ok("ratchet", "checks", "abc-1", "--head", sha)
        self.assertIn(f"abc-1: checks passed on {sha[:7]} squashed onto {BRANCH}", out)
        log = str(self.store.root / "orchard" / "checks" / "abc-1.review.log")
        self.assertIn(f"; log {log}; profile checks", out)
        self.assertEqual(self.run_count(), 1)
        rec = self.store.get_ratchet("orchard")["cycle"]["checked"]
        self.assertEqual((rec["head"], rec["tip"], rec["profile"], rec["failed"]), (sha, self.away_tip(), "checks", None))
        self.set_pr(sha)
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(self.run_count(), 1)  # nothing ran again
        self.assertIn(f"checks: reused from {rec['at']}; ", out)
        merge = self.merges()[0]
        self.assertEqual([(c["result"], c["reused"], c["log"]) for c in merge["checks"]], [("pass", rec["at"], log)])
        self.assertEqual(out_of("rev-parse", f"{merge['sha']}^{{tree}}", cwd=self.repo), rec["tree"])
        self.assertNotIn("checked", self.store.get_ratchet("orchard")["cycle"])  # the next cycle starts clean

    def test_reuse_is_off_unless_the_project_turns_it_on(self):
        self.project(checks=(self.counting(),))
        sha = self.ratchet_lane("--max-items", "3")
        self.ok("ratchet", "checks", "abc-1", "--head", sha)  # still runs and records, for the reviewer
        self.assertIsNone(self.store.get_ratchet("orchard")["cycle"]["checked"]["failed"])
        self.set_pr(sha)
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertNotIn("reused", out)
        self.assertEqual(self.run_count(), 2)  # a matching pass, and the merge ran them again

    def test_a_moved_away_tip_runs_the_checks_again(self):
        self.project(checks=(self.counting(),), reuse=True)
        sha = self.ratchet_lane("--max-items", "3")
        self.ok("ratchet", "checks", "abc-1", "--head", sha)
        self.away_commit("other.txt", "other\n")
        self.set_pr(sha)
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(self.run_count(), 2)
        self.assertNotIn("reused", out)
        self.assertNotIn("reused", self.merges()[0]["checks"][0])

    def checks_then_config_changes(self, extra):
        """A recorded pass, then the project's checks config changes before the merge: the merge's output."""
        self.project(checks=(self.counting(),), reuse=True)
        sha = self.ratchet_lane("--max-items", "3")
        self.ok("ratchet", "checks", "abc-1", "--head", sha)
        toml = self.repo / ".bosun" / "project.toml"
        toml.write_text(toml.read_text() + extra)
        git("commit", "-q", "-am", "other checks", cwd=self.repo)
        git("push", "-q", cwd=self.repo)
        self.set_pr(sha)
        return self.ok("lane", "merge", "abc-1", "--head", sha)

    def test_a_changed_timeout_runs_the_checks_again(self):
        self.assertNotIn("reused", self.checks_then_config_changes("checks_timeout = 99\n"))
        self.assertEqual(self.run_count(), 2)

    def test_a_changed_checks_list_runs_the_new_list(self):
        out = self.checks_then_config_changes('away_checks = ["true"]\n')
        self.assertNotIn("reused", out)
        self.assertIn("profile away_checks", out)
        self.assertEqual(self.run_count(), 1)  # the new list ran, not the recorded one

    def test_a_new_head_runs_the_checks_again(self):
        self.project(checks=(self.counting(),), reuse=True)
        sha = self.ratchet_lane("--max-items", "3")
        self.ok("ratchet", "checks", "abc-1", "--head", sha)
        (self.ws / "feature.txt").write_text("faster\n")
        git("commit", "-q", "-am", "fix round", cwd=self.ws)
        git("push", "-q", "origin", f"HEAD:refs/heads/{self.branch}", cwd=self.ws)
        head = out_of("rev-parse", "HEAD", cwd=self.ws)
        self.set_pr(head)
        out = self.ok("lane", "merge", "abc-1", "--head", head)
        self.assertNotIn("reused", out)
        self.assertEqual(self.run_count(), 2)

    def test_a_recorded_red_is_recorded_and_the_merge_runs_the_checks_itself(self):
        self.project(checks=(self.counting(),), reuse=True)
        sha = self.ratchet_lane("--max-items", "3", files={"red": "x\n"})
        rc, out, err = self.run_cli("ratchet", "checks", "abc-1", "--head", sha)
        self.assertEqual((rc, out), (1, ""), err)
        self.assertIn("abc-1: checks failed on", err)
        self.assertIn("failed (exit 1)", err)
        self.assertIn("failed (exit 1)", self.store.get_ratchet("orchard")["cycle"]["checked"]["failed"])
        self.set_pr(sha)
        self.assertIn("failed (exit 1)", self.refused("abc-1", sha))
        self.assertEqual(self.run_count(), 2)

    def test_a_forged_or_partial_record_is_not_reused(self):
        self.project(checks=(self.counting(),), reuse=True)
        sha = self.ratchet_lane("--max-items", "3")
        self.ok("ratchet", "checks", "abc-1", "--head", sha)
        good = self.store.get_ratchet("orchard")["cycle"]["checked"]
        for bad in ({}, {"results": []}, {"results": [{**good["results"][0], "result": "fail"}]}, {"lane": "abc-2"},
                    {"tree": "0" * 40}, {"profile": "away_checks"}, {"failed": "check failed"}, {"at": None},
                    {"timeout": 1}, {"checks": [["true"]]}, {"tip": "0" * 40}):
            with self.subTest(bad=bad):
                def forge(raw, bad=bad):
                    raw["cycle"]["checked"] = {**good, **bad}
                    return raw, None
                self.store.update_ratchet("orchard", forge)
                trial = away.Trial(self.repo, self.away_tip(), sha, "x", squash=True)
                try:
                    cfg = load_config(self.repo)
                    got = away.reusable(self.store.get_ratchet("orchard"), "abc-1", trial, cfg)
                    self.assertEqual(got is not None, not bad)  # only the record bosun wrote is reused
                finally:
                    trial.close()

    def test_ratchet_checks_is_refused_off_the_cycles_lane(self):
        self.project(checks=(self.counting(),), reuse=True)
        sha = self.ratchet_lane("--max-items", "3")
        self.ok("ratchet", "cycle", "--phase", "build")
        rc, _, err = self.run_cli("ratchet", "checks", "abc-1", "--head", sha)
        self.assertEqual(rc, 1)
        self.assertIn("not review or merge", err)
        self.assertEqual(self.run_count(), 0)

    def test_checks_green_squashes_the_item_onto_the_away_branch_and_counts_it(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        before = self.away_tip()
        self.set_pr(sha)
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        tip = self.away_tip()
        self.assertIn(f"merged abc-1 PR #41 {sha[:7]} into {BRANCH} as {tip[:7]} (items 1/3; checks passed; CI green)",
                      out)
        git("fetch", "-q", "origin", cwd=self.repo)
        self.assertEqual(out_of("log", "-1", "--format=%P", tip, cwd=self.repo).split(), [before])  # one parent
        self.assertEqual(out_of("rev-parse", f"{tip}^{{tree}}", cwd=self.repo),
                         out_of("rev-parse", f"{sha}^{{tree}}", cwd=self.repo))
        self.assertEqual(out_of("log", "-1", "--format=%s", tip, cwd=self.repo), "away: faster status")
        body = out_of("log", "-1", "--format=%b", tip, cwd=self.repo)
        self.assertIn(f"Pull request #41 (lane abc-1, head {sha})", body)
        self.assertIn("faster status", body.split("\n", 1)[1])  # the item's own commit messages
        self.assertNotEqual(subprocess.run(["git", "merge-base", "--is-ancestor", sha, tip],
                                           cwd=self.repo).returncode, 0)
        # GitHub does not see the item PR as merged: bosun closes it, naming the squash commit.
        self.assertIn(f"pr close 41 --comment Squashed onto {BRANCH} as {tip} by bosun's away merge",
                      (self.fakebin / "gh.log").read_text())
        st = self.store.get_ratchet("orchard")
        self.assertEqual([(m["pr"], m["item"], m["sha"]) for m in st["merges"]], [(41, "faster status", tip)])
        self.assertEqual(st["merges"][0]["paths"], sorted(out_of("diff", "--name-only", before, tip, cwd=self.repo).split()))
        self.assertEqual((st["cycle"]["phase"], st["cycle"]["last_outcome"]), ("idle", "merged"))
        closes = [dict(e.data) for e, _ in self.store.read_events()
                  if e.kind == "ratchet.cycle" and "outcome" in e.data]
        self.assertEqual([(d["outcome"], d["sha"], d["pr"]) for d in closes], [("merged", tip, 41)])
        self.assertNotIn("pr merge", (self.fakebin / "gh.log").read_text())  # git did it, not GitHub
        self.assertEqual(out_of("ls-remote", "--heads", "origin", self.branch, cwd=self.repo), "")
        self.assertFalse(self.ws.exists())
        self.assertEqual(self.status()["projects"][0]["lanes"], [])
        self.assertEqual(out_of("rev-parse", "--abbrev-ref", "HEAD", cwd=self.repo), "main")  # main untouched
        self.assertEqual(out_of("worktree", "list", "--porcelain", cwd=self.repo).count("worktree "), 1)

    def test_an_item_is_dropped_by_a_plain_revert_and_a_later_sync_stays_a_merge(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        self.ok("lane", "merge", "abc-1", "--head", sha)
        item = self.away_tip()
        main = self.main_moves()
        self.ok("ratchet", "sync")
        synced = self.away_tip()
        git("fetch", "-q", "origin", cwd=self.repo)
        self.assertEqual(out_of("log", "-1", "--format=%P", synced, cwd=self.repo).split(), [item, main])
        other = self.tmp / "other"
        git("clone", "-q", "-b", BRANCH, str(self.tmp / "origin.git"), str(other), cwd=self.tmp)
        git("revert", "--no-edit", item, cwd=other)  # no -m: the item is one ordinary commit
        self.assertFalse((other / "feature.txt").exists())
        self.assertTrue((other / "later.txt").exists())
        body = ratchet_summary.summary_body("orchard", self.store.get_ratchet("orchard"))
        self.assertIn("drop one with `bosun ratchet drop <pr>`", body)  # the summary PR tells the owner so
        self.assertNotIn("-m 1", body)

    def test_a_projects_failing_pre_commit_hook_does_not_stop_the_squash(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.set_pr(sha)
        self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(len(self.merges()), 1)

    def test_a_head_carrying_integration_commits_the_away_branch_lacks_is_refused(self):
        self.project()
        self.ratchet_lane("--max-items", "3")
        self.main_moves()
        git("fetch", "-q", "origin", cwd=self.ws)
        git("merge", "-q", "--no-edit", "origin/main", cwd=self.ws)
        git("push", "-q", "--no-verify", "origin", f"HEAD:refs/heads/{self.branch}", cwd=self.ws)
        sha = out_of("rev-parse", "HEAD", cwd=self.ws)
        self.set_pr(sha)
        err = self.refused("abc-1", sha)
        self.assertIn(f"the head carries 1 commit(s) of main that {BRANCH} lacks; merge {BRANCH} into the lane, "
                      "not main, and review again", err)
        self.assert_untouched()

    def test_a_failed_pr_close_warns_and_the_merge_stands(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        (self.fakebin / "close-fail").write_text("")
        rc, out, err = self.run_cli("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(rc, 0, err)
        self.assertIn("merged abc-1 PR #41", out)
        self.assertIn("could not close PR #41 (gh: close failed); close it by hand", err)
        self.assertEqual(len(self.merges()), 1)

    def test_checks_failing_refuse_and_merge_nothing(self):
        self.project()
        sha = self.ratchet_lane(files={"red": "x\n"})
        self.set_pr(sha)
        err = self.refused("abc-1", sha)
        self.assertIn("check `python3 -c", err)
        self.assertIn("failed (exit 1)", err)
        self.assertIn("nothing merged (CI green)", err)
        log = self.store.root / "orchard" / "checks" / "abc-1.log"
        self.assertIn(str(log), err)
        self.assertIn("exit 1", log.read_text())
        self.assert_untouched()
        self.assertEqual(out_of("worktree", "list", "--porcelain", cwd=self.repo).count("worktree "), 2)  # + lane

    def test_checks_unset_refuse(self):
        self.project()  # `ratchet on` refuses a project with none; they are dropped after it started
        sha = self.ratchet_lane()
        toml = self.repo / ".bosun" / "project.toml"
        toml.write_text("".join(l for l in toml.read_text().splitlines(True) if not l.startswith("checks")))
        git("commit", "-q", "-am", "drop the checks", cwd=self.repo)
        git("push", "-q", cwd=self.repo)
        self.set_pr(sha)
        self.assertIn('names no local checks, and an away merge is gated on them: set checks = ["<command>", ...] '
                      "in .bosun/project.toml", self.refused("abc-1", sha))
        self.assert_untouched()

    def test_a_check_past_its_timeout_fails(self):
        self.project(checks=["python3 -c \"import time; time.sleep(30)\""], timeout=0.2)
        sha = self.ratchet_lane()
        self.set_pr(sha)
        self.assertIn("timed out after 0.2s", self.refused("abc-1", sha))
        self.assert_untouched()

    def test_ci_red_with_checks_green_still_merges_and_says_so(self):
        self.project()
        sha = self.ratchet_lane()
        self.set_pr(sha, statusCheckRollup=[{"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE"}])
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertIn("checks passed; CI not green: unit (failure))", out)
        self.assertEqual(len(self.merges()), 1)

    # -- away_ci: what item-PR CI an away merge needs
    def ci(self, name, conclusion="FAILURE", status="COMPLETED"):
        return {"name": name, "status": status, "conclusion": conclusion}

    def baseline(self, runs=(), statuses=()):
        """The away tip's CI, as gh's commit check-runs and status endpoints give it."""
        (self.fakebin / "commit-check-runs.json").write_text(json.dumps({"check_runs": list(runs)}))
        (self.fakebin / "commit-status.json").write_text(json.dumps({"statuses": list(statuses)}))

    def test_away_ci_full_refuses_red_and_pending_and_merges_green(self):
        self.project(away_ci="full")
        sha = self.ratchet_lane()
        for rollup, said in (([self.ci("unit"), self.ci("lint", "SUCCESS")], "away_ci = full: CI not green: unit (failure)"),
                             ([self.ci("unit", None, "IN_PROGRESS")], "away_ci = full: CI pending: unit (pending); "
                                                                      "merge again once it has finished")):
            with self.subTest(said=said):
                self.set_pr(sha, statusCheckRollup=rollup)
                self.assertIn(f"{said}; nothing merged", self.refused("abc-1", sha))
                self.assert_untouched()
        self.assertFalse((self.store.root / "orchard" / "checks" / "abc-1.log").exists())  # refused before checks
        self.set_pr(sha)
        self.assertIn("checks passed; CI green)", self.ok("lane", "merge", "abc-1", "--head", sha))
        self.assertEqual(len(self.merges()), 1)

    def test_away_ci_full_and_delta_refuse_a_pr_with_no_ci_and_none_merges_it(self):
        for mode in ("full", "delta"):
            with self.subTest(mode=mode):
                self.assertIn('needs CI on the item PR, and it has none (docs/ratchet.md, "CI that costs less": '
                              'branches-ignore away/** turns item CI off)',
                              away.ci_refusal(mode, [], dict))
                self.assertIsNotNone(away.ci_refusal(mode, None, dict))
        self.project(away_ci="delta")
        sha = self.ratchet_lane()
        self.set_pr(sha, statusCheckRollup=[])
        self.assertIn("abc-1: away_ci = delta needs CI on the item PR, and it has none",
                      self.refused("abc-1", sha))
        self.assert_untouched()

    def test_away_ci_full_and_delta_refuse_only_skipped_or_neutral_ci(self):
        skipped = [self.ci("unit", "SKIPPED"), self.ci("lint", "NEUTRAL")]
        for mode in ("full", "delta"):
            with self.subTest(mode=mode):
                self.assertEqual(away.ci_refusal(mode, skipped, dict),
                                 f"away_ci = {mode}: no successful check yet (only skipped or neutral); "
                                 "merge again once CI has run")
                self.assertIsNone(away.ci_refusal(mode, [self.ci("unit", "SUCCESS"), *skipped], dict))
        self.assertIsNone(away.ci_refusal("none", skipped, dict))
        # delta: a red the away tip shares still passes with nothing green
        self.assertIsNone(away.ci_refusal("delta", [self.ci("unit"), *skipped],
                                          lambda: {away._ci_key(self.ci("unit")): True}))

    def test_away_ci_none_is_the_default_and_only_shows_ci(self):
        self.assertIsNone(away.ci_refusal("none", [self.ci("unit")], dict))
        self.project()
        sha = self.ratchet_lane()
        self.set_pr(sha, statusCheckRollup=[])
        self.assertIn("checks passed; CI not run)", self.ok("lane", "merge", "abc-1", "--head", sha))
        self.assertNotIn("/commits/", (self.fakebin / "gh.log").read_text())

    def test_away_ci_delta_passes_only_a_red_the_away_tip_shows_red_too(self):
        self.project(away_ci="delta")
        sha = self.ratchet_lane()
        tip = self.away_tip()
        self.set_pr(sha, statusCheckRollup=[self.ci("unit"), {"context": "lint", "state": "ERROR"},
                                            self.ci("docs", "SUCCESS")])
        # Unreadable baseline (gh gives no runs): counts as green, so both reds are new.
        self.assertIn("away_ci = delta: CI red on the item and not on the away tip: unit (failure), lint (error); "
                      "nothing merged", self.refused("abc-1", sha))
        self.assertIn(f"api repos/{{owner}}/{{repo}}/commits/{tip}/check-runs", (self.fakebin / "gh.log").read_text())
        # Pending or green on the tip proves nothing.
        self.baseline(runs=[self.ci("unit", None, "QUEUED")], statuses=[{"context": "lint", "state": "success"}])
        self.assertIn("not on the away tip: unit (failure), lint (error)", self.refused("abc-1", sha))
        self.baseline(runs=[self.ci("unit")], statuses=[{"context": "lint", "state": "success"}])
        self.assertIn("not on the away tip: lint (error); nothing merged", self.refused("abc-1", sha))
        self.assert_untouched()
        self.baseline(runs=[self.ci("unit", "TIMED_OUT")], statuses=[{"context": "lint", "state": "failure"}])
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertIn("checks passed; CI not green: unit (failure), lint (error))", out)
        self.assertEqual(len(self.merges()), 1)

    def test_away_ci_delta_counts_only_failure_and_timed_out_on_the_tip_as_red(self):
        self.project(away_ci="delta")
        sha = self.ratchet_lane()
        self.set_pr(sha, statusCheckRollup=[self.ci("unit"), {"context": "lint", "state": "FAILURE"}])
        for conclusion in ("CANCELLED", "STALE", "ACTION_REQUIRED", "STARTUP_FAILURE"):
            with self.subTest(conclusion=conclusion):
                self.baseline(runs=[self.ci("unit", conclusion)], statuses=[{"context": "lint", "state": "error"}])
                self.assertIn("not on the away tip: unit (failure); nothing merged", self.refused("abc-1", sha))
        self.baseline(runs=[self.ci("unit", "TIMED_OUT")], statuses=[{"context": "lint", "state": "pending"}])
        self.assertIn("not on the away tip: lint (failure); nothing merged", self.refused("abc-1", sha))
        self.assert_untouched()

    def test_away_ci_refuses_a_check_the_tip_runs_and_the_item_lacks(self):
        for mode in ("full", "delta"):
            with self.subTest(mode=mode):
                self.assertEqual(
                    away.ci_refusal(mode, [self.ci("unit", "SUCCESS")],
                                    lambda: {("check", "", "unit"): False, ("check", "ci", "lint"): False,
                                             ("status", "deploy"): True}),
                    f"away_ci = {mode}: CI on the away tip runs checks the item PR lacks: ci / lint, deploy; "
                    "merge again once they have run")
        self.project(away_ci="full")
        sha = self.ratchet_lane()
        self.set_pr(sha)  # unit green
        self.baseline(runs=[self.ci("unit", "SUCCESS"), self.ci("slow", None, "IN_PROGRESS")])
        self.assertIn("away_ci = full: CI on the away tip runs checks the item PR lacks: slow; merge again once they "
                      "have run; nothing merged", self.refused("abc-1", sha))
        self.assert_untouched()

    def test_away_ci_delta_matches_a_check_by_workflow_and_name(self):
        self.project(away_ci="delta")
        sha = self.ratchet_lane()
        self.set_pr(sha, statusCheckRollup=[{**self.ci("test"), "workflowName": "A"},
                                            {**self.ci("test"), "workflowName": "B"},
                                            {"context": "test", "state": "FAILURE"}])
        (self.fakebin / "actions-runs.json").write_text(json.dumps(
            {"workflow_runs": [{"name": "A", "check_suite_id": 1}, {"name": "B", "check_suite_id": 2}]}))
        self.baseline(runs=[{**self.ci("test"), "check_suite": {"id": 1}},
                            {**self.ci("test", "SUCCESS"), "check_suite": {"id": 2}}])
        self.assertIn("not on the away tip: test (failure), test (failure); nothing merged", self.refused("abc-1", sha))
        tip = self.away_tip()
        self.assertIn(f"api repos/{{owner}}/{{repo}}/actions/runs?head_sha={tip}", (self.fakebin / "gh.log").read_text())
        self.assertEqual(away.baseline_ci(self.repo, tip),
                         {("check", "A", "test"): True, ("check", "B", "test"): False})
        self.baseline(runs=[{**self.ci("test"), "check_suite": {"id": 1}}, {**self.ci("test"), "check_suite": {"id": 2}}],
                      statuses=[{"context": "test", "state": "failure"}])
        self.assertIn("CI not green: test (failure), test (failure), test (failure))",
                      self.ok("lane", "merge", "abc-1", "--head", sha))

    def test_away_ci_an_actions_check_on_the_tip_with_no_workflow_read_is_neither_missing_nor_matched(self):
        self.project(away_ci="delta")
        sha = self.ratchet_lane()
        actions = {"app": {"slug": "github-actions"}, "check_suite": {"id": 7}}
        self.baseline(runs=[{**self.ci("unit"), **actions}, {**self.ci("lint", "SUCCESS"), **actions}])
        tip = self.away_tip()  # no actions-runs.json: gh reads no workflow runs ("[]")
        self.assertEqual(away.baseline_ci(self.repo, tip), {})
        green = [{**self.ci("unit", "SUCCESS"), "workflowName": "CI"}]
        red = [{**self.ci("unit"), "workflowName": "CI"}]
        for mode in ("full", "delta"):
            with self.subTest(mode=mode):
                self.assertIsNone(away.ci_refusal(mode, green, lambda: away.baseline_ci(self.repo, tip)))
                self.assertIn("unit (failure)", away.ci_refusal(mode, red, lambda: away.baseline_ci(self.repo, tip)))
        self.set_pr(sha, statusCheckRollup=red)
        self.assertIn("away_ci = delta: CI red on the item and not on the away tip: unit (failure); nothing merged",
                      self.refused("abc-1", sha))
        self.set_pr(sha, statusCheckRollup=green)
        self.assertIn("checks passed; CI green)", self.ok("lane", "merge", "abc-1", "--head", sha))

    def test_away_ci_refusing_a_rerun_whose_squash_is_below_a_later_commit_says_it_is_on_the_branch(self):
        self.project(away_ci="full")
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        with mock.patch.object(StateStore, "put_ratchet", side_effect=Killed), self.assertRaises(Killed):
            self.run_cli("lane", "merge", "abc-1", "--head", sha)
        pushed = self.away_tip()
        git("fetch", "-q", "origin", cwd=self.repo)
        git("checkout", "-q", "--detach", f"origin/{BRANCH}", cwd=self.repo)
        git("commit", "-q", "--allow-empty", "-m", "by hand", cwd=self.repo)
        git("push", "-q", "--no-verify", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=self.repo)
        git("checkout", "-q", "main", cwd=self.repo)
        self.set_pr(sha, statusCheckRollup=[self.ci("unit")])
        err = self.refused("abc-1", sha)
        self.assertIn(f"abc-1: away_ci = full: CI not green: unit (failure); its squash commit {pushed[:12]} is "
                      f"already on {BRANCH} but not recorded, below a later commit", err)
        self.assertNotIn("nothing merged", err)
        self.assert_untouched()

    def test_away_ci_delta_refuses_pending_without_reading_the_tip(self):
        self.project(away_ci="delta")
        sha = self.ratchet_lane()
        self.set_pr(sha, statusCheckRollup=[self.ci("unit"), self.ci("lint", None, "QUEUED")])
        self.baseline(runs=[self.ci("unit")])
        self.assertIn("away_ci = delta: CI pending: lint (pending)", self.refused("abc-1", sha))
        self.assertNotIn("/commits/", (self.fakebin / "gh.log").read_text())

    def test_away_ci_delta_counts_a_failing_gh_as_a_green_baseline(self):
        self.assertEqual(away.baseline_ci(self.repo, "0" * 40), {})  # fake gh: "[]"
        (self.fakebin / "api-fail").write_text("")
        self.assertEqual(away.baseline_ci(self.repo, "0" * 40), {})

    def test_the_merge_that_fills_the_cap_says_to_wrap_up(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "1")
        self.set_pr(sha)
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertIn("orchard: no new cycle (--max-items 1 reached (1 merged)); wrap up with `bosun ratchet drained`", out)

    def test_the_last_slot_is_counted_again_under_the_lock(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "1")
        self.set_pr(sha)
        real = away.run_checks

        def another_coordinator_merges_meanwhile(*a, **kw):
            self.store.update_ratchet("orchard", lambda st: (
                {**st, "merges": [{"pr": 40, "item": "other", "sha": "abcdef1", "at": "x"}]}, None))
            return real(*a, **kw)

        with mock.patch.object(away, "run_checks", another_coordinator_merges_meanwhile):
            self.assertIn("--max-items 1 reached (1 merged); nothing more merges this period; nothing merged",
                          self.refused("abc-1", sha))
        self.assertEqual(len(self.merges()), 1)
        self.assertTrue(self.ws.exists())

    def test_the_push_and_the_count_happen_under_the_ratchet_lock(self):
        self.project()
        sha = self.ratchet_lane()
        self.set_pr(sha)
        real, held = away.push, []

        def push(*a, **kw):
            fd = os.open(self.store.root / "orchard" / ".ratchet.json.lock", os.O_WRONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                os.close(fd)
            return real(*a, **kw)

        with mock.patch.object(away, "push", push):
            self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(held, [True])

    def test_an_away_branch_that_moved_is_not_overwritten(self):
        self.project()
        sha = self.ratchet_lane()
        self.set_pr(sha)
        real = away.run_checks

        def someone_pushes_meanwhile(*a, **kw):
            other = self.tmp / "other"
            git("clone", "-q", "-b", BRANCH, str(self.tmp / "origin.git"), str(other), cwd=self.tmp)
            (other / "x.txt").write_text("x\n")
            git("add", ".", cwd=other)
            git("commit", "-q", "-m", "x", cwd=other)
            git("push", "-q", "origin", BRANCH, cwd=other)
            return real(*a, **kw)

        with mock.patch.object(away, "run_checks", someone_pushes_meanwhile):
            rc, _, err = self.run_cli("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(rc, 1)
        self.assertIn(f"pushing {BRANCH} failed", err)
        self.assertEqual(self.merges(), [])

    def test_an_away_branch_moved_backward_is_not_overwritten(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        start = self.away_tip()
        other = self.tmp / "other"
        git("clone", "-q", "-b", BRANCH, str(self.tmp / "origin.git"), str(other), cwd=self.tmp)
        (other / "bad.txt").write_text("bad\n")
        git("add", ".", cwd=other)
        git("commit", "-q", "-m", "a bad item", cwd=other)
        git("push", "-q", "origin", BRANCH, cwd=other)
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet")  # cut from the bad item
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "faster status", "--lane", "abc-1")
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        (ws / "feature.txt").write_text("fast\n")
        git("add", ".", cwd=ws)
        git("commit", "-q", "-m", "faster status", cwd=ws)
        git("push", "-q", "origin", "HEAD:refs/heads/" + out_of("rev-parse", "--abbrev-ref", "HEAD", cwd=ws), cwd=ws)
        self.ok("ratchet", "cycle", "--phase", "review", "--lane", "abc-1-r1", "--pr", "41")
        sha = out_of("rev-parse", "HEAD", cwd=ws)
        self.set_pr(sha)
        real = away.run_checks

        def the_owner_drops_the_bad_item_meanwhile(*a, **kw):
            git("push", "-q", "--force", "origin", f"{start}:refs/heads/{BRANCH}", cwd=other)
            return real(*a, **kw)

        with mock.patch.object(away, "run_checks", the_owner_drops_the_bad_item_meanwhile):
            rc, _, err = self.run_cli("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(rc, 1, err)
        self.assertIn(f"pushing {BRANCH} failed", err)
        self.assertEqual(self.away_tip(), start)  # the dropped item stays dropped
        self.assertEqual(self.merges(), [])

    def test_off_or_at_the_cap_refuses_and_draining_still_lands(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "2")
        self.set_pr(sha)
        saved = self.store.get_ratchet("orchard")
        self.store.update_ratchet("orchard", lambda st: (
            {**st, "merges": [{"pr": 1, "item": "a", "sha": "abcdef1", "at": "x"},
                              {"pr": 2, "item": "b", "sha": "abcdef2", "at": "x"}]}, None))
        self.assertIn("--max-items 2 reached (2 merged)", self.refused("abc-1", sha))  # wrapped up
        path = self.store.root / "orchard" / "ratchet.json"
        path.unlink()
        self.assertIn(f"the ratchet is off for orchard; nothing merges into {BRANCH}", self.refused("abc-1", sha))
        self.store.put_ratchet("orchard", saved)
        self.ok("ratchet", "off")
        self.assertIn("items 1/2", self.ok("lane", "merge", "abc-1", "--head", sha))

    def test_a_deny_path_hit_or_denied_folder_name_refuses(self):
        for deny in ("secrets/*,.github/*", "secrets/"):
            with self.subTest(deny):
                self.setUp()
                self.project()
                sha = self.ratchet_lane("--deny-paths", deny, files={"secrets/key.txt": "x\n"})
                self.set_pr(sha)
                start = self.away_tip()
                self.assertIn("the item changes a denied path: secrets/key.txt", self.refused("abc-1", sha))
                self.assertEqual(self.away_tip(), start)
                self.assert_untouched()

    def test_the_wrong_cycle_or_pr_refuses(self):
        self.project()
        sha = self.ratchet_lane()
        self.set_pr(sha, base="main")
        self.assertIn(f"PR #41 targets main, not the away branch {BRANCH}", self.refused("abc-1", sha))
        self.set_pr(sha)
        self.assertIn("head moved", self.refused("abc-1", "f" * 40))
        self.ok("ratchet", "cycle", "--phase", "review", "--lane", "abc-1-r1")
        self.store.update_ratchet("orchard", lambda st: ({**st, "cycle": {**st["cycle"], "lane": "abc-9"}}, None))
        self.assertIn("the cycle's build lane is abc-9, not abc-1", self.refused("abc-1", sha))

    # -- a crash between the push and the state write (bosun-7qc.62)
    def away_items(self):
        git("fetch", "-q", "origin", cwd=self.repo)
        return out_of("log", "--format=%H %s", f"origin/{BRANCH}", cwd=self.repo).count(" away: faster status")

    def test_a_merge_killed_after_its_push_runs_again_and_counts_the_item_once(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        real = StateStore.put_ratchet

        def killed_once(store, *a, **kw):
            if not killed:
                killed.append(True)
                raise Killed
            return real(store, *a, **kw)

        killed = []
        with mock.patch.object(StateStore, "put_ratchet", killed_once), self.assertRaises(Killed):
            self.run_cli("lane", "merge", "abc-1", "--head", sha)
        pushed = self.away_tip()
        self.assertEqual((self.away_items(), self.merges()), (1, []))  # origin has it, the state does not
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertIn(f"as {pushed[:7]} (items 1/3", out)
        self.assertEqual(self.away_tip(), pushed)
        self.assertEqual(self.away_items(), 1)
        self.assertEqual([m["sha"] for m in self.merges()], [pushed])

    def test_a_rerun_does_not_record_a_pushed_item_the_owner_dropped_meanwhile(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        start = self.away_tip()
        self.set_pr(sha)
        with mock.patch.object(StateStore, "put_ratchet", side_effect=Killed), self.assertRaises(Killed):
            self.run_cli("lane", "merge", "abc-1", "--head", sha)
        real = away.run_checks

        def the_owner_drops_it_meanwhile(*a, **kw):
            git("push", "-q", "--force", "origin", f"{start}:refs/heads/{BRANCH}", cwd=self.repo)
            return real(*a, **kw)

        with mock.patch.object(away, "run_checks", the_owner_drops_it_meanwhile):
            rc, _, err = self.run_cli("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(rc, 1, err)
        self.assertIn(f"is no longer on {BRANCH}; run the merge again", err)
        self.assertEqual((self.away_tip(), self.merges()), (start, []))

    def test_a_head_that_changes_nothing_on_the_away_branch_is_refused(self):
        self.project()
        self.ratchet_lane("--max-items", "3")
        git("revert", "--no-edit", "HEAD", cwd=self.ws)  # the head's tree is the away tip's again
        git("push", "-q", "origin", f"HEAD:refs/heads/{self.branch}", cwd=self.ws)
        sha = out_of("rev-parse", "HEAD", cwd=self.ws)
        self.set_pr(sha)
        self.assertIn("changes nothing on the away branch", self.refused("abc-1", sha))
        self.assert_untouched()

    def test_the_summary_refresh_runs_after_the_merge_is_recorded(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        with mock.patch.object(ratchet_summary, "_ensure_summary_pr", side_effect=Killed), \
                self.assertRaises(Killed):
            self.run_cli("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual([m["sha"] for m in self.merges()], [self.away_tip()])

    # -- what a merge leaves after its record, and a rerun's refusals (bosun-7qc.70)
    def assert_closed(self, tip):
        self.assertIn(f"pr close 41 --comment Squashed onto {BRANCH} as {tip}", (self.fakebin / "gh.log").read_text())
        self.assertEqual(out_of("ls-remote", "--heads", "origin", self.branch, cwd=self.repo), "")
        self.assertFalse(self.ws.exists())
        self.assertEqual(self.status()["projects"][0]["lanes"], [])

    def test_a_refresh_refused_after_the_record_still_closes_the_pr_and_the_lane(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        real = away.refresh_summary

        def unreadable_meanwhile(*a, **kw):
            (self.store.root / "orchard" / "ratchet.json").write_text("{")
            return real(*a, **kw)

        with mock.patch.object(away, "refresh_summary", unreadable_meanwhile):
            rc, out, err = self.run_cli("lane", "merge", "abc-1", "--head", sha)
        tip = self.away_tip()
        self.assertEqual(rc, 0, err)
        self.assertIn(f"as {tip[:7]} (items 1/3", out)
        self.assertIn("could not refresh the summary PR", err)
        self.assertIn("ratchet.json is unreadable", err)
        self.assert_closed(tip)

    def test_a_rerun_after_a_death_past_the_record_finishes_the_closing(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        with mock.patch.object(away, "refresh_summary", side_effect=Killed), self.assertRaises(Killed):
            self.run_cli("lane", "merge", "abc-1", "--head", sha)
        tip = self.away_tip()
        self.assertTrue(self.ws.exists())
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertIn(f"abc-1 PR #41 {sha[:7]} is already merged into {BRANCH} as {tip[:7]} (items 1/3)", out)
        self.assertEqual((self.away_tip(), [m["sha"] for m in self.merges()]), (tip, [tip]))
        self.assert_closed(tip)

    def test_a_rerun_after_a_death_past_the_record_and_a_wrap_up_still_closes(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        with mock.patch.object(away, "refresh_summary", side_effect=Killed), self.assertRaises(Killed):
            self.run_cli("lane", "merge", "abc-1", "--head", sha)
        tip = self.away_tip()
        self.ok("ratchet", "off")
        self.ok("ratchet", "drained")
        self.assertFalse(self.store.get_ratchet("orchard"))  # ratchet.json is gone
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        self.assertIn(f"abc-1 PR #41 {sha[:7]} is already on {BRANCH} as {tip[:7]} (the ratchet is off); "
                      "closed what was left open", out)
        self.assert_closed(tip)

    def test_a_rerun_after_a_death_inside_the_closing_does_not_warn_of_the_deleted_branch(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        with mock.patch.object(away, "close_lane", side_effect=Killed), self.assertRaises(Killed):
            self.run_cli("lane", "merge", "abc-1", "--head", sha)
        rc, _, err = self.run_cli("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("could not delete", err)
        self.assert_closed(self.away_tip())

    def test_a_rerun_of_a_pushed_item_whose_checks_fail_says_it_is_on_origin(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        with mock.patch.object(StateStore, "put_ratchet", side_effect=Killed), self.assertRaises(Killed):
            self.run_cli("lane", "merge", "abc-1", "--head", sha)
        pushed = self.away_tip()
        failed = away.CheckRun("`flaky` failed (exit 1)", ({"command": "flaky", "result": "fail", "log": "x"},))
        with mock.patch.object(away, "run_checks", return_value=failed):
            err = self.refused("abc-1", sha)
        self.assertIn(f"`flaky` failed (exit 1); {pushed[:12]} is already on {BRANCH} but not recorded", err)
        self.assertNotIn("nothing merged", err)
        self.assert_untouched()

    def test_a_rerun_of_a_pushed_item_whose_scan_hits_says_it_is_on_origin(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        with mock.patch.object(StateStore, "put_ratchet", side_effect=Killed), self.assertRaises(Killed):
            self.run_cli("lane", "merge", "abc-1", "--head", sha)
        pushed = self.away_tip()
        self.set_pr(sha, body=f"see {LAN_IP_BODY}")  # a hit the first run did not have
        err = self.run_cli("lane", "merge", "abc-1", "--head", sha)[2]
        self.assertIn(f"{pushed[:12]} is already on {BRANCH} but not recorded", err)
        self.assertNotIn("nothing merged", err)
        self.assert_untouched()

    def test_a_rerun_finds_its_pushed_squash_below_a_later_commit(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        with mock.patch.object(StateStore, "put_ratchet", side_effect=Killed), self.assertRaises(Killed):
            self.run_cli("lane", "merge", "abc-1", "--head", sha)
        pushed = self.away_tip()
        git("fetch", "-q", "origin", cwd=self.repo)
        git("checkout", "-q", "--detach", f"origin/{BRANCH}", cwd=self.repo)
        git("commit", "-q", "--allow-empty", "-m", "by hand", cwd=self.repo)
        git("push", "-q", "--no-verify", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=self.repo)
        git("checkout", "-q", "main", cwd=self.repo)
        err = self.refused("abc-1", sha)
        self.assertIn(f"its squash commit {pushed[:12]} is already on {BRANCH} but not recorded", err)
        self.assert_untouched()

    # -- ordinary lanes
    def ordinary_lane(self, carry_away):
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-2"
        if carry_away:
            git("fetch", "-q", "origin", BRANCH, cwd=ws)
            git("merge", "-q", "--no-edit", f"origin/{BRANCH}", cwd=ws)
        (ws / "plain.txt").write_text("plain\n")
        git("add", ".", cwd=ws)
        git("commit", "-q", "-m", "plain", cwd=ws)
        branch = out_of("rev-parse", "--abbrev-ref", "HEAD", cwd=ws)
        git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=ws)
        return out_of("rev-parse", "HEAD", cwd=ws)

    def test_an_ordinary_lane_carrying_away_commits_is_refused(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        sha = self.ordinary_lane(carry_away=True)
        self.set_pr(sha, base="main")
        rc, out, err = self.run_cli("lane", "merge", "abc-2", "--head", sha)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn(f"the head carries 1 commit(s) of {BRANCH}; ratchet work reaches main only through the "
                      "owner's summary PR", err)
        self.assertNotIn("pr merge", (self.fakebin / "gh.log").read_text())

    def test_an_ordinary_lane_without_away_commits_still_merges_while_the_ratchet_runs(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        sha = self.ordinary_lane(carry_away=False)
        self.set_pr(sha, base="main")
        self.assertIn("merged abc-2 PR #41", self.ok("lane", "merge", "abc-2", "--head", sha))
        self.assertIn(f"pr merge 41 --squash --delete-branch --match-head-commit {sha}",
                      (self.fakebin / "gh.log").read_text())

    def test_an_ordinary_lane_may_not_merge_into_an_away_branch(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        sha = self.ordinary_lane(carry_away=False)
        self.set_pr(sha)
        rc, _, err = self.run_cli("lane", "merge", "abc-2", "--head", sha)
        self.assertEqual(rc, 1)
        self.assertIn(f"PR #41 targets {BRANCH}; only a ratchet lane", err)

    # -- keeping the away branch up with main, and the owner's work first (bosun-7qc.14)
    def main_moves(self, name="later.txt", text="later\n", remove=()):
        """A commit on origin's main that the away branch lacks: its sha."""
        for r in remove:
            git("rm", "-q", r, cwd=self.repo)
        if name:
            (self.repo / name).write_text(text)
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", f"main: {name or 'cleanup'}", cwd=self.repo)
        git("push", "-q", "origin", "main", cwd=self.repo)
        return out_of("rev-parse", "HEAD", cwd=self.repo)

    def away_commit(self, name, text):
        other = self.tmp / "other"
        if not other.exists():
            git("clone", "-q", "-b", BRANCH, str(self.tmp / "origin.git"), str(other), cwd=self.tmp)
        git("pull", "-q", "--no-rebase", "origin", BRANCH, cwd=other)
        (other / name).write_text(text)
        git("add", ".", cwd=other)
        git("commit", "-q", "-m", f"away: {name}", cwd=other)
        git("push", "-q", "origin", BRANCH, cwd=other)

    def events(self, kind):
        return [dict(e.data) for e, _ in self.store.read_events() if e.kind == kind]

    def sync_refused(self):
        tip = self.away_tip()
        rc, out, err = self.run_cli("ratchet", "sync")
        self.assertEqual((rc, out), (1, ""), err)
        self.assertEqual(err.count("\n"), 1, err)
        self.assertEqual(self.away_tip(), tip)  # nothing pushed
        self.assertEqual(self.store.get_ratchet("orchard")["syncs"], [])
        return err

    def test_sync_lands_mains_commits_in_the_away_branch_after_the_checks_pass(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "1")
        before = self.away_tip()
        main = self.main_moves()
        out = self.ok("ratchet", "sync")
        tip = self.away_tip()
        self.assertIn(f"synced main {main[:7]} (1 commit(s)) into {BRANCH} as {tip[:7]} (checks passed", out)
        git("fetch", "-q", "origin", cwd=self.repo)
        self.assertEqual(out_of("log", "-1", "--format=%P", tip, cwd=self.repo).split(), [before, main])
        self.assertEqual(out_of("log", "-1", "--format=%s", tip, cwd=self.repo), "away: sync main")
        self.assertEqual(out_of("rev-list", "--count", "main", "--not", tip, cwd=self.repo), "0")
        st = self.store.get_ratchet("orchard")
        self.assertEqual([(s["from"], s["sha"]) for s in st["syncs"]], [(main, tip)])
        self.assertEqual(self.events("ratchet.sync")[-1]["outcome"], "merged")
        self.assertEqual(self.events("ratchet.sync")[-1]["sha"], tip)
        # never lands in main
        self.assertEqual(out_of("ls-remote", "origin", "refs/heads/main", cwd=self.repo).split()[0], main)
        self.assertIn("nothing to sync", self.ok("ratchet", "sync"))

    def test_a_sync_that_finds_the_away_branch_current_moves_met(self):
        """bosun-7qc.59 review m1: every sync, merged or already current, records the integration sha met."""
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        main = out_of("rev-parse", "origin/main", cwd=self.repo)
        self.store.update_ratchet("orchard", lambda st: ({**st, "git": {**st["git"], "met": "0" * 40}}, None))
        self.assertIn("nothing to sync", self.ok("ratchet", "sync"))
        st = self.store.get_ratchet("orchard")
        self.assertEqual(st["git"]["met"], main)
        self.assertEqual((st["syncs"], st["blocked"]), ([], None))  # no merge recorded, no block

    def test_the_sync_is_not_counted_toward_max_items(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00", "--max-items", "1")
        self.main_moves()
        self.ok("ratchet", "sync")
        st = self.store.get_ratchet("orchard")
        self.assertEqual(st["merges"], [])
        self.assertIsNone(ratchet.why_no_new_cycle(st))
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet")
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "faster status", "--lane", "abc-1")
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        (ws / "feature.txt").write_text("fast\n")
        git("add", ".", cwd=ws)
        git("commit", "-q", "-m", "faster status", cwd=ws)
        git("push", "-q", "origin", "HEAD:refs/heads/" + out_of("rev-parse", "--abbrev-ref", "HEAD", cwd=ws), cwd=ws)
        self.ok("ratchet", "cycle", "--phase", "review", "--lane", "abc-1-r1", "--pr", "41")
        sha = out_of("rev-parse", "HEAD", cwd=ws)
        self.set_pr(sha)
        self.assertIn("items 1/1", self.ok("lane", "merge", "abc-1", "--head", sha))

    def test_a_new_cycle_waits_for_the_sync_when_main_moved(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.main_moves()
        for phase in (("scout",), ("build", "--item", "a")):
            rc, _, err = self.run_cli("ratchet", "cycle", "--phase", *phase)
            self.assertEqual(rc, 1)
            self.assertIn(f"{BRANCH} lacks 1 commit(s) of main; run `bosun ratchet sync` first", err)
        self.assertEqual(self.store.get_ratchet("orchard")["cycle"]["phase"], "idle")
        self.ok("ratchet", "sync")
        self.ok("ratchet", "cycle", "--phase", "scout")

    def test_a_scouts_pick_builds_when_main_moved_during_the_scout(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "cycle", "--phase", "scout", "--lane", "s-1")
        self.main_moves()
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "faster status")
        self.assertEqual(self.store.get_ratchet("orchard")["cycle"]["phase"], "build")
        self.ok("ratchet", "cycle", "--phase", "idle")  # the next cycle waits for the sync
        rc, _, err = self.run_cli("ratchet", "cycle", "--phase", "scout")
        self.assertEqual(rc, 1)
        self.assertIn("run `bosun ratchet sync` first", err)
        self.ok("ratchet", "sync")
        self.ok("ratchet", "cycle", "--phase", "scout")

    def test_a_red_check_refuses_the_sync_and_cycles_go_on_until_one_lands(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        main = self.main_moves("red", "x\n")
        err = self.sync_refused()
        self.assertIn("sync refused, nothing pushed: check", err)
        self.assertIn("failed (exit 1)", err)
        # bosun-7qc.59 review m2: the refusal gives the no-wait default, never "tell the owner".
        self.assertIn("cycles go on, unsynced; the owner has the notice; never resolve it by dropping either side", err)
        self.assertNotIn("Tell the owner", err)
        st = self.store.get_ratchet("orchard")
        self.assertEqual((st["blocked"]["outcome"], st["blocked"]["from"]), ("red", main))
        self.assertEqual(self.events("ratchet.sync")[-1]["outcome"], "red")
        self.ok("ratchet", "cycle", "--phase", "scout")  # a block holds no cycle back, though main moved
        self.assertIn("sync red: cycles go on unsynced", self.ok("ratchet", "status"))
        self.assertEqual(self.store.get_ratchet("orchard")["blocked"]["outcome"], "red")
        self.ok("ratchet", "cycle", "--phase", "idle")
        self.main_moves("again.txt", "again\n")  # main moves past the blocked commit: retry the sync first
        rc, _, err = self.run_cli("ratchet", "cycle", "--phase", "scout")
        self.assertEqual(rc, 1)
        self.assertIn("run `bosun ratchet sync` first", err)
        self.main_moves(None, remove=["red"])  # main is fixed
        self.ok("ratchet", "sync")
        self.assertIsNone(self.store.get_ratchet("orchard")["blocked"])
        self.ok("ratchet", "cycle", "--phase", "scout")

    def test_a_conflict_refuses_the_sync_and_drops_neither_side(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.away_commit("README.md", "away side\n")
        self.main_moves("README.md", "main side\n")
        err = self.sync_refused()
        self.assertIn("main at", err)
        self.assertIn(f"does not merge cleanly onto {BRANCH}", err)
        self.assertIn("never resolve it by dropping either side", err)
        self.assertEqual(self.store.get_ratchet("orchard")["blocked"]["outcome"], "conflict")
        self.ok("ratchet", "cycle", "--phase", "scout")  # the block keeps the notice, not the cycles
        self.ok("ratchet", "cycle", "--phase", "idle")
        # the owner settles it on the away branch: the next sync finds it current and clears the block
        other = self.tmp / "other"
        git("fetch", "-q", "origin", "main", cwd=other)
        subprocess.run(["git", "merge", "-q", "--no-edit", "origin/main"], cwd=other, capture_output=True)
        (other / "README.md").write_text("away side\nmain side\n")
        git("add", ".", cwd=other)
        git("commit", "-q", "--no-edit", cwd=other)
        git("push", "-q", "origin", BRANCH, cwd=other)
        self.assertIn("block cleared", self.ok("ratchet", "sync"))
        self.assertEqual(self.events("ratchet.sync")[-1]["outcome"], "current")
        self.ok("ratchet", "cycle", "--phase", "scout")

    def test_an_away_branch_that_moved_during_the_sync_is_not_overwritten(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.main_moves()
        real = away.run_checks

        def someone_pushes_meanwhile(*a, **kw):
            self.away_commit("x.txt", "x\n")
            return real(*a, **kw)

        with mock.patch.object(away, "run_checks", someone_pushes_meanwhile):
            rc, _, err = self.run_cli("ratchet", "sync")
        self.assertEqual(rc, 1)
        self.assertIn(f"pushing {BRANCH} failed", err)
        st = self.store.get_ratchet("orchard")
        self.assertEqual((st["syncs"], st["blocked"]), ([], None))  # a race, not a block: run it again
        self.ok("ratchet", "sync")

    def test_the_sync_runs_only_between_cycles_and_never_from_a_lane(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.main_moves()
        with mock.patch.dict("os.environ", {"BOSUN_LANE": "abc-1"}):
            rc, _, err = self.run_cli("ratchet", "sync")
        self.assertEqual(rc, 1)
        self.assertIn("lanes never run the ratchet", err)
        self.store.update_ratchet("orchard", lambda st: (
            {**st, "cycle": {**st["cycle"], "phase": "scout"}}, None))
        rc, _, err = self.run_cli("ratchet", "sync")
        self.assertEqual(rc, 1)
        self.assertIn("a cycle is at scout", err)

    def test_a_ratchet_lane_never_takes_an_issue_with_an_open_lane(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.2", "--role", "builder", "--ratchet")
        self.assertEqual(rc, 1)
        self.assertIn("refused: orchard-abc.2 has an open lane (abc-2)", err)
        self.assertEqual(len(self.status()["projects"][0]["lanes"]), 1)

    def test_a_failed_lane_record_does_not_hold_the_issue(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        self.store.update_lane("orchard", "abc-2", lambda r: dataclasses.replace(r, phase="failed"))
        bosun_clifake.FakeTracker.release(bosun_clifake.FakeTracker(), "orchard-abc.2")
        out = self.ok("lane", "open", "orchard-abc.2", "--role", "builder", "--ratchet")
        self.assertEqual(self.store.read_lane("orchard", out.split()[0]).workspace.base, BRANCH)

    def test_a_ratchet_lane_never_takes_a_claimed_issue(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        tracker = bosun_clifake.FakeTracker
        i = tracker.issues["orchard-abc.3"]
        tracker.issues["orchard-abc.3"] = type(i)(i.id, i.title, status="in_progress")
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.3", "--role", "builder", "--ratchet")
        self.assertEqual(rc, 1)
        self.assertIn("orchard-abc.3 is in_progress, not open: a claimed issue is someone's work", err)
        self.assertNotIn(("claim", "orchard-abc.3", "abc-3"), tracker.log)

    def test_a_ratchet_lane_leaves_ordinary_work_free_to_open(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet")
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet")
        self.assertEqual(rc, 1)
        self.assertIn("refused: orchard-abc.1 has an open lane (abc-1)", err)
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")  # ordinary work is not held back

    # -- wrap-up readies the summary PR; `ratchet land` lands it on the owner's yes (bosun-7qc.16)
    def summary_pr(self, sha, **over):
        """The summary PR as gh shows it: #50 from the away branch into main, ready, green, at `sha`."""
        self.set_pr(sha, base="main", **{"number": 50, "headRefName": BRANCH, **over})

    def gh_calls(self, verb):
        log = self.fakebin / "gh.log"
        return [c for c in (log.read_text().splitlines() if log.exists() else []) if c.startswith(verb)]

    def wrapped_up(self):
        """A period wrapped up (drained): the away branch's tip, which the summary PR shows."""
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "off")
        self.summary_pr(self.away_tip())
        self.ok("ratchet", "drained")
        return self.away_tip()

    def test_wrap_up_syncs_writes_the_summary_in_the_body_and_readies_the_pr(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        before = self.away_tip()
        main = self.main_moves()
        self.ok("ratchet", "off")
        self.summary_pr("0" * 40, statusCheckRollup=[{"name": "unit", "status": "IN_PROGRESS"}],
                        mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")
        summary = self.tmp / "summary.md"
        summary.write_text("One sync, no items.\n")
        out = self.ok("ratchet", "drained", "--summary-file", str(summary))
        tip = self.away_tip()
        git("fetch", "-q", "origin", cwd=self.repo)
        self.assertEqual(out_of("log", "-1", "--format=%P", tip, cwd=self.repo).split(), [before, main])
        self.assertEqual(self.events("ratchet.sync")[-1]["outcome"], "merged")
        patch = self.gh_calls("api --method PATCH")
        self.assertEqual(len(patch), 1)
        self.assertTrue(patch[0].startswith("api --method PATCH repos/{owner}/{repo}/pulls/50 -f body="), patch[0])
        body = (self.fakebin / "pr-body.txt").read_text()
        self.assertIn("One sync, no items.", body)
        self.assertIn("away-summary", body)
        self.assertIn("away-items", body)
        comments = self.gh_calls("pr comment")
        self.assertEqual(len(comments), 1)
        self.assertIn("period wrapped up", comments[0])
        self.assertIn("PR #50", comments[0])
        self.assertEqual(self.gh_calls("pr ready"), ["pr ready 50"])
        self.assertIn(f"PR #50 ({BRANCH} into main) ready for the owner at {'0' * 40}; CI pending: unit (pending); "
                      "mergeable unknown", out)
        self.assertEqual(self.store.get_ratchet("orchard"), {})

    def test_a_wrap_up_conflict_leaves_the_period_draining_and_the_pr_a_draft(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.away_commit("README.md", "away side\n")
        self.main_moves("README.md", "main side\n")
        self.ok("ratchet", "off")
        tip = self.away_tip()
        rc, out, err = self.run_cli("ratchet", "drained")
        self.assertEqual((rc, out), (1, ""), err)
        self.assertEqual(err.count("\n"), 1, err)
        self.assertIn(f"does not merge cleanly onto {BRANCH}", err)
        self.assertIn("still draining", err)
        self.assertIn("never resolve it by dropping either side", err)
        self.assertEqual(self.away_tip(), tip)
        st = self.store.get_ratchet("orchard")
        self.assertEqual((st["phase"], st["blocked"]["outcome"]), ("draining", "conflict"))
        self.assertEqual((self.gh_calls("api --method PATCH"), self.gh_calls("pr ready")), ([], []))

    def test_a_wrap_up_red_check_leaves_the_period_draining(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.main_moves("red", "x\n")
        self.ok("ratchet", "off")
        rc, _, err = self.run_cli("ratchet", "drained")
        self.assertEqual(rc, 1)
        self.assertIn("failed (exit 1)", err)
        self.assertEqual(self.store.get_ratchet("orchard")["blocked"]["outcome"], "red")
        self.main_moves(None, remove=["red"])  # main is fixed: the next wrap-up takes it in
        self.summary_pr(self.away_tip())
        self.ok("ratchet", "drained")
        self.assertEqual(self.store.get_ratchet("orchard"), {})

    def test_a_failed_ready_leaves_the_period_draining_and_a_rerun_edits_and_readies(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "off")
        self.summary_pr(self.away_tip())
        summary = self.tmp / "summary.md"
        summary.write_text("Ready soon.\n")
        (self.fakebin / "ready-fail").write_text("")
        rc, out, err = self.run_cli("ratchet", "drained", "--summary-file", str(summary))
        self.assertEqual((rc, out), (1, ""), err)
        self.assertIn("marking PR #50 ready failed (gh: ready failed); still draining, run `drained` again", err)
        st = self.store.get_ratchet("orchard")
        self.assertEqual((st["phase"], st["git"]["pr"]), ("draining", 50))
        self.assertEqual(len(self.gh_calls("pr ready")), 1)
        first_body = self.pr_body()
        self.assertEqual(self.region_content("away-summary"), "Ready soon.")
        self.assertIn("<!-- bosun:away-summary digest=", first_body)
        (self.fakebin / "ready-fail").unlink()
        self.assertIn("PR #50 (away/2026-12-11 into main) ready for the owner",
                      self.ok("ratchet", "drained", "--summary-file", str(summary)))
        self.assertEqual(self.gh_calls("pr ready"), ["pr ready 50", "pr ready 50"])
        self.assertEqual(self.pr_body(), first_body)
        self.assertEqual(self.store.get_ratchet("orchard"), {})

    def test_a_failed_merge_prints_ghs_error_and_changes_nothing_else(self):
        self.project()
        sha = self.wrapped_up()
        (self.fakebin / "merge-fail").write_text("")
        with mock.patch.object(cli.core, "pull_base") as pull:
            rc, out, err = self.run_cli("ratchet", "land", "--pr", "50", "--head", sha)
        self.assertEqual((rc, out), (1, ""), err)
        self.assertIn("gh: base branch policy prohibits the merge; nothing else changed", err)
        self.assertEqual(len(self.gh_calls("pr merge")), 1)
        pull.assert_not_called()

    def test_land_refuses_over_an_unreadable_ratchet_json(self):
        self.project()
        sha = self.wrapped_up()
        (self.store.root / "orchard" / "ratchet.json").write_text("{not json")
        self.assertIn("ratchet.json is unreadable", self.land_refused("--pr", "50", "--head", sha))

    def land_refused(self, *argv):
        rc, out, err = self.run_cli("ratchet", "land", *argv)
        self.assertEqual((rc, out), (1, ""), err)
        self.assertEqual(err.count("\n"), 1, err)
        self.assertEqual(self.gh_calls("pr merge"), [])
        return err

    def test_land_merges_the_summary_pr_with_a_merge_commit_pinned_to_the_head(self):
        self.project()
        sha = self.wrapped_up()
        out = self.ok("ratchet", "land", "--pr", "50", "--head", sha)
        self.assertEqual(self.gh_calls("pr merge"), [f"pr merge 50 --merge --match-head-commit {sha}"])
        self.assertIn(f"landed PR #50 {sha[:7]} ({BRANCH}) into main", out)

    def test_land_refuses_unless_the_pr_is_ready_at_the_head_green_and_up_to_date(self):
        self.project()
        sha = self.wrapped_up()
        for over, why in (({"isDraft": True}, "PR #50 is a draft"),
                          ({"headRefOid": "1" * 40}, "head moved"),
                          ({"state": "MERGED"}, "PR #50 is merged, not open"),
                          ({"statusCheckRollup": [{"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE"}]},
                           "checks not green: unit (failure)"),
                          ({"statusCheckRollup": [{"name": "unit", "status": "QUEUED"}]},
                           "checks not green: unit (pending)"),
                          ({"mergeStateStatus": "BEHIND"}, "PR #50 is behind main"),
                          ({"mergeable": "CONFLICTING"}, "merge conflicts"),
                          ({"statusCheckRollup": []}, "PR #50 has no successful check yet; wait for CI and run land again"),
                          ({"statusCheckRollup": None}, "PR #50 has no successful check yet"),
                          ({"statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SKIPPED"}]},
                           "PR #50 has no successful check yet"),
                          ({"statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "NEUTRAL"},
                                                  {"name": "lint", "status": "COMPLETED", "conclusion": "SKIPPED"}]},
                           "PR #50 has no successful check yet")):
            with self.subTest(why=why):
                self.summary_pr(sha, **over)
                self.assertIn(why, self.land_refused("--pr", "50", "--head", sha))

    def test_land_refuses_a_pr_that_is_not_the_projects_summary_pr(self):
        self.project()
        sha = self.wrapped_up()
        for over, why in (({"headRefName": "feature"}, "not from an away/* branch"),
                          ({"baseRefName": "release"}, "targets release, not main"),
                          ({"number": 51}, "not a summary PR wrapped up for orchard")):
            with self.subTest(why=why):
                self.summary_pr(sha, **over)
                number = str(over.get("number", 50))
                self.assertIn(why, self.land_refused("--pr", number, "--head", sha))

    def test_land_refuses_while_the_period_is_on_or_draining_and_from_a_lane(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        sha = self.away_tip()
        self.summary_pr(sha)
        self.assertIn("the ratchet is on for orchard", self.land_refused("--pr", "50", "--head", sha))
        self.ok("ratchet", "off")
        self.assertIn("the ratchet is draining for orchard", self.land_refused("--pr", "50", "--head", sha))
        self.ok("ratchet", "drained")
        with mock.patch.dict("os.environ", {"BOSUN_LANE": "abc-1"}):
            self.assertIn("lanes never run the ratchet", self.land_refused("--pr", "50", "--head", sha))
        self.ok("ratchet", "land", "--pr", "50", "--head", sha)


    # -- the draft summary PR body: generated regions, refreshed on merge and sync (bosun-7qc.6)
    def region_content(self, name):
        state, m = ratchet_summary._find_region(self.pr_body(), name)
        self.assertEqual(state, "ok", self.pr_body())
        return m.group(2)

    def test_away_merge_refreshes_the_summary_pr_body_with_the_item_and_counts(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        out = self.ok("lane", "merge", "abc-1", "--head", sha)
        tip = self.away_tip()
        self.assertIn("items 1/3", out)
        items = self.region_content("away-items")
        self.assertIn("items 1/3", items)
        self.assertIn("#41 faster status", items)
        self.assertIn(f"`{tip[:12]}`", items)
        self.assertIn("issue orchard-abc.1", items)
        self.assertEqual(self.store.get_ratchet("orchard")["merges"][0]["issue"], "orchard-abc.1")
        log = "\n".join(self.gh_calls(""))
        self.assertIn("api --method PATCH repos/{owner}/{repo}/pulls/50", log)
        self.assertIn("away-items", self.pr_body())

    def test_a_failed_summary_refresh_warns_only_and_the_next_sync_catches_up(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        (self.fakebin / "api-fail").write_text("")
        (self.fakebin / "edit-fail").write_text("")
        rc, out, err = self.run_cli("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(rc, 0, f"stdout: {out}\nstderr: {err}")
        self.assertIn("writing the summary into PR #50 failed (gh: edit failed); it will catch up", err)
        self.assertEqual(len(self.store.get_ratchet("orchard")["merges"]), 1)
        self.assertNotIn("#41 faster status", self.pr_body())  # the refresh failed; the merge stands
        (self.fakebin / "api-fail").unlink()
        (self.fakebin / "edit-fail").unlink()
        self.main_moves()
        self.ok("ratchet", "sync")
        items = self.region_content("away-items")
        self.assertIn("#41 faster status", items)
        self.assertIn("items 1/3", items)

    def test_a_hand_edited_items_region_is_left_alone_and_warns_on_merge(self):
        self.project()
        sha = self.ratchet_lane()
        self.set_pr(sha)
        body = self.pr_body()
        state, m = ratchet_summary._find_region(body, "away-items")
        self.assertEqual(state, "ok")
        edited = body[:m.start(2)] + "- #41 my own note" + body[m.end(2):]
        (self.fakebin / "pr-body.txt").write_text(edited)
        rc, out, err = self.run_cli("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(rc, 0, f"stdout: {out}\nstderr: {err}")
        self.assertIn("away-items region was edited by hand; left as it is", err)
        self.assertEqual(self.region_content("away-items"), "- #41 my own note")
        self.assertEqual(len(self.store.get_ratchet("orchard")["merges"]), 1)

    def test_a_crlf_body_from_the_browser_is_refreshed_and_keeps_the_owner_note(self):
        self.project()
        sha = self.ratchet_lane("--max-items", "3")
        self.set_pr(sha)
        crlf = self.pr_body().replace("\n", "\r\n") + "\r\nowner note in the browser\r\n"
        (self.fakebin / "pr-body.txt").write_text(crlf)
        rc, out, err = self.run_cli("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual(rc, 0, f"stdout: {out}\nstderr: {err}")
        self.assertNotIn("malformed", err)
        after = self.pr_body()
        self.assertNotIn("\r\n", after)
        self.assertIn("owner note in the browser", after)
        items = self.region_content("away-items")
        self.assertIn("#41 faster status", items)
        self.assertIn("items 1/3", items)

    def test_a_noop_sync_opens_and_records_the_summary_pr_under_the_lock(self):
        self.project()
        (self.fakebin / "gh-fail").write_text("")
        rc, out, err = self.run_cli("ratchet", "on", "--until", "2027-12-31T23:00")
        self.assertEqual(rc, 0, err)
        self.assertIsNone(self.store.get_ratchet("orchard")["git"]["pr"])
        (self.fakebin / "gh-fail").unlink()
        self.ok("ratchet", "sync")
        self.assertEqual(self.store.get_ratchet("orchard")["git"]["pr"], 50)
        self.assertIn("away-items", self.pr_body())

    def test_sync_refreshes_the_summary_pr_body(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        st = self.store.get_ratchet("orchard")
        merged = {"pr": 41, "item": "older merge", "sha": "abcdef123456", "at": ratchet.stamp(T0),
                  "issue": "orchard-abc.1"}
        self.store.put_ratchet("orchard", {**st, "merges": [merged]})
        self.main_moves()
        self.ok("ratchet", "sync")
        items = self.region_content("away-items")
        self.assertIn("items 1/-", items)
        self.assertIn("#41 older merge", items)
        self.assertIn("issue orchard-abc.1", items)


    # -- the away merge's secret and private-name scans (bosun-7qc.25)
    def visibility(self, value):
        (self.fakebin / "repo-visibility").write_text(value + "\n")

    def register_other(self, name="copperline"):
        path = cli.projects_path()
        path.write_text(path.read_text() + f'{name} = "/srv/{name}"\n')

    def scan_refused(self, sha, *values):
        """A scan refusal: nothing merged, the cycle as it was, the checks never run, no value shown."""
        tip = self.away_tip()
        rc, out, err = self.run_cli("lane", "merge", "abc-1", "--head", sha)
        self.assertEqual((rc, out), (1, ""), err)
        self.assertIn("secret or private-name hit(s), values not shown; nothing merged", err)
        self.assertEqual(self.away_tip(), tip)
        self.assertFalse((self.store.root / "orchard" / "checks" / "abc-1.log").exists())
        for value in values:
            self.assertNotIn(value.lower(), err.lower())
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.store.get_ratchet("orchard")["cycle"]["phase"], "review")
        self.assertTrue(self.ws.exists())
        self.assertEqual(self.store.read_lane("orchard", "abc-1").phase, "started")
        return err

    def test_a_token_in_an_added_line_refuses_naming_kind_file_and_line(self):
        self.project()
        sha = self.ratchet_lane(files={"src/conf.py": "A = 1\nKEY = '" + TOKEN + "'\n"}, no_verify=True)
        self.set_pr(sha)
        err = self.scan_refused(sha, TOKEN)
        self.assertIn("  a token in src/conf.py, line 2\n", err)
        self.assertEqual(err.count("\n  "), 1, err)

    def test_each_secret_kind_is_one_line_with_its_file_and_line(self):
        self.project()
        sha = self.ratchet_lane(files={
            "notes.md": "ok\nsee " + HOME_DIR + "\nthe box at " + LAN_IP_7 + "\n",
            "key.pem": KEY_BLOCK}, no_verify=True)
        self.set_pr(sha)
        err = self.scan_refused(sha, "quentin", LAN_IP_7)
        for line in ("a path under a home folder in notes.md, line 2", "a private IP address in notes.md, line 3",
                     "a private key block in key.pem, line 1"):
            self.assertIn(f"  {line}\n", err)
        self.assertEqual(err.count("\n  "), 3, err)

    def test_text_already_on_the_away_branch_is_not_scanned_again(self):
        self.project()
        (self.repo / "old.md").write_text("the old box at " + LAN_IP_OLD + "\n")
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "old", cwd=self.repo)
        git("push", "-q", cwd=self.repo)
        sha = self.ratchet_lane(files={"old.md": "the old box at " + LAN_IP_OLD + "\nmore\n"})
        self.set_pr(sha)
        self.assertIn("checks passed", self.ok("lane", "merge", "abc-1", "--head", sha))

    def test_a_renamed_files_lines_are_scanned_at_its_new_path(self):
        self.project()
        (self.repo / "old.md").write_text("the old box at " + LAN_IP_OLD + "\n")
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "old", cwd=self.repo)
        git("push", "-q", cwd=self.repo)
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet")
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "move notes", "--lane", "abc-1")
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        git("mv", "old.md", "docs-notes.md", cwd=ws)
        git("commit", "-q", "-m", "move", cwd=ws)
        branch = out_of("rev-parse", "--abbrev-ref", "HEAD", cwd=ws)
        git("push", "-q", "--no-verify", "origin", f"HEAD:refs/heads/{branch}", cwd=ws)
        self.ok("ratchet", "cycle", "--phase", "review", "--lane", "abc-1-r1", "--pr", "41")
        self.ws = ws
        sha = out_of("rev-parse", "HEAD", cwd=ws)
        self.set_pr(sha)
        err = self.scan_refused(sha, LAN_IP_OLD)
        self.assertIn("  a private IP address in docs-notes.md, line 1\n", err)

    def test_the_item_title_and_the_pr_body_are_scanned(self):
        self.project()
        sha = self.ratchet_lane(item="use " + TOKEN)
        self.set_pr(sha, body="## What\nTalks to " + LAN_IP_BODY + " now.\n")
        err = self.scan_refused(sha, TOKEN, LAN_IP_BODY)
        self.assertIn("  a token in the item title\n", err)
        self.assertIn("  a private IP address in the PR body, line 2\n", err)

    def test_a_public_repo_refuses_this_machines_and_other_projects_names(self):
        self.project()
        self.register_other()
        self.visibility("PUBLIC")
        sha = self.ratchet_lane(files={"a.md": "ok\nbuilt on Marlowe-Box\nby quillon\nlike Copperline does\n",
                                       "orchard.md": "this repo names itself: orchard\n"}, no_verify=True)
        self.set_pr(sha)
        err = self.scan_refused(sha, "marlowe", "quillon", "copperline")
        for line in ("this machine's host name in a.md, line 2", "this machine's user name in a.md, line 3",
                     "another registered project's name in a.md, line 4"):
            self.assertIn(f"  {line}\n", err)
        self.assertEqual(err.count("\n  "), 3, err)
        self.assertEqual(len(self.gh_calls("repo view")), 1)  # visibility read once per merge

    def test_a_file_path_holding_a_name_is_not_shown(self):
        self.project()
        self.visibility("PUBLIC")
        sha = self.ratchet_lane(files={"docs/quillon-notes.md": "hello\nat " + LAN_IP_9 + "\n"}, no_verify=True)
        self.set_pr(sha)
        err = self.scan_refused(sha, "quillon", LAN_IP_9)
        self.assertIn("  this machine's user name in the path of a file the item adds (not shown)\n", err)
        self.assertIn("  a private IP address in a file whose path is not shown, line 2\n", err)

    def test_a_private_repo_skips_the_names_scan_but_not_the_secret_scan(self):
        self.project()
        self.register_other()
        self.visibility("PRIVATE")
        sha = self.ratchet_lane(files={"a.md": "by quillon on marlowe, like copperline\n"})
        self.set_pr(sha)
        self.assertIn("checks passed", self.ok("lane", "merge", "abc-1", "--head", sha))

    def test_an_unreadable_visibility_scans_names_fail_closed(self):
        self.project()
        sha = self.ratchet_lane(files={"a.md": "by quillon\n"}, no_verify=True)
        self.set_pr(sha)
        self.assertFalse((self.fakebin / "repo-visibility").exists())
        err = self.scan_refused(sha, "quillon")
        self.assertIn("  this machine's user name in a.md, line 1\n", err)

    def test_a_clean_item_in_a_public_repo_merges(self):
        self.project()
        self.register_other()
        self.visibility("PUBLIC")
        sha = self.ratchet_lane(files={"a.md": "Example at 192.0.2.10 and ~/.config/orchard.\n"})
        self.set_pr(sha, body="## What\nFaster status for orchard.\n")
        self.assertIn("checks passed", self.ok("lane", "merge", "abc-1", "--head", sha))

    def test_the_wrap_up_summary_is_scanned_before_anything_changes(self):
        self.project()
        self.register_other()
        self.visibility("PUBLIC")
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "off")
        self.summary_pr(self.away_tip())
        summary = self.tmp / "summary.md"
        summary.write_text("One item.\nAsk copperline's owner.\nKey " + TOKEN + "\n")
        before = self.store.get_ratchet("orchard")
        rc, out, err = self.run_cli("ratchet", "drained", "--summary-file", str(summary))
        self.assertEqual((rc, out), (1, ""), err)
        self.assertIn("--summary-file: what it would publish holds 2 secret or private-name hit(s), values not "
                      "shown; nothing changed\n", err)
        self.assertIn("  another registered project's name in the summary, line 2\n", err)
        self.assertIn("  a token in the summary, line 3\n", err)
        self.assertNotIn("copperline", err.lower())
        self.assertNotIn(TOKEN, err)
        self.assertEqual(self.store.get_ratchet("orchard"), before)
        self.assertEqual((self.gh_calls("api --method PATCH"), self.gh_calls("pr ready")), ([], []))
        summary.write_text("One item.\n")
        self.ok("ratchet", "drained", "--summary-file", str(summary))
        self.assertEqual(self.store.get_ratchet("orchard"), {})

    # -- the push scan: a ratchet lane's own pushes, before they leave the machine
    def open_ratchet_lane(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet")
        self.ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        self.branch = out_of("rev-parse", "--abbrev-ref", "HEAD", cwd=self.ws)
        return self.ws

    def lane_commit(self, files, message="faster status"):
        for name, text in files.items():
            (self.ws / name).parent.mkdir(parents=True, exist_ok=True)
            (self.ws / name).write_text(text)
        git("add", ".", cwd=self.ws)
        git("commit", "-q", "-m", message, cwd=self.ws)
        return out_of("rev-parse", "HEAD", cwd=self.ws)

    def lane_push(self, cwd=None):
        """git push from the lane's worktree, as the lane runs it: (exit status, stderr)."""
        p = subprocess.run(["git", "push", "-q", "origin", f"HEAD:refs/heads/{self.branch}"], cwd=cwd or self.ws,
                           capture_output=True, text=True)
        return p.returncode, p.stderr

    def on_origin(self, branch):
        return out_of("ls-remote", "--heads", "origin", branch, cwd=self.repo)

    def test_a_ratchet_lanes_push_with_a_secret_is_refused_before_it_leaves(self):
        self.open_ratchet_lane()
        sha = self.lane_commit({"src/conf.py": "A = 1\nKEY = '" + TOKEN + "'\n",
                                "notes.md": "at " + LAN_IP_7 + "\n"})
        rc, err = self.lane_push()
        self.assertNotEqual(rc, 0, err)
        self.assertIn("push refused: what it would publish holds 2 secret or private-name hit(s), values not "
                      "shown; nothing pushed\n", err)
        self.assertIn(f"  a token in src/conf.py, line 2 (commit {sha[:12]})\n", err)
        self.assertIn(f"  a private IP address in notes.md, line 1 (commit {sha[:12]})\n", err)
        self.assertIn("git commit --amend", err)
        self.assertNotIn(TOKEN, err)
        self.assertNotIn(LAN_IP_7, err)
        self.assertEqual(self.on_origin(self.branch), "")  # nothing reached the Git host
        # The fix rewrites the unpushed commit, so no commit the push publishes holds the values.
        (self.ws / "src" / "conf.py").write_text("A = 1\n")
        (self.ws / "notes.md").write_text("at the office\n")
        git("commit", "-q", "-a", "--amend", "--no-edit", cwd=self.ws)
        rc, err = self.lane_push()
        self.assertEqual(rc, 0, err)
        self.assertNotEqual(self.on_origin(self.branch), "")

    def test_a_secret_added_then_removed_in_unpushed_commits_is_still_refused(self):
        self.open_ratchet_lane()
        sha = self.lane_commit({"conf.py": "KEY = '" + TOKEN + "'\n"})
        self.lane_commit({"conf.py": "A = 1\n"}, "drop the value")
        rc, err = self.lane_push()
        self.assertNotEqual(rc, 0, err)  # the branch's end state is clean, but the push carries both commits
        self.assertIn(f"  a token in conf.py, line 1 (commit {sha[:12]})\n", err)
        self.assertNotIn(TOKEN, err)
        self.assertEqual(self.on_origin(self.branch), "")

    def test_a_merge_of_the_away_branch_scans_only_what_the_lane_adds(self):
        self.open_ratchet_lane()
        self.lane_commit({"a.md": "fast\n"})
        self.assertEqual(self.lane_push()[0], 0)
        # The away branch moves on with text already published there; the lane merges it in.
        other = self.tmp / "other"
        git("clone", "-q", "-b", BRANCH, str(self.tmp / "origin.git"), str(other), cwd=self.tmp)
        (other / "old.md").write_text("the old box at " + LAN_IP_OLD + "\n")
        git("add", ".", cwd=other)
        git("commit", "-q", "-m", "old", cwd=other)
        git("push", "-q", "origin", BRANCH, cwd=other)
        git("fetch", "-q", "origin", cwd=self.ws)
        git("merge", "-q", "--no-edit", f"origin/{BRANCH}", cwd=self.ws)
        rc, err = self.lane_push()
        self.assertEqual(rc, 0, err)

    def test_a_commit_message_with_a_secret_is_refused_and_an_amend_clears_it(self):
        self.open_ratchet_lane()
        sha = self.lane_commit({"a.md": "fast\n"}, "faster status\n\nTalks to " + LAN_IP_BODY + " now")
        rc, err = self.lane_push()
        self.assertNotEqual(rc, 0, err)
        self.assertIn(f"  a private IP address in the commit message of {sha[:12]}, line 3\n", err)
        self.assertNotIn(LAN_IP_BODY, err)
        self.assertEqual(self.on_origin(self.branch), "")
        git("commit", "-q", "--amend", "-m", "faster status", cwd=self.ws)
        rc, err = self.lane_push()
        self.assertEqual(rc, 0, err)

    def test_text_already_on_the_away_branch_does_not_refuse_a_push(self):
        self.project()
        (self.repo / "old.md").write_text("the old box at " + LAN_IP_OLD + "\n")
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "old", cwd=self.repo)
        git("push", "-q", cwd=self.repo)
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet")
        self.ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        self.branch = out_of("rev-parse", "--abbrev-ref", "HEAD", cwd=self.ws)
        self.lane_commit({"old.md": "the old box at " + LAN_IP_OLD + "\nmore\n"})
        rc, err = self.lane_push()
        self.assertEqual(rc, 0, err)

    def test_the_push_scan_runs_the_projects_own_pre_push_and_touches_no_other_worktree(self):
        hooks = Path(out_of("rev-parse", "--path-format=absolute", "--git-path", "hooks", cwd=self.repo))
        hooks.mkdir(parents=True, exist_ok=True)
        marker = self.tmp / "own-hook-ran"
        (hooks / "pre-push").write_text(f"#!/bin/sh\ncat > '{marker}'\nexit ${{OWN_HOOK_EXIT:-0}}\n")
        (hooks / "pre-push").chmod(0o755)
        self.open_ratchet_lane()
        sha = self.lane_commit({"a.md": "fast\n"})
        with mock.patch.dict(os.environ, {"OWN_HOOK_EXIT": "1"}):
            rc, _ = self.lane_push()
        self.assertNotEqual(rc, 0)  # the project's own hook still decides
        self.assertIn(sha, marker.read_text())  # and got git's pre-push input
        rc, err = self.lane_push()
        self.assertEqual(rc, 0, err)
        # The main checkout keeps the project's hooks: no core.hooksPath there, and no scan of its pushes.
        self.assertEqual(subprocess.run(["git", "config", "--get", "core.hooksPath"], cwd=self.repo,
                                        capture_output=True).returncode, 1)
        folder = Path(out_of("rev-parse", "--path-format=absolute", "--git-dir", cwd=self.ws)) / "bosun-hooks"
        self.assertEqual(out_of("config", "--worktree", "--get", "core.hooksPath", cwd=self.ws), str(folder))
        # Only the hooks the project has are handed on (pre-push always), so git forks nothing else.
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["pre-push"])
        # Out of the worktree: git clean -fdx cannot turn the scan off.
        git("clean", "-fdxq", cwd=self.ws)
        self.lane_commit({"b.md": "key " + TOKEN + "\n"})
        rc, err = self.lane_push()
        self.assertNotEqual(rc, 0, err)
        self.assertIn("a token in b.md, line 1", err)

    def test_an_ordinary_lane_gets_no_push_scan(self):
        self.project()
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-2"
        self.assertEqual(subprocess.run(["git", "config", "--get", "core.hooksPath"], cwd=ws,
                                        capture_output=True).returncode, 1)
        self.assertFalse((Path(out_of("rev-parse", "--path-format=absolute", "--git-dir", cwd=ws))
                          / "bosun-hooks").exists())

    def test_the_push_scan_refuses_private_names_in_a_public_repo(self):
        self.open_ratchet_lane()
        self.register_other()
        self.visibility("PUBLIC")
        sha = self.lane_commit({"a.md": "by quillon\nlike Copperline\n"}, "fix for copperline")
        line = f"refs/heads/{self.branch} {sha} refs/heads/{self.branch} {'0' * 40}\n"
        with mock.patch("sys.stdin", io.StringIO(line)):
            rc, out, err = self.run_cli("ratchet", "push-scan", "--project", "orchard", cwd=self.ws)
        self.assertEqual((rc, out), (1, ""), err)
        for hit in (f"this machine's user name in a.md, line 1 (commit {sha[:12]})",
                    f"another registered project's name in a.md, line 2 (commit {sha[:12]})",
                    f"another registered project's name in the commit message of {sha[:12]}"):
            self.assertIn(f"  {hit}\n", err)
        self.assertNotIn("copperline", err.lower())
        self.assertNotIn("quillon", err.lower())
        self.visibility("PRIVATE")
        with mock.patch("sys.stdin", io.StringIO(line)):
            self.ok("ratchet", "push-scan", "--project", "orchard", cwd=self.ws)

    def test_a_ratchet_lane_is_not_placed_on_another_machine(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet",
                                  "--machine", "box1")
        self.assertEqual(rc, 1)
        self.assertIn("--ratchet runs the lane on this machine", err)

    def test_the_away_merge_scans_the_commit_messages_it_carries(self):
        self.project()
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet")
        self.ok("ratchet", "cycle", "--phase", "build", "--item", "faster status", "--lane", "abc-1")
        self.ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        self.branch = out_of("rev-parse", "--abbrev-ref", "HEAD", cwd=self.ws)
        first = self.lane_commit({"a.md": "fast\n"}, "faster status\n\nkey " + TOKEN)
        sha = self.lane_commit({"b.md": "faster\n"}, "more")
        git("push", "-q", "--no-verify", "origin", f"HEAD:refs/heads/{self.branch}", cwd=self.ws)  # past the hook
        self.ok("ratchet", "cycle", "--phase", "review", "--lane", "abc-1-r1", "--pr", "41")
        self.set_pr(sha)
        err = self.scan_refused(sha, TOKEN)
        self.assertIn(f"  a token in the commit message of {first[:12]}, line 3\n", err)
        self.assertEqual(err.count("\n  "), 1, err)


class UnattendedLaneTest(CliCase):
    """bosun-7qc.58: with policy off (the default), a ratchet lane and a coordinator started while the period is
    on carry the harness setting that refuses instead of prompting; an ordinary lane and coordinator do not."""

    def setUp(self):
        super().setUp()
        write_gh(self.fakebin)
        patcher = mock.patch.object(ratchet, "now", lambda: T0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.init_project("--check", "true")

    def settings(self, address):
        spec = bosun_clifake.ORCH.spec(next(s.handle for s in bosun_clifake.ORCH.list()
                                            if s.handle.address == address))
        return settings_of(spec) if "--settings" in spec.argv else {}

    def refuses(self, address):
        return self.settings(address).get("permissions", {}).get("denyInsteadOfPrompting") is True

    def test_a_ratchet_lane_and_its_restart_refuse_an_ordinary_lane_does_not(self):
        ordinary = self.ok("lane", "open", "orchard-abc.2", "--role", "builder").split()[1]
        self.assertFalse(self.refuses(ordinary))
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        lane = self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet").split()[1]
        self.assertTrue(self.refuses(lane))
        bosun_clifake.ORCH.set_status(next(s.handle for s in bosun_clifake.ORCH.list()
                                           if s.handle.address == lane), AgentStatus.EXITED)
        again = self.ok("lane", "restart", "abc-1").split()[1]
        self.assertNotEqual(again, lane)
        self.assertTrue(self.refuses(again))

    def test_a_harness_that_cannot_refuse_starts_the_lane_with_a_warning(self):
        from bosun.builtin.claude import ClaudeHarness
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        with mock.patch.object(ClaudeHarness, "unattended", None):
            rc, out, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder", "--ratchet")
        self.assertEqual(rc, 0, err)
        self.assertIn("harness claude cannot refuse instead of prompting", err)
        self.assertFalse(self.refuses(out.split()[1]))

    def test_a_coordinator_started_while_the_period_is_on_refuses(self):
        address = self.ok("coordinator", "start", "orchard").split()[1]
        self.assertFalse(self.refuses(address))
        self.ok("coordinator", "stop", "orchard")
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        address = self.ok("coordinator", "start", "orchard").split()[1]
        self.assertTrue(self.refuses(address))

    def test_a_coordinator_started_while_draining_or_with_an_unreadable_period_refuses(self):
        self.ok("ratchet", "on", "--until", "2027-12-31T23:00")
        self.ok("ratchet", "off")  # draining: the period runs to its wrap-up
        self.assertEqual(self.ok("ratchet", "status").split()[1:2], ["draining"])
        address = self.ok("coordinator", "start", "orchard").split()[1]
        self.assertTrue(self.refuses(address))
        self.ok("coordinator", "stop", "orchard")
        (StateStore().root / "orchard" / "ratchet.json").write_text('{"v": 999}')
        address = self.ok("coordinator", "start", "orchard").split()[1]
        self.assertTrue(self.refuses(address))


class ScanTest(unittest.TestCase):
    """The diff reader and the hit lines, on a real git repo."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="bosun-scan-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.repo)])
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(self.repo)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        out_of("init", "-q", "-b", "main", cwd=self.repo)
        (self.repo / "a.txt").write_text("one\ntwo\nthree\n")
        out_of("add", ".", cwd=self.repo)
        out_of("commit", "-q", "-m", "base", cwd=self.repo)
        self.base = out_of("rev-parse", "HEAD", cwd=self.repo)

    def commit(self, files):
        for name, data in files.items():
            (self.repo / name).write_bytes(data if isinstance(data, bytes) else data.encode())
        out_of("add", ".", cwd=self.repo)
        out_of("commit", "-q", "-m", "item", cwd=self.repo)
        return out_of("rev-parse", "HEAD", cwd=self.repo)

    def test_added_lines_carry_their_new_line_numbers_and_odd_content(self):
        head = self.commit({"a.txt": "one\n++ two\nthree\n+++ b/x\n", "tab\tname.md": "x\n",
                            "ü.md": "y\n", "bin.dat": b"\x00\x01\xff", "latin.txt": b"caf\xe9\n"})
        lines = sorted(scan.added_lines(self.repo, self.base, head))
        self.assertEqual(lines, [("a.txt", 2, "++ two"), ("a.txt", 4, "+++ b/x"), ("latin.txt", 1, "caf\ufffd"),
                                 ("tab\tname.md", 1, "x"), ("ü.md", 1, "y")])
        self.assertEqual(sorted(scan.added_paths(self.repo, self.base, head)),
                         ["a.txt", "bin.dat", "latin.txt", "tab\tname.md", "ü.md"])

    def test_a_deleted_file_adds_nothing(self):
        (self.repo / "a.txt").unlink()
        head = self.commit({})
        self.assertEqual(list(scan.added_lines(self.repo, self.base, head)), [])
        self.assertEqual(scan.added_paths(self.repo, self.base, head), [])

    def test_names_match_whole_words_in_any_case(self):
        names = {"quillon": scan.USER_NAME, "copperline": scan.PROJECT_NAME}
        self.assertEqual(scan.kinds("Quillon wrote it", names), [scan.USER_NAME])
        self.assertEqual(scan.kinds("copperline-api and quillons", names), [scan.PROJECT_NAME])
        self.assertEqual(scan.kinds("quillon", None), [])

    def test_private_names_leave_out_the_project_itself_and_generic_names(self):
        with mock.patch.object(scan, "machine_names", lambda: {"marlowe": scan.HOST_NAME}):
            self.assertEqual(scan.private_names("orchard", ["orchard", "copperline", "ab"]),
                             {"copperline": scan.PROJECT_NAME, "marlowe": scan.HOST_NAME})
        with mock.patch("getpass.getuser", lambda: "root"), \
                mock.patch("socket.gethostname", lambda: "localhost.localdomain"):
            self.assertEqual(scan.machine_names(), {})
        with mock.patch("getpass.getuser", lambda: "quillon"), \
                mock.patch("socket.gethostname", lambda: "marlowe.example.net"):
            self.assertEqual(scan.machine_names(), {"marlowe.example.net": scan.HOST_NAME,
                                                    "marlowe": scan.HOST_NAME, "quillon": scan.USER_NAME})

    def test_pushed_heads_and_commit_messages(self):
        head = self.commit({"b.txt": "b\n"})
        zero = "0" * 40
        self.assertEqual(scan.pushed_heads([f"refs/heads/x {head} refs/heads/x {zero}", "",
                                            f"(delete) {zero} refs/heads/y {head}"]), [head])
        self.assertEqual(scan.commit_messages(self.repo, head, self.base), [(head, "item")])
        self.assertEqual(scan.commit_messages(self.repo, head, head), [])

    def test_a_refusal_lists_at_most_its_limit(self):
        text = scan.refusal([f"hit {i}" for i in range(45)])
        self.assertEqual(text.count("\n") + 1, 41)
        self.assertTrue(text.endswith("  and 5 more"))


class ChecksConfigTest(unittest.TestCase):
    def project(self, text):
        repo = Path(tempfile.mkdtemp(prefix="bosun-checks-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(repo)])
        (repo / ".bosun").mkdir()
        (repo / ".bosun" / "project.toml").write_text('key = "ORC"\n' + text)
        empty = repo / "machine.toml"
        empty.write_text("")
        return load_config(repo, machine_path=empty)

    def test_checks_are_argv_lists_split_without_a_shell(self):
        cfg = self.project('checks = ["python3 -m unittest", "make \'a b\'"]\nchecks_timeout = 60\n')
        self.assertEqual(cfg.checks, (("python3", "-m", "unittest"), ("make", "a b")))
        self.assertEqual(cfg.checks_timeout, 60.0)
        self.assertEqual(self.project("").checks, ())
        self.assertFalse(self.project("").reuse_checks)  # off unless the project says so
        self.assertTrue(self.project("reuse_checks = true\n").reuse_checks)

    def test_bad_checks_are_config_errors(self):
        for text in ('checks = "make"\n', 'checks = [""]\n', "checks = [1]\n", 'checks = ["a \'b"]\n',
                     "checks_timeout = 0\n", 'checks_timeout = "1"\n', 'reuse_checks = "yes"\n'):
            with self.assertRaises(ConfigError, msg=text):
                self.project(text)


if __name__ == "__main__":
    unittest.main()
