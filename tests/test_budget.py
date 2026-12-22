"""The budget extension (extensions/budget): the usage reading, its Gate and the bosun-budget line.

Every feed and settings file here is a temporary one; the machine's own are never read."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from support import TESTS

from bosun.cli import core
from bosun.model import Decision, LaneRequest
from bosun.ports import Gate
from bosun.registry import Registry
from test_cli import CliCase

EXT = TESTS.parent / "extensions" / "budget"
sys.path.insert(0, str(EXT))

import bosun_budget  # noqa: E402

PROGRAM = EXT / "bosun-budget"
TIERS = {"swift": "none", "standard": "claude:sonnet", "deep": "claude-team:opus",
         "top": "opencode:some/model", "team": "none"}
HOUR = 3600


def sample(ts, weekly, session=0.10, weekly_reset=None, session_reset=None):
    now = time.time()
    return {"ts": ts, "weekly": weekly, "session": session,
            "weekly_reset": weekly_reset or now + 72 * HOUR, "session_reset": session_reset or now + 2 * HOUR}


class Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bosun-budget-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.feed = self.tmp / "usage.jsonl"
        self.settings = self.tmp / "budget.toml"
        patcher = mock.patch.dict(os.environ, {"BOSUN_BUDGET_CONFIG": str(self.settings)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_feed(self, *samples):
        self.feed.write_text("".join((s if isinstance(s, str) else json.dumps(s)) + "\n" for s in samples))

    def write_settings(self, body="ceiling = 80\n", feed=None):
        self.settings.write_text(f'feed = "{feed or self.feed}"\n{body}')


class ReadingTest(Files):
    def read(self, now=None):
        return bosun_budget.read_usage(self.feed, now or time.time())

    def test_idle_sessions_after_an_extra_reset_are_left_out(self):
        now = time.time()
        weekly_reset, old_session, new_session = now + 72 * HOUR, now + 1 * HOUR, now + 4 * HOUR
        old = dict(weekly_reset=weekly_reset, session_reset=old_session)
        new = dict(weekly_reset=weekly_reset, session_reset=new_session)
        self.write_feed(sample(now - 300, 0.97, 1.0, **old), sample(now - 200, 0.07, 0.02, **new),
                        sample(now - 100, 0.97, 1.0, **old), sample(now - 10, 0.97, 1.0, **old))
        reading = self.read(now)
        self.assertEqual((reading.weekly, reading.window), (7, 2))
        self.assertAlmostEqual(reading.age, 200, delta=1)  # the age of what was read, not of the file

    def test_the_highest_in_a_window_wins_never_the_lowest(self):
        now = time.time()
        resets = dict(weekly_reset=now + 72 * HOUR, session_reset=now + 2 * HOUR)
        self.write_feed(sample(now - 90, 0.61, 0.40, **resets), sample(now - 30, 0.22, 0.05, **resets))
        reading = self.read(now)
        self.assertEqual((reading.weekly, reading.window), (61, 40))

    def test_reset_times_that_jitter_are_one_window(self):
        now = time.time()
        weekly_reset, session_reset = 1_900_000_800, 1_899_990_000
        self.write_feed(sample(now - 60, 0.50, weekly_reset=weekly_reset, session_reset=session_reset),
                        sample(now - 30, 0.48, weekly_reset=weekly_reset + 7, session_reset=session_reset + 90))
        self.assertEqual(self.read(now).weekly, 50)

    def test_an_expired_window_reads_0_and_weekly_stands(self):
        now = time.time()
        self.write_feed(sample(now - HOUR, 0.55, 0.90, session_reset=now - 1200))
        reading = self.read(now)
        self.assertEqual((reading.weekly, reading.window), (55, 0))

    def test_an_expired_week_reads_0(self):
        now = time.time()
        self.write_feed(sample(now - HOUR, 0.95, 0.30, weekly_reset=now - 1200))
        self.assertEqual(self.read(now).weekly, 0)

    def test_lines_that_are_not_samples_are_skipped(self):
        now = time.time()
        self.write_feed("", "{cut", "[1]", {"ts": now}, {**sample(now, 0.9), "weekly": "0.9"},
                        {**sample(now, 0.9), "weekly": True}, sample(now - 5, 0.30))
        self.assertEqual(self.read(now).weekly, 30)

    def test_only_the_end_of_a_long_feed_is_read(self):
        now = time.time()
        later = sample(now - 5, 0.30)
        ancient = {**sample(now - 9, 0.99), "weekly_reset": later["weekly_reset"] + 24 * HOUR}
        self.write_feed(ancient, *[later] * 20)
        with mock.patch.object(bosun_budget, "TAIL_BYTES", 600):
            self.assertEqual(self.read(now).weekly, 30)

    def test_no_feed_or_no_samples_is_an_error(self):
        for make in (lambda: None, lambda: self.write_feed(), lambda: self.write_feed("nonsense")):
            make()
            with self.assertRaises(bosun_budget.BudgetError):
                self.read()


class SettingsTest(Files):
    def load(self):
        return bosun_budget.load_settings()

    def test_defaults(self):
        self.settings.write_text("ceiling = 80\n")
        s = self.load()
        self.assertEqual((s.ceiling_for("orchard"), s.margin_new, s.margin_stop), (80, 7, 4))
        self.assertEqual(s.harnesses, ("claude", "claude-team"))
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            self.assertEqual(self.load().feed, self.tmp / ".claude" / "usage-history.jsonl")

    def test_a_project_has_its_own_ceiling(self):
        self.write_settings("ceiling = 80\n[projects]\norchard = 40\n")
        self.assertEqual((self.load().ceiling_for("orchard"), self.load().ceiling_for("demo")), (40, 80))

    def test_an_override_replaces_every_ceiling_and_margin_it_names_until_it_expires(self):
        def settings(until):
            self.write_settings("ceiling = 80\n[projects]\norchard = 40\n[override]\n"
                                f'until = {until.isoformat(timespec="seconds")}\n'
                                'note = "run to 98 today"\nceiling = 98\nmargin_new = 0\nmargin_stop = 0\n')
            return self.load()

        now = datetime.now(timezone.utc)
        live = settings(now + timedelta(hours=1))
        self.assertEqual((live.ceiling_for("orchard"), live.ceiling_for("demo"), live.margin_new), (98, 98, 0))
        gone = settings(now - timedelta(hours=1))
        self.assertEqual((gone.ceiling_for("orchard"), gone.margin_new), (40, 7))

    def test_mistakes_are_refused_not_read_loosely(self):
        for body in ("", "ceiling = 101\n", 'ceiling = "80"\n', "ceiling = true\n", "ceiling = 80\nmargin = 2\n",
                     "ceiling = 80\nmargin_new = 2\nmargin_stop = 4\n", "ceiling = 80\nharnesses = \"claude\"\n",
                     "ceiling = 80\n[projects]\norchard = -1\n", "ceiling = 80\n[override]\nceiling = 90\n",
                     'ceiling = 80\n[override]\nuntil = 2026-01-01T00:00:00Z\nceiling = 90\n',
                     'ceiling = 80\n[override]\nuntil = "tomorrow"\nnote = "x"\nceiling = 90\n',
                     "ceiling = 80\nceiling =\n"):
            with self.subTest(body=body):
                self.settings.write_text(body)
                with self.assertRaises(bosun_budget.BudgetError):
                    self.load()

    def test_no_file_says_how_to_make_one(self):
        with self.assertRaisesRegex(bosun_budget.BudgetError, "ceiling"):
            self.load()


def request(role="builder", tier="standard", model=None, project="orchard"):
    workspace = "commit" if role in ("reviewer", "design-reviewer") else "branch"
    return LaneRequest(project=project, issue="orchard-abc.1", role=role, tier=tier, lane_id="abc-1",
                       workspace=workspace, commit="a" * 40 if workspace == "commit" else None, model=model)


class GateTest(Files):
    def setUp(self):
        super().setUp()
        self.write_settings()  # ceiling 80: no new work at 73, stop at 76
        self.gate = bosun_budget.BudgetGate(tiers=TIERS)

    def usage(self, weekly, age=0):
        self.write_feed(sample(time.time() - age, weekly))

    def decisions(self):
        return [self.gate.check(request(role)).decision for role in ("builder", "reviewer", "design-reviewer")]

    def test_it_is_a_gate(self):
        self.assertIsInstance(self.gate, Gate)

    def test_below_the_first_step_every_lane_starts(self):
        self.usage(0.72)
        self.assertEqual(self.decisions(), [Decision.ALLOW] * 3)

    def test_no_new_work_still_starts_reviewers(self):
        self.usage(0.73)
        self.assertEqual(self.decisions(), [Decision.DEFER, Decision.ALLOW, Decision.ALLOW])
        for role in ("frontend-builder", "team-lead", "debugger", "scout"):
            self.assertEqual(self.gate.check(request(role)).decision, Decision.DEFER, role)

    def test_stop_defers_every_lane(self):
        self.usage(0.76)
        self.assertEqual(self.decisions(), [Decision.DEFER] * 3)

    def test_the_reason_names_the_reading_the_ceiling_and_the_step(self):
        self.usage(0.74, age=600)
        verdict = self.gate.check(request())
        self.assertEqual(verdict.reason, "budget: weekly usage 74% (reading 10 min old), ceiling 80%: "
                                         "step 2 no-new-work (from 73%)")
        self.assertEqual(verdict.retry_after, 300)
        self.usage(0.90)
        self.assertIn("step 4 stop (from 76%)", self.gate.check(request("reviewer")).reason)

    def test_the_project_ceiling_applies(self):
        self.write_settings("ceiling = 80\n[projects]\norchard = 40\n")
        self.usage(0.50)
        self.assertEqual(self.gate.check(request()).decision, Decision.DEFER)
        self.assertEqual(self.gate.check(request(project="demo")).decision, Decision.ALLOW)

    def test_an_old_reading_still_counts(self):
        self.usage(0.90, age=30 * HOUR)
        verdict = self.gate.check(request())
        self.assertEqual(verdict.decision, Decision.DEFER)
        self.assertIn("reading 30 h old", verdict.reason)

    def test_only_the_named_harnesses_are_held(self):
        self.usage(0.90)
        self.assertEqual(self.gate.check(request(tier="deep")).decision, Decision.DEFER)
        self.assertEqual(self.gate.check(request(tier="top")).decision, Decision.ALLOW)
        self.assertEqual(self.gate.check(request(model="opencode:some/model")).decision, Decision.ALLOW)
        self.assertEqual(self.gate.check(request(tier="top", model="claude:opus")).decision, Decision.DEFER)
        self.write_settings('ceiling = 80\nharnesses = ["opencode"]\n')
        self.assertEqual(self.gate.check(request()).decision, Decision.ALLOW)

    def test_no_reading_denies_and_says_how_to_set_it_up(self):
        for make in (lambda: self.feed.unlink(missing_ok=True), lambda: self.write_feed("nonsense"),
                     lambda: self.settings.unlink()):
            make()
            verdict = self.gate.check(request())
            self.assertEqual(verdict.decision, Decision.DENY)
            self.assertIn("extensions/budget/README.md", verdict.reason)
        # with no settings the default harnesses still say which lanes are not the budget's business
        self.assertEqual(self.gate.check(request(tier="top")).decision, Decision.ALLOW)

    def test_the_registry_builds_it_with_the_tiers(self):
        reg = Registry()
        reg.load_extension("bosun_budget", EXT)
        gate = core.create(reg, "Gate", "budget", {"tiers": TIERS, "project": "orchard", "repo": self.tmp})
        self.usage(0.90)
        self.assertEqual(gate.check(request(tier="top")).decision, Decision.ALLOW)
        self.assertEqual(gate.check(request()).decision, Decision.DEFER)


class ProgramTest(Files):
    def run_budget(self, *args):
        r = subprocess.run([sys.executable, str(self.link), *args], capture_output=True, text=True, cwd=self.tmp)
        return r.returncode, r.stdout, r.stderr

    def setUp(self):
        super().setUp()
        self.link = self.tmp / "bosun-budget"  # as installed: a symlink on PATH
        self.link.symlink_to(PROGRAM)
        self.write_settings("ceiling = 80\n[projects]\norchard = 40\n")

    def test_the_line(self):
        self.write_feed(sample(time.time(), 0.74, 0.31))
        self.assertEqual(self.run_budget(), (0, "weekly=74 window=31 ceiling=80 step=2 no-new-work window_step=0\n", ""))
        self.assertEqual(self.run_budget("--project", "orchard"),
                         (0, "weekly=74 window=31 ceiling=40 step=4 stop window_step=0\n", ""))
        self.write_feed(sample(time.time(), 0.10, 0.31))
        self.assertEqual(self.run_budget()[1], "weekly=10 window=31 ceiling=80 step=0 ok window_step=0\n")

    def test_the_thresholds_need_no_reading(self):
        self.assertEqual(self.run_budget("--steps"), (0, "ceiling=80 margins=7/4 no-new-work=73 stop=76\n", ""))
        self.assertEqual(self.run_budget("--steps", "--project", "orchard")[1],
                         "ceiling=40 margins=7/4 no-new-work=33 stop=36\n")

    def test_no_feed_is_exit_1_and_nothing_on_stdout(self):
        rc, out, err = self.run_budget()
        self.assertEqual((rc, out), (1, ""))
        self.assertTrue(err.startswith("bosun-budget: "), err)
        self.assertEqual(err.count("\n"), 1)

    def test_it_is_executable(self):
        self.assertTrue(os.access(PROGRAM, os.X_OK))


class LaneOpenTest(CliCase):
    def test_a_lane_over_budget_is_deferred(self):
        cfg = self.tmp / "config" / "bosun" / "config.toml"
        text = "\n".join(l for l in cfg.read_text().splitlines() if not l.startswith("gates"))
        text = 'gates = ["budget"]\n' + text.replace(
            "[extensions]", f'[extensions]\nbudget = {{ module = "bosun_budget", path = "{EXT}" }}')
        cfg.write_text(text + "\n")
        self.init_project()
        feed = self.tmp / "usage.jsonl"
        feed.write_text(json.dumps(sample(time.time(), 0.90)) + "\n")
        (self.tmp / "config" / "bosun" / "budget.toml").write_text(f'ceiling = 80\nfeed = "{feed}"\n')
        with mock.patch.dict(os.environ):
            os.environ.pop("BOSUN_BUDGET_CONFIG", None)  # the default: beside config.toml
            rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder")
        self.assertEqual(rc, core.EXIT_DEFERRED, err)
        self.assertIn("budget: weekly usage 90%", err)


if __name__ == "__main__":
    unittest.main()
