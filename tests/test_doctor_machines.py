"""`bosun doctor`'s lines for the machines lanes can be placed on. Fakes only: no real Orca or hc is run."""

import json
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "adapters" / "orca")]

from unittest import mock

from bosun.cli import doctor
from bosun.config import Config
from bosun.errors import PortError
from bosun.model import CommandResult
from bosun.ports import REMOTE, REMOTE_REPORT
from bosun_orca import OrcaOrchestrator, OrcaResult


def answer(result):
    return OrcaResult(0, json.dumps({"ok": True, "result": result}))


class FakeOrchestrator:
    """Machines by name: the text of their bosun config (None: no file), the programs missing there, or
    `down` (PortError), or `hang` (never answers)."""

    def __init__(self, config=None, missing="", down=(), hang=(), versions=None):
        self.config, self.missing, self.down, self.hang = config or {}, missing, set(down), set(hang)
        self.versions, self.release = versions or {}, threading.Event()

    def capabilities(self):
        return frozenset({REMOTE, REMOTE_REPORT})

    def machines(self):
        return ["desk", "box"]

    def _reach(self, machine):
        if machine in self.hang:
            self.release.wait(5)
        if machine in self.down:
            raise PortError(f"{machine} timed out")

    def machine_status(self, machine):
        self._reach(machine)
        v = self.versions.get(machine, "1.0")
        return f"orca {v}", (None if v == "1.0" else "its Orca is older")

    def read_file(self, machine, path):
        self._reach(machine)
        return self.config.get(machine)

    def run_command(self, machine, argv, timeout=60.0):
        self._reach(machine)
        return CommandResult(0, self.missing, "")


class Reg:
    def __init__(self, factory):
        self._f = factory

    def names(self, port):
        return ["fake"]

    def factory(self, port, name):
        return self._f


class MachineLinesTest(unittest.TestCase):
    def lines(self, orch, home="hub", timeout=5.0):
        cfg = Config(orchestrator="fake", machine=home)
        with mock.patch.object(doctor, "build_orchestrator", return_value=orch):
            return doctor.machine_lines(Reg(type(orch)), cfg, {}, timeout)

    def test_a_machine_that_answers_and_opted_in_is_listed_with_its_version(self):
        orch = FakeOrchestrator({m: 'accept_lanes_from = ["hub"]\n' for m in ("desk", "box")})
        out = self.lines(orch)
        self.assertEqual(out[0], "machines to place lanes on: desk, box")
        self.assertEqual(out[1], "  desk: orca 1.0; accepts lanes from hub; programs on PATH: bosun, git")
        self.assertEqual(len(out), 3)

    def test_a_machine_that_did_not_opt_in_is_a_warning(self):
        out = self.lines(FakeOrchestrator({"desk": 'accept_lanes_from = ["hub"]\n'}))
        self.assertIn("accepts lanes from hub", out[1])
        self.assertIn("box: orca 1.0; warning: it does not accept lanes from hub", out[2])

    def test_a_missing_program_and_a_version_gap_are_warnings(self):
        cfg = {m: 'accept_lanes_from = ["hub"]\n' for m in ("desk", "box")}
        self.assertIn("warning: not on its PATH there: bosun", self.lines(FakeOrchestrator(cfg, missing="bosun\n"))[1])
        out = self.lines(FakeOrchestrator(cfg, versions={"desk": "0.9"}))
        self.assertIn("desk: orca 0.9; warning: its Orca is older", out[1])

    def test_a_machine_that_is_down_is_a_warning_and_the_others_are_still_asked(self):
        cfg = {m: 'accept_lanes_from = ["hub"]\n' for m in ("desk", "box")}
        out = self.lines(FakeOrchestrator(cfg, down=["desk"]))
        self.assertEqual(out[1], "  desk: warning: does not answer: desk timed out")
        self.assertIn("box: orca 1.0; accepts", out[2])

    def test_a_machine_that_hangs_is_a_warning_after_the_timeout_not_a_hang(self):
        orch = FakeOrchestrator(hang=["desk"])
        self.addCleanup(orch.release.set)
        out = self.lines(orch, timeout=0.2)
        self.assertEqual(out[1], "  desk: warning: no answer within 0.2 s")
        self.assertEqual(len(out), 3)

    def test_machines_are_asked_at_once_so_two_hanging_ones_cost_one_timeout(self):
        orch = FakeOrchestrator(hang=["desk", "box"])
        self.addCleanup(orch.release.set)
        start = time.monotonic()
        out = self.lines(orch, timeout=0.5)
        self.assertLess(time.monotonic() - start, 0.9)  # one timeout, not two
        self.assertEqual(out[1:], ["  desk: warning: no answer within 0.5 s", "  box: warning: no answer within 0.5 s"])

    def test_every_machine_is_asked_by_its_own_orchestrator(self):
        built = []
        orch = FakeOrchestrator({m: 'accept_lanes_from = ["hub"]\n' for m in ("desk", "box")})
        with mock.patch.object(doctor, "build_orchestrator", side_effect=lambda *a: built.append(1) or orch):
            doctor.machine_lines(Reg(FakeOrchestrator), Config(orchestrator="fake", machine="hub"), {}, 5.0)
        self.assertEqual(len(built), 3)  # one to list, one per machine

    def test_an_orchestrator_without_machines_prints_nothing(self):
        class Plain:
            pass
        self.assertEqual(doctor.machine_lines(Reg(Plain), Config(orchestrator="fake"), {}), [])

    def test_a_listing_that_fails_is_one_line(self):
        class Broken(FakeOrchestrator):
            def machines(self):
                raise PortError("orca: environment list timed out")
        self.assertEqual(self.lines(Broken()), ["machines: cannot list them: orca: environment list timed out"])


class OrcaMachinesTest(unittest.TestCase):
    def orca(self, runner, environment=""):
        return OrcaOrchestrator(runner, sleep=lambda s: None, environment=environment)

    def test_machines_are_the_saved_environments_but_not_its_own(self):
        seen = []

        def runner(argv, timeout):
            seen.append(argv)
            return answer({"environments": [{"name": "desk"}, {"name": "box"}, {"name": "local"}, {"id": "x"}]})

        self.assertEqual(self.orca(runner, "box").machines(), ["desk"])
        self.assertEqual(seen, [["orca-ide", "environment", "list", "--json"]])

    def test_a_listing_orca_does_not_give_is_a_port_error(self):
        for res in (OrcaResult(1, "no json"), answer({}), answer({"environments": "x"})):
            with self.subTest(res=res):
                with self.assertRaises(PortError):
                    self.orca(lambda argv, timeout: res).machines()

    def test_status_shows_the_version_and_warns_on_a_gap(self):
        def runner(argv, timeout):
            env = argv[argv.index("--environment") + 1]
            return answer({"appVersion": {"local": "1.4", "desk": "1.3", "box": "1.4"}[env]})

        orca = self.orca(runner)
        self.assertEqual(orca.machine_status("box"), ("orca 1.4", None))
        shown, warning = orca.machine_status("desk")
        self.assertEqual(shown, "orca 1.3")
        self.assertIn("1.3", warning)

    def test_status_of_a_machine_that_does_not_answer_raises(self):
        def runner(argv, timeout):
            raise PortError("orca: `orca-ide status` timed out")
        with self.assertRaises(PortError):
            self.orca(runner).machine_status("desk")


if __name__ == "__main__":
    unittest.main()
