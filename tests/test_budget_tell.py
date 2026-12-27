"""`bosun-budget --tell` (extensions/budget): running lanes and coordinators are told to stop at the stop step.

`bosun` is a fake on PATH that records its calls; HOME and every XDG folder are temporary."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from test_budget import HOUR, PROGRAM, Files, sample

FAKE = """#!{python}
import json, sys
from pathlib import Path
root = Path({root!r})
args = sys.argv[1:]
if args[:2] == ["lane", "list"]:
    rows = root / ("rows-" + args[args.index("--project") + 1] + ".json")
    if not rows.exists():
        sys.exit("bosun: cannot list")
    print(rows.read_text())
    sys.exit(0)
with open(root / "calls.jsonl", "a") as log:
    log.write(json.dumps(args) + "\\n")
target = args[2]
if (root / ("pending-" + target)).exists():
    sys.exit("bosun: warning: not delivered to " + target + ": it stays in the inbox")
if (root / ("fail-" + target)).exists():
    print("warning: first line", file=sys.stderr)
    sys.exit("bosun: not delivered to " + target)
print("sent to " + target)
"""


def row(lane, role="builder", tier="standard", model=None, address=None, project="orchard"):
    return {"project": project, "lane_id": lane, "role": role, "tier": tier, "model": model,
            "address": address or f"t-{lane}", "phase": "started", "status": "working"}


COORD = row("orchard-coord", role="coordinator", tier="deep")


class TellTest(Files):
    def setUp(self):
        super().setUp()
        config = self.tmp / "config" / "bosun"
        config.mkdir(parents=True)
        (config / "config.toml").write_text(
            'orchestrator = "headless"\nharness = "claude"\n[tiers]\nswift = "claude:haiku"\n'
            'standard = "claude:sonnet"\ndeep = "claude-team:opus"\ntop = "opencode:some/model"\n')
        self.repos("orchard")
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        (fakebin / "bosun").write_text(FAKE.format(python=sys.executable, root=str(self.tmp)))
        (fakebin / "bosun").chmod(0o755)
        env = {"HOME": str(self.tmp / "home"), "XDG_CONFIG_HOME": str(self.tmp / "config"),
               "XDG_STATE_HOME": str(self.tmp / "state"), "XDG_DATA_HOME": str(self.tmp / "data"),
               "PATH": f"{fakebin}{os.pathsep}{os.environ.get('PATH', '')}"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("BOSUN_LANE", None)
        self.write_settings()  # ceiling 80: stop at 76
        now = time.time()
        self.resets = {"weekly_reset": now + 72 * HOUR, "session_reset": now + 2 * HOUR}
        self.usage(0.80)
        self.rows(COORD, row("abc-1"), row("abc-2", role="reviewer", tier="deep"))

    def repos(self, *names):
        lines = ["[projects]"]
        for name in names:
            (self.tmp / name).mkdir(exist_ok=True)
            lines.append(f'{name} = "{self.tmp / name}"')
        (self.tmp / "config" / "bosun" / "projects.toml").write_text("\n".join(lines) + "\n")

    def usage(self, weekly, **resets):
        self.resets.update(resets)
        self.write_feed(sample(time.time(), weekly, **self.resets))

    def rows(self, *rows, project="orchard"):
        (self.tmp / f"rows-{project}.json").write_text(json.dumps(rows))

    def tell(self, *args):
        r = subprocess.run([sys.executable, str(PROGRAM), "--tell", *args], capture_output=True, text=True,
                           cwd=self.tmp)
        return r.returncode, r.stdout, r.stderr

    def calls(self):
        log = self.tmp / "calls.jsonl"
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        log.unlink(missing_ok=True)
        return calls

    def told(self):
        return [c[2] for c in self.calls()]

    def test_below_the_stop_step_nothing_is_sent(self):
        self.usage(0.75)  # "no new work", not "stop"
        rc, out, err = self.tell()
        self.assertEqual((rc, err, out.count("\n")), (0, "", 1))
        self.assertIn("below the stop step", out)
        self.assertEqual(self.calls(), [])

    def test_each_lane_then_the_coordinator_gets_one_message(self):
        rc, _, err = self.tell()
        self.assertEqual((rc, err), (0, ""))
        first, second, coord = self.calls()
        self.assertEqual((first[:3], second[:3]), (["lane", "send", "abc-1"], ["lane", "send", "abc-2"]))
        self.assertEqual(first[3], second[3])
        # its own sender, never the owner's; a wait well under the time a killed send would take
        options = ["--from", "bosun-budget", "--timeout", "60"]
        self.assertEqual(first[4:], ["--project", "orchard", *options])
        self.assertEqual(coord[4:], options)
        for words in ("stop step", "push", "status blocked", "do not start new work"):
            self.assertIn(words, first[3].lower())
        self.assertEqual(coord[:3], ["coordinator", "send", "orchard"])
        for words in ("stop step", "handover", "open no lanes", "wait"):
            self.assertIn(words, coord[3])

    def test_a_second_run_sends_nothing_even_when_reset_times_jitter(self):
        self.tell()
        self.calls()
        self.usage(0.81, weekly_reset=self.resets["weekly_reset"] + 7,
                   session_reset=self.resets["session_reset"] + 90)
        rc, out, _ = self.tell()
        self.assertEqual((rc, self.calls()), (0, []))
        self.assertIn("nothing new", out)

    def test_a_new_window_sends_again(self):
        for which in ("session_reset", "weekly_reset"):
            self.tell()
            self.calls()
            self.usage(0.80, **{which: self.resets[which] + HOUR})
            self.tell()
            self.assertEqual(self.told(), ["abc-1", "abc-2", "orchard"], which)

    def test_a_later_lane_and_a_new_terminal_get_one(self):
        self.tell()
        self.calls()
        self.rows(COORD, row("abc-1", address="t-again"), row("abc-2"), row("abc-3"))
        self.tell()
        self.assertEqual(self.told(), ["abc-1", "abc-3"])

    def test_only_lanes_on_a_harness_the_budget_applies_to(self):
        # model: the label `lane list` gives, bare when its harness is the project's default
        self.rows(row("tier-other", tier="top"), row("model-other", model="opencode:some/model"),
                  row("model-bare", tier="top", model="opus"), row("model-team", model="claude-team:opus"),
                  row("no-terminal") | {"address": None})
        self.tell()
        self.assertEqual(self.told(), ["model-bare", "model-team"])

    def test_a_lane_that_has_reported_is_left_alone_until_it_works_again(self):
        self.rows(row("abc-1") | {"phase": "reported"}, row("abc-2") | {"phase": "merged"}, row("abc-3"))
        self.tell()
        self.assertEqual(self.told(), ["abc-3"])
        self.rows(row("abc-1"), row("abc-3"))
        self.tell()
        self.assertEqual(self.told(), ["abc-1"])

    def test_a_lane_that_had_finished_is_asked_for_a_report_that_differs(self):
        self.tell()
        message = self.calls()[0][3]
        self.assertIn("one added line under ## Notes", message)
        self.assertNotIn("unchanged", message)

    def test_an_exited_lane_is_not_sent_to(self):
        self.rows(row("abc-1") | {"status": "exited"}, row("abc-2") | {"status": "idle"})
        self.tell()
        self.assertEqual(self.told(), ["abc-2"])

    def test_an_exited_coordinator_is_not_sent_to(self):
        self.rows(COORD | {"status": "exited"}, row("abc-1"))
        self.tell()
        self.assertEqual(self.told(), ["abc-1"])

    def test_a_default_harness_model_name_with_a_colon_is_still_that_harness(self):
        self.rows(row("bare", model="us.example.claude-sonnet-v1:0"), row("other", model="opencode:some/model:free"))
        self.tell()
        self.assertEqual(self.told(), ["bare"])

    def test_a_message_left_in_the_inbox_counts_as_told(self):
        (self.tmp / "pending-abc-1").touch()
        rc, out, err = self.tell()
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(self.told(), ["abc-1", "abc-2", "orchard"])
        self.tell()
        self.assertEqual(self.calls(), [])

    def test_a_state_file_that_cannot_be_written_sends_nothing_and_names_each_target(self):
        state = self.tmp / "state" / "bosun"
        state.mkdir(parents=True)
        (state / ".budget-tell.json.lock").touch()
        state.chmod(0o555)
        self.addCleanup(state.chmod, 0o755)
        rc, _, err = self.tell()
        self.assertEqual((rc, self.calls()), (1, []))
        self.assertEqual(len(err.splitlines()), 3, err)
        for target in ("abc-1", "abc-2", "coordinator of orchard"):
            self.assertIn(f"{target}: not sent", err)

    def test_each_project_has_its_own_stop_step(self):
        self.repos("demo", "orchard")
        self.write_settings("ceiling = 80\n[projects]\ndemo = 100\n")
        self.rows(row("dem-1", project="demo"), project="demo")
        self.tell()
        self.assertEqual(self.told(), ["abc-1", "abc-2", "orchard"])
        self.tell("--project", "demo")
        self.assertEqual(self.calls(), [])

    def test_one_failure_does_not_stop_the_others_and_is_retried(self):
        self.repos("demo", "orchard")  # demo's lanes cannot be listed
        (self.tmp / "fail-abc-1").touch()
        rc, _, err = self.tell()
        self.assertEqual(rc, 1)
        self.assertEqual(self.told(), ["abc-1", "abc-2", "orchard"])
        lines = err.splitlines()
        self.assertEqual(len(lines), 2, err)
        self.assertIn("demo", lines[0])
        self.assertIn("not delivered to abc-1", lines[1])
        (self.tmp / "fail-abc-1").unlink()
        self.repos("orchard")
        self.assertEqual(self.tell()[0], 0)
        self.assertEqual(self.told(), ["abc-1"])

    def test_dry_run_prints_and_neither_sends_nor_records(self):
        rc, out, _ = self.tell("--dry-run")
        self.assertEqual((rc, self.calls()), (0, []))
        for target in ("abc-1", "abc-2", "coordinator of orchard"):
            self.assertIn(f"would tell {target}", out)
        self.assertFalse((self.tmp / "state").exists())
        self.tell()
        self.assertEqual(len(self.calls()), 3)

    def test_no_reading_is_exit_1(self):
        self.feed.unlink()
        rc, out, err = self.tell()
        self.assertEqual((rc, out, err.count("\n"), self.calls()), (1, "", 1, []))

    def test_dry_run_needs_tell(self):
        r = subprocess.run([sys.executable, str(PROGRAM), "--dry-run"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
