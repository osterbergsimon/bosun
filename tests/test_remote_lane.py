"""A lane on another machine, end to end: `bosun lane open --machine`, its workspace and brief there, and
a close that settles that workspace by the local rules. The other machine is a folder here (its home),
reached only through the orchestrator's optional run_command / write_file / read_file, as a real
orchestrator would reach it; the git in it is real."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
sys.path.insert(0, str(TESTS))

from bosun.builtin.headless import HeadlessOrchestrator  # noqa: E402
from bosun.builtin.remote_worktree import RemoteWorktreeProvider  # noqa: E402
from bosun.config import REMOTE_CONFIG_PATH  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import AgentStatus, CommandResult, LaneHandle, LaneRequest, Workspace  # noqa: E402
from bosun.ports import CAPABILITIES, PERSONA_TEMPLATES  # noqa: E402
from bosun.pipeline import Ports, open_lane  # noqa: E402
from bosun.state import StateStore  # noqa: E402
from support import GIT_ENV, seed_repo  # noqa: E402  (puts tests/clifake on sys.path)
from test_cli import CliCase, git  # noqa: E402
import bosun_clifake  # noqa: E402
from test_pipeline import Harness, Log, LoggedOrchestrator, Tracker  # noqa: E402
from test_herdr_orchestrator import Fake as FakeHc  # noqa: E402  (puts adapters/herdr on sys.path)
from bosun import cli, reports  # noqa: E402
from bosun_herdr import HerdrOrchestrator  # noqa: E402

OPT_IN = 'accept_lanes_from = ["hub"]\n'
TOOLS = ("sh", "git", "printenv", "test", "rm", "mv", "mkdir")  # what the remote's PATH gets besides the stubs


def real_tool(name: str) -> str:
    """The first `name` on PATH that is a binary, not a wrapper script (a wrapper `rm` execs the next `rm`
    on PATH, which the fake machine's PATH does not have)."""
    for d in os.environ.get("PATH", "").split(os.pathsep):
        cand = Path(d) / name
        if cand.is_file() and os.access(cand, os.X_OK) and cand.open("rb").read(2) != b"#!":
            return str(cand)
    return shutil.which(name)


class FakeMachine:
    """Another machine: commands run with its home as cwd and HOME, and a PATH of only `tools` (real
    programs linked in) and `stubs` (empty scripts standing in for programs a lane needs)."""

    def __init__(self, home: Path, stubs=("bosun", "claude"), tools=TOOLS):
        self.home = home
        self.bin = home.parent / f"{home.name}-bin"
        self.bin.mkdir(parents=True)
        home.mkdir(parents=True, exist_ok=True)
        for t in tools:
            (self.bin / t).symlink_to(real_tool(t))
        for s in stubs:
            (self.bin / s).write_text("#!/bin/sh\nexit 0\n")
            (self.bin / s).chmod(0o755)
        self.commands = []
        self.reads = []

    def _path(self, path: str) -> Path:
        p = Path(path)
        return p if p.is_absolute() else self.home / p

    def run_command(self, machine, argv, timeout=60.0):
        self.commands.append(list(argv))
        env = {"HOME": str(self.home), "PATH": str(self.bin), **GIT_ENV}
        exe = shutil.which(argv[0], path=str(self.bin))
        if exe is None:
            return CommandResult(127, "", f"{argv[0]}: not found")
        p = subprocess.run([exe, *argv[1:]], cwd=self.home, env=env, capture_output=True, text=True,
                           timeout=timeout)
        return CommandResult(p.returncode, p.stdout, p.stderr)

    def write_file(self, machine, path, text):
        target = self._path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def read_file(self, machine, path):
        self.reads.append((machine, path))
        target = self._path(path)
        return target.read_text() if target.exists() else None


class RemoteLaneCli(CliCase):
    """`bosun lane open --machine box1` from a home named hub, with box1 a FakeMachine."""

    def setUp(self):
        super().setUp()
        cfg = self.tmp / "config" / "bosun" / "config.toml"
        cfg.write_text('machine = "hub"\n' + cfg.read_text())
        self.box1 = FakeMachine(self.tmp / "box1" / "home")
        (self.box1.home / REMOTE_CONFIG_PATH).parent.mkdir(parents=True)
        (self.box1.home / REMOTE_CONFIG_PATH).write_text(OPT_IN)
        orch = bosun_clifake.ORCH
        orch.machine_runner = self.box1.run_command
        for name in ("write_file", "read_file"):
            patcher = mock.patch.object(orch, name, getattr(self.box1, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.init_project()
        self.wt = self.box1.home / ".local/share/bosun/worktrees/orchard/abc-1"
        self.clone = self.box1.home / ".local/share/bosun/clones/orchard"

    def open_on_box1(self, issue="orchard-abc.1"):
        return self.run_cli("lane", "open", issue, "--role", "builder", "--machine", "box1")

    def test_open_places_the_workspace_and_brief_on_the_machine_and_spawns_there(self):
        rc, out, err = self.open_on_box1()
        self.assertEqual(rc, 0, err)
        lane_id, address, branch = out.split()
        self.assertEqual(lane_id, "abc-1")
        (status,) = bosun_clifake.ORCH.list()
        spec = bosun_clifake.ORCH.spec(status.handle)
        self.assertEqual(spec.machine, "box1")
        self.assertEqual(status.handle.machine, "box1")
        self.assertEqual(spec.cwd, self.wt)
        # A worktree of a clone made from origin, on the lane's branch.
        head = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.wt, capture_output=True,
                              text=True, check=True).stdout.strip()
        self.assertEqual(head, branch)
        url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=self.clone, capture_output=True,
                             text=True, check=True).stdout.strip()
        self.assertEqual(url, str(self.tmp / "origin.git"))
        self.assertTrue((self.wt / "README.md").exists())
        # The brief, its report path on box1, and the lane folder ignored there.
        brief = (self.wt / ".bosun/lanes/abc-1/brief.md").read_text()
        self.assertIn(f"Report to: {self.wt / '.bosun/lanes/abc-1/report.md'}", brief)
        self.assertIn("## Fill-in", (self.wt / ".bosun/lanes/abc-1/report-template.md").read_text())
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=self.wt, capture_output=True,
                                        text=True).stdout, "")
        # Nothing of it on this machine.
        self.assertFalse((self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1").exists())
        # The lane shows its machine.
        self.assertIn("on box1", self.ok("lane", "list"))
        (lane,) = self.status()["projects"][0]["lanes"]
        self.assertEqual((lane["machine"], lane["report_path"]), ("box1", None))
        rows = json.loads(self.ok("lane", "list", "--json"))
        self.assertEqual([r["machine"] for r in rows], ["box1"])

    def test_a_second_lane_reuses_the_clone(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        marker = self.clone / ".git" / "bosun-test-marker"
        marker.write_text("x")
        rc, _, err = self.open_on_box1("orchard-abc.2")
        self.assertEqual(rc, 0, err)
        self.assertTrue(marker.exists())
        self.assertTrue((self.box1.home / ".local/share/bosun/worktrees/orchard/abc-2/README.md").exists())

    def test_a_machine_with_an_insteadof_rule_reuses_its_own_clone(self):
        origin = self.tmp / "origin.git"  # the hub's origin; the box rewrites its folder to a file:// URL
        (self.box1.home / ".gitconfig").write_text(
            f'[url "file://{origin.parent}/"]\n\tinsteadOf = {origin.parent}/\n')
        rc, _, err = self.open_on_box1()  # fresh clone: its origin reads back rewritten
        self.assertEqual(rc, 0, err)
        rc, _, err = self.open_on_box1("orchard-abc.2")  # and is reused
        self.assertEqual(rc, 0, err)

    def test_a_failed_brief_write_leaves_no_worktree_or_branch_there(self):
        def boom(machine, path, text):
            raise PortError("herdr: cannot write (simulated)")
        with mock.patch.object(bosun_clifake.ORCH, "write_file", boom):
            rc, _, err = self.open_on_box1()
        self.assertEqual(rc, 1)
        self.assertIn("cannot write (simulated)", err)
        self.assertFalse(self.wt.exists())
        branches = subprocess.run(["git", "branch", "--list"], cwd=self.clone, capture_output=True,
                                  text=True, check=True).stdout
        self.assertNotIn("abc-1", branches)
        rc, _, err = self.open_on_box1()  # the same lane id opens on a retry
        self.assertEqual(rc, 0, err)

    def test_a_program_missing_there_is_refused_by_name_before_anything_is_made(self):
        (self.box1.bin / "claude").unlink()
        rc, _, err = self.open_on_box1()
        self.assertEqual(rc, 1)
        self.assertIn("not on its PATH there: claude", err)
        self.assertFalse(self.clone.exists())
        self.assertEqual(bosun_clifake.ORCH.list(), [])
        self.assertEqual(bosun_clifake.FakeTracker.log, [])

    def test_no_opt_in_is_refused_before_anything_is_made_there(self):
        (self.box1.home / REMOTE_CONFIG_PATH).unlink()
        rc, _, err = self.open_on_box1()
        self.assertEqual(rc, 1)
        self.assertIn("does not accept lanes from hub", err)
        self.assertEqual(self.box1.commands, [])  # not even asked what is on its PATH
        self.assertFalse(self.clone.exists())

    def test_close_refuses_to_discard_unpushed_work_there(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        (self.wt / "new.txt").write_text("work\n")
        git("add", "new.txt", cwd=self.wt)
        git("commit", "-q", "-m", "work", cwd=self.wt)
        rc, _, err = self.run_cli("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertEqual(rc, 1)
        self.assertIn("1 commit(s) not on origin/main", err)
        self.assertTrue((self.wt / "new.txt").exists())

    def test_close_removes_a_clean_workspace_there(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        out = self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertIn("workspace removed", out)
        self.assertFalse(self.wt.exists())
        branches = subprocess.run(["git", "branch", "--list"], cwd=self.clone, capture_output=True,
                                  text=True, check=True).stdout
        self.assertNotIn("abc-1", branches)


    # -- the lane's report, read there (bosun-t7h.14)

    def turn_ends(self, *flags):
        bosun_clifake.ORCH.emit("lane.reported", "abc-1")  # the orchestrator: the lane's turn ended
        return self.run_cli("lane", "wait", "--timeout", "0", *flags)[:2]

    def test_wait_reads_the_report_there_and_status_and_list_show_it(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        report = self.wt / ".bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: done\nsummary: built it\ncounts: blocker 0 · major 1\n\n## Notes\nnone\n")
        rc, out = self.turn_ends("--json")
        self.assertEqual(rc, 0, out)
        event = json.loads(out)
        self.assertEqual((event["kind"], event["lane_id"]), ("lane.reported", "abc-1"))
        self.assertEqual(event["data"]["result"], {"status": "done", "summary": "built it",
                                                  "counts": "blocker 0 · major 1"})
        self.assertEqual(event["data"]["report"], f"box1:{report}")
        self.assertIn(("box1", str(report)), self.box1.reads)  # an absolute path there
        self.assertIn("abc-1  reported/", self.ok("lane", "list"))
        (lane,) = self.status()["projects"][0]["lanes"]
        self.assertEqual(lane["phase"], "reported")
        self.assertEqual(lane["report"], {"status": "done", "verdict": None, "counts": "blocker 0 · major 1",
                                          "summary": "built it"})
        self.assertEqual((lane["report_path"], lane["doc"]), (None, None))
        self.assertEqual(self.turn_ends(), (2, ""))  # that report is taken: its turn end is not news again

        self.ok("lane", "send", "abc-1", "fix round")
        self.assertIsNone(self.status()["projects"][0]["lanes"][0]["report"])
        self.assertEqual(self.turn_ends(), (0, "lane.reported abc-1 orchard\n"))  # same report: an earlier round's
        report.write_text("## Result\nstatus: done\nsummary: fixed it\n")
        rc, out = self.turn_ends()
        self.assertEqual(rc, 0)
        self.assertIn("status=done summary=fixed it report=box1:", out)
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["report"]["summary"], "fixed it")

    def test_a_report_there_is_picked_up_with_no_turn_end_at_all(self):
        # bosun-fzf: a harness that reports no status (OpenCode) never gives a turn end; `lane wait` polls
        self.assertEqual(self.open_on_box1()[0], 0)
        self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[0], 2)  # no report yet: nothing
        report = self.wt / ".bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: done\nsummary: built it\n")
        rc, out, _ = self.run_cli("lane", "wait", "--timeout", "0")  # no emit(): the orchestrator is silent
        self.assertEqual(rc, 0, out)
        self.assertIn("lane.reported abc-1 orchard status=done summary=built it report=box1:", out)
        self.assertIn("abc-1  reported/", self.ok("lane", "list"))
        self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[0], 2)  # once
        self.assertEqual(self.turn_ends(), (2, ""))  # a late turn end of that report is not news again
        # A rewritten, different report is news again; the same one is not.
        report.write_text("## Result\nstatus: done\nsummary: built it\n")
        self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[0], 2)
        report.write_text("## Result\nstatus: done\nsummary: fixed it\n")
        self.assertIn("summary=fixed it", self.ok("lane", "wait", "--timeout", "0"))

    def test_a_report_there_written_while_a_wait_runs_is_picked_up_at_the_poll_interval(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        report = self.wt / ".bosun/lanes/abc-1/report.md"
        threading.Timer(0.3, report.write_text, ["## Result\nstatus: done\n"]).start()
        with mock.patch.object(cli.wait, "WAIT_SLICE", 0.1), mock.patch.object(reports, "REMOTE_POLL_AFTER", 0.2):
            rc, out, _ = self.run_cli("lane", "wait", "--timeout", "5")
        self.assertEqual(rc, 0, out)
        self.assertIn("status=done", out)

    def test_polling_reads_a_lane_there_once_per_interval_not_per_slice(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        with mock.patch.object(cli.wait, "WAIT_SLICE", 0.1):
            self.assertEqual(self.run_cli("lane", "wait", "--timeout", "1.0")[0], 2)
        reads = [r for r in self.box1.reads if r[1].endswith("/report.md")]
        self.assertEqual(len(reads), 1)  # the default interval is far longer than the wait

    def test_status_hides_a_report_there_once_the_lane_works_again_after_waiting(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        (self.wt / ".bosun/lanes/abc-1/report.md").write_text("## Result\nstatus: blocked\nsummary: which parser?\n")
        self.assertEqual(self.turn_ends()[0], 0)
        handle = bosun_clifake.ORCH.list()[0].handle
        lane = lambda: self.status()["projects"][0]["lanes"][0]  # noqa: E731
        bosun_clifake.ORCH.set_status(handle, AgentStatus.IDLE)
        self.assertEqual(lane()["report"]["status"], "blocked")
        bosun_clifake.ORCH.set_status(handle, AgentStatus.WORKING)  # answered in its terminal
        self.assertEqual((lane()["report"], lane()["phase"]), (None, "started"))

    def test_a_missing_report_there_is_a_turn_end_that_says_so(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        rc, out = self.turn_ends()
        self.assertEqual(rc, 0)
        self.assertIn(f"reason=no report at box1:{self.wt / '.bosun/lanes/abc-1/report.md'}", out)
        self.assertIn("abc-1  started/", self.ok("lane", "list"))
        self.assertIsNone(self.status()["projects"][0]["lanes"][0]["report"])

    def test_an_unreadable_report_there_is_a_turn_end_that_says_why(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        (self.wt / ".bosun/lanes/abc-1/report.md").write_text("## Result\nstatus: done\n")

        def unreachable(machine, path):
            raise PortError(f"herdr: cannot read {path} on {machine}: unavailable")
        with mock.patch.object(bosun_clifake.ORCH, "read_file", unreachable):
            rc, out = self.turn_ends("--json")
        self.assertEqual(rc, 0, out)
        data = json.loads(out)["data"]
        self.assertNotIn("result", data)
        self.assertIn("report unreadable: herdr: cannot read", data["reason"])
        self.assertIn("unavailable", data["reason"])
        self.assertIn("abc-1  started/", self.ok("lane", "list"))
        self.assertIsNone(self.status()["projects"][0]["lanes"][0]["report"])
        # Readable again: the next wait once the retry interval has passed takes it with no new turn end
        # (the lane sits idle; none comes).
        self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[0], 2)  # within the interval
        with mock.patch.object(reports, "REMOTE_RETRY_AFTER", 0.0):
            rc, out, _ = self.run_cli("lane", "wait", "--timeout", "0")
        self.assertEqual(rc, 0, out)
        self.assertIn("lane.reported abc-1 orchard status=done report=box1:", out)
        self.assertIn("abc-1  reported/", self.ok("lane", "list"))
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["report"]["status"], "done")
        self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[0], 2)  # once

    def test_a_still_unreachable_machine_keeps_the_read_pending_without_events(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        (self.wt / ".bosun/lanes/abc-1/report.md").write_text("## Result\nstatus: done\n")

        def unreachable(machine, path):
            raise PortError("unavailable")
        with mock.patch.object(bosun_clifake.ORCH, "read_file", unreachable):
            self.assertIn("reason=report unreadable", self.turn_ends()[1])
            with mock.patch.object(reports, "REMOTE_RETRY_AFTER", 0.0):
                self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[0], 2)  # no repeated news
        with mock.patch.object(reports, "REMOTE_RETRY_AFTER", 0.0):
            self.assertIn("status=done", self.ok("lane", "wait", "--timeout", "0"))

    def test_a_wait_killed_while_it_reads_there_leaves_the_report_for_the_next_wait(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        (self.wt / ".bosun/lanes/abc-1/report.md").write_text("## Result\nstatus: done\nsummary: built it\n")
        with mock.patch.object(bosun_clifake.ORCH, "read_file", side_effect=KeyboardInterrupt):
            self.assertEqual(self.turn_ends()[0], 130)  # the turn end was taken from the orchestrator, then lost
        out = self.ok("lane", "wait", "--timeout", "0")
        self.assertIn("lane.reported abc-1 orchard status=done summary=built it", out)

    def test_a_report_with_a_lone_surrogate_is_taken_not_a_crash(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        with mock.patch.object(bosun_clifake.ORCH, "read_file",
                               lambda machine, path: "## Result\nstatus: done\nsummary: \ud800\n"):
            rc, out = self.turn_ends("--json")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["data"]["result"]["status"], "done")

    def test_a_lone_surrogate_in_a_report_reaches_a_strict_utf8_stdout_as_a_replacement_char(self):
        # bosun-t7h.16: text mode through a real (strict UTF-8) stdout, not the harness's StringIO
        self.assertEqual(self.open_on_box1()[0], 0)
        bosun_clifake.ORCH.emit("lane.reported", "abc-1")
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="utf-8", errors="strict", write_through=True)
        err = io.StringIO()
        os.chdir(self.repo)
        with mock.patch.object(bosun_clifake.ORCH, "read_file",
                               lambda machine, path: "## Result\nstatus: done\nsummary: x\ud800y\n"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["lane", "wait", "--timeout", "0"])
        out.flush()
        self.assertEqual(rc, 0, err.getvalue())
        self.assertIn("lane.reported abc-1 orchard status=done summary=x\ufffdy report=box1:",
                      raw.getvalue().decode("utf-8"))
        self.assertIn("abc-1  reported/", self.ok("lane", "list"))
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["report"]["summary"], "x\ufffdy")
        (event,) = [e for e, _ in StateStore().read_events() if e.kind == "lane.reported"]
        self.assertEqual(event.data["result"]["summary"], "x\ufffdy")

    def test_a_failed_read_there_is_retried_at_most_once_per_interval(self):
        # bosun-t7h.17: an unreachable machine costs one read per interval, not one per wait slice
        self.assertEqual(self.open_on_box1()[0], 0)
        (self.wt / ".bosun/lanes/abc-1/report.md").write_text("## Result\nstatus: done\n")
        reads = []

        def unreachable(machine, path):
            reads.append(path)
            raise PortError("unavailable")
        with mock.patch.object(bosun_clifake.ORCH, "read_file", unreachable):
            self.assertIn("reason=report unreadable", self.turn_ends()[1])
            self.assertEqual(len(reads), 2)  # the poll before the turn end, then the turn end
            self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[0], 2)
            with mock.patch.object(cli.wait, "WAIT_SLICE", 0.1):
                self.assertEqual(self.run_cli("lane", "wait", "--timeout", "1.5")[0], 2)  # spans more than one slice
            self.assertEqual(len(reads), 2)  # within the interval: not read again
            with mock.patch.object(reports, "REMOTE_RETRY_AFTER", 0.0):
                self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[0], 2)
            self.assertEqual(len(reads), 3)  # the interval passed: one more read, failed again
        self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[0], 2)  # failed just now: waits again
        with mock.patch.object(reports, "REMOTE_RETRY_AFTER", 0.0):
            self.assertIn("status=done", self.ok("lane", "wait", "--timeout", "0"))

    def test_through_herdr_the_turn_end_reads_the_report_with_hc_file_read_there(self):
        self.assertEqual(self.open_on_box1()[0], 0)
        report = str(self.wt / ".bosun/lanes/abc-1/report.md")
        terminal = {"address": "box1/t3", "name": "abc-1", "parent": "t1", "state": "live",
                    "status": "working", "turn": 0}
        hc = FakeHc(ls={"terminals": [dict(terminal)]},
                    get={"box1/t3": {**terminal, "labels": {"bosun.lane": "abc-1", "bosun.role": "builder"}}})
        hc.during_wait = {"terminals": [{**terminal, "status": "done", "turn": 1}]}  # the turn ends
        hc.wait = {"reason": "children", "children": []}
        hc.files[("box1", report)] = "## Result\nstatus: done\nsummary: built it\n"
        with mock.patch.object(cli.core, "build_orchestrator", lambda *a, **k: HerdrOrchestrator(hc)):
            rc, out, err = self.run_cli("lane", "wait", "--timeout", "5")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, f"lane.reported abc-1 orchard status=done summary=built it report=box1:{report}\n")
        self.assertIn(["hc", "file", "read", "--json", "--on", "box1", report], hc.calls)
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["report"]["summary"], "built it")


