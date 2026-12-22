import hashlib
import json
import os
import sys
from dataclasses import replace
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.builtin.ledger import Ledger  # noqa: E402
from bosun.builtin.headless import HeadlessOrchestrator  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import AgentStatus, Issue, LaneHandle, LaneRequest, LaunchSpec, Verdict, Workspace  # noqa: E402
from bosun.config import REMOTE_CONFIG_PATH  # noqa: E402
from bosun.ports import CAPABILITIES, PERSONA_TEMPLATES, REMOTE, REMOTE_REPORT  # noqa: E402
from bosun.pipeline import Ports, close_lane, file_persona_loader, open_lane, record_merged, restart_lane  # noqa: E402
from bosun.state import StateStore  # noqa: E402

REPO = Path(__file__).resolve().parents[1]


class Log(list):
    pass


class Tracker:
    def __init__(self, log):
        self.log = log

    def ready(self): return []
    def get(self, issue_id): self.log.append("tracker.get"); return Issue(issue_id, "Do it")
    def claim(self, issue_id, lane_id): self.log.append("tracker.claim")
    def release(self, issue_id): self.log.append("tracker.release")
    def close(self, issue_id, reason): self.log.append(f"tracker.close:{reason}")
    def comment(self, issue_id, text): pass


class ClaimTracker(Tracker):
    """Keeps the claim the way a real tracker would: whether it is held, and by which lanes."""

    def __init__(self, log):
        super().__init__(log)
        self.claimed, self.lanes, self.closed = False, set(), False

    def get(self, issue_id):
        issue = super().get(issue_id)
        return replace(issue, status="closed") if self.closed else issue

    def close(self, issue_id, reason): super().close(issue_id, reason); self.closed = True

    def claim(self, issue_id, lane_id): super().claim(issue_id, lane_id); self.claimed = True; self.lanes.add(lane_id)
    def release(self, issue_id): super().release(issue_id); self.claimed = False; self.lanes.clear()
    def drop_claim(self, issue_id, lane_id): self.log.append(f"tracker.drop_claim:{lane_id}"); self.lanes.discard(lane_id)


class Workspaces:
    def __init__(self, log, created=True, path="/tmp/ws", ignore_mode=False):
        self.log, self.created, self.path, self.ignore_mode = log, created, Path(path), ignore_mode

    def create(self, request):
        self.log.append("ws.create")
        mode = "branch" if self.ignore_mode else request.workspace
        created = self.created and mode != "none"
        return Workspace(self.path, "b" if mode == "branch" else "", "main", None, created, mode, request.commit)

    def remove(self, workspace, force=False): self.log.append(f"ws.remove:force={force}")
    def list(self): return []


class Harness:
    def tiers(self): return {}
    def resume(self, handle): return None

    def launch(self, request, persona, task, workspace):
        self.seen = (persona, task)
        return LaunchSpec(("agent",), workspace.path, request.lane_id)


class Wrapper:
    def __init__(self, name, log, fail_wrap=False):
        self.name, self.log, self.fail_wrap = name, log, fail_wrap

    def prepare(self, request, workspace): self.log.append(f"{self.name}.prepare")

    def wrap(self, spec, request, workspace):
        self.log.append(f"{self.name}.wrap")
        if self.fail_wrap:
            raise PortError("wrap broke")
        return LaunchSpec((self.name, *spec.argv), spec.cwd, spec.name, labels=spec.labels)

    def teardown(self, lane_id): self.log.append(f"{self.name}.teardown")


class Gate:
    def __init__(self, verdict): self.verdict = verdict
    def check(self, request): return self.verdict


class Hook:
    def __init__(self, fail=False): self.events, self.fail = [], fail

    def on_event(self, event):
        self.events.append(event.kind)
        if self.fail:
            raise RuntimeError("hook boom")


class LoggedOrchestrator(HeadlessOrchestrator):
    def __init__(self, log, fail=False, capabilities=None):
        super().__init__(CAPABILITIES - {PERSONA_TEMPLATES} if capabilities is None else capabilities)
        self.log, self.fail = log, fail

    def spawn(self, spec):
        self.log.append("spawn")
        if self.fail:
            raise PortError("no terminal")
        return super().spawn(spec)

    def stop(self, handle):
        self.log.append("stop")
        super().stop(handle)


class OnMachine(Wrapper):
    """A wrapper that places the lane on another machine (spec.machine)."""

    def __init__(self, machine, log):
        super().__init__("on", log)
        self.machine = machine

    def wrap(self, spec, request, workspace):
        self.log.append(f"{self.name}.wrap")
        return replace(spec, machine=self.machine)


