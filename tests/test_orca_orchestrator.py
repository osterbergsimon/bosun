"""The Orca adapter. No test here runs the real `orca-ide`: a fake runner, or a stub in a temp dir on PATH."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "adapters" / "orca")]

from bosun import cli
from bosun.errors import PortError
from bosun.model import AgentStatus, LaneHandle, LaunchSpec
from bosun.ports import Orchestrator
from bosun.registry import Registry
from bosun_orca import OrcaOrchestrator, OrcaResult, register, subprocess_runner
from bosun_orca import orchestrator as module

REAL_RUN = subprocess.run
LOCAL = ["--environment", "local", "--json"]  # ends every call: this machine's own Orca


def guarded_run(argv, *args, **kwargs):
    """subprocess.run for the adapter in tests: an `orca-ide` outside the temp dir is never started."""
    found = shutil.which(argv[0])
    if found is not None and not Path(found).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise AssertionError(f"a test would run the real {argv[0]}: {found}")
    return REAL_RUN(argv, *args, **kwargs)


def terminal(n, connected=True, **extra):
    """A `terminal list` row, shaped as Orca 1.4.308 gives it."""
    return {"handle": f"term_{n}", "ptyId": f"pty-{n}", "orphaned": False, "worktreeId": "repo::/w/orchard",
            "worktreePath": "/w/orchard", "branch": "main", "tabId": f"tab-{n}", "leafId": f"leaf-{n}",
            "title": "demo", "connected": connected, "writable": connected, "lastOutputAt": 1,
            "preview": "", **extra}


def agent(n, state):
    """An `agent list` row, shaped as Orca 1.4.308 gives it."""
    return {"orcaSessionId": f"session-{n}", "kind": "terminal", "agent": "claude", "state": state,
            "worktreeId": "repo::/w/orchard", "workspace": "orchard", "paneKey": f"tab-{n}:leaf-{n}",
            "title": "demo", "lastAssistantMessage": None, "updatedAt": 1}


def ok(result):
    return OrcaResult(0, json.dumps({"id": "1", "ok": True, "result": result, "_meta": {"runtimeId": "r"}}))


def failed(code, message="no"):
    return OrcaResult(1, json.dumps({"id": "1", "ok": False, "error": {"code": code, "message": message}}))


class Fake:
    def __init__(self, terminals=(), agents=(), close=None, truncated=(False, False)):
        self.calls = []
        self.answers = {
            ("terminal", "list"): ok({"terminals": list(terminals), "totalCount": len(terminals),
                                      "truncated": truncated[0]}),
            ("agent", "list"): ok({"agents": list(agents), "truncated": truncated[1]}),
            ("terminal", "close"): close or ok({"close": {"handle": "term_1", "ptyKilled": True}}),
        }

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        return self.answers[(argv[1], argv[2])]


def statuses(fake):
    return {s.handle.address: s.status for s in OrcaOrchestrator(fake).list()}


class Guarded(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(module.subprocess, "run", guarded_run)
        patch.start()
        self.addCleanup(patch.stop)


class PortTest(Guarded):
    def test_port_capabilities_and_registration(self):
        reg = Registry()
        register(reg)
        self.assertIs(reg.factory("Orchestrator", "orca"), OrcaOrchestrator)
        self.assertIn("orca", cli.adapter_registry().names("Orchestrator"))
        o = OrcaOrchestrator(Fake())
        self.assertIsInstance(o, Orchestrator)
        self.assertEqual(o.capabilities(), frozenset())
        self.assertIsNone(o.install_persona("builder", "standard", "text", ["claude"]))

    def test_requires_orca_ide_never_the_screen_reader(self):
        self.assertEqual(OrcaOrchestrator.requires(), ["orca-ide"])
        reg = Registry()
        register(reg)

    def test_never_the_default_until_it_can_run_a_lane(self):
        reg = Registry()
        register(reg)
        with mock.patch.object(cli.shutil, "which", return_value="/bin/x"):
            self.assertEqual(cli.default_orchestrator(reg), "")
        with mock.patch.object(cli.shutil, "which", side_effect=lambda p: "/bin/x" if p == "orca-ide" else None):
            self.assertEqual(cli.default_orchestrator(cli.adapter_registry()), "")

    def test_herdr_stays_the_default_where_both_are_installed(self):
        with mock.patch.object(cli.shutil, "which", return_value="/bin/x"):
            self.assertEqual(cli.default_orchestrator(cli.adapter_registry()), "herdr")

    def test_what_is_not_built_raises(self):
        fake = Fake()
        o = OrcaOrchestrator(fake)
        spec = LaunchSpec(argv=("claude",), cwd=Path("/w/orchard"), name="demo")
        for call, issue in ((lambda: o.spawn(spec), "ero.13"),
                            (lambda: o.send(LaneHandle("a", "term_1"), "hi"), "ero.13"),
                            (lambda: o.next_event(1), "ero.14")):
            with self.assertRaisesRegex(PortError, f"not built yet.*{issue}"):
                call()
        self.assertEqual(fake.calls, [])


class ListTest(Guarded):
    def test_commands(self):
        fake = Fake()
        self.assertEqual(statuses(fake), {})
        self.assertEqual(fake.calls, [["orca-ide", "terminal", "list", "--limit", "10000", *LOCAL],
                                      ["orca-ide", "agent", "list", *LOCAL]])

    def test_status_of_each_terminal(self):
        terminals = [terminal(n) for n in range(1, 7)]
        terminals += [terminal(7, connected=False, exitCause={"kind": "exit"}),
                      terminal(8, connected=False), terminal(9, connected=False)]
        agents = [agent(1, "working"), agent(2, "blocked"), agent(3, "waiting"), agent(4, "done"),
                  agent(5, "pondering"), agent(7, "working"), agent(9, "done")]
        chat = {**agent(6, "working"), "kind": "chat", "paneKey": "chat:x"}
        self.assertEqual(statuses(Fake(terminals, [*agents, chat])), {
            "term_1": AgentStatus.WORKING, "term_2": AgentStatus.BLOCKED, "term_3": AgentStatus.BLOCKED,
            "term_4": AgentStatus.DONE, "term_5": AgentStatus.UNKNOWN, "term_6": AgentStatus.IDLE,
            "term_7": AgentStatus.EXITED, "term_8": AgentStatus.UNKNOWN, "term_9": AgentStatus.DONE})

    def test_no_labels_parent_or_lane_id(self):
        (got,) = OrcaOrchestrator(Fake([terminal(1)])).list()
        self.assertEqual((got.handle, got.labels, got.parent), (LaneHandle("", "term_1"), {}, None))

    def test_cut_agent_list_makes_an_unmatched_terminal_unknown(self):
        fake = Fake([terminal(1), terminal(2)], [agent(1, "working")], truncated=(False, True))
        self.assertEqual(statuses(fake), {"term_1": AgentStatus.WORKING, "term_2": AgentStatus.UNKNOWN})

    def test_cut_terminal_list_is_an_error(self):
        with self.assertRaisesRegex(PortError, "only part"):
            statuses(Fake([terminal(1)], truncated=(True, False)))

    def test_unexpected_shape_is_an_error(self):
        for result in ({}, {"terminals": None}, {"terminals": ["term_1"]}):
            with self.assertRaisesRegex(PortError, "no 'terminals' list"):
                OrcaOrchestrator(lambda argv, timeout, r=result: ok(r)).list()


class StopTest(Guarded):
    def test_closes_the_tab(self):
        fake = Fake()
        OrcaOrchestrator(fake).stop(LaneHandle("a", "term_1"))
        self.assertEqual(fake.calls,
                         [["orca-ide", "terminal", "close", "--terminal", "term_1", "--tab", *LOCAL]])

    def test_a_terminal_already_gone_is_stopped(self):
        for code in ("terminal_not_found", "terminal_gone"):
            OrcaOrchestrator(Fake(close=failed(code))).stop(LaneHandle("a", "term_1"))

    def test_other_failures_raise(self):
        for code in ("terminal_handle_stale", "terminal_stop_live", "terminal_tab_pinned", "runtime_unavailable"):
            with self.assertRaisesRegex(PortError, f"{code}: why"):
                OrcaOrchestrator(Fake(close=failed(code, "why"))).stop(LaneHandle("a", "term_1"))


class RunTest(Guarded):
    def test_bad_answers_are_port_errors(self):
        for res, says in ((OrcaResult(1, "", "boom"), "no JSON.*boom"), (OrcaResult(0, "[1]"), "no JSON"),
                          (OrcaResult(0, '{"ok": true}'), "no result"), (OrcaResult(1, '{"ok": false}'), "exit 1"),
                          (OrcaResult(1, '{"ok": true, "result": {}}'), "exited 1")):
            with self.assertRaisesRegex(PortError, says):
                OrcaOrchestrator(lambda argv, timeout, r=res: r)._run(["terminal", "list"])


class SubprocessTest(Guarded):
    """The default runner, against a stub `orca-ide` that is all PATH holds."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name)
        patch = mock.patch.dict(os.environ, {"PATH": str(self.bin)})
        patch.start()
        self.addCleanup(patch.stop)

    def stub(self, body):
        path = self.bin / "orca-ide"
        path.write_text(f"#!{sys.executable}\n{body}\n")
        path.chmod(0o755)

    def test_list_through_the_stub(self):
        answers = {"terminal": ok({"terminals": [terminal(1)], "truncated": False}).stdout,
                   "agent": ok({"agents": [agent(1, "done")], "truncated": False}).stdout}
        self.stub(f"import sys\nprint({answers!r}[sys.argv[1]])")
        self.assertEqual([s.status for s in OrcaOrchestrator().list()], [AgentStatus.DONE])

    def test_missing_program(self):
        with self.assertRaisesRegex(PortError, "not found on PATH"):
            OrcaOrchestrator().list()

    def test_timeout(self):
        self.stub("import time\ntime.sleep(30)")
        with self.assertRaisesRegex(PortError, "timed out"):
            subprocess_runner(["orca-ide", "terminal", "list"], 0.2)

    def test_the_guard_fails_a_test_that_would_run_the_real_program(self):
        outside = str(Path(sys.executable).resolve())  # any program outside the temp dir
        with mock.patch.object(shutil, "which", return_value=outside):
            with self.assertRaisesRegex(AssertionError, "would run the real orca-ide"):
                OrcaOrchestrator().list()


if __name__ == "__main__":
    unittest.main()