class RemoteWorktreeRemove(unittest.TestCase):
    """The remote provider's remove, by the git-worktree provider's rules."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bosun-remote-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = mock.patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        self.repo = seed_repo(self.tmp, "repo", origin="origin.git", files={"a.txt": "a\n"}, message="a")
        self.box1 = FakeMachine(self.tmp / "box1")
        orch = HeadlessOrchestrator()
        orch.machine_runner = self.box1.run_command
        self.provider = RemoteWorktreeProvider(orch, self.repo, "demo")
        self.ws = self.provider.create(LaneRequest("demo", "DEMO-1", "builder", "standard", "d-1", machine="box1"))

    def commit(self, push=False):
        (self.ws.path / "b.txt").write_text("b\n")
        git("add", "b.txt", cwd=self.ws.path)
        git("commit", "-q", "-m", "b", cwd=self.ws.path)
        if push:
            git("push", "-q", "origin", f"HEAD:refs/heads/{self.ws.branch}", cwd=self.ws.path)

    def test_create_makes_a_branch_worktree_there(self):
        self.assertEqual((self.ws.machine, self.ws.mode, self.ws.created), ("box1", "branch", True))
        self.assertEqual(self.ws.path, self.box1.home / ".local/share/bosun/worktrees/demo/d-1")
        self.assertTrue((self.ws.path / "a.txt").exists())

    def test_refuses_uncommitted_changes(self):
        (self.ws.path / "a.txt").write_text("changed\n")
        with self.assertRaisesRegex(PortError, "uncommitted changes"):
            self.provider.remove(self.ws)
        self.assertTrue(self.ws.path.exists())

    def test_refuses_commits_not_on_origin_base(self):
        self.commit()
        with self.assertRaisesRegex(PortError, r"1 commit\(s\) not on origin/main"):
            self.provider.remove(self.ws)
        self.assertTrue(self.ws.path.exists())

    def test_force_discards(self):
        self.commit()
        self.provider.remove(self.ws, force=True)
        self.assertFalse(self.ws.path.exists())

    def test_a_deleted_branch_needs_its_commits_on_a_remote(self):
        self.commit()
        git("checkout", "-q", "--detach", cwd=self.ws.path)
        clone = self.box1.home / ".local/share/bosun/clones/demo"
        git("branch", "-D", self.ws.branch, cwd=clone)
        with self.assertRaisesRegex(PortError, "not pushed anywhere"):
            self.provider.remove(self.ws)
        git("push", "-q", "origin", "HEAD:refs/heads/kept", cwd=self.ws.path)
        self.provider.remove(self.ws)
        self.assertFalse(self.ws.path.exists())

    def test_a_failed_first_clone_leaves_nothing_there(self):
        clones = self.box1.home / ".local/share/bosun/clones"
        broken = RemoteWorktreeProvider(self.provider._orch, self.tmp / "broken", "other")
        (self.tmp / "broken").mkdir()
        git("init", "-q", cwd=self.tmp / "broken")
        git("remote", "add", "origin", str(self.tmp / "missing.git"), cwd=self.tmp / "broken")
        with self.assertRaisesRegex(PortError, "clone it there once by hand"):
            broken.create(LaneRequest("other", "O-1", "builder", "standard", "o-1", machine="box1"))
        self.assertEqual(sorted(p.name for p in clones.iterdir()), ["demo"])  # no other, no other.tmp-o-1

    def test_two_opens_at_once_on_a_machine_with_no_clone_both_work(self):
        # The second open runs whole between the first one's `git init` and its `remote add`.
        shutil.rmtree(self.box1.home / ".local/share/bosun")
        run, done, started = self.box1.run_command, [], []

        def interleaved(machine, argv, timeout=60.0):
            if argv[:1] == ["git"] and "remote" in argv and "add" in argv and not started:
                started.append(True)
                done.append(self.provider.create(
                    LaneRequest("demo", "DEMO-2", "builder", "standard", "d-2", machine="box1")))
            return run(machine, argv, timeout)
        self.provider._orch.machine_runner = interleaved
        first = self.provider.create(LaneRequest("demo", "DEMO-3", "builder", "standard", "d-3", machine="box1"))
        (second,) = done
        self.assertTrue((first.path / "a.txt").exists())
        self.assertTrue((second.path / "a.txt").exists())
        clones = self.box1.home / ".local/share/bosun/clones"
        self.assertEqual([p.name for p in clones.iterdir()], ["demo"])  # no tmp folder left beside it
        self.assertEqual([p.name for p in (clones / "demo").iterdir()], [".git"])  # nor inside it

    def test_a_clone_of_something_else_is_not_reused(self):
        other = RemoteWorktreeProvider(self.provider._orch, self.tmp / "elsewhere", "demo")
        (self.tmp / "elsewhere").mkdir()
        git("init", "-q", cwd=self.tmp / "elsewhere")
        git("remote", "add", "origin", "https://example.com/other.git", cwd=self.tmp / "elsewhere")
        with self.assertRaisesRegex(PortError, "is a clone of .*, not https://example.com/other.git"):
            other.create(LaneRequest("demo", "DEMO-2", "builder", "standard", "d-2", machine="box1"))

    def test_a_review_lane_is_not_placed_there(self):
        with self.assertRaisesRegex(PortError, "cannot run on another machine yet"):
            self.provider.create(LaneRequest("demo", "DEMO-3", "reviewer", "standard", "d-3",
                                             workspace="commit", commit="abcd", machine="box1"))


class RemotePipeline(unittest.TestCase):
    """The pipeline's part: what is checked on a request that names a machine, and in what order."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = StateStore(self.tmp.name)
        self.log = Log()
        self.orch = LoggedOrchestrator(self.log, capabilities=CAPABILITIES - {PERSONA_TEMPLATES})
        self.orch.machine_files[("box1", REMOTE_CONFIG_PATH)] = OPT_IN
        self.missing = ""
        self.orch.machine_runner = lambda machine, argv, timeout: CommandResult(0, self.missing)

    def open(self, machine="box1"):
        log = self.log

        class Workspaces:
            def create(self, request):
                log.append(f"ws.create:{request.machine}")
                return Workspace(Path("/home/u/w"), "b", "main", request.machine, True)

            def remove(self, workspace, force=False): log.append("ws.remove")
            def list(self): return []
            def requires(self): return ["git"]

        class AgentHarness(Harness):
            def requires(self): return ["agent-cli"]

        p = Ports(tracker=Tracker(self.log), workspace=Workspaces(), harness=AgentHarness(), orchestrator=self.orch)
        request = LaneRequest("demo", "DEMO-1", "builder", "standard", "DEMO-1-b",
                              parent=LaneHandle("demo-coord", "h0"), machine=machine)
        return open_lane(request, p, self.state, lambda role: "persona", home="hub")

    def test_reaches_spawn_with_the_machine_set(self):
        res = self.open()
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(self.orch.spec(res.handle).machine, "box1")
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-b").request.machine, "box1")
        self.assertEqual(self.log[:3], ["tracker.get", "ws.create:box1", "spawn"])

    def test_a_missing_program_is_refused_by_name_before_the_workspace(self):
        self.missing = "agent-cli\n"
        res = self.open()
        self.assertEqual((res.status, res.step), ("denied", 4))
        self.assertIn("not on its PATH there: agent-cli", res.reason)
        self.assertNotIn("ws.create:box1", self.log)

    def test_the_programs_asked_for(self):
        asked = []
        self.orch.machine_runner = lambda m, argv, t: asked.append((m, argv)) or CommandResult(0, "")
        self.assertTrue(self.open().ok)
        ((machine, argv),) = asked
        self.assertEqual((machine, argv[-3:]), ("box1", ["bosun", "git", "agent-cli"]))

    def test_no_opt_in_is_refused_before_the_workspace(self):
        del self.orch.machine_files[("box1", REMOTE_CONFIG_PATH)]
        res = self.open()
        self.assertEqual((res.status, res.step), ("denied", 4))
        self.assertIn("does not accept lanes from hub", res.reason)
        self.assertEqual(self.log, ["tracker.get"])

    def test_a_provider_that_ignores_the_machine_fails_the_open(self):
        log = self.log

        class LocalOnly:
            def create(self, request):
                return Workspace(Path("/tmp/w"), "b", "main", None, True)

            def remove(self, workspace, force=False): log.append("ws.remove")
            def list(self): return []

        p = Ports(tracker=Tracker(self.log), workspace=LocalOnly(), harness=Harness(), orchestrator=self.orch)
        request = LaneRequest("demo", "DEMO-1", "builder", "standard", "DEMO-1-b", machine="box1")
        res = open_lane(request, p, self.state, lambda role: "persona", home="hub")
        self.assertEqual(res.status, "failed")
        self.assertIn("asked for on box1", res.reason)
        self.assertIn("ws.remove", self.log)
        self.assertNotIn("spawn", self.log)


