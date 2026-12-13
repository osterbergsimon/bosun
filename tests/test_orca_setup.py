"""A lane's agent starts only after the project's Orca setup: real git, fake Orca, fake clock."""

import contextlib
import io
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "adapters" / "orca"), str(ROOT / "tests")]

from bosun.errors import PortError
from bosun.model import LaunchSpec
from bosun_orca import OrcaOrchestrator, OrcaResult
from bosun_orca.setup import REPORT_LINE, SETUP_TIMEOUT
from test_orca_workspace import Case, FakeOrca, git, request

REPORTING = f"#!/usr/bin/env bash\nset -e\n{REPORT_LINE}\nnpm ci\n"


class SetupOrca(FakeOrca):
    """Also writes the runner script a setup gets, and answers what `spawn` asks."""

    script = None  # the runner script; None: the project has no setup
    warning = None

    def worktree_create(self, flags, argv):
        result = super().worktree_create(flags, argv)
        if self.script is not None:
            runner = gitdir(result["worktree"]["path"]) / "orca" / "setup-runner.sh"
            runner.parent.mkdir()
            runner.write_text(self.script)
        if self.warning:
            result["warning"] = self.warning
        return result

    def terminal_create(self, flags, argv):
        return {"terminal": {"handle": "term_9"}}


def gitdir(path):
    return Path(git(path, "rev-parse", "--absolute-git-dir"))


class SetupTest(Case):
    def setUp(self):
        super().setUp()
        self.orca = SetupOrca(self.repo, self.tmp / "orca-workspaces")
        self.provider.__init__(self.repo, runner=self.orca)
        self.now, self.slept, self.on_sleep = 0.0, [], lambda: None
        self.orchestrator = OrcaOrchestrator(self.orca, sleep=self.sleep, clock=lambda: self.now)

    def sleep(self, seconds):
        self.assertEqual(self.orca.commands("terminal", "create"), [], "an agent started during setup")
        self.slept.append(seconds)
        self.now += seconds
        self.on_sleep()

    def spawn(self, ws):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.orchestrator.spawn(LaunchSpec(argv=("claude",), cwd=ws.path, name="hka-3"))
        return err.getvalue()

    def lane(self, script, **kw):
        self.orca.script = script
        return self.provider.create(request(**kw))

    def report(self, ws, status):
        (gitdir(ws.path) / "bosun-setup-status").write_text(status)

    def started(self):
        return len(self.orca.commands("terminal", "create"))

    def test_the_documented_line_reports_the_scripts_exit_status(self):
        ws = self.lane(None)
        for body, status in (("true", "0"), ("false", "1"), ("exit 7", "7")):
            with self.subTest(body):
                subprocess.run(["bash", "-c", f"set -e\n{REPORT_LINE}\n{body}"], cwd=ws.path, check=False)
                self.assertEqual((gitdir(ws.path) / "bosun-setup-status").read_text().strip(), status)

    def test_the_agent_starts_only_after_the_setup_succeeded(self):
        for lane, kw in (("hka-3", {}), ("hka-3-r1", dict(role="reviewer", workspace="commit",
                                                          commit=self.first))):
            with self.subTest(lane):
                self.orca.calls.clear()
                self.slept.clear()
                ws = self.lane(REPORTING, lane=lane, **kw)
                # nothing yet, then the file opened and still empty, then the status
                steps = iter([lambda: None, lambda: self.report(ws, ""), lambda: self.report(ws, "0\n")])
                self.on_sleep = lambda: next(steps)()
                self.assertEqual(self.spawn(ws), "")
                self.assertEqual((self.slept, self.started()), ([1.0] * 3, 1))

    def test_a_failed_setup_is_an_error_and_the_worktree_stays(self):
        ws = self.lane(REPORTING)
        self.report(ws, "2\n")
        with self.assertRaisesRegex(PortError, "setup script .*failed with status 2; no agent was started"):
            self.spawn(ws)
        self.assertEqual(self.started(), 0)
        with self.assertRaisesRegex(PortError, "stays for you to look at"):
            self.provider.remove(ws)  # what the core does after a failed open
        self.assertTrue(ws.path.is_dir())
        self.assertIn(ws.branch, self.branches())
        self.provider.remove(ws, force=True)
        self.assertFalse(ws.path.exists())

    def test_a_setup_that_never_reports_times_out(self):
        ws = self.lane(REPORTING)
        with self.assertRaisesRegex(PortError, f"setup script .*did not report within {SETUP_TIMEOUT:.0f} s"):
            self.spawn(ws)
        self.assertEqual((self.now, self.started()), (SETUP_TIMEOUT, 0))
        with self.assertRaisesRegex(PortError, "stays"):
            self.provider.remove(ws)

    def test_a_later_success_releases_the_worktree(self):
        ws = self.lane(REPORTING)
        self.report(ws, "1\n")
        with self.assertRaises(PortError):
            self.spawn(ws)
        self.report(ws, "0\n")
        self.spawn(ws)
        self.provider.remove(ws)
        self.assertFalse(ws.path.exists())

    def test_a_script_without_the_line_starts_at_once_with_a_warning(self):
        for n, script in enumerate(("set -e\nnpm ci\n", f"set -e\n# {REPORT_LINE}\nnpm ci\n")):
            with self.subTest(script):
                ws = self.lane(script, lane=f"hka-{n}")
                said = self.spawn(ws)
                self.assertIn("warning: orca setup", said)
                self.assertIn(REPORT_LINE, said)
                self.assertEqual((self.slept, self.started()), ([], n + 1))

    def test_no_setup_script_is_as_before(self):
        ws = self.lane(None)
        self.assertEqual(self.spawn(ws), "")
        self.assertEqual((self.slept, self.started()), ([], 1))

    def test_the_main_checkout_is_never_waited_on(self):
        ws = self.provider.create(request(role="scout", workspace="none"))
        runner = self.repo / ".git" / "orca" / "setup-runner.sh"
        runner.parent.mkdir()
        runner.write_text(REPORTING)
        self.spawn(ws)
        self.assertEqual((self.slept, self.started()), ([], 1))

    def test_orcas_warning_about_the_setup_is_passed_on(self):
        self.orca.warning = "Setup did not run"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.lane(None)
        self.assertIn("orca setup: Orca: Setup did not run", err.getvalue())


if __name__ == "__main__":
    unittest.main()
