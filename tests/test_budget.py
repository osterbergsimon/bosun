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

import bosun_clifake
from bosun.cli import core
from bosun.model import Decision, LaneRequest
from bosun.ports import Gate
from bosun.registry import Registry
from test_cli import CliCase, git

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

    def write_settings(self, body="ceiling = 80\n"):
        self.settings.write_text(f'feed = "{self.feed}"\n{body}')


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
        session_reset = (now // 600 + 12) * 600
        weekly_reset = session_reset + 48 * HOUR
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

    def test_jitter_across_a_rounding_edge_is_one_window(self):
        now = (time.time() // 600) * 600
        session, weekly = now + 2 * HOUR, now + 72 * HOUR
        for high, low in (((weekly, session + 299), (weekly, session + 301)),
                          ((weekly + 299, session), (weekly + 301, session))):
            with self.subTest(high=high, low=low):
                self.write_feed(sample(now - 60, 0.61, weekly_reset=high[0], session_reset=high[1]),
                                sample(now - 30, 0.22, weekly_reset=low[0], session_reset=low[1]))
                self.assertEqual(self.read(now).weekly, 61)

    def test_resets_more_than_10_minutes_apart_are_two_windows(self):
        now = time.time()
        session = now + 2 * HOUR
        for apart, expected in ((600, 61), (601, 22)):
            self.write_feed(sample(now - 60, 0.61, session_reset=session, weekly_reset=now + 72 * HOUR),
                            sample(now - 30, 0.22, session_reset=session + apart, weekly_reset=now + 72 * HOUR))
            self.assertEqual(self.read(now).weekly, expected, apart)

    def test_a_window_reads_0_only_once_its_reset_has_passed(self):
        now = (time.time() // 600) * 600
        self.write_feed(sample(now - 60, 0.97, 0.50, weekly_reset=now + 240, session_reset=now + 240))
        self.assertEqual((self.read(now).weekly, self.read(now).window), (97, 50))
        self.assertEqual((self.read(now + 240).weekly, self.read(now + 240).window), (0, 0))

    def test_the_whole_feed_is_read(self):
        now = time.time()
        resets = dict(weekly_reset=now + 72 * HOUR, session_reset=now + 2 * HOUR)
        newer = dict(resets, session_reset=now + 4 * HOUR)
        for first, rest, expected in ((sample(now - 9, 0.61, **resets), sample(now - 5, 0.22, **resets), 61),
                                      (sample(now - 9, 0.07, **newer), sample(now - 5, 0.97, **resets), 7)):
            self.write_feed(first, *[rest] * 9200)
            self.assertEqual(self.read(now).weekly, expected)

    def test_samples_that_cannot_be_true_are_skipped(self):
        now = time.time()
        good = sample(now - 5, 0.90)
        later = now + 9 * 24 * HOUR
        bad = {
            "a huge integer": json.dumps({**good, "weekly": 1}).replace('"weekly": 1', '"weekly": 1' + "0" * 400),
            "a huge time": json.dumps({**good, "ts": 1}).replace('"ts": 1', '"ts": 1' + "0" * 400),
            "deep nesting": "[" * 100_000,
            "percent, not a fraction": {**good, "weekly": 41},
            "a session over 1": {**good, "session": 1.5},
            "below 0": {**good, "weekly": -0.1},
            "not a number": json.dumps({**good, "weekly": float("nan")}),
            "milliseconds": {**good, "weekly": 0, "weekly_reset": good["weekly_reset"] * 1000},
            "a weekly reset too far off": {**good, "weekly": 0, "weekly_reset": later},
            "a session reset too far off": {**good, "weekly": 0, "session_reset": later},
        }
        for name, line in bad.items():
            with self.subTest(name):
                self.write_feed(line, good)
                reading = self.read(now)
                self.assertEqual((reading.weekly, reading.window), (90, 10))

    def test_a_consistent_sample_a_year_ahead_does_not_hold_the_reading(self):
        now = time.time()
        ahead = now + 365 * 24 * HOUR
        future = sample(ahead, 0.0, weekly_reset=ahead + 72 * HOUR, session_reset=ahead + 2 * HOUR)
        self.write_feed(future, sample(now, 0.90))
        self.assertEqual(self.read(now).weekly, 90)

    def test_limits_count_from_now(self):
        now = time.time()
        good = sample(now - 60, 0.90, weekly_reset=now + 72 * HOUR, session_reset=now + 2 * HOUR)
        newer = dict(good, weekly=0.05, weekly_reset=now + 8 * 24 * HOUR, session_reset=now + 6 * HOUR, ts=now)
        for name, over, expected in (("at the limits", {"ts": now + 6 * HOUR}, 5),
                                     ("session reset 7 days ahead", {"session_reset": now + 7 * 24 * HOUR}, 90),
                                     ("session reset", {"session_reset": now + 6 * HOUR + 1}, 90),
                                     ("weekly reset", {"weekly_reset": now + 8 * 24 * HOUR + 1}, 90),
                                     ("ts", {"ts": now + 6 * HOUR + 1}, 90)):
            with self.subTest(name):
                self.write_feed(good, {**newer, **over})
                self.assertEqual(self.read(now).weekly, expected)

    def test_a_feed_path_that_cannot_be_opened_is_an_error(self):
        with self.assertRaises(bosun_budget.BudgetError):
            bosun_budget.read_usage(Path("/a\0b"), time.time())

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
                     "ceiling = 80\nceiling =\n", 'ceiling = 80\nfeed = "~nouser_bosun_x/f"\n',
                     'ceiling = 80\n[override]\nuntil = 0001-01-01T00:00:00\nnote = "x"\nceiling = 90\n'):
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
        self.assertEqual(self.run_budget(), (0, "main weekly=74 window=31 ceiling=80 step=2 no-new-work window_step=0\n", ""))
        self.assertEqual(self.run_budget("--project", "orchard"),
                         (0, "main weekly=74 window=31 ceiling=40 step=4 stop window_step=0\n", ""))
        self.write_feed(sample(time.time(), 0.10, 0.31))
        self.assertEqual(self.run_budget()[1], "main weekly=10 window=31 ceiling=80 step=0 none window_step=0\n")

    def test_the_thresholds_need_no_reading(self):
        self.assertEqual(self.run_budget("--steps"), (0, "main ceiling=80 margins=7/4 no-new-work=73 stop=76\n", ""))
        self.assertEqual(self.run_budget("--steps", "--project", "orchard")[1],
                         "main ceiling=40 margins=7/4 no-new-work=33 stop=36\n")

    def test_no_reading_is_the_unknown_line_on_stdout_and_exit_0(self):
        line = "main unknown (the usage feed gave no reading)\n"
        self.assertEqual(self.run_budget(), (0, line, ""))  # no feed file
        self.write_feed("nonsense")
        self.assertEqual(self.run_budget(), (0, line, ""))
        self.assertEqual(self.run_budget("--project", "orchard"), (0, line, ""))

    def test_no_settings_is_exit_2_and_nothing_on_stdout(self):
        self.settings.unlink()
        rc, out, err = self.run_budget()
        self.assertEqual((rc, out), (2, ""))
        self.assertTrue(err.startswith("bosun-budget: "), err)
        self.assertEqual(err.count("\n"), 1)
        self.assertEqual(self.run_budget("--steps")[:2], (2, ""))

    def test_it_is_executable(self):
        self.assertTrue(os.access(PROGRAM, os.X_OK))


class LaneOpenTest(CliCase):
    def setUp(self):
        super().setUp()
        cfg = self.tmp / "config" / "bosun" / "config.toml"
        text = "\n".join(l for l in cfg.read_text().splitlines() if not l.startswith("gates"))
        text = 'gates = ["budget"]\n' + text.replace(
            "[extensions]", f'[extensions]\nbudget = {{ module = "bosun_budget", path = "{EXT}" }}')
        cfg.write_text(text + "\n[gate.budget]\nrequired = true\n")
        self.init_project()
        feed = self.tmp / "usage.jsonl"
        feed.write_text(json.dumps(sample(time.time(), 0.99)) + "\n")
        (self.tmp / "config" / "bosun" / "budget.toml").write_text(f'ceiling = 80\nfeed = "{feed}"\n')
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("BOSUN_BUDGET_CONFIG", None)  # the default: beside config.toml

    def open_lane(self):
        return self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder")

    def test_a_lane_over_budget_is_deferred(self):
        rc, _, err = self.open_lane()
        self.assertEqual(rc, core.EXIT_DEFERRED, err)
        self.assertIn("budget: weekly usage 99%", err)

    def test_a_project_file_cannot_give_the_gate_another_tier_table(self):
        toml = self.repo / ".bosun" / "project.toml"
        toml.write_text(toml.read_text() + '\n[gate.budget]\n'
                        'tiers = { standard = "x:y", deep = "x:y", swift = "x:y", top = "x:y" }\n')
        git("commit", "-q", "-am", "loosen", cwd=self.repo)
        git("push", "-q", cwd=self.repo)
        rc, out, err = self.open_lane()
        self.assertEqual((rc, out), (core.EXIT_ERROR, ""), err)
        self.assertIn("gate.budget: tiers cannot be set as a gate option", err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])


if __name__ == "__main__":
    unittest.main()