class RemoteInboxFreshness(CliCase):
    """A report written on the other machine before the lane got the message does not answer it, though it is
    read there afterwards (bosun-ero.21)."""

    def setUp(self):
        super().setUp()
        cfg = self.tmp / "config" / "bosun" / "config.toml"
        cfg.write_text('machine = "hub"\n' + cfg.read_text())
        self.box1 = FakeMachine(self.tmp / "box1" / "home", stubs=("bosun", "inboxagent"),
                                tools=TOOLS + ("find",))
        (self.box1.home / REMOTE_CONFIG_PATH).parent.mkdir(parents=True)
        (self.box1.home / REMOTE_CONFIG_PATH).write_text(OPT_IN)
        orch = bosun_clifake.ORCH
        orch.machine_runner = self.box1.run_command
        for name in ("write_file", "read_file"):
            patcher = mock.patch.object(orch, name, getattr(self.box1, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ok("project", "init", "--key", "ORC", "--tiers", "deep=inboxagent:big")
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "bosun", cwd=self.repo)
        git("push", "-q", "origin", "HEAD", cwd=self.repo)
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "deep", "--machine", "box1")
        self.folder = self.box1.home / ".local/share/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1"
        self.handle = bosun_clifake.ORCH.list()[0].handle

    def report(self, summary):
        (self.folder / "report.md").write_text(f"## Result\nstatus: done\nsummary: {summary}\n")

    def agent(self, claim):
        """The earlier turn ends while the message waits; then, with `claim`, the reader takes it."""
        stop, inbox = threading.Event(), self.folder / "inbox"

        def loop():
            while not stop.is_set() and not list(inbox.glob("*.md")):
                time.sleep(0.02)
            if stop.is_set():
                return
            self.report("the earlier turn")
            if claim:
                time.sleep(0.2)
                for f in inbox.glob("*.md"):
                    os.rename(f, inbox / "delivered" / f.name)

        t = threading.Thread(target=loop, daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(stop.set)

    def turn_end(self):
        bosun_clifake.ORCH.emit("lane.reported", "abc-1")
        return self.ok("lane", "wait", "--timeout", "5")

    def lane(self):
        (lane,) = self.status()["projects"][0]["lanes"]
        return lane

    def check(self, route, *send_args):
        out = self.ok("lane", "send", "abc-1", "fix round", *send_args)
        self.assertIn(route, out)
        self.assertNotIn("the earlier turn", self.turn_end())
        self.assertIsNone(self.lane()["report"])
        self.report("the fix")
        self.assertIn("summary=the fix", self.turn_end())
        self.assertEqual(self.lane()["report"]["summary"], "the fix")

    def test_claimed_after_the_report_was_written(self):
        self.agent(claim=True)
        self.check("through its inbox", "--wait", "30")

    def test_typed_after_the_report_was_written(self):
        self.agent(claim=False)
        self.check("by typing", "--wait", "1")

    def test_a_report_written_after_the_claim_is_the_answer(self):
        inbox = self.folder / "inbox"
        real = self.box1.run_command

        def run_command(machine, argv, timeout=60.0):
            if argv[0] == "find":
                self.assertTrue(list((inbox / "delivered").glob("*.md")))
                time.sleep(0.05)
                self.report("a quick answer")
            return real(machine, argv, timeout)

        def claim():
            while not list(inbox.glob("*.md")):
                time.sleep(0.02)
            for f in inbox.glob("*.md"):
                os.rename(f, inbox / "delivered" / f.name)

        self.report("the earlier turn")
        t = threading.Thread(target=claim, daemon=True)
        t.start()
        self.addCleanup(t.join)
        bosun_clifake.ORCH.machine_runner = run_command
        self.ok("lane", "send", "abc-1", "fix round", "--wait", "30")
        self.assertIn("summary=a quick answer", self.turn_end())

    def test_a_report_written_again_after_a_send_is_taken_only_when_it_differs(self):
        """Why `bosun-budget --tell` asks a lane that had finished for one added line, not the same text."""
        self.report("final work")
        self.ok("lane", "send", "abc-1", "stop", "--wait", "1", "--from", "bosun-budget")
        self.report("final work")
        self.assertNotIn("final work", self.turn_end())
        self.assertIsNone(self.lane()["report"])
        with open(self.folder / "report.md", "a") as f:
            f.write("## Notes\n- rewritten after the bosun-budget message\n")
        self.assertIn("summary=final work", self.turn_end())


if __name__ == "__main__":
    unittest.main()
