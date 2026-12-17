import contextlib
import fcntl
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "adapters" / "herdr")]

from bosun.errors import PortError
from bosun.model import AgentStatus, LaneHandle, LaunchSpec
from bosun.ports import CAPABILITIES, Orchestrator
from bosun.registry import Registry
from bosun_herdr import HcResult, HerdrOrchestrator
from bosun_herdr.orchestrator import LOCK_TIMEOUT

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
        ls, get = json.loads(json.dumps(ls)), json.loads(json.dumps(get))  # kill and rm change them
        self.calls, self.ls, self.get, self.wait = [], ls, get, wait or {"reason": "timeout"}
        self.out = {}
        self.fail = {}  # hc subcommand -> error message
        self.during_wait = None  # a listing that takes effect while `hc wait --children` runs

        self.inputs = {}  # call index -> what was piped in
        self.files = {}  # (machine, path) -> text for `hc file read --on`; a missing one is not_found
        self.read_error = None  # (exit, kind) every `hc file read` fails with

    def __call__(self, argv, timeout=None, input=None):
        if input is not None:
            self.inputs[len(self.calls)] = input
        self.calls.append(list(argv))
        cmd = argv[1]
        if cmd == "ls":
            return HcResult(0, json.dumps(self.ls))
        if cmd == "get":
            if argv[-1] not in self.get:
                return HcResult(3, "", json.dumps({"error": {"kind": "not_found", "message": "no terminal"}}))
            return HcResult(0, json.dumps(self.get[argv[-1]]))
        if cmd in ("kill", "rm") and cmd not in self.fail:
            address = argv[-1]
            for t in [*self.ls.get("terminals", []), self.get.get(address, {})]:
                if t.get("address") == address:
                    t["state"] = "finished"
            if cmd == "rm":
                self.ls["terminals"] = [t for t in self.ls["terminals"] if t["address"] != address]
                self.get.pop(address, None)
        if cmd == "wait" and argv[2] == "--children":
            if self.during_wait is not None:
                self.ls, self.during_wait = self.during_wait, None
            return HcResult(0, json.dumps(self.wait))
        if cmd == "run":
            return HcResult(0, json.dumps({"address": "t9", "agent": "sh", "name": "x", "state": "live", "turn": 0}))
        if cmd in self.fail:
            return HcResult(1, "", json.dumps({"error": {"message": self.fail[cmd]}}))
        if cmd == "fail":
            return HcResult(3, "", json.dumps({"error": {"message": "no terminal"}}))
        if cmd == "file" and argv[2] == "read":
            machine, path = argv[argv.index("--on") + 1], argv[-1]
            if self.read_error is not None:
                code, kind = self.read_error
                return HcResult(code, "", json.dumps({"error": {"kind": kind, "message": f"{kind} on {machine}"}}))
            if (machine, path) not in self.files:
                return HcResult(3, "", json.dumps({"error": {"kind": "not_found", "message": f"no file {path}"}}))
            text = self.files[(machine, path)]
            n = len(text.splitlines())  # as hc counts: a last line needs no newline
            return HcResult(0, json.dumps({"first": 1, "last": n, "lines": n, "text": text}))
        return HcResult(0, "{}")