class PlacementTest(unittest.TestCase):
    """A lane placed on another machine (box1) by a project homed here (hub): the orchestrator must be
    able to do it and box1 must have opted in to lanes from hub."""

    OPT_IN = 'machine = "box1"\naccept_lanes_from = ["hub"]\n'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = StateStore(self.tmp.name)
        self.log = Log()

    def open(self, capabilities=CAPABILITIES - {PERSONA_TEMPLATES}, box1_config=OPT_IN, home="hub",
             parent=LaneHandle("hub-coord", "h0"), orchestrator=None):
        orch = orchestrator or LoggedOrchestrator(self.log, capabilities=capabilities)
        if box1_config is not None and hasattr(orch, "machine_files"):
            orch.machine_files[("box1", REMOTE_CONFIG_PATH)] = box1_config
        self.orch = orch
        p = Ports(tracker=Tracker(self.log), workspace=Workspaces(self.log), harness=Harness(),
                  orchestrator=orch, wrappers=(OnMachine("box1", self.log),))
        request = LaneRequest("demo", "DEMO-1", "builder", "standard", "DEMO-1-b", parent=parent)
        return open_lane(request, p, self.state, lambda role: "persona", home=home)

    def assertRefused(self, res, *words):
        self.assertEqual((res.status, res.step), ("denied", 7))
        for w in words:
            self.assertIn(w, res.reason)
        self.assertNotIn("spawn", self.log)
        self.assertNotIn("tracker.claim", self.log)
        self.assertIn("ws.remove:force=False", self.log)  # what steps 4-6 made is undone
        self.assertIn("on.teardown", self.log)
        self.assertEqual(self.state.list_lanes("demo"), [])
        events = [e for e, _ in self.state.read_events()]
        self.assertEqual(events[-1].kind, "lane.denied")
        self.assertEqual(events[-1].data["reason"], res.reason)

    def test_allowed_when_the_machine_opted_in_and_the_orchestrator_can(self):
        res = self.open()
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(res.handle.machine, "box1")
        self.assertEqual(self.orch.spec(res.handle).machine, "box1")
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-b").phase, "started")

    def test_a_lane_without_a_starter_needs_no_report_capability(self):
        self.assertTrue(self.open(capabilities={REMOTE}, parent=None).ok)

    def test_refused_without_an_opt_in(self):
        res = self.open(box1_config=None)  # box1 has no bosun config at all
        self.assertRefused(res, "box1", "does not accept lanes from hub", "accept_lanes_from")

    def test_refused_when_the_opt_in_names_other_homes(self):
        self.assertRefused(self.open(box1_config='accept_lanes_from = ["box2"]'), "does not accept lanes from hub")

    def test_refused_when_the_opt_in_cannot_be_read(self):
        self.assertRefused(self.open(box1_config="accept_lanes_from = ["), "box1", "could not be read", "invalid TOML")

    def test_refused_without_a_name_for_this_machine(self):
        self.assertRefused(self.open(home=""), "this machine has no name", "machine =")

    def test_refused_without_the_remote_or_report_capability(self):
        for missing, expected in ((REMOTE, ("box1", "no remote capability")),
                                  (REMOTE_REPORT, ("box1", "could not report", "remote_report"))):
            with self.subTest(missing=missing):
                self.assertRefused(self.open(capabilities=CAPABILITIES - {PERSONA_TEMPLATES, missing}), *expected)

    def test_refused_when_the_orchestrator_cannot_read_the_opt_in(self):
        class NoRead(LoggedOrchestrator):
            read_file = None
        orch = NoRead(self.log, capabilities=CAPABILITIES - {PERSONA_TEMPLATES})
        self.assertRefused(self.open(orchestrator=orch), "cannot read box1's bosun config")

    def test_a_lane_on_this_machine_needs_no_opt_in_or_name(self):
        p = Ports(tracker=Tracker(self.log), workspace=Workspaces(self.log), harness=Harness(),
                  orchestrator=LoggedOrchestrator(self.log, capabilities=set()))
        request = LaneRequest("demo", "DEMO-1", "builder", "standard", "DEMO-1-b", parent=LaneHandle("c", "h0"))
        self.assertTrue(open_lane(request, p, self.state, lambda role: "persona").ok)


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = StateStore(self.tmp.name)
        self.log = Log()
        self.persona = lambda role: f"persona:{role}"

    def ports(self, **kw):
        base = dict(
            tracker=Tracker(self.log), workspace=Workspaces(self.log), harness=Harness(),
            orchestrator=LoggedOrchestrator(self.log),
        )
        base.update(kw)
        return Ports(**base)

    def request(self, parent=None):
        return LaneRequest("demo", "DEMO-1", "builder", "standard", "DEMO-1-b", parent=parent)

    def kinds(self):
        return [e.kind for e, _ in self.state.read_events()]

    def test_templates_on_persona_not_in_argv(self):
        orch = LoggedOrchestrator(self.log, capabilities=CAPABILITIES)
        p = self.ports(orchestrator=orch, wrappers=(Wrapper("w1", self.log),))
        res = open_lane(self.request(), p, self.state, self.persona)
        self.assertTrue(res.ok)
        self.assertEqual(p.harness.seen[0], "")
        spec = orch.spec(res.handle)
        self.assertEqual(spec.template, "bosun-builder-standard")
        self.assertEqual(orch.templates["bosun-builder-standard"], "persona:builder")
        self.assertEqual(spec.argv, ("w1", "agent"))
        self.assertIn("DEMO-1", spec.task or p.harness.seen[1])

    def test_templates_off_persona_in_harness(self):
        p = self.ports()
        res = open_lane(self.request(), p, self.state, self.persona)
        self.assertEqual(p.harness.seen[0], "persona:builder")
        self.assertIsNone(p.orchestrator.spec(res.handle).template)
        self.assertEqual(p.orchestrator.templates, {})

    def test_the_lane_record_keeps_the_environment(self):
        res = open_lane(self.request(), self.ports(environment="box"), self.state, self.persona)
        self.assertTrue(res.ok)
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-b").environment, "box")

    def test_a_tier_without_a_harness_opens_nothing(self):
        res = open_lane(self.request(), self.ports(harness=None), self.state, self.persona)
        self.assertEqual((res.status, res.step), ("failed", 4))
        self.assertIn('is "none"', res.reason)
        self.assertEqual(self.log, ["tracker.get"])  # no workspace, no spawn, no claim

    def test_claude_harness_omits_persona_flag_when_empty(self):
        from bosun.builtin.claude import ClaudeHarness
        h = ClaudeHarness({"standard": "claude:opus"})
        ws = Workspace(Path("/tmp/ws"), "b", "main")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.tmp.name}):  # not the owner's settings
            self.assertNotIn("--append-system-prompt", h.launch(self.request(), "", "t", ws).argv)
            self.assertIn("--append-system-prompt", h.launch(self.request(), "p", "t", ws).argv)

    def test_files_placed_in_workspace(self):
        class FilesWrapper(Wrapper):
            def wrap(self, spec, request, workspace):
                return replace(spec, files={"policy/p.json": "{}", "x.txt": "x"})
        d = Path(self.tmp.name) / "ws"
        d.mkdir()
        p = self.ports(workspace=Workspaces(self.log, path=d), wrappers=(FilesWrapper("f", self.log),))
        self.assertTrue(open_lane(self.request(), p, self.state, self.persona).ok)
        self.assertEqual((d / "policy/p.json").read_text(), "{}")
        self.assertEqual((d / "x.txt").read_text(), "x")

    def test_files_outside_workspace_refused(self):
        for bad in ("/etc/x", "../x", "a/../../x"):
            class FilesWrapper(Wrapper):
                def wrap(self, spec, request, workspace, bad=bad):
                    return replace(spec, files={"ok.txt": "1", bad: "x"})
            d = Path(self.tmp.name) / "ws"
            d.mkdir(exist_ok=True)
            self.log.clear()
            p = self.ports(workspace=Workspaces(self.log, path=d), wrappers=(FilesWrapper("f", self.log),))
            res = open_lane(self.request(), p, self.state, self.persona)
            self.assertEqual((res.status, res.step), ("failed", 7))
            self.assertFalse((d / "ok.txt").exists())
            self.assertNotIn("spawn", self.log)

    def test_success(self):
        hook = Hook()
        wr = [Wrapper("w1", self.log), Wrapper("w2", self.log)]
        parent = LaneHandle("coord", "h0")
        p = self.ports(wrappers=tuple(wr), hooks=(hook,), gates=(Gate(Verdict.allow()),))
        res = open_lane(self.request(parent), p, self.state, self.persona)
        self.assertTrue(res.ok)
        self.assertEqual(self.log, ["tracker.get", "ws.create", "w1.prepare", "w1.wrap", "w2.prepare",
                                    "w2.wrap", "spawn", "tracker.claim"])
        spec = p.orchestrator.spec(res.handle)
        self.assertEqual(spec.argv, ("w2", "w1", "agent"))
        self.assertEqual(spec.parent, parent)
        self.assertEqual(dict(spec.labels), {
            "bosun.project": "demo", "bosun.role": "builder", "bosun.lane": "DEMO-1-b",
            "bosun.issue": "DEMO-1", "bosun.tier": "standard", "bosun.parent": "h0"})
        self.assertEqual(p.harness.seen[0], "persona:builder")
        self.assertIn("DEMO-1", p.harness.seen[1])
        rec = self.state.read_lane("demo", "DEMO-1-b")
        self.assertEqual((rec.phase, rec.handle), ("started", res.handle))
        self.assertEqual(self.kinds(), ["lane.requested", "lane.started"])
        self.assertEqual(hook.events, ["lane.requested", "lane.started"])

    def test_what_ran_the_lane_is_on_lane_started_and_the_ledger_line(self):
        p = self.ports(model="claude:opus", hooks=(Ledger(self.state),))
        self.assertTrue(open_lane(self.request(), p, self.state, self.persona).ok)
        ran = {"role": "builder", "tier": "standard", "model": "claude:opus",
               "persona_sha": hashlib.sha1(b"persona:builder").hexdigest()}
        (started,) = [e for e, _ in self.state.read_events() if e.kind == "lane.started"]
        self.assertEqual({k: started.data.get(k) for k in ran}, ran)

        # A persona or tier table edited after the launch does not change what the ledger says ran.
        record_merged("demo", "DEMO-1-b", p, self.state, pr=5)
        close_lane("demo", "DEMO-1-b", "merged", replace(p, model="claude:haiku"), self.state)
        lines = [json.loads(x) for x in
                 (Path(self.tmp.name) / "demo" / "ledger.jsonl").read_text().splitlines()]
        self.assertEqual([x["kind"] for x in lines], ["lane.merged", "lane.closed"])
        for line in lines:
            self.assertEqual({k: line["data"].get(k) for k in ran}, ran)

    def test_the_model_label_is_the_model_part_on_the_default_harness_and_harness_model_otherwise(self):
        from bosun.pipeline import model_label
        cases = [
            ("opencode:opencode-go/deepseek-v4-pro", "opencode", "deepseek-v4-pro"),
            ("opencode:opencode-go/deepseek-v4.1-flash", "opencode", "deepseek-v4.1-flash"),
            ("claude:opus", "opencode", "claude:opus"),
            ("claude:opus", "claude", "opus"),
            ("opencode:deepseek-v4-pro", "opencode", "deepseek-v4-pro"),
            ("opencode:opencode-go/deepseek-v4-pro", "", "opencode:opencode-go/deepseek-v4-pro"),
        ]
        for model, default, shown in cases:
            with self.subTest(model=model, default=default):
                self.assertEqual(model_label(model, default), shown)

    def test_every_lane_carries_the_model_label_and_records_the_full_model(self):
        p = self.ports(model="opencode:opencode-go/deepseek-v4-pro", default_harness="opencode")
        self.assertTrue(open_lane(self.request(), p, self.state, self.persona).ok)
        spec = p.orchestrator.spec(p.orchestrator.list()[0].handle)
        self.assertEqual(spec.labels["bosun.model"], "deepseek-v4-pro")
        self.assertEqual(spec.labels["bosun.tier"], "standard")
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-b").request.model,
                         "opencode:opencode-go/deepseek-v4-pro")

    def test_a_lane_on_another_harness_keeps_the_harness_prefix(self):
        p = self.ports(model="claude:opus", default_harness="opencode")
        self.assertTrue(open_lane(self.request(), p, self.state, self.persona).ok)
        spec = p.orchestrator.spec(p.orchestrator.list()[0].handle)
        self.assertEqual(spec.labels["bosun.model"], "claude:opus")

    def test_persona_sha_follows_the_persona_text(self):
        for lane, text in (("A", "be brief"), ("B", "be brief"), ("C", "be thorough")):
            request = replace(self.request(), lane_id=lane)
            self.assertTrue(open_lane(request, self.ports(), self.state, lambda role, t=text: t).ok)
        shas = [e.data.get("persona_sha") for e, _ in self.state.read_events() if e.kind == "lane.started"]
        self.assertEqual(shas[0], shas[1])
        self.assertNotEqual(shas[0], shas[2])

    def test_defer_and_deny(self):
        for verdict, status, kind in ((Verdict.defer("busy", 30), "deferred", "lane.deferred"),
                                      (Verdict.deny("no"), "denied", "lane.denied")):
            self.log.clear()
            res = open_lane(self.request(), self.ports(gates=(Gate(Verdict.allow()), Gate(verdict))),
                            self.state, self.persona)
            self.assertEqual((res.status, res.step), (status, 3))
            self.assertEqual(self.log, ["tracker.get"])  # nothing created, nothing claimed
            self.assertIn(kind, self.kinds())
        self.assertEqual(res.reason, "no")
        with self.assertRaises(FileNotFoundError):
            self.state.read_lane("demo", "DEMO-1-b")

    def test_defer_carries_retry_after(self):
        res = open_lane(self.request(), self.ports(gates=(Gate(Verdict.defer("busy", 30)),)),
                        self.state, self.persona)
        self.assertEqual((res.reason, res.retry_after), ("busy", 30))

    def test_wrap_failure_unwinds(self):
        wr = (Wrapper("w1", self.log), Wrapper("w2", self.log, fail_wrap=True))
        res = open_lane(self.request(), self.ports(wrappers=wr), self.state, self.persona)
        self.assertEqual((res.status, res.reason, res.step), ("failed", "wrap broke", 6))
        self.assertEqual(self.log[self.log.index("w2.wrap") + 1:],
                         ["w2.teardown", "w1.teardown", "ws.remove:force=False"])
        self.assertNotIn("spawn", self.log)
        self.assertNotIn("tracker.claim", self.log)
        self.assertNotIn("lane.started", self.kinds())

    def test_spawn_failure_unwinds_and_never_claims(self):
        p = self.ports(wrappers=(Wrapper("w1", self.log),), orchestrator=LoggedOrchestrator(self.log, fail=True))
        res = open_lane(self.request(), p, self.state, self.persona)
        self.assertEqual((res.status, res.step), ("failed", 7))
        self.assertEqual(self.log[-2:], ["w1.teardown", "ws.remove:force=False"])
        self.assertNotIn("tracker.claim", self.log)

    def test_undelivered_first_message_keeps_the_lane(self):
        orch = LoggedOrchestrator(self.log)
        orch.refuse_first_message = "blocked (permission)"
        res = open_lane(self.request(), self.ports(orchestrator=orch), self.state, self.persona)
        self.assertTrue(res.ok)  # the terminal runs, so the lane is recorded, never left unrecorded
        self.assertNotIn("stop", self.log)
        self.assertIn("tracker.claim", self.log)
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-b").handle, res.handle)
        self.assertTrue(any("first message not delivered" in e and "blocked (permission)" in e for e in res.errors))

    def test_preexisting_workspace_is_not_removed(self):
        p = self.ports(workspace=Workspaces(self.log, created=False),
                       orchestrator=LoggedOrchestrator(self.log, fail=True))
        open_lane(self.request(), p, self.state, self.persona)
        self.assertFalse([x for x in self.log if x.startswith("ws.remove")])

    def test_claim_failure_stops_the_lane(self):
        p = self.ports()
        p.tracker.claim = lambda i, l: (_ for _ in ()).throw(PortError("taken"))
        res = open_lane(self.request(), p, self.state, self.persona)
        self.assertEqual((res.status, res.step), ("failed", 8))
        self.assertEqual(self.log[-2:], ["stop", "ws.remove:force=False"])

    def test_hook_failure_does_not_break(self):
        hook = Hook(fail=True)
        res = open_lane(self.request(), self.ports(hooks=(hook,)), self.state, self.persona)
        self.assertTrue(res.ok)
        self.assertTrue(any("hook boom" in e for e in res.errors))
        self.assertEqual(hook.events, ["lane.requested", "lane.started"])

    def test_close_merged(self):
        wr = (Wrapper("w1", self.log), Wrapper("w2", self.log))
        hook = Hook()
        p = self.ports(wrappers=wr, hooks=(hook,))
        open_lane(self.request(), p, self.state, self.persona)
        self.log.clear()
        res = close_lane("demo", "DEMO-1-b", "merged", p, self.state, reason="done")
        self.assertTrue(res.ok and res.workspace_removed)
        # every event names its project, so machine-wide hooks (the ledger) can file it
        events = [e for e, _ in self.state.read_events()]
        self.assertTrue(events)
        self.assertTrue(all(e.data.get("project") == "demo" for e in events))
        self.assertEqual(self.log, ["stop", "w2.teardown", "w1.teardown", "ws.remove:force=True",
                                    "tracker.close:done"])
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-b").phase, "closed")
        self.assertEqual(hook.events[-1], "lane.closed")
        self.assertEqual(self.kinds()[-1], "lane.closed")

    def test_a_close_whose_record_closed_says_so_though_a_step_failed(self):  # bosun-6q8
        p = self.ports()
        open_lane(self.request(), p, self.state, self.persona)
        p.orchestrator.stop = lambda h: (_ for _ in ()).throw(PortError("orca: terminal_handle_stale"))
        res = close_lane("demo", "DEMO-1-b", "kept", p, self.state)
        self.assertTrue(res.closed)
        self.assertFalse(res.ok)

    def test_close_abandoned_releases(self):
        p = self.ports()
        open_lane(self.request(), p, self.state, self.persona)
        self.log.clear()
        close_lane("demo", "DEMO-1-b", "abandoned", p, self.state)
        self.assertEqual(self.log, ["stop", "ws.remove:force=False", "tracker.get", "tracker.release"])

    def test_close_kept_leaves_workspace(self):
        p = self.ports()
        open_lane(self.request(), p, self.state, self.persona)
        self.log.clear()
        res = close_lane("demo", "DEMO-1-b", "kept", p, self.state)
        self.assertFalse(res.workspace_removed)
        self.assertEqual(self.log, ["stop", "tracker.get", "tracker.release"])

    def test_close_continues_past_failures(self):
        p = self.ports()
        open_lane(self.request(), p, self.state, self.persona)
        p.workspace.remove = lambda ws, force=False: (_ for _ in ()).throw(PortError("has commits"))
        res = close_lane("demo", "DEMO-1-b", "merged", p, self.state)
        self.assertFalse(res.ok)
        self.assertFalse(res.workspace_removed)
        self.assertIn("tracker.close:merged", self.log)
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-b").phase, "closed")

    def test_close_unknown_lane_and_outcome(self):
        with self.assertRaises(FileNotFoundError):
            close_lane("demo", "nope", "merged", self.ports(), self.state)
        with self.assertRaises(ValueError):
            close_lane("demo", "x", "bogus", self.ports(), self.state)

    def test_close_never_removes_a_lane_without_a_worktree(self):
        p = self.ports()
        req = replace(self.request(), role="scout", workspace="none")
        self.assertTrue(open_lane(req, p, self.state, self.persona).ok)
        self.log.clear()
        res = close_lane("demo", "DEMO-1-b", "abandoned", p, self.state, force=True)
        self.assertTrue(res.ok)
        self.assertFalse(res.workspace_removed)
        self.assertEqual(self.log, ["stop", "tracker.get", "tracker.release"])

    def test_close_removes_a_review_checkout(self):
        p = self.ports()
        req = replace(self.request(), role="reviewer", workspace="commit", commit="abc123")
        res = open_lane(req, p, self.state, self.persona)
        self.assertEqual((res.workspace.mode, res.workspace.commit), ("commit", "abc123"))
        self.log.clear()
        self.assertTrue(close_lane("demo", "DEMO-1-b", "abandoned", p, self.state).workspace_removed)
        self.assertEqual(self.log, ["stop", "ws.remove:force=False", "tracker.get", "tracker.release"])
        saved = self.state.read_lane("demo", "DEMO-1-b")
        self.assertEqual((saved.request.workspace, saved.request.commit), ("commit", "abc123"))
        self.assertEqual(saved.workspace.mode, "commit")

    def builder_and_reviewer(self, tracker):
        p = self.ports(tracker=tracker)
        review = replace(self.request(), role="reviewer", lane_id="DEMO-1-r", workspace="commit", commit="abc123")
        self.assertTrue(open_lane(self.request(), p, self.state, self.persona).ok)
        self.assertTrue(open_lane(review, p, self.state, self.persona).ok)
        self.log.clear()
        return p

    def close(self, p, lane_id, outcome="abandoned"):
        res = close_lane("demo", lane_id, outcome, p, self.state)
        self.assertTrue(res.ok, res.errors)

    def test_closing_a_reviewer_keeps_the_builders_claim(self):
        for outcome in ("abandoned", "kept"):
            with self.subTest(outcome):
                self.state = StateStore(Path(self.tmp.name) / outcome)
                tracker = ClaimTracker(self.log)
                p = self.builder_and_reviewer(tracker)
                self.close(p, "DEMO-1-r", outcome)
                self.assertTrue(tracker.claimed)
                self.assertEqual(tracker.lanes, {"DEMO-1-b"})
                self.assertNotIn("tracker.release", self.log)

    def test_closing_the_last_lane_releases(self):
        tracker = ClaimTracker(self.log)
        p = self.builder_and_reviewer(tracker)
        self.close(p, "DEMO-1-r")
        self.close(p, "DEMO-1-b")
        self.assertFalse(tracker.claimed)
        self.assertEqual(tracker.lanes, set())

    def test_merged_close_closes_the_issue_with_a_reviewer_still_open(self):
        p = self.builder_and_reviewer(ClaimTracker(self.log))
        self.close(p, "DEMO-1-b", "merged")
        self.assertIn("tracker.close:merged", self.log)

    def test_a_reviewers_merged_close_never_closes_the_issue(self):  # bosun-0pq
        tracker = ClaimTracker(self.log)
        p = self.builder_and_reviewer(tracker)
        self.close(p, "DEMO-1-r", "merged")
        self.assertFalse(tracker.closed)
        self.assertNotIn("tracker.close:merged", self.log)
        self.assertEqual(tracker.lanes, {"DEMO-1-b"})
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-r").phase, "closed")
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-b").phase, "started")

    def test_lanes_on_other_issues_or_projects_do_not_hold_the_claim(self):
        tracker = ClaimTracker(self.log)
        p = self.ports(tracker=tracker)
        for other in (replace(self.request(), issue="DEMO-2", lane_id="DEMO-2-b"),
                      replace(self.request(), project="orchard", lane_id="DEMO-1-o"),
                      self.request()):
            self.assertTrue(open_lane(other, p, self.state, self.persona).ok)
        self.log.clear()
        self.close(p, "DEMO-1-b")
        self.assertIn("tracker.release", self.log)

    def test_closing_a_lane_on_a_closed_issue_leaves_it_closed(self):
        for outcome in ("abandoned", "kept"):
            with self.subTest(outcome):
                self.state = StateStore(Path(self.tmp.name) / outcome)
                tracker = ClaimTracker(self.log)
                p = self.builder_and_reviewer(tracker)
                self.close(p, "DEMO-1-b", "merged")
                self.log.clear()
                self.close(p, "DEMO-1-r", outcome)
                self.assertNotIn("tracker.release", self.log)
                self.assertFalse([e for e in self.log if e.startswith("tracker.drop_claim")])

    def break_the_record(self, lane_id):
        """The open of `lane_id` fails after its claim: the lane record cannot be written."""
        write = self.state.write_lane

        def fail(record):
            if record.request.lane_id == lane_id:
                raise OSError("disk full")
            write(record)

        self.state.write_lane = fail

    def test_a_failed_open_releases_its_own_claim(self):
        tracker = ClaimTracker(self.log)
        self.break_the_record("DEMO-1-b")
        with self.assertRaises(OSError):
            open_lane(self.request(), self.ports(tracker=tracker), self.state, self.persona)
        self.assertFalse(tracker.claimed)

    def test_a_failed_open_keeps_another_lanes_claim(self):
        tracker = ClaimTracker(self.log)
        p = self.ports(tracker=tracker)
        self.assertTrue(open_lane(self.request(), p, self.state, self.persona).ok)
        self.break_the_record("DEMO-1-r")
        with self.assertRaises(OSError):
            open_lane(replace(self.request(), lane_id="DEMO-1-r"), p, self.state, self.persona)
        self.assertTrue(tracker.claimed)
        self.assertEqual(tracker.lanes, {"DEMO-1-b"})

    def test_two_closes_at_once_leave_the_issue_released(self):
        """The builder closes inside the reviewer's `drop_claim`: the interleaving that once left the issue
        claimed by no lane."""
        tracker = ClaimTracker(self.log)
        p = self.builder_and_reviewer(tracker)
        drop = tracker.drop_claim

        def overlapping(issue_id, lane_id):
            drop(issue_id, lane_id)
            if lane_id == "DEMO-1-r":
                tracker.drop_claim = drop
                self.close(p, "DEMO-1-b")

        tracker.drop_claim = overlapping
        self.close(p, "DEMO-1-r")
        self.assertFalse(tracker.claimed)
        self.assertEqual(tracker.lanes, set())

    def test_a_failed_unclaim_on_close_is_named_for_what_it_did(self):
        tracker = ClaimTracker(self.log)
        p = self.builder_and_reviewer(tracker)

        def boom(issue_id, lane_id): raise RuntimeError("bd down")

        tracker.drop_claim = boom
        res = close_lane("demo", "DEMO-1-r", "abandoned", p, self.state)
        self.assertEqual(res.errors, ("tracker unclaim: bd down",))

    def test_a_reviewer_close_during_a_merge_does_not_release_the_merged_issue(self):
        tracker = ClaimTracker(self.log)
        p = self.builder_and_reviewer(tracker)
        record_merged("demo", "DEMO-1-b", p, self.state)
        close = tracker.close

        def reviewer_closes_first(issue_id, reason):
            tracker.close = close
            self.close(p, "DEMO-1-r")
            close(issue_id, reason)

        tracker.close = reviewer_closes_first
        self.close(p, "DEMO-1-b", "merged")
        self.assertTrue(tracker.closed)
        self.assertNotIn("tracker.release", self.log)

    def test_a_close_interrupted_before_the_unclaim_leaves_the_lane_open(self):
        tracker = ClaimTracker(self.log)
        p = self.builder_and_reviewer(tracker)

        def interrupted(issue_id, lane_id): raise KeyboardInterrupt

        tracker.drop_claim = interrupted
        with self.assertRaises(KeyboardInterrupt):
            close_lane("demo", "DEMO-1-r", "abandoned", p, self.state)
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-r").phase, "started")
        del tracker.drop_claim
        self.close(p, "DEMO-1-r")
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-r").phase, "closed")

    def test_an_interrupted_close_keeps_a_send_recorded_meanwhile(self):  # bosun-mpu review m2
        tracker = ClaimTracker(self.log)
        p = self.builder_and_reviewer(tracker)

        def send_then_interrupt(issue_id, lane_id):
            self.state.update_lane("demo", "DEMO-1-r", lambda r: replace(r, times={**r.times, "sent": 9.0}))
            raise KeyboardInterrupt

        tracker.drop_claim = send_then_interrupt
        with self.assertRaises(KeyboardInterrupt):
            close_lane("demo", "DEMO-1-r", "abandoned", p, self.state)
        rec = self.state.read_lane("demo", "DEMO-1-r")
        self.assertEqual((rec.phase, rec.times.get("sent")), ("started", 9.0))

    def test_a_close_between_another_lanes_claim_and_its_open_keeps_that_claim(self):
        tracker = ClaimTracker(self.log)
        p = self.ports(tracker=tracker)
        self.assertTrue(open_lane(self.request(), p, self.state, self.persona).ok)
        claim = tracker.claim

        def builder_closes_meanwhile(issue_id, lane_id):
            claim(issue_id, lane_id)
            tracker.claim = claim
            self.close(p, "DEMO-1-b")

        tracker.claim = builder_closes_meanwhile
        review = replace(self.request(), role="reviewer", lane_id="DEMO-1-r", workspace="commit", commit="abc123")
        self.assertTrue(open_lane(review, p, self.state, self.persona).ok)
        self.assertTrue(tracker.claimed)
        self.assertEqual(tracker.lanes, {"DEMO-1-r"})

    def test_a_failed_claim_marks_the_lane_record_failed(self):
        tracker = ClaimTracker(self.log)

        def refuse(issue_id, lane_id): raise OSError("bd down")

        tracker.claim = refuse
        with self.assertRaises(OSError):
            open_lane(self.request(), self.ports(tracker=tracker), self.state, self.persona)
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-b").phase, "failed")

    def test_a_reviewer_close_that_reads_the_issue_just_before_a_merge_does_not_release_it(self):
        """bosun-o7o m1: the reviewer reads the issue (still open), then the builder's whole merged close runs,
        then the reviewer looks for other holders."""
        tracker = ClaimTracker(self.log)
        p = self.builder_and_reviewer(tracker)
        record_merged("demo", "DEMO-1-b", p, self.state)
        get = tracker.get

        def merge_lands_after_the_read(issue_id):
            issue = get(issue_id)
            tracker.get = get
            self.close(p, "DEMO-1-b", "merged")
            return issue

        tracker.get = merge_lands_after_the_read
        self.close(p, "DEMO-1-r")
        self.assertTrue(tracker.closed)
        self.assertNotIn("tracker.release", self.log)

    def test_a_failed_claim_while_the_other_lane_closes_releases_the_issue(self):
        """bosun-o7o m2: the builder closes (leaving the claim to the opening reviewer), then the reviewer's
        claim fails. No lane is left, so the issue must not stay claimed."""
        tracker = ClaimTracker(self.log)
        p = self.ports(tracker=tracker)
        self.assertTrue(open_lane(self.request(), p, self.state, self.persona).ok)
        claim = tracker.claim

        def builder_closes_then_claim_fails(issue_id, lane_id):
            tracker.claim = claim
            self.close(p, "DEMO-1-b")
            raise PortError("bd down")

        tracker.claim = builder_closes_then_claim_fails
        review = replace(self.request(), role="reviewer", lane_id="DEMO-1-r", workspace="commit", commit="abc123")
        res = open_lane(review, p, self.state, self.persona)
        self.assertEqual(res.status, "failed")
        self.assertFalse(tracker.claimed)
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-r").phase, "failed")

    def test_a_failed_claim_with_no_other_lane_leaves_the_issue_alone(self):
        """The claim may have failed because someone else holds the issue: that claim is not this lane's."""
        tracker = ClaimTracker(self.log)
        tracker.claimed = True

        def taken(issue_id, lane_id): raise PortError("taken")

        tracker.claim = taken
        res = open_lane(self.request(), self.ports(tracker=tracker), self.state, self.persona)
        self.assertEqual(res.status, "failed")
        self.assertTrue(tracker.claimed)
        self.assertNotIn("tracker.release", self.log)

    def test_a_merged_close_whose_tracker_close_fails_keeps_holding_the_issue(self):
        """bosun-o7o m3: the lane stays `merged`, so a reviewer close does not release the merged issue and the
        builder's close can be rerun."""
        tracker = ClaimTracker(self.log)
        p = self.builder_and_reviewer(tracker)
        record_merged("demo", "DEMO-1-b", p, self.state)
        close = tracker.close

        def bd_down(issue_id, reason): raise PortError("bd down")

        tracker.close = bd_down
        res = close_lane("demo", "DEMO-1-b", "merged", p, self.state)
        self.assertEqual(res.errors, ("tracker close: bd down",))
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-b").phase, "merged")
        self.assertNotIn("lane.closed", self.kinds())
        self.close(p, "DEMO-1-r")
        self.assertNotIn("tracker.release", self.log)
        self.assertTrue(tracker.claimed)
        tracker.close = close
        close_lane("demo", "DEMO-1-b", "merged", p, self.state)
        self.assertTrue(tracker.closed)
        self.assertEqual(self.state.read_lane("demo", "DEMO-1-b").phase, "closed")

    def test_a_failed_read_still_drops_the_closing_lanes_mark(self):
        """bosun-ul9 m1: while another lane holds the issue, a failed `get` does not keep the label."""
        tracker = ClaimTracker(self.log)
        p = self.builder_and_reviewer(tracker)

        def bd_down(issue_id): raise PortError("bd down")

        tracker.get = bd_down
        res = close_lane("demo", "DEMO-1-r", "abandoned", p, self.state)
        self.assertEqual(res.errors, ("tracker unclaim: bd down",))
        self.assertEqual(tracker.lanes, {"DEMO-1-b"})
        self.assertTrue(tracker.claimed)

    def test_drop_claim_docstring_states_when_the_core_calls_it(self):
        from bosun.ports import Tracker
        doc = " ".join(Tracker.__doc__.split())
        for phrase in ("close, or an open that fails after its claim", "another open lane",
                       "not called when", "issue is closed", "never reopen"):
            self.assertIn(phrase, doc)

    def test_a_tracker_without_drop_claim_still_keeps_the_claim(self):
        p = self.builder_and_reviewer(Tracker(self.log))
        self.close(p, "DEMO-1-r")
        self.assertNotIn("tracker.release", self.log)

    def test_provider_that_ignores_the_mode_fails_the_open(self):
        p = self.ports(workspace=Workspaces(self.log, ignore_mode=True))
        req = replace(self.request(), role="reviewer", workspace="commit", commit="abc123")
        res = open_lane(req, p, self.state, self.persona)
        self.assertEqual((res.status, res.step), ("failed", 4))
        self.assertIn("needs commit", res.reason)
        self.assertEqual(self.log, ["tracker.get", "ws.create", "ws.remove:force=False"])

    def test_provider_that_ignores_the_base_fails_the_open(self):
        p = self.ports(workspace=Workspaces(self.log))  # cuts every lane from main
        res = open_lane(replace(self.request(), base="away/2026-12-11"), p, self.state, self.persona)
        self.assertEqual((res.status, res.step), ("failed", 4))
        self.assertIn("cut the lane from main; it was asked for on away/2026-12-11", res.reason)
        self.assertEqual(self.log, ["tracker.get", "ws.create", "ws.remove:force=False"])

    def test_files_never_placed_in_the_main_checkout(self):
        class FilesWrapper(Wrapper):
            def wrap(self, spec, request, workspace):
                return replace(spec, files={"policy.json": "{}"})
        d = Path(self.tmp.name) / "main"
        d.mkdir()
        p = self.ports(workspace=Workspaces(self.log, path=d), wrappers=(FilesWrapper("w1", self.log),))
        req = replace(self.request(), role="scout", workspace="none")
        res = open_lane(req, p, self.state, self.persona)
        self.assertEqual(res.status, "failed")
        self.assertIn("main checkout", res.reason)
        self.assertFalse((d / "policy.json").exists())

    def test_request_workspace_and_commit_go_together(self):
        with self.assertRaises(ValueError):
            replace(self.request(), workspace="commit")
        with self.assertRaises(ValueError):
            replace(self.request(), commit="abc123")
        with self.assertRaises(ValueError):
            replace(self.request(), workspace="elsewhere")

    def test_file_persona_loader_strips_frontmatter(self):
        text = file_persona_loader(REPO)("builder")
        self.assertTrue(text.startswith("# Builder"))
        self.assertNotIn("default_tier", text)


