import sys
from dataclasses import replace
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.builtin import register_builtins  # noqa: E402
from bosun.builtin.headless import HeadlessOrchestrator  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import AgentStatus, LaneHandle, LaunchSpec  # noqa: E402
from bosun.ports import CAPABILITIES, Orchestrator  # noqa: E402
from bosun.registry import Registry  # noqa: E402


def spec(name="DEMO-1", **kw):
    base = dict(argv=("true",), cwd=Path("/tmp"), name=name, labels={"bosun.lane": name, "bosun.role": "builder"})
    base.update(kw)
    return LaunchSpec(**base)


class HeadlessTest(unittest.TestCase):
    def test_protocol_and_registry(self):
        self.assertIsInstance(HeadlessOrchestrator(), Orchestrator)
        reg = Registry()
        register_builtins(reg)
        o = reg.create("Orchestrator", "headless", capabilities={"labels"})
        self.assertEqual(o.capabilities(), frozenset({"labels"}))

    def test_capabilities(self):
        self.assertEqual(HeadlessOrchestrator().capabilities(), CAPABILITIES)
        self.assertEqual(HeadlessOrchestrator([]).capabilities(), frozenset())
        with self.assertRaises(ValueError):
            HeadlessOrchestrator(["teleport"])

    def test_spawn_addresses_are_deterministic(self):
        o = HeadlessOrchestrator()
        a, b = o.spawn(spec("A")), o.spawn(spec("B"))
        self.assertEqual((a.address, b.address), ("h1", "h2"))
        self.assertEqual(a.lane_id, "A")
        self.assertIs(o.spec(a).name, "A")

    def test_send_records_per_handle(self):
        o = HeadlessOrchestrator()
        a, b = o.spawn(spec("A")), o.spawn(spec("B"))
        o.send(a, "one")
        o.send(a, "two")
        o.send(b, "x")
        self.assertEqual(o.sent(a), ["one", "two"])
        self.assertEqual(o.sent(b), ["x"])
        with self.assertRaises(PortError):
            o.send(LaneHandle("Z", "h99"), "hi")

    def test_next_event(self):
        o = HeadlessOrchestrator()
        self.assertIsNone(o.next_event(0))
        self.assertIsNone(o.next_event(5))  # must not block
        o.emit("lane.reported", "A", pr="url")
        o.emit("lane.asked", "A")
        e = o.next_event()
        self.assertEqual((e.kind, e.lane_id, e.data["pr"]), ("lane.reported", "A", "url"))
        self.assertEqual(o.next_event(0).kind, "lane.asked")
        self.assertIsNone(o.next_event(0))
        with self.assertRaises(ValueError):
            o.emit("lane.bogus")

    def test_list_and_set_status(self):
        o = HeadlessOrchestrator()
        a = o.spawn(spec("A"))
        self.assertEqual(o.list()[0].status, AgentStatus.WORKING)
        o.set_status(a, AgentStatus.BLOCKED)
        self.assertEqual(o.list()[0].status, AgentStatus.BLOCKED)
        self.assertEqual(o.list()[0].handle, a)

    def test_labels_toggle(self):
        on = HeadlessOrchestrator({"labels"})
        on.spawn(spec("A"))
        self.assertEqual(on.list()[0].labels["bosun.role"], "builder")
        off = HeadlessOrchestrator(CAPABILITIES - {"labels"})
        off.spawn(spec("A"))
        self.assertEqual(dict(off.list()[0].labels), {})

    def test_parent_child_toggle(self):
        for caps, expected in ((CAPABILITIES, "h1"), (CAPABILITIES - {"parent_child"}, None)):
            o = HeadlessOrchestrator(caps)
            p = o.spawn(spec("P"))
            o.spawn(replace(spec("C"), parent=p))
            st = o.list()
            self.assertIsNone(st[0].parent)
            self.assertEqual(st[1].parent, expected)

    def test_stop(self):
        o = HeadlessOrchestrator()
        a = o.spawn(spec("A"))
        o.stop(a)
        self.assertEqual(o.list()[0].status, AgentStatus.EXITED)
        e = o.next_event(0)
        self.assertEqual((e.kind, e.lane_id), ("lane.exited", "A"))

    def test_persona_templates_toggle(self):
        on = HeadlessOrchestrator({"persona_templates"})
        self.assertEqual(on.install_persona("builder", "deep", "text", ["claude"]), "bosun-builder-deep")
        self.assertEqual(on.templates["bosun-builder-deep"], "text")
        off = HeadlessOrchestrator(CAPABILITIES - {"persona_templates"})
        self.assertIsNone(off.install_persona("builder", "deep", "text", ["claude"]))

    def test_remote_toggle(self):
        off = HeadlessOrchestrator(CAPABILITIES - {"remote"})
        with self.assertRaises(PortError):
            off.spawn(spec(machine="box"))
        self.assertEqual(off.list(), [])
        on = HeadlessOrchestrator({"remote"})
        self.assertEqual(on.spawn(spec(machine="box")).machine, "box")
        self.assertIsNone(off.spawn(spec()).machine)

    def test_read_file_on_another_machine(self):
        on = HeadlessOrchestrator({"remote"})
        on.machine_files[("box1", "a/b.toml")] = "x"
        self.assertEqual(on.read_file("box1", "a/b.toml"), "x")
        self.assertIsNone(on.read_file("box1", "other"))
        with self.assertRaises(PortError):
            HeadlessOrchestrator([]).read_file("box1", "a/b.toml")

    def test_ui_flag_is_only_reported(self):
        self.assertIn("ui", HeadlessOrchestrator({"ui"}).capabilities())
        self.assertNotIn("ui", HeadlessOrchestrator([]).capabilities())


if __name__ == "__main__":
    unittest.main()