class HerdrTest(unittest.TestCase):
    def test_machines_are_the_ones_hc_lists(self):
        fake = Fake(ls={"terminals": [], "machines": [{"name": "box1", "state": "connected"}, {"state": "x"}]})
        self.assertEqual(HerdrOrchestrator(fake).machines(), ["box1"])
        self.assertEqual(fake.calls, [["hc", "ls", "--json"]])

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
                          labels={"bosun.lane": "a", "bosun.role": "builder"},
                          task="do it", parent=LaneHandle("coord", "t1"))
        h = HerdrOrchestrator(f).spawn(spec)
        self.assertEqual(h, LaneHandle("a", "t9"))
        self.assertEqual(f.calls[0], [
            "hc", "run", "--bg", "--json", "--name", "lane-a", "--cwd", "/w/a",
            "--label", "bosun.lane=a", "--label", "bosun.role=builder", "--parent", "t1", "--outlive-parent", "--no-notify", "--keep",
            "--", "env", "A=1", "claude", "--model", "x"])
        self.assertEqual(f.calls[1], ["hc", "wait", "t9", "--timeout", "60"])
        self.assertEqual(f.calls[2][:3], ["hc", "send", "t9"])
        self.assertTrue(f.calls[2][3].startswith("do it\n\n"))
        self.assertIn("Never run `hc send t1`", f.calls[2][3])

    def test_remote_spawn_from_the_parents_terminal_leaves_the_parent_to_hc(self):
        # hc resolves --parent on the --on machine: a bare "t1" there is a stranger's terminal (bosun-t7h.4).
        f = Fake()
        spec = LaunchSpec(("claude",), Path("/w/a"), "lane-a", labels={"bosun.lane": "a"}, machine="vps",
                          task="do it", parent=LaneHandle("coord", "t1"))
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1"}):
            h = HerdrOrchestrator(f).spawn(spec)
        self.assertEqual(h, LaneHandle("a", "t9", "vps"))
        self.assertEqual(f.calls[0], [
            "hc", "run", "--bg", "--json", "--name", "lane-a", "--cwd", "/w/a", "--label", "bosun.lane=a",
            "--on", "vps", "--outlive-parent", "--no-notify", "--keep", "--", "claude"])
        self.assertIn("Never run `hc send t1`", f.calls[2][3])

    def test_remote_spawn_with_any_other_parent_is_refused(self):
        spec = LaunchSpec(("claude",), Path("/w/a"), "lane-a", machine="vps", task="do it",
                          parent=LaneHandle("coord", "t1"))
        for caller in ({}, {"HC_TERMINAL_ID": "t2"}):
            f = Fake()
            env = {k: v for k, v in os.environ.items() if k != "HC_TERMINAL_ID"} | caller
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(PortError, "parent t1.*looks? the parent up on vps"):
                    HerdrOrchestrator(f).spawn(spec)
            self.assertEqual(f.calls, [])  # nothing started

    def test_remote_spawn_without_a_parent_is_refused(self):
        f = Fake()
        with self.assertRaisesRegex(PortError, "cannot start a lane on vps with no parent"):
            HerdrOrchestrator(f, keep=False).spawn(LaunchSpec(("sh",), Path("/w"), "n", machine="vps"))
        self.assertEqual(f.calls, [])  # nothing started

    @mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1"})
    def test_remote_template_launch_copies_the_template_there_first(self):
        with tempfile.TemporaryDirectory() as d:
            f = Fake()
            o = HerdrOrchestrator(f, templates_dir=d, keep=False)
            name = o.install_persona("builder", "deep", "You build.", ["claude", "--model", "opus"])
            f.calls.clear()
            o.spawn(LaunchSpec(("x",), Path("/w"), "n", machine="vps", template=name, task="go",
                               parent=LaneHandle("coord", "t1")))
            self.assertEqual(f.calls[0], ["hc", "file", "write", "--on", "vps",
                                          f".config/herdr-core/templates/{name}.md"])
            self.assertEqual(f.inputs[0], (Path(d) / f"{name}.md").read_text())
            self.assertEqual(f.calls[1][:2], ["hc", "run"])
            self.assertEqual(f.calls[1][-2], name)
            self.assertTrue(f.calls[1][-1].startswith("go\n\n"))

    @mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1"})
    def test_remote_template_launch_is_refused_when_the_template_cannot_get_there(self):
        name = "bosun-builder-standard"
        with tempfile.TemporaryDirectory() as d:
            f = Fake()
            with self.assertRaisesRegex(PortError, f"template {name} is not in .*cannot be copied to vps"):
                HerdrOrchestrator(f, templates_dir=d).spawn(
                    LaunchSpec(("x",), Path("/w"), "n", machine="vps", template=name, task="go",
                               parent=LaneHandle("coord", "t1")))
            self.assertEqual(f.calls, [])
            (Path(d) / f"{name}.md").write_text(f"---\nname: {name}\n---\n")
            f.fail = {"file": 'unknown machine "vps"'}
            # hc's JSON error is reduced to its message, as for every other hc failure
            with self.assertRaisesRegex(PortError, f'^herdr: could not copy template {name} to vps: unknown machine "vps"$'):
                HerdrOrchestrator(f, templates_dir=d).spawn(
                    LaunchSpec(("x",), Path("/w"), "n", machine="vps", template=name, task="go",
                               parent=LaneHandle("coord", "t1")))
            self.assertEqual([c[1] for c in f.calls], ["file"])  # never started

    @mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1"})
    def test_remote_launch_of_a_template_bosun_did_not_write_is_not_copied(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "mine.md").write_text("owner's own\n")
            f = Fake()
            HerdrOrchestrator(f, templates_dir=d, keep=False).spawn(
                LaunchSpec(("x",), Path("/w"), "n", machine="vps", template="mine", task="go",
                           parent=LaneHandle("coord", "t1")))
            self.assertEqual([c[1] for c in f.calls[:1]], ["run"])  # no `hc file write`
            self.assertEqual(f.calls[0][-2], "mine")
            self.assertTrue(f.calls[0][-1].startswith("go\n\n"))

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

    @mock.patch.dict(os.environ, {}, clear=True)
    def test_a_program_hc_cannot_see_ready_gets_its_first_message_in_argv(self):
        """hc sends a first message once the program reports a status; one that names a prompt flag never
        does, so persona and task are in its argv and hc is asked neither to wait nor to send."""
        with tempfile.TemporaryDirectory() as tmp:
            f = Fake()
            o = HerdrOrchestrator(f, templates_dir=tmp)
            name = o.install_persona("builder", "standard", "# Builder\nReport as the template says.\n", ["x"])
            del f.calls[:]
            h = o.spawn(LaunchSpec(("x", "mini"), Path("/w"), "n", template=name, task="Read b.md.",
                                   parent=LaneHandle("coord", "t1"), env={"A": "1"},
                                   labels={"bosun.prompt_flag": "--prompt"}))
            self.assertEqual([c[1] for c in f.calls], ["run"])
            cmd = f.calls[0]
            argv = cmd[cmd.index("--") + 1:]
            self.assertEqual(argv[:-1], ["env", "A=1", "x", "mini", "--prompt"])
            self.assertTrue(argv[-1].startswith("# Builder\nReport as the template says.\n\nRead b.md.\n\n"),
                            argv[-1])
            self.assertIn("Never run `hc send t1`", argv[-1])
            self.assertNotIn("description:", argv[-1])  # the template's frontmatter is hc's, not the agent's
            self.assertNotIn(name, cmd)
            self.assertFalse([a for a in cmd if "prompt_flag" in a])
            self.assertIsNone(o.undelivered(h))

    def test_a_prompt_flag_without_a_template_carries_the_task_and_nothing_without_one(self):
        labels = {"bosun.prompt_flag": "--prompt", "bosun.role": "coordinator"}
        for task, tail in (("go", ["x", "--prompt", "go"]), (None, ["x"])):
            f = Fake()
            HerdrOrchestrator(f).spawn(LaunchSpec(("x",), Path("/w"), "n", task=task, labels=labels))
            self.assertEqual([c[1] for c in f.calls], ["run"])
            self.assertEqual(f.calls[0][f.calls[0].index("--") + 1:], tail)

    @mock.patch.dict(os.environ, {}, clear=True)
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

    def test_template_lane_with_a_parent_is_told_not_to_hc_send_it(self):
        for task in ("go", ""):
            f = Fake()
            HerdrOrchestrator(f).spawn(LaunchSpec(("x",), Path("/w"), "n", template="bosun-builder-deep",
                                                  task=task, parent=LaneHandle("coord", "t1")))
            cmd = f.calls[0]
            at = cmd.index("bosun-builder-deep")
            self.assertEqual(len(cmd), at + 2)
            self.assertTrue(cmd[at + 1].startswith(task))
            self.assertIn("Never run `hc send t1`", cmd[at + 1])
            self.assertIn("end your turn", cmd[at + 1])

    def test_parentless_lane_from_an_hc_terminal_is_told_not_to_hc_send_the_caller(self):
        spec = LaunchSpec(("x",), Path("/w"), "n", template="bosun-builder-deep", task="go")
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t9"}):
            f = Fake()
            HerdrOrchestrator(f).spawn(spec)
            cmd = f.calls[0]
            self.assertIn("--no-parent", cmd)
            self.assertIn("Never run `hc send t9`", cmd[-1])
            f = Fake()  # a coordinator is top-level on purpose: nothing to forbid
            HerdrOrchestrator(f).spawn(LaunchSpec(("x",), Path("/w"), "n", template="bosun-coordinator-deep",
                                                  task="go", labels={"bosun.role": "coordinator"}))
            self.assertEqual(f.calls[0][-1], "go")
        env = {k: v for k, v in os.environ.items() if k != "HC_TERMINAL_ID"}
        with mock.patch.dict(os.environ, env, clear=True):  # no caller terminal: nobody to name
            f = Fake()
            HerdrOrchestrator(f).spawn(spec)
            self.assertEqual(f.calls[0][-1], "go")

    def test_plain_lane_with_a_parent_and_no_task_is_sent_nothing(self):
        f = Fake()
        HerdrOrchestrator(f).spawn(LaunchSpec(("sh",), Path("/w"), "n", parent=LaneHandle("coord", "t1")))
        self.assertEqual([c[1] for c in f.calls], ["run"])

    def test_top_level_spawn_gets_its_own_space_and_no_parent(self):
        f = Fake()
        spec = LaunchSpec(("claude",), Path("/r"), "orchard-coord",
                          labels={"bosun.project": "orchard", "bosun.role": "coordinator", "bosun.lane": "orchard-coord"})
        HerdrOrchestrator(f, keep=False).spawn(spec)
        cmd = f.calls[0]
        self.assertIn("--no-parent", cmd)
        self.assertNotIn("--parent", cmd)
        self.assertNotIn("--no-notify", cmd)
        self.assertIn("herdr.space=bosun-orchard", cmd)
        self.assertIn("herdr.tab=orchard.orchard-coord", cmd)

    def test_send_stop(self):
        f = Fake()
        o = HerdrOrchestrator(f)
        o.send(LaneHandle("a", "t2"), "hi")
        o.stop(LaneHandle("a", "t2"))
        self.assertEqual(f.calls, [["hc", "send", "t2", "hi"], ["hc", "get", "--json", "t2"],
                                   ["hc", "kill", "t2"], ["hc", "get", "--json", "t2"], ["hc", "rm", "t2"]])

    def test_stop_of_a_finished_or_gone_terminal_does_not_kill_it(self):
        for state, calls in (("finished", ["get", "rm"]), (None, ["get"])):  # None: the terminal is gone
            with self.subTest(state):
                f = Fake()
                if state:
                    f.get["t2"]["state"] = state
                else:
                    del f.get["t2"]
                HerdrOrchestrator(f).stop(LaneHandle("a", "t2"))
                self.assertEqual([c[1] for c in f.calls], calls)

    def test_stop_waits_for_the_killed_terminal_to_finish_before_rm(self):
        f = Fake()

        def slow(argv, timeout=None):  # kill returns before the program has ended
            if argv[1] == "kill":
                f.calls.append(list(argv))
                return HcResult(0, "{}")
            if argv[1] == "get" and [c[1] for c in f.calls].count("get") == 2:
                f.get["t2"]["state"] = "finished"  # ends by the second look after the kill
            return f(argv, timeout)
        with mock.patch("bosun_herdr.orchestrator.time.sleep"):
            HerdrOrchestrator(slow).stop(LaneHandle("a", "t2"))
        self.assertEqual([c[1] for c in f.calls], ["get", "kill", "get", "get", "rm"])

    def test_stop_never_removes_what_is_not_this_lane(self):
        cases = {
            "no bosun label": {"herdr.space": "sp1"},
            "another lane": {"bosun.lane": "b", "bosun.role": "builder"},
            "a coordinator": {"bosun.lane": "a", "bosun.role": "coordinator"},
        }
        for why, labels in cases.items():
            with self.subTest(why):
                f = Fake()
                f.get["t2"]["labels"] = labels
                HerdrOrchestrator(f).stop(LaneHandle("a", "t2"))
                self.assertEqual([c[1] for c in f.calls], ["get", "kill"])
        with self.subTest("the caller's own terminal"), mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t2"}):
            f = Fake()
            HerdrOrchestrator(f).stop(LaneHandle("a", "t2"))
            self.assertEqual([c[1] for c in f.calls], ["get", "kill"])

    def test_stop_raises_when_hc_cannot_say(self):
        o = HerdrOrchestrator(lambda argv, timeout=None: HcResult(1, "", json.dumps({"error": {"message": "server down"}})))
        with self.assertRaisesRegex(PortError, "server down"):
            o.stop(LaneHandle("a", "t2"))

    def test_stop_raises_when_the_killed_terminal_never_finishes(self):
        f = Fake()

        def stuck(argv, timeout=None):
            if argv[1] == "kill":
                f.calls.append(list(argv))
                return HcResult(0, "{}")  # the program ignores it
            return f(argv, timeout)
        with mock.patch("bosun_herdr.orchestrator.STOP_TIMEOUT", 0.0):
            with self.assertRaisesRegex(PortError, "not removed"):
                HerdrOrchestrator(stuck).stop(LaneHandle("a", "t2"))
        self.assertNotIn("rm", [c[1] for c in f.calls])

    def test_stop_of_a_terminal_that_vanishes_while_waiting_is_done(self):  # bosun-hka.26 m2
        for vanishes in ("the poll", "the rm"):
            with self.subTest(vanishes), mock.patch("bosun_herdr.orchestrator.time.sleep"):
                f = Fake()

                def wrapped(argv, timeout=None):
                    if argv[1] == "kill":  # returns before the program ends; then someone removes it
                        f.calls.append(list(argv))
                        if vanishes == "the poll":
                            f.get.pop("t2")
                        return HcResult(0, "{}")
                    if argv[1] == "get" and [c[1] for c in f.calls].count("get") == 2:
                        f.get["t2"]["state"] = "finished"
                    if argv[1] == "rm":
                        f.calls.append(list(argv))
                        f.get.pop("t2")
                        return HcResult(3, "", json.dumps({"error": {"kind": "not_found", "message": "no terminal"}}))
                    return f(argv, timeout)
                HerdrOrchestrator(wrapped).stop(LaneHandle("a", "t2"))

    def test_stop_forgets_the_lane_before_it_kills(self):  # bosun-hka.26 m3
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "seen.json"
            f = Fake()
            o = HerdrOrchestrator(f, seen_path=path)
            self.assertIsNone(o.next_event(1))
            states = []

            def wrapped(argv, timeout=None):
                if argv[1] == "kill":
                    states.append(json.loads(path.read_text())["seen"]["t2"]["status"])
                return f(argv, timeout)
            o._run = wrapped
            o.stop(LaneHandle("a", "t2"))
            self.assertEqual(states, ["exited"])

    def test_a_failed_kill_of_a_terminal_that_finished_meanwhile_still_removes_it(self):  # bosun-hka.26 m4
        for gone in (False, True):
            with self.subTest(gone=gone):
                f = Fake()

                def wrapped(argv, timeout=None):
                    if argv[1] == "kill":
                        f.calls.append(list(argv))
                        if gone:
                            f.get.pop("t2")
                        else:
                            f.get["t2"]["state"] = "finished"
                        return HcResult(1, "", json.dumps({"error": {"message": "already finished"}}))
                    return f(argv, timeout)
                HerdrOrchestrator(wrapped).stop(LaneHandle("a", "t2"))
                self.assertEqual("rm" in [c[1] for c in f.calls], not gone)

    def test_a_failed_kill_of_a_live_terminal_still_raises_and_forgets_it(self):  # bosun-hka.26 m4
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "seen.json"
            f = Fake()
            o = HerdrOrchestrator(f, seen_path=path)
            self.assertIsNone(o.next_event(1))
            f.fail["kill"] = "refused"
            with self.assertRaisesRegex(PortError, "refused"):
                o.stop(LaneHandle("a", "t2"))
            self.assertEqual(json.loads(path.read_text())["seen"]["t2"]["status"], "exited")

    def test_a_lane_spawned_at_an_address_once_not_a_lane_is_still_seen(self):  # bosun-hka.26 m1
        with tempfile.TemporaryDirectory() as d:
            f = Fake()
            f.ls["terminals"].append({"address": "t9", "agent": "sh", "state": "live", "turn": 0})
            f.get["t9"] = {"address": "t9", "labels": {}, "state": "live", "turn": 0}
            o = HerdrOrchestrator(f, seen_path=Path(d) / "seen.json")
            self.assertIsNone(o.next_event(1))  # t9 carries no bosun label: remembered as not a lane
            f.get["t9"]["labels"] = {"bosun.lane": "new"}  # removed, and its address reused by a new lane
            h = o.spawn(LaunchSpec(("sh",), Path("/w"), "new", labels={"bosun.lane": "new"}))
            self.assertEqual(h.address, "t9")
            f.wait = {"reason": "children"}
            self.assertIsNone(o.next_event(1))  # not lane.exited for a lane that just opened
            f.ls["terminals"][-1]["status"] = "blocked"
            ev = o.next_event(1)
            self.assertEqual((ev.kind, ev.lane_id), ("lane.asked", "new"))

    def test_a_slow_killed_terminal_is_removed_by_a_later_wait(self):  # bosun-hka.26 m4, review M1
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "seen.json"
            f = Fake()
            o = HerdrOrchestrator(f, seen_path=path)
            self.assertIsNone(o.next_event(1))

            def stuck(argv, timeout=None):
                if argv[1] == "kill":
                    f.calls.append(list(argv))
                    return HcResult(0, "{}")
                return f(argv, timeout)
            o._run = stuck
            with mock.patch("bosun_herdr.orchestrator.STOP_TIMEOUT", 0.0):
                with self.assertRaisesRegex(PortError, "hc rm t2"):
                    o.stop(LaneHandle("a", "t2"))
            f.wait = {"reason": "children"}
            o2 = HerdrOrchestrator(f, seen_path=path)  # a later process
            self.assertIsNone(o2.next_event(1))
            self.assertNotIn("rm", [c[1] for c in f.calls])  # still running: not removed
            f.get["t2"]["state"] = "finished"
            f.ls["terminals"][1]["state"] = "finished"
            o2.next_event(1)  # may report the end of the lane that outlived its stop; the CLI drops it (closed)
            self.assertIn(["hc", "rm", "t2"], f.calls)
            self.assertNotIn("t2", [t["address"] for t in f.ls["terminals"]])
            self.assertEqual(json.loads(path.read_text())["unremoved"], [])

    def test_without_a_seen_file_the_error_does_not_promise_a_later_wait(self):  # bosun-hka.30 m1
        f = Fake()
        o = HerdrOrchestrator(f)
        self.assertIsNone(o._seen_path)

        def stuck(argv, timeout=None, input=None):
            return HcResult(0, "{}") if argv[1] == "kill" else f(argv, timeout)
        o._run = stuck
        with mock.patch("bosun_herdr.orchestrator.STOP_TIMEOUT", 0.0), self.assertRaises(PortError) as cm:
            o.stop(LaneHandle("a", "t2"))
        self.assertIn("hc rm t2", str(cm.exception))
        self.assertNotIn("later", str(cm.exception))

    def test_next_event_gives_every_hc_call_under_the_lock_a_timeout(self):  # bosun-hka.30 review m1
        with tempfile.TemporaryDirectory() as d:
            f = Fake()
            o = HerdrOrchestrator(f, seen_path=Path(d) / "seen.json")
            o.next_event(1)  # learn the lanes
            o._seen["m/t7"] = o._seen[next(iter(o._seen))]  # a seen lane on another machine, not listed
            o._unremoved.add("t2")
            under_lock = []

            def spy(argv, timeout=None, input=None):
                if argv[1] != "wait":
                    under_lock.append((argv[1], timeout))
                return f(argv, timeout)
            o._run = spy
            o._others.clear()
            o.next_event(1)
            self.assertTrue(under_lock)
            self.assertEqual([c for c, t in under_lock if t is None], [])

    def test_reap_stops_at_its_budget(self):  # bosun-hka.30 review m2
        with tempfile.TemporaryDirectory() as d:
            f = Fake()
            o = HerdrOrchestrator(f, seen_path=Path(d) / "seen.json")
            o._unremoved.update({"t2", "t3"})
            calls = []
            o._run = lambda argv, timeout=None, input=None: (calls.append(argv), HcResult(1, "", "timeout"))[1]
            with mock.patch("bosun_herdr.orchestrator.REAP_BUDGET", 0.0):
                o._reap()
            self.assertEqual(calls, [])
            self.assertEqual(o._unremoved, {"t2", "t3"})

    def test_reap_gives_every_hc_call_a_timeout_and_survives_a_hang(self):  # bosun-hka.30 m2
        with tempfile.TemporaryDirectory() as d:
            f = Fake()
            o = HerdrOrchestrator(f, seen_path=Path(d) / "seen.json")
            o._unremoved.add("t2")
            timeouts = []

            def hung(argv, timeout=None, input=None):
                timeouts.append(timeout)
                raise PortError("herdr: `hc get --json` timed out")
            o._run = hung
            o._reap()
            self.assertEqual(o._unremoved, {"t2"})  # kept for the next call
            self.assertTrue(timeouts and all(t is not None for t in timeouts))
            f.get["t2"]["state"] = "finished"
            seen = []
            o._run = lambda argv, timeout=None, input=None: (seen.append(timeout), f(argv, timeout))[1]
            o._reap()
            self.assertEqual(o._unremoved, set())
            self.assertTrue(len(seen) >= 2 and all(t is not None for t in seen))

    def test_a_closed_lane_whose_terminal_is_removed_is_no_event(self):
        for removed in (True, False):  # gone from `hc ls --all`, or only finished
            with self.subTest(removed=removed), tempfile.TemporaryDirectory() as d, \
                    mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1"}):
                store = mock.Mock(root=Path(d))
                f = Fake()
                self.assertIsNone(HerdrOrchestrator(f, store=store).next_event(1))  # lane a seen working
                if not removed:
                    f.fail["rm"] = "not now"
                with contextlib.suppress(PortError):
                    HerdrOrchestrator(f, store=store).stop(LaneHandle("a", "t2"))  # `bosun lane close`
                self.assertEqual("t2" in [t["address"] for t in f.ls["terminals"]], not removed)
                f.wait = {"reason": "children"}
                self.assertIsNone(HerdrOrchestrator(f, store=store).next_event(1))
                self.assertIsNone(HerdrOrchestrator(f, store=store).next_event(1))

    def test_an_open_lane_whose_terminal_disappears_is_still_exited(self):
        # Only a stop makes a disappearance quiet; a lane terminal removed by anything else is news.
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "seen.json"
            f = Fake()
            self.assertIsNone(HerdrOrchestrator(f, seen_path=path).next_event(1))
            f.ls = {"terminals": [LS["terminals"][0]]}
            ev = HerdrOrchestrator(f, seen_path=path).next_event(1)
            self.assertEqual((ev.kind, ev.lane_id), ("lane.exited", "a"))

    def test_next_event_gets_only_terminals_it_needs(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "seen.json"
            ls = json.loads(json.dumps(LS))
            ls["terminals"] += [{"address": f"t{n}", "agent": "sh", "state": "finished", "turn": 0} for n in (3, 4)]
            get = dict(GET, **{f"t{n}": {"address": f"t{n}", "labels": {}, "state": "finished"} for n in (3, 4)})
            f = Fake(ls=ls, get=get)
            self.assertIsNone(HerdrOrchestrator(f, seen_path=path).next_event(1))
            gets = [c[-1] for c in f.calls if c[1] == "get"]
            self.assertEqual(sorted(gets), ["t1", "t2"])  # never the finished terminals
            f.calls.clear()
            f.wait = {"reason": "children"}
            self.assertIsNone(HerdrOrchestrator(f, seen_path=path).next_event(1))  # a new process
            self.assertEqual([c for c in f.calls if c[1] == "get"], [])  # t1 is not a lane, t2 is known
            f.ls["terminals"][1]["status"] = "blocked"
            ev = HerdrOrchestrator(f, seen_path=path).next_event(1)
            self.assertEqual((ev.kind, ev.lane_id), ("lane.asked", "a"))  # still seen without a get

    def test_list_gets_only_terminals_it_needs(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "seen.json"
            f = Fake()
            HerdrOrchestrator(f, seen_path=path).next_event(1)  # t1 found to be no lane
            f.calls.clear()
            got = HerdrOrchestrator(f, seen_path=path).list()
            self.assertEqual([c[-1] for c in f.calls if c[1] == "get"], ["t2"])
            self.assertEqual(got[0].labels["bosun.role"], "builder")  # list still carries labels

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
                f.during_wait = self._with_status(status, state, turn)  # changes while we wait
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

    def test_events_between_separate_wait_processes(self):
        # Each `bosun lane wait` is a new process: a fresh orchestrator over the same state dir.
        cases = [
            ("blocked", "live", 0, "lane.asked"),
            ("error", "live", 0, "lane.stuck"),
            (None, "finished", 0, "lane.exited"),
        ]
        for status, state, turn, kind in cases:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as d:
                store = mock.Mock(root=Path(d))
                f = Fake()
                with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1"}):
                    self.assertIsNone(HerdrOrchestrator(f, store=store).next_event(1))  # first wait: lane working
                    f.ls = self._with_status(status, state, turn)  # changes while no wait runs
                    f.calls.clear()
                    ev = HerdrOrchestrator(f, store=store).next_event(1)  # second wait
                    self.assertEqual((ev.kind, ev.lane_id), (kind, "a"))
                    self.assertNotIn("wait", [c[1] for c in f.calls])  # found before waiting
                    self.assertIsNone(HerdrOrchestrator(f, store=store).next_event(1))  # not again
                    self.assertTrue((Path(d) / "herdr" / "seen-t1.json").is_file())

    def test_spawned_lane_is_known_to_the_next_process(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "seen.json"
            f = Fake()
            HerdrOrchestrator(f, seen_path=path).spawn(LaunchSpec(("sh",), Path("/w"), "n", labels={"bosun.lane": "n"}))
            f.ls = {"terminals": [{"address": "t9", "state": "finished", "turn": 0}]}
            f.get = {"t9": {"address": "t9", "labels": {"bosun.lane": "n"}, "state": "finished"}}
            ev = HerdrOrchestrator(f, seen_path=path).next_event(1)  # exited before any wait saw it
            self.assertEqual((ev.kind, ev.lane_id), ("lane.exited", "n"))

    def test_queued_events_survive_the_process(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "seen.json"
            ls = json.loads(json.dumps(LS))
            ls["terminals"].append({"address": "t3", "state": "live", "turn": 0})
            get = dict(GET, t3={"address": "t3", "labels": {"bosun.lane": "b"}, "state": "live", "status": None})
            f = Fake(ls=ls, get=get)
            self.assertIsNone(HerdrOrchestrator(f, seen_path=path).next_event(1))
            for t in f.ls["terminals"][1:]:
                t["state"] = "finished"  # both lanes exit between two waits
            got = [HerdrOrchestrator(f, seen_path=path).next_event(1) for _ in range(3)]
            self.assertEqual(sorted(e.lane_id for e in got[:2]), ["a", "b"])  # one per wait, none lost
            self.assertEqual({e.kind for e in got[:2]}, {"lane.exited"})
            self.assertIsNone(got[2])

    def test_first_sight_reports_only_a_lane_that_needs_someone(self):
        for status, state, turn, kind in [("blocked", "live", 0, "lane.asked"), ("error", "live", 0, "lane.stuck"),
                                          ("done", "live", 3, None), ("idle", "live", 3, None),
                                          (None, "finished", 0, None), (None, "live", 0, None)]:
            with self.subTest(status=status, state=state), tempfile.TemporaryDirectory() as d:
                f = Fake(ls=self._with_status(status, state, turn))
                ev = HerdrOrchestrator(f, seen_path=Path(d) / "s.json").next_event(1)
                self.assertEqual(ev and ev.kind, kind)

    def test_unreadable_seen_file_is_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "seen.json"
            path.write_text("{not json")
            self.assertIsNone(HerdrOrchestrator(Fake(), seen_path=path).next_event(1))
            self.assertIn("t2", json.loads(path.read_text())["seen"])

    def test_no_caller_terminal_keeps_state_in_memory_only(self):
        # A shell `lane wait --project A` must not consume project B's events for another shell.
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HC_TERMINAL_ID", None)
            store = mock.Mock(root=Path(d))
            f = Fake()
            self.assertIsNone(HerdrOrchestrator(f, store=store).next_event(1))
            f.ls = self._with_status(None, "finished", 0)
            HerdrOrchestrator(f, store=store).next_event(1)
            self.assertFalse((Path(d) / "herdr").exists())

    def test_caller_key_is_one_to_one(self):
        with tempfile.TemporaryDirectory() as d:
            store = mock.Mock(root=Path(d))
            for caller in ("vps/t1", "vps_t1", "none"):
                with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": caller}):
                    HerdrOrchestrator(Fake(), store=store).next_event(1)
            names = sorted(p.name for p in (Path(d) / "herdr").glob("*.json"))
            self.assertEqual(names, ["seen-none.json", "seen-vps%2Ft1.json", "seen-vps_t1.json"])

    def test_no_store_keeps_state_in_memory_only(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_STATE_HOME": d}):
            HerdrOrchestrator(Fake()).next_event(1)
            self.assertEqual(os.listdir(d), [])

    def test_install_persona(self):
        with tempfile.TemporaryDirectory() as d:
            o = HerdrOrchestrator(Fake(), templates_dir=d)
            name = o.install_persona("builder", "deep", "You build.\n", ["claude", "--model", "opus", "--flag", "a b"])
            self.assertRegex(name, r"^bosun-builder-deep-[0-9a-f]{10}$")
            text = (Path(d) / f"{name}.md").read_text()
            self.assertTrue(text.startswith(f"---\nname: {name}\n"))
            # hc reads a frontmatter value literally: no quotes around it (bosun-hka.13).
            self.assertIn("\ncommand: claude --model opus --flag 'a b'\n", text)
            self.assertIn("\ndescription: bosun builder (deep tier)\n", text)
            with self.assertRaises(PortError):
                o.install_persona("builder", "deep", "x", ["a\nb"])
            self.assertTrue(text.endswith("---\n\nYou build.\n"))

    def test_different_argv_or_persona_get_their_own_template(self):
        with tempfile.TemporaryDirectory() as d:
            o = HerdrOrchestrator(Fake(), templates_dir=d)
            a = o.install_persona("builder", "deep", "x", ["claude", "--add-dir", "/w/orchard-a"])
            b = o.install_persona("builder", "deep", "x", ["claude", "--add-dir", "/w/orchard-b"])
            c = o.install_persona("builder", "deep", "y", ["claude", "--add-dir", "/w/orchard-a"])
            self.assertEqual(len({a, b, c}), 3)
            self.assertIn("/w/orchard-a\n", (Path(d) / f"{a}.md").read_text())
            self.assertIn("/w/orchard-b\n", (Path(d) / f"{b}.md").read_text())

    def test_identical_template_is_reused(self):
        with tempfile.TemporaryDirectory() as d:
            o = HerdrOrchestrator(Fake(), templates_dir=d)
            a = o.install_persona("builder", "deep", "x", ["claude"])
            path = Path(d) / f"{a}.md"
            os.utime(path, (0, 0))
            inode = path.stat().st_ino
            self.assertEqual(o.install_persona("builder", "deep", "x", ["claude"]), a)
            self.assertEqual(path.stat().st_ino, inode)  # not rewritten
            self.assertGreater(path.stat().st_mtime, 0)  # but counts as in use again
            self.assertEqual({p.name for p in Path(d).iterdir()}, {f"{a}.md", ".bosun.lock"})

    def test_prune_makes_no_hc_call_under_the_templates_lock(self):
        with tempfile.TemporaryDirectory() as d:
            stale = Path(d) / "bosun-builder-deep-0000000000.md"
            stale.write_text(bosun_template(stale.name))
            os.utime(stale, (0, 0))
            locked = []

            def hc(argv, timeout=None):  # a slow hc here would stall every other lane open (bosun-hka.14)
                with open(Path(d) / ".bosun.lock", "a") as other:
                    try:
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked.append(False)
                    except BlockingIOError:
                        locked.append(True)
                return Fake()(argv, timeout)

            HerdrOrchestrator(hc, templates_dir=d).install_persona("scout", "swift", "x", ["claude"])
            self.assertTrue(locked)
            self.assertFalse(any(locked))
            self.assertFalse(stale.exists())  # and the prune still removed it

    def test_a_template_reinstalled_during_the_hc_calls_is_not_pruned(self):
        with tempfile.TemporaryDirectory() as d:
            stale = Path(d) / "bosun-builder-deep-0000000000.md"
            stale.write_text(bosun_template(stale.name))
            os.utime(stale, (0, 0))

            def hc(argv, timeout=None):  # another lane installs it while this one asks hc
                os.utime(stale)
                return Fake()(argv, timeout)

            HerdrOrchestrator(hc, templates_dir=d).install_persona("scout", "swift", "x", ["claude"])
            self.assertTrue(stale.exists())

    def test_failed_write_leaves_no_tmp_file(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch("os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                HerdrOrchestrator(Fake(), templates_dir=d).install_persona("scout", "swift", "x", ["claude"])
            self.assertEqual([p.name for p in Path(d).iterdir()], [".bosun.lock"])


def remote_ls(link, *terminals):
    return {"machines": [{"name": "vps", "state": link}], "terminals": list(terminals)}


class RemoteHome(unittest.TestCase):
    """A coordinator homed on another machine (hub) opens a lane on this one (box1) (bosun-t7h.6)."""

    CONFIG = 'machine = "box1"\naccept_lanes_from = ["hub"]\n'

    def test_read_file_reads_it_on_that_machine_from_its_home(self):
        f = Fake()
        f.files[("box1", ".config/bosun/config.toml")] = self.CONFIG
        self.assertEqual(HerdrOrchestrator(f).read_file("box1", ".config/bosun/config.toml"), self.CONFIG)
        self.assertEqual(f.calls, [["hc", "file", "read", "--json", "--on", "box1", ".config/bosun/config.toml"]])

    def test_read_file_of_a_missing_file_is_none(self):
        self.assertIsNone(HerdrOrchestrator(Fake()).read_file("box1", ".config/bosun/config.toml"))

    def test_read_file_times_out(self):
        # A link that hangs must not hang `bosun lane open`: every read has a timeout.
        timeouts = []

        def runner(argv, timeout=None, input=None):
            timeouts.append(timeout)
            raise PortError("herdr: `hc file read` timed out")
        with self.assertRaisesRegex(PortError, "timed out"):
            HerdrOrchestrator(runner).read_file("box1", ".config/bosun/config.toml")
        self.assertGreater(timeouts[0], 30)  # hc's own `unavailable` answer comes first

    def test_read_file_failures_are_port_errors_that_say_what_to_do(self):
        for (code, kind), says in {
            (4, "machine_unknown"): "hc machine add",
            (5, "unavailable"): "hc machine login box1",
            (1, "needs_update"): "hc machine update box1",
            (1, "not_text"): "not_text on box1",
            (1, "io"): "io on box1",
        }.items():
            with self.subTest(kind):
                f = Fake()
                f.read_error = (code, kind)
                with self.assertRaisesRegex(PortError, says):
                    HerdrOrchestrator(f).read_file("box1", ".config/bosun/config.toml")

    def test_read_file_refuses_a_cut_or_odd_answer(self):
        cut = {"first": 1, "last": 2, "lines": 9, "text": "a\nb\n"}  # hc gives at most 8 MB
        for out in (json.dumps(cut), json.dumps({"lines": 0}), "not json"):
            with self.subTest(out):
                with self.assertRaises(PortError):
                    HerdrOrchestrator(lambda argv, timeout=None, input=None: HcResult(0, out)).read_file("box1", "x")

    def test_the_home_places_a_lane_here_only_with_this_machines_opt_in(self):
        from bosun.pipeline import placement_problem
        spec = LaunchSpec(("claude",), Path("/w/a"), "lane-a", labels={"bosun.lane": "a"}, machine="box1",
                          task="do it", parent=LaneHandle("coord", "t1"))
        f = Fake()
        o = HerdrOrchestrator(f)
        self.assertRegex(placement_problem(spec, o, "hub"), "does not accept lanes from hub")  # no file
        f.files[("box1", ".config/bosun/config.toml")] = 'accept_lanes_from = ["box2"]\n'
        self.assertRegex(placement_problem(spec, o, "hub"), "does not accept lanes from hub")
        f.read_error = (4, "machine_unknown")
        self.assertRegex(placement_problem(spec, o, "hub"), "opt-in could not be read.*hc machine add")
        f.read_error = None
        f.files[("box1", ".config/bosun/config.toml")] = self.CONFIG
        self.assertIsNone(placement_problem(spec, o, "hub"))
        f.calls.clear()
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1"}):  # the coordinator's own terminal on hub
            h = o.spawn(spec)
        self.assertEqual(h, LaneHandle("a", "t9", "box1"))
        self.assertEqual(f.calls[0][f.calls[0].index("--on"):f.calls[0].index("--on") + 4],
                         ["--on", "box1", "--outlive-parent", "--no-notify"])


class RemoteWorkspace(unittest.TestCase):
    """run_command and write_file: how the core prepares a lane's workspace on another machine (bosun-t7h.13)."""

    @staticmethod
    def answer(out=None, code=0, stderr=""):
        def runner(argv, timeout=None, input=None):
            runner.calls.append((list(argv), timeout, input))
            return HcResult(code, json.dumps(out) if out is not None else "", stderr)
        runner.calls = []
        return runner

    @staticmethod
    def b64(text):
        import base64
        return base64.b64encode(text.encode()).decode()

    def test_run_command_runs_argv_through_a_login_shell_on_that_machine(self):
        r = self.answer({"code": 0, "signal": None, "stdout": self.b64("/home/u\n"), "stderr": "",
                         "timed_out": False, "truncated": False})
        res = HerdrOrchestrator(r).run_command("box1", ["printenv", "HOME"], 30)
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "/home/u\n", ""))
        (argv, timeout, _), = r.calls
        self.assertEqual(argv, ["hc", "exec", "--json", "--on", "box1", "--timeout", "30", "--",
                                "sh", "-lc", 'exec "$@"', "sh", "printenv", "HOME"])
        self.assertGreater(timeout, 30)  # hc ends the command first

    def test_run_command_caps_the_timeout_at_hcs_limit(self):
        r = self.answer({"code": 0, "stdout": "", "stderr": ""})
        HerdrOrchestrator(r).run_command("box1", ["git", "fetch"], 3600)
        argv = r.calls[0][0]
        self.assertEqual(argv[argv.index("--timeout") + 1], "600")

    def test_run_command_gives_a_failing_exit_and_127_for_a_missing_program(self):
        r = self.answer({"code": 127, "stdout": "", "stderr": self.b64("sh: exec: git: not found\n")})
        res = HerdrOrchestrator(r).run_command("box1", ["git", "status"])
        self.assertEqual(res.returncode, 127)
        self.assertIn("not found", res.stderr)

    def test_run_command_refuses_a_timeout_a_signal_or_cut_output(self):
        for out, says in (({"code": None, "signal": 15, "timed_out": True}, "did not finish in 60 s"),
                          ({"code": None, "signal": 9, "timed_out": False}, "without an exit code"),
                          ({"code": 0, "stdout": "", "truncated": True}, "only part")):
            with self.subTest(says):
                with self.assertRaisesRegex(PortError, says):
                    HerdrOrchestrator(self.answer(out)).run_command("box1", ["git", "clone"])

    def test_run_command_on_an_unreachable_machine_says_what_to_do(self):
        err = json.dumps({"error": {"kind": "unavailable", "message": "box1 needs a login"}})
        with self.assertRaisesRegex(PortError, "hc machine login box1"):
            HerdrOrchestrator(self.answer(code=5, stderr=err)).run_command("box1", ["true"])

    def test_write_file_pipes_the_text_to_hc_file_write_there(self):
        r = self.answer({"bytes": 3, "path": "/home/u/w/x"})
        HerdrOrchestrator(r).write_file("box1", "/home/u/w/.bosun/lanes/a/brief.md", "hi\n")
        (argv, timeout, text), = r.calls
        self.assertEqual(argv, ["hc", "file", "write", "--json", "--on", "box1", "/home/u/w/.bosun/lanes/a/brief.md"])
        self.assertEqual(text, "hi\n")
        self.assertIsNotNone(timeout)

    def test_write_file_failure_is_a_port_error(self):
        err = json.dumps({"error": {"kind": "machine_unknown", "message": "unknown machine box1"}})
        with self.assertRaisesRegex(PortError, "cannot write .* on box1.*hc machine add"):
            HerdrOrchestrator(self.answer(code=4, stderr=err)).write_file("box1", "x", "y")


class LostLink(unittest.TestCase):
    """While a machine is not connected, `hc ls` exits 0 and leaves its terminals out (bosun-t7h.7)."""
    TERMINAL = {"address": "vps/t1", "state": "live", "status": "working", "turn": 1}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "seen.json"
        self.hc = Fake(ls=remote_ls("connected", self.TERMINAL),
                       get={"vps/t1": {"address": "vps/t1", "state": "live", "labels": {"bosun.lane": "a"}}})
        self.assertIsNone(self.wait())  # seen working

    def wait(self):  # each `bosun lane wait` is a new process
        return HerdrOrchestrator(self.hc, seen_path=self.path).next_event(1)

    def listed(self):
        return [(s.handle.address, s.handle.machine, s.handle.lane_id, s.status)
                for s in HerdrOrchestrator(self.hc, seen_path=self.path).list()]

    def test_a_lane_on_a_machine_that_is_not_connected_is_unknown_not_exited(self):
        for link in ("needs_login", "connecting"):
            with self.subTest(link):
                self.hc.ls = remote_ls(link)
                self.assertIsNone(self.wait())
                self.assertIsNone(self.wait())
                self.assertEqual(self.listed(), [("vps/t1", "vps", "a", AgentStatus.UNKNOWN)])
        self.hc.ls = remote_ls("connected", self.TERMINAL)
        self.assertIsNone(self.wait())  # nothing to take back
        self.assertEqual(self.listed(), [("vps/t1", "vps", "a", AgentStatus.WORKING)])

    def test_what_happened_during_a_lost_link_is_reported_when_it_returns(self):
        finished = dict(self.TERMINAL, state="finished")
        for why, back in (("finished", [finished]), ("removed", [])):
            with self.subTest(why):
                self.setUp()
                self.hc.ls = remote_ls("needs_login")
                self.assertIsNone(self.wait())
                self.hc.ls = remote_ls("connected", *back)
                if not back:
                    del self.hc.get["vps/t1"]  # `hc get` then says not_found
                ev = self.wait()
                self.assertEqual((ev.kind, ev.lane_id), ("lane.exited", "a"))

    def test_another_machines_lost_link_does_not_hide_an_exit(self):
        self.hc.ls = {"machines": [{"name": "vps", "state": "connected"}, {"name": "nas", "state": "needs_login"}],
                      "terminals": []}
        del self.hc.get["vps/t1"]
        self.assertEqual(self.wait().kind, "lane.exited")

    def silent(self, kind="unavailable"):
        """The link stops answering before hc notices: still `connected`, terminals left out."""
        self.hc.ls = remote_ls("connected")
        asked = []

        def hc(argv, timeout=None):
            if argv[1] == "get" and argv[-1].startswith("vps/"):
                asked.append(argv[-1])
                return HcResult(5, "", json.dumps({"error": {"kind": kind, "message": "vps didn't answer"}}))
            return self.fake(argv, timeout)
        self.fake, self.hc = self.hc, hc
        return asked

    def test_a_silent_link_loss_is_not_an_exit(self):
        for kind in ("unavailable", "internal"):
            with self.subTest(kind):
                self.setUp()
                self.silent(kind)
                self.assertIsNone(self.wait())
                self.assertEqual(self.listed(), [("vps/t1", "vps", "a", AgentStatus.UNKNOWN)])
                self.hc = self.fake
                self.hc.ls = remote_ls("connected", self.TERMINAL)
                self.assertIsNone(self.wait())
                self.assertEqual(self.listed(), [("vps/t1", "vps", "a", AgentStatus.WORKING)])

    def test_a_silent_machine_is_asked_once_per_listing(self):
        self.hc.ls = remote_ls("connected", self.TERMINAL, dict(self.TERMINAL, address="vps/t2"))
        self.hc.get["vps/t2"] = {"address": "vps/t2", "state": "live", "labels": {"bosun.lane": "b"}}
        self.assertIsNone(self.wait())
        asked = self.silent()
        self.assertEqual([s[3] for s in self.listed()], [AgentStatus.UNKNOWN] * 2)
        self.assertEqual(len(asked), 1)

    def forgotten(self):
        """The machine was removed from hc (`hc machine rm`): it is gone from `machines`, and `hc get` on
        its addresses says machine_unknown."""
        self.hc.ls = {"machines": [], "terminals": []}
        fake = self.hc

        def hc(argv, timeout=None):
            if argv[1] in ("get", "kill", "rm") and argv[-1].startswith("vps/"):
                return HcResult(4, "", json.dumps({"error": {"kind": "machine_unknown", "message": 'unknown machine "vps"'}}))
            return fake(argv, timeout)
        self.hc = hc

    def test_a_lane_of_a_machine_removed_from_hc_is_exited_not_unknown_for_good(self):
        self.forgotten()
        self.assertEqual(self.listed(), [])
        ev = self.wait()
        self.assertEqual((ev.kind, ev.lane_id), ("lane.exited", "a"))
        self.assertIn("removed or renamed", ev.data["unreachable"])  # not "it stopped": it may still run
        self.assertIn("by hand", ev.data["unreachable"])
        self.assertEqual(self.listed(), [])
        self.assertIsNone(self.wait())  # dropped: no second event

    def test_a_lane_of_a_machine_removed_from_hc_can_be_stopped(self):
        self.forgotten()
        HerdrOrchestrator(self.hc, seen_path=self.path).stop(LaneHandle("a", "vps/t1", machine="vps"))
        self.assertEqual(self.listed(), [])
        self.assertIsNone(self.wait())  # recorded as exited, so no lane.exited either

    def test_a_hung_get_on_a_silent_machine_is_unknown_and_asked_once(self):
        self.hc.ls = remote_ls("connected", self.TERMINAL, dict(self.TERMINAL, address="vps/t2"))
        self.hc.get["vps/t2"] = {"address": "vps/t2", "state": "live", "labels": {"bosun.lane": "b"}}
        self.assertIsNone(self.wait())
        self.hc.ls = remote_ls("connected")
        asked, fake = [], self.hc

        def hc(argv, timeout=None):
            if argv[1] == "get" and argv[-1].startswith("vps/"):
                asked.append((argv[-1], timeout))
                raise PortError("herdr: `hc get --json` timed out")  # what the runner raises on a hang
            return fake(argv, timeout)
        self.hc = hc
        self.assertEqual([s[3] for s in self.listed()], [AgentStatus.UNKNOWN] * 2)
        self.assertEqual(len(asked), 1)  # one wait of at most LOCK_TIMEOUT, not one per lane
        self.assertEqual(asked[0][1], LOCK_TIMEOUT)
        self.assertIsNone(self.wait())

    def test_a_terminal_hc_calls_finished_is_exited_though_not_listed(self):
        self.hc.ls = remote_ls("connected")
        self.hc.get["vps/t1"]["state"] = "finished"
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.wait().kind, "lane.exited")

    def test_a_lane_stopped_before_the_link_was_lost_is_not_listed(self):
        HerdrOrchestrator(self.hc, seen_path=self.path)._forget("vps/t1")  # what stop records
        self.hc.ls = remote_ls("needs_login")
        self.assertEqual(self.listed(), [])
        self.assertIsNone(self.wait())


def spawned_name(lane_id, project=None):
    f = Fake()
    labels = {"bosun.lane": lane_id, **({"bosun.project": project} if project else {})}
    h = HerdrOrchestrator(f, keep=False).spawn(LaunchSpec(("sh",), Path("/w"), lane_id, labels=labels))
    cmd = f.calls[0]
    assert h.lane_id == lane_id and f"bosun.lane={lane_id}" in cmd  # the label keeps the real id
    return cmd[cmd.index("--name") + 1]


class TerminalNames(unittest.TestCase):
    VALID = r"^[a-z0-9][a-z0-9_-]{0,31}$"

    def test_same_issue_number_in_two_projects(self):
        a, b = spawned_name("12", "orchard"), spawned_name("12", "demo")
        self.assertRegex(a, r"^orchard-12-[0-9a-f]{6}$")
        self.assertRegex(b, r"^demo-12-[0-9a-f]{6}$")
        self.assertEqual(a, spawned_name("12", "orchard"))  # the same lane gets the same name

    def test_dot_and_capitals(self):
        name = spawned_name("My.App-coord", "My.App")
        self.assertRegex(name, r"^my-app-coord-[0-9a-f]{6}$")  # the project is not repeated
        self.assertNotEqual(name, spawned_name("my-app-coord", "my-app"))  # same slug, other project

    def test_long_ids_are_cut_and_stay_unique(self):
        long = "orchard-with-a-very-long-project-name"
        names = [spawned_name(i, long) for i in ("hka-20-review-code-1", "hka-20-review-code-2")]
        names += [spawned_name("x" * 60 + n, "demo") for n in ("1", "2")]
        for name in names:
            self.assertRegex(name, self.VALID)
        self.assertEqual(len(set(names)), 4)
        self.assertIn("hka-20-review", names[0])  # a long project name leaves room for the lane

    def test_a_long_projects_coordinator_still_says_coord(self):
        for project in ("p" * 20, "p" * 40, "orchard-inventory-service"):
            with self.subTest(project):
                name = spawned_name(f"{project}-coord", project)
                self.assertRegex(name, self.VALID)
                self.assertRegex(name, r"-coord-[0-9a-f]{6}$")

    def test_ambiguous_joins_differ(self):
        self.assertNotEqual(spawned_name("b-c", "a"), spawned_name("c", "a-b"))

    def test_without_a_project(self):
        self.assertEqual(spawned_name("lane-a"), "lane-a")  # already valid: unchanged
        for lane_id in ("My.App", "_x", "y" * 40, "..."):
            with self.subTest(lane_id):
                self.assertRegex(spawned_name(lane_id), self.VALID)


def bosun_template(file):
    """A template as this adapter writes it."""
    return f"---\nname: {file[:-3]}\ndescription: bosun builder (deep tier)\ncommand: claude\n---\n\nx\n"


class Prune(unittest.TestCase):
    STALE = "bosun-builder-deep-0000000000.md"
    USED = "bosun-reviewer-deep-1111111111.md"
    LEGACY = ("bosun-builder-standard.md", "bosun-design-reviewer-top.md")

    def run_install(self, files, fake, age=7200):
        with tempfile.TemporaryDirectory() as d:
            then = time.time() - age
            for f in files:
                (Path(d) / f).write_text(bosun_template(f) if f in (self.STALE, self.USED, *self.LEGACY) else "old")
                os.utime(Path(d) / f, (then, then))
            name = HerdrOrchestrator(fake, templates_dir=d).install_persona("scout", "cheap", "x", ["claude"])
            return {p.name for p in Path(d).iterdir()} - {f"{name}.md", ".bosun.lock"}

    def fake(self):
        # t2 has finished and carries no bosun labels: its template is still kept.
        return Fake(get={**GET, "t2": {"address": "t2", "state": "finished", "template": self.USED[:-3]}})

    def test_unused_template_is_removed_and_one_a_terminal_names_is_kept(self):
        f = self.fake()
        self.assertEqual(self.run_install([self.STALE, self.USED], f), {self.USED})
        self.assertIn(["hc", "ls", "--json", "--all"], f.calls)

    def test_recent_template_is_kept_for_the_launch_about_to_use_it(self):
        self.assertEqual(self.run_install([self.STALE], self.fake(), age=60), {self.STALE})

    def test_only_hashed_bosun_templates_are_touched(self):
        mine = {"reviewer.md", "bosun-builder-deep.md", "bosun-notes.md"}  # none written by bosun
        self.assertEqual(self.run_install([*mine, self.STALE], self.fake()), mine)

    def test_a_matching_name_bosun_did_not_write_is_kept(self):
        mine = {"bosun-notes-2026121100.md", "bosun-review-deadbeef00.md"}
        self.assertEqual(self.run_install([*mine, self.STALE], self.fake()), mine)

    def test_unused_legacy_template_is_removed_and_one_in_use_is_kept(self):
        used = "bosun-reviewer-deep.md"
        f = Fake(get={**GET, "t2": {"address": "t2", "state": "live", "template": used[:-3]}})
        self.LEGACY = (*self.LEGACY, used)
        self.assertEqual(self.run_install([*self.LEGACY], f), {used})

    def test_prune_hc_calls_have_a_short_timeout(self):
        timeouts = []

        def hc(argv, timeout=None):
            timeouts.append(timeout)
            return self.fake()(argv, timeout)

        self.run_install([self.STALE], hc)
        self.assertTrue(timeouts)
        self.assertTrue(all(t is not None and t <= 10 for t in timeouts), timeouts)

    def test_old_tmp_file_of_a_dead_process_is_removed(self):
        mine = {".notes.tmp"}
        left = ".bosun-builder-deep-0000000000.123.tmp"
        self.assertEqual(self.run_install([*mine, left], self.fake()), mine)

    def test_nothing_is_removed_when_hc_cannot_say_what_is_in_use(self):
        def broken(argv, timeout=None):
            return HcResult(1, "", "no core")

        self.assertEqual(self.run_install([self.STALE], broken), {self.STALE})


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
