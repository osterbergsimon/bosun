import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "adapters" / "herdr")]

from bosun.errors import PortError
from bosun.model import AgentStatus, LaneHandle, LaunchSpec
from bosun.ports import CAPABILITIES, Orchestrator
from bosun.registry import Registry
from bosun_herdr import HcResult, HerdrOrchestrator

# Shapes captured from real hc output (anonymised).
LS = {"hidden_finished": 0, "terminals": [
    {"address": "t1", "agent": "claude-code", "cwd": "/home/u", "state": "live", "status": "working", "turn": 7, "where": "~ / 1"},
    {"address": "t2", "agent": "sh", "cwd": "/w/a", "name": "lane-a", "parent": "t1", "state": "live", "turn": 0},
]}
GET = {
    "t1": {"address": "t1", "labels": {"herdr.space": "sp1"}, "state": "live", "status": {"app": "claude-code", "state": "working"}, "turn": 7},
    "t2": {"address": "t2", "name": "lane-a", "parent": "t1", "state": "live", "status": None, "turn": 0,
           "labels": {"bosun.lane": "a", "bosun.role": "builder"}},
}


class Fake:
    def __init__(self, ls=LS, get=GET, wait=None):
        self.calls, self.ls, self.get, self.wait = [], ls, get, wait or {"reason": "timeout"}
        self.out = {}
        self.fail = {}  # hc subcommand -> error message

    def __call__(self, argv, timeout=None):
        self.calls.append(list(argv))
        cmd = argv[1]
        if cmd == "ls":
            return HcResult(0, json.dumps(self.ls))
        if cmd == "get":
            return HcResult(0, json.dumps(self.get[argv[-1]]))
        if cmd == "wait" and argv[2] == "--children":
            return HcResult(0, json.dumps(self.wait))
        if cmd == "run":
            return HcResult(0, json.dumps({"address": "t9", "agent": "sh", "name": "x", "state": "live", "turn": 0}))
        if cmd in self.fail:
            return HcResult(1, "", json.dumps({"error": {"message": self.fail[cmd]}}))
        if cmd == "fail":
            return HcResult(3, "", json.dumps({"error": {"message": "no terminal"}}))
        return HcResult(0, "{}")


