"""A lane on a paired Orca machine, end to end through the Orca adapter: `bosun lane open --machine desk`
(the opt-in read there, the programs checked there, the remote worktree made there), the lane's terminal
made in Orca there, and `bosun lane wait` taking its turn end and reading its report there.

The fake stands in for the Orca CLI (never `orca-ide` itself). On `desk` it keeps the helper terminal of
test_orca_remote, which runs what is typed with a real `sh` (and real git) in a temp home, and lane
terminals whose agent state the test sets."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS.parent / "src"), str(TESTS.parent / "adapters" / "orca"), str(TESTS)]

from bosun.config import REMOTE_CONFIG_PATH  # noqa: E402
from bosun_orca import orchestrator  # noqa: E402
from test_cli import CliCase  # noqa: E402
from test_orca_remote import FakeOrca, failed, ok  # noqa: E402

LANE_ROOT = ".local/share/bosun"


class PairedOrca:
    """The Orca CLI as a box sees it: its own (`local`, no terminals) and the paired `desk`, whose helper
    terminal is a FakeOrca and whose lane terminals are kept here. A worktree there is known to Orca once
    `repo add` has been run for its clone."""

    def __init__(self, home: Path) -> None:
        self.helper = FakeOrca.__new__(FakeOrca)
        FakeOrca.__init__(self.helper, home)
        self.home = home
        self.lanes: dict[str, dict] = {}  # handle -> {"cwd", "title", "state", "sent"}
        self.repos: list[str] = []
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout):
        environment = argv[argv.index("--environment") + 1]
        args = argv[1:argv.index("--environment")]
        self.calls.append([environment, *args])
        opt = lambda name: args[args.index(name) + 1] if name in args else None
        if environment == "local":
            if args[:2] == ["terminal", "list"]:
                return ok({"terminals": [], "truncated": False})
            if args[:2] == ["agent", "list"]:
                return ok({"agents": [], "truncated": False})
            raise AssertionError(f"unexpected local call {args}")
        assert environment == "desk", argv
        if args[:2] == ["repo", "add"]:
            self.repos.append(opt("--path"))
            return ok({"repo": {"path": opt("--path")}})
        if args[:2] == ["terminal", "create"] and opt("--title") != "bosun-exec":
            cwd = opt("--worktree").removeprefix("path:")
            if not any(cwd.startswith(repo.removesuffix("clones/orchard") + "worktrees/orchard/")
                       for repo in self.repos):
                return failed("selector_not_found")
            handle = f"term_L{len(self.lanes) + 1}"
            self.lanes[handle] = {"cwd": cwd, "title": opt("--title"), "state": "working", "sent": []}
            return ok({"terminal": {"handle": handle}})
        if args[:2] == ["terminal", "list"]:
            rows = [{"handle": h, "tabId": f"tab-{h}", "leafId": "leaf", "title": t["title"], "connected": True}
                    for h, t in self.lanes.items()]
            if opt("--worktree"):
                rows = [r for r in rows if self.lanes[r["handle"]]["cwd"] == opt("--worktree")[5:]]
            return ok({"terminals": rows, "truncated": False})
        if args[:2] == ["agent", "list"]:
            return ok({"agents": [{"paneKey": f"tab-{h}:leaf", "state": t["state"], "updatedAt": t["state"]}
                                  for h, t in self.lanes.items()], "truncated": False})
        handle = opt("--terminal")
        if handle in self.lanes:
            if args[:2] == ["terminal", "wait"]:
                return ok({"wait": {"handle": handle, "satisfied": True}})
            if args[:2] == ["terminal", "send"]:
                self.lanes[handle]["sent"].append(next(a[7:] for a in args if a.startswith("--text=")))
                self.lanes[handle]["state"] = "working"  # the agent takes the message: a new turn
                return ok({"send": {"handle": handle, "accepted": True}})
            if args[:2] == ["terminal", "close"]:
                del self.lanes[handle]
                return ok({"close": {"handle": handle}})
        return self.helper([argv[0], *args, "--environment", "desk", "--json"], timeout)


class OrcaRemoteLaneCli(CliCase):
    """`bosun lane open --machine desk` from a box named hub, with desk a paired Orca environment."""

    def setUp(self):
        super().setUp()
        cfg = self.tmp / "config" / "bosun" / "config.toml"
        cfg.write_text('machine = "hub"\n' + cfg.read_text().replace('orchestrator = "headless-shared"',
                                                                       'orchestrator = "orca"'))
        # Programs the lane needs on desk's PATH (the helper's shell gets this process's PATH).
        stubs = self.tmp / "desk-stubs"
        stubs.mkdir()
        for name in ("bosun", "claude", "fakeagent-bin"):
            (stubs / name).write_text("#!/bin/sh\nexit 0\n")
            (stubs / name).chmod(0o755)
        os.environ["PATH"] = f"{stubs}{os.pathsep}{os.environ['PATH']}"
        self.desk_home = self.tmp / "desk" / "home"
        self.orca = PairedOrca(self.desk_home)
        (self.desk_home / REMOTE_CONFIG_PATH).parent.mkdir(parents=True)
        (self.desk_home / REMOTE_CONFIG_PATH).write_text('accept_lanes_from = ["hub"]\n')
        for patcher in (mock.patch.object(orchestrator, "subprocess_runner", self.orca),
                        mock.patch.dict(os.environ, {"ORCA_PROGRAM": "orca-ide"})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.init_project()
        self.wt = self.desk_home / LANE_ROOT / "worktrees/orchard/abc-1"

    def test_open_wait_and_close_a_lane_there(self):
        rc, out, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder", "--machine", "desk")
        self.assertEqual(rc, 0, err)
        lane_id, address, branch = out.split()
        self.assertEqual((lane_id, address), ("abc-1", "desk/term_L1"))
        # The worktree there, on the lane's branch, with its brief; its clone added to Orca there once.
        head = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.wt, capture_output=True,
                              text=True, check=True).stdout.strip()
        self.assertEqual(head, branch)
        self.assertTrue((self.wt / ".bosun/lanes/abc-1/brief.md").is_file())
        self.assertEqual(self.orca.repos, [str(self.desk_home / LANE_ROOT / "clones/orchard")])
        lane = self.orca.lanes["term_L1"]
        self.assertEqual(lane["cwd"], str(self.wt))
        self.assertEqual(len(lane["sent"]), 1, "the task was typed into the lane's terminal there")
        self.assertFalse(any(c[0] == "local" and c[1:3] == ["terminal", "create"] for c in self.orca.calls))
        (rec,) = json.loads(self.ok("lane", "list", "--json"))
        self.assertEqual(rec["machine"], "desk")

        # A second lane there finds the clone known: no second `repo add`.
        self.assertEqual(self.run_cli("lane", "open", "orchard-abc.2", "--role", "builder", "--machine", "desk")[0], 0)
        self.assertEqual(len(self.orca.repos), 1)

        # Its turn ends there: `lane wait` gives lane.reported with the report read there.
        self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[0], 2)  # working: nothing yet
        (self.wt / ".bosun/lanes/abc-1/report.md").write_text("## Result\nstatus: done\nsummary: built it\n")
        lane["state"] = "done"
        rc, out, err = self.run_cli("lane", "wait", "--timeout", "0")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, f"lane.reported abc-1 orchard status=done summary=built it "
                              f"report=desk:{self.wt / '.bosun/lanes/abc-1/report.md'}\n")

        # A message reaches the terminal there; a close stops it and removes the clean worktree there.
        self.ok("lane", "send", "abc-1", "fix round", "--timeout", "0")  # no inbox reader there: typed
        self.assertIn("fix round", lane["sent"][-1])
        self.assertEqual(len(lane["sent"]), 2)
        self.assertIn("workspace removed", self.ok("lane", "close", "abc-1", "--outcome", "abandoned"))
        self.assertNotIn("term_L1", self.orca.lanes)
        self.assertFalse(self.wt.exists())

    def test_a_desk_that_does_not_opt_in_is_refused_before_anything_is_made(self):
        (self.desk_home / REMOTE_CONFIG_PATH).unlink()
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder", "--machine", "desk")
        self.assertEqual(rc, 1)
        self.assertIn("does not accept lanes from hub", err)
        self.assertFalse((self.desk_home / LANE_ROOT / "clones").exists())
        self.assertEqual(self.orca.lanes, {})