class RestartTest(unittest.TestCase):
    """`restart_lane`: a fresh agent for a lane whose agent exited, on its own workspace, branch and brief."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = StateStore(self.tmp.name)
        self.log = Log()
        self.harness = Harness()
        self.orch = LoggedOrchestrator(self.log)
        self.ports = Ports(tracker=Tracker(self.log), workspace=Workspaces(self.log), harness=self.harness,
                           orchestrator=self.orch, hooks=(Hook(),))
        request = LaneRequest("demo", "DEMO-1", "builder", "standard", "DEMO-1-b",
                              brief=Path(".bosun/lanes/DEMO-1-b/brief.md"))
        self.opened = open_lane(request, self.ports, self.state, lambda role: "persona")
        self.assertTrue(self.opened.ok, self.opened.reason)
        self.log.clear()

    def restart(self):
        return restart_lane("demo", "DEMO-1-b", self.ports, self.state, lambda role: "persona")

    def test_an_exited_lane_gets_a_new_agent_on_the_same_workspace(self):
        self.orch.set_status(self.opened.handle, AgentStatus.EXITED)
        res = self.restart()
        self.assertTrue(res.ok, res.reason)
        self.assertNotEqual(res.handle.address, self.opened.handle.address)
        self.assertNotIn("ws.create", self.log)  # the workspace is the one it had
        self.assertNotIn("tracker.claim", self.log)  # and so is the claim
        self.assertEqual(res.workspace, self.opened.workspace)
        (rec,) = self.state.list_lanes("demo")
        self.assertEqual((rec.handle, rec.phase, rec.workspace), (res.handle, "started", self.opened.workspace))
        self.assertIn("restarted", rec.times)
        task = self.harness.seen[1]
        self.assertIn(".bosun/lanes/DEMO-1-b/brief.md", task)
        self.assertIn("Continue from your branch b", task)
        self.assertIn(".bosun/lanes/DEMO-1-b/report.md", task)
        started = [e for e, _ in self.state.read_events() if e.kind == "lane.started"]
        self.assertEqual(started[-1].data.get("restarted"), True)

    def test_a_lane_the_orchestrator_no_longer_lists_counts_as_exited(self):
        self.orch._handles.clear()  # a reboot: the orchestrator knows nothing of it
        self.assertTrue(self.restart().ok)

    def test_a_running_lane_is_refused(self):
        for status in (AgentStatus.WORKING, AgentStatus.DONE, AgentStatus.IDLE, AgentStatus.BLOCKED, AgentStatus.UNKNOWN):
            self.orch.set_status(self.opened.handle, status)
            res = self.restart()
            self.assertEqual(res.status, "denied", status)
            self.assertIn("still running", res.reason)
        self.assertNotIn("spawn", self.log)

    def test_a_closed_lane_is_refused(self):
        close_lane("demo", "DEMO-1-b", "kept", self.ports, self.state)
        res = self.restart()
        self.assertEqual(res.status, "denied")
        self.assertIn("closed", res.reason)
        self.assertNotIn("spawn", self.log)

    def test_an_orchestrator_that_cannot_list_refuses(self):
        self.orch.set_status(self.opened.handle, AgentStatus.EXITED)
        with mock.patch.object(self.orch, "list", side_effect=PortError("down")):
            res = self.restart()
        self.assertEqual(res.status, "denied")
        self.assertIn("down", res.reason)
        self.assertNotIn("spawn", self.log)

    def test_a_failed_spawn_leaves_the_record_as_it_was(self):
        self.orch.set_status(self.opened.handle, AgentStatus.EXITED)
        self.orch.fail = True
        res = self.restart()
        self.assertEqual(res.status, "failed")
        (rec,) = self.state.list_lanes("demo")
        self.assertEqual((rec.handle, rec.phase), (self.opened.handle, "started"))
        self.assertNotIn("restarting", rec.times)  # the claim is given back: a later restart may run
        self.assertNotIn("tracker.release", self.log)

    def live(self):
        return [s.handle.address for s in self.orch.list()
                if s.labels.get("bosun.lane") == "DEMO-1-b" and s.status is not AgentStatus.EXITED]

    def test_two_overlapping_restarts_start_one_agent(self):
        self.orch.set_status(self.opened.handle, AgentStatus.EXITED)
        spawn, inner = self.orch.spawn, []

        def racing(spec):  # a second restart lands while the first is launching
            if not inner:
                inner.append(None)
                inner[0] = self.restart()
            return spawn(spec)

        with mock.patch.object(self.orch, "spawn", side_effect=racing):
            outer = self.restart()
        self.assertTrue(outer.ok, outer.reason)
        self.assertEqual(inner[0].status, "denied")
        self.assertIn("already being restarted", inner[0].reason)
        (rec,) = self.state.list_lanes("demo")
        self.assertEqual(self.live(), [rec.handle.address])
        self.assertNotIn("restarting", rec.times)

    def test_a_restart_whose_claim_was_taken_over_stops_its_own_agent(self):
        self.orch.set_status(self.opened.handle, AgentStatus.EXITED)
        spawn, inner = self.orch.spawn, []

        def slow(spec):  # the first restart outlives its claim, and a second one takes it over
            if not inner:
                self.state.update_lane("demo", "DEMO-1-b", lambda cur: replace(
                    cur, times={**cur.times, "restarting": cur.times["restarting"] - 3600}))
                inner.append(None)
                inner[0] = self.restart()
            return spawn(spec)

        with mock.patch.object(self.orch, "spawn", side_effect=slow):
            outer = self.restart()
        self.assertTrue(inner[0].ok, inner[0].reason)
        self.assertEqual(outer.status, "failed")
        self.assertIn("restarted it meanwhile", outer.reason)
        (rec,) = self.state.list_lanes("demo")
        self.assertEqual((rec.handle, self.live()), (inner[0].handle, [inner[0].handle.address]))

    def restart_with(self, meanwhile):
        """A restart whose spawn first runs `meanwhile`, once; (its result, the log from then on)."""
        self.orch.set_status(self.opened.handle, AgentStatus.EXITED)
        self.ports = replace(self.ports, wrappers=(Wrapper("w1", self.log),))
        spawn, ran = self.orch.spawn, []

        def slow(spec):
            if not ran:
                ran.append(True)
                meanwhile()
                self.log.clear()
            return spawn(spec)

        with mock.patch.object(self.orch, "spawn", side_effect=slow):
            return self.restart(), list(self.log)

    def outlive_the_claim(self):
        self.state.update_lane("demo", "DEMO-1-b", lambda cur: replace(
            cur, times={**cur.times, "restarting": cur.times["restarting"] - 3600}))

    def test_a_restart_that_was_taken_over_leaves_the_newer_ones_wrappers_alone(self):
        def take_over():
            self.outlive_the_claim()
            self.assertTrue(self.restart().ok)

        res, log = self.restart_with(take_over)
        self.assertEqual(res.status, "failed")
        self.assertIn("stop", log)  # its own agent
        self.assertNotIn("w1.teardown", log)

    def test_a_restart_that_fails_while_another_holds_the_claim_leaves_the_wrappers_alone(self):
        def take_over():
            self.state.update_lane("demo", "DEMO-1-b", lambda cur: replace(
                cur, times={**cur.times, "restarting": cur.times["restarting"] + 700}))
            self.orch.fail = True

        res, log = self.restart_with(take_over)
        self.assertEqual(res.status, "failed")
        self.assertNotIn("w1.teardown", log)

    def test_a_restart_whose_taker_failed_tears_down_its_wrappers(self):
        def take_over_and_fail():
            self.outlive_the_claim()
            self.orch.fail = True
            self.assertEqual(self.restart().status, "failed")
            self.orch.fail = False

        res, log = self.restart_with(take_over_and_fail)
        self.assertEqual(res.status, "failed")
        self.assertIn("w1.teardown", log)

    def test_a_restart_of_a_lane_closed_meanwhile_tears_down_its_wrappers(self):
        res, log = self.restart_with(lambda: close_lane("demo", "DEMO-1-b", "kept", self.ports, self.state))
        self.assertEqual(res.status, "failed")
        self.assertIn("w1.teardown", log)

    def test_an_undelivered_first_message_is_reported(self):
        self.orch.set_status(self.opened.handle, AgentStatus.EXITED)
        self.orch.refuse_first_message = "agent not ready"
        res = self.restart()
        self.assertTrue(res.ok, res.reason)
        self.assertTrue(any("first message not delivered" in e and "agent not ready" in e
                            and "bosun lane send" in e for e in res.errors), res.errors)

    def test_the_old_exited_terminal_is_stopped(self):
        self.orch.set_status(self.opened.handle, AgentStatus.EXITED)
        with mock.patch.object(self.orch, "stop", wraps=self.orch.stop) as stop:
            res = self.restart()
        self.assertTrue(res.ok, res.reason)
        stop.assert_called_once_with(self.opened.handle)
        self.assertEqual(self.live(), [res.handle.address])

    def test_a_failed_stop_of_the_old_terminal_is_noted_not_fatal(self):
        self.orch.set_status(self.opened.handle, AgentStatus.EXITED)
        with mock.patch.object(self.orch, "stop", side_effect=PortError("gone")):
            res = self.restart()
        self.assertTrue(res.ok, res.reason)
        self.assertTrue(any("gone" in e for e in res.errors), res.errors)

    def test_an_old_terminal_no_longer_listed_is_not_stopped(self):
        self.orch._handles.clear()
        res = self.restart()
        self.assertTrue(res.ok, res.reason)
        self.assertNotIn("stop", self.log)


if __name__ == "__main__":
    unittest.main()