class HerdrTest(unittest.TestCase):
    def test_port_and_caps(self):
        o = HerdrOrchestrator(Fake())
        self.assertIsInstance(o, Orchestrator)
        self.assertEqual(o.capabilities(), CAPABILITIES)

    def test_register_via_extension(self):
        r = Registry()
        r.load_extension("bosun_herdr", path=ROOT / "adapters" / "herdr")
        self.assertEqual(r.names("Orchestrator"), ["herdr"])

    def test_spawn_plain_sends_task_after_wait(self):
        f = Fake()
        spec = LaunchSpec(("claude", "--model", "x"), Path("/w/a"), "lane-a", env={"A": "1"},
                          labels={"bosun.lane": "a", "bosun.role": "builder"}, machine="vps",
                          task="do it", parent=LaneHandle("coord", "t1"))
        h = HerdrOrchestrator(f).spawn(spec)
        self.assertEqual(h, LaneHandle("a", "t9", "vps"))
        self.assertEqual(f.calls[0], [
            "hc", "run", "--bg", "--json", "--name", "lane-a", "--cwd", "/w/a",
            "--label", "bosun.lane=a", "--label", "bosun.role=builder", "--on", "vps", "--parent", "t1", "--outlive-parent", "--keep",
            "--", "env", "A=1", "claude", "--model", "x"])
        self.assertEqual(f.calls[1], ["hc", "wait", "t9", "--timeout", "60"])
        self.assertEqual(f.calls[2], ["hc", "send", "t9", "do it"])

    def test_spawn_returns_the_handle_when_the_first_message_fails(self):
        for cmd in ("send", "wait"):
            f = Fake()
            f.fail = {cmd: "blocked (permission)"}
            o = HerdrOrchestrator(f)
            spec = LaunchSpec(("claude",), Path("/w/a"), "coord", labels={"bosun.lane": "c"}, task="hello")
            h = o.spawn(spec)  # the terminal exists, so the caller must get its handle to record it
            self.assertEqual(h, LaneHandle("c", "t9"))
            self.assertIn("blocked (permission)", o.undelivered(h))
            self.assertIsNone(o.undelivered(LaneHandle("x", "t1")))

    def test_delivered_first_message_has_no_warning(self):
        o = HerdrOrchestrator(Fake())
        h = o.spawn(LaunchSpec(("claude",), Path("/w/a"), "a", task="hello"))
        self.assertIsNone(o.undelivered(h))

    def test_spawn_template_takes_task_last(self):
        f = Fake()
        spec = LaunchSpec(("x",), Path("/w"), "n", labels={}, template="bosun-builder-deep", task="go")
        h = HerdrOrchestrator(f, keep=False).spawn(spec)
        self.assertEqual(h.lane_id, "n")
        self.assertEqual(f.calls, [["hc", "run", "--bg", "--json", "--name", "n", "--cwd", "/w",
                                    "--label", "bosun.lane=n", "--no-parent", "bosun-builder-deep", "go"]])
        self.assertEqual(len(f.calls), 1)  # a template launch never takes the wait-then-send path
        with self.assertRaisesRegex(PortError, "env"):
            HerdrOrchestrator(f).spawn(LaunchSpec(("x",), Path("/w"), "n", env={"A": "1"}, template="t"))

    def test_top_level_spawn_gets_its_own_space_and_no_parent(self):
        f = Fake()
        spec = LaunchSpec(("claude",), Path("/r"), "orchard-coord",
                          labels={"bosun.project": "orchard", "bosun.role": "coordinator", "bosun.lane": "orchard-coord"})
        HerdrOrchestrator(f, keep=False).spawn(spec)
        cmd = f.calls[0]
        self.assertIn("--no-parent", cmd)
        self.assertNotIn("--parent", cmd)
        self.assertIn("herdr.space=bosun-orchard", cmd)
        self.assertIn("herdr.tab=orchard-coord", cmd)

    def test_send_stop(self):
        f = Fake()
        o = HerdrOrchestrator(f)
        o.send(LaneHandle("a", "t2"), "hi")
        o.stop(LaneHandle("a", "t2"))
        self.assertEqual(f.calls, [["hc", "send", "t2", "hi"], ["hc", "kill", "t2"]])

    def test_error_becomes_port_error(self):
        o = HerdrOrchestrator(lambda argv, timeout=None: HcResult(3, "", json.dumps({"error": {"message": "no terminal"}})))
        with self.assertRaisesRegex(PortError, "no terminal"):
            o.send(LaneHandle("a", "t2"), "x")

    def test_list_filters_bosun_labels(self):
        got = HerdrOrchestrator(Fake()).list()
        self.assertEqual(len(got), 1)
        s = got[0]
        self.assertEqual((s.handle.lane_id, s.handle.address, s.parent), ("a", "t2", "t1"))
        self.assertEqual(s.status, AgentStatus.WORKING)
        self.assertEqual(s.labels["bosun.role"], "builder")

    def _with_status(self, status, state="live", turn=1):
        ls = json.loads(json.dumps(LS))
        ls["terminals"][1].update(state=state, turn=turn)
        if status:
            ls["terminals"][1]["status"] = status
        return ls

    def test_events(self):
        cases = [
            ("blocked", "live", 0, "lane.asked"),
            ("error", "live", 0, "lane.stuck"),
            ("done", "live", 1, "lane.reported"),
            ("idle", "live", 1, "lane.reported"),
            (None, "finished", 0, "lane.exited"),
        ]
        for status, state, turn, kind in cases:
            with self.subTest(kind=kind, status=status):
                f = Fake()
                o = HerdrOrchestrator(f)
                o.list(); o._diff(o._snapshot(all_=True))  # prime
                f.ls = self._with_status(status, state, turn)
                f.wait = {"reason": "children", "children": []}
                ev = o.next_event(5)
                self.assertEqual((ev.kind, ev.lane_id), (kind, "a"))
                self.assertIn(["hc", "wait", "--children", "any", "--json", "--timeout", "5"], f.calls)

    def test_timeout_and_no_change_give_none(self):
        f = Fake()
        o = HerdrOrchestrator(f)
        o._diff(o._snapshot(all_=True))
        self.assertIsNone(o.next_event(1))  # reason timeout
        f.wait = {"reason": "children"}
        self.assertIsNone(o.next_event(1))  # woke, but nothing changed for lanes

    def test_removed_lane_is_exited(self):
        f = Fake()
        o = HerdrOrchestrator(f)
        o._diff(o._snapshot(all_=True))
        f.ls = {"terminals": [LS["terminals"][0]]}
        f.wait = {"reason": "children"}
        self.assertEqual(o.next_event(1).kind, "lane.exited")

    def test_install_persona(self):
        with tempfile.TemporaryDirectory() as d:
            name = HerdrOrchestrator(Fake(), templates_dir=d).install_persona(
                "builder", "deep", "You build.\n", ["claude", "--model", "opus", "--flag", "a b"])
            self.assertEqual(name, "bosun-builder-deep")
            text = (Path(d) / "bosun-builder-deep.md").read_text()
            self.assertTrue(text.startswith("---\nname: bosun-builder-deep\n"))
            # hc reads a frontmatter value literally: no quotes around it (bosun-hka.13).
            self.assertIn("\ncommand: claude --model opus --flag 'a b'\n", text)
            self.assertIn("\ndescription: bosun builder (deep tier)\n", text)
            with self.assertRaises(PortError):
                HerdrOrchestrator(Fake(), templates_dir=d).install_persona("builder", "deep", "x", ["a\nb"])
            self.assertTrue(text.endswith("---\n\nYou build.\n"))


@unittest.skipUnless(os.environ.get("BOSUN_HERDR_IT") == "1", "set BOSUN_HERDR_IT=1 (needs a running hc core)")
class HerdrIntegration(unittest.TestCase):
    def test_spawn_list_stop(self):
        o = HerdrOrchestrator()
        h = o.spawn(LaunchSpec(("sh", "-c", "sleep 1"), Path("/tmp"), "bosun-it-test",
                               labels={"bosun.lane": "it-test"}))
        try:
            self.assertIn(h.address, [s.handle.address for s in o.list()])
        finally:
            o.stop(h)


if __name__ == "__main__":
    unittest.main()
