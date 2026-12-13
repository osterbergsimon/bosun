"""A test-only extension for tests/test_cli.py: an in-memory tracker and one shared headless
orchestrator, so state survives between cli.main() calls in one test process, and a second harness
(`fakeagent`) for choosing the harness per tier."""

from pathlib import Path

from bosun.builtin.headless import HeadlessOrchestrator
from bosun.errors import PortError
from bosun.model import Issue, LaunchSpec

API = {"Tracker": 1, "Orchestrator": 1, "Harness": 1}


class FakeTracker:
    issues: dict = {}
    log: list = []

    def __init__(self, repo=None):
        self.repo = repo

    def ready(self):
        return [i for i in self.issues.values() if i.status == "open"]

    def get(self, issue_id):
        if issue_id not in self.issues:
            raise PortError(f"no such issue: {issue_id}")
        return self.issues[issue_id]

    def claim(self, issue_id, lane_id):
        self.log.append(("claim", issue_id, lane_id))
        i = self.get(issue_id)
        self.issues[issue_id] = Issue(i.id, i.title, status="in_progress")

    def release(self, issue_id):
        self.log.append(("release", issue_id))
        i = self.get(issue_id)
        self.issues[issue_id] = Issue(i.id, i.title, status="open")

    def close(self, issue_id, reason):
        self.log.append(("close", issue_id, reason))
        i = self.get(issue_id)
        self.issues[issue_id] = Issue(i.id, i.title, status="closed")

    def comment(self, issue_id, text):
        pass


class FakeAgentHarness:
    """Launches `fakeagent <model>` for the tiers mapped to fakeagent:<model>."""

    def __init__(self, tiers=None):
        self.table = dict(tiers or {})

    def default_tiers(self):
        return {"swift": "none", "standard": "fakeagent:small", "deep": "fakeagent:big", "top": "fakeagent:big"}

    def requires(self):
        return ["fakeagent-bin"]

    def skill_dirs(self):
        return [Path.home() / ".fakeagent" / "skills"]

    def tiers(self):
        return {t: e.partition(":")[2] for t, e in self.table.items() if e.partition(":")[0] == "fakeagent"}

    def launch(self, request, persona, task, workspace):
        model = self.tiers().get(request.tier)
        if model is None:
            raise PortError(f"fakeagent: tier {request.tier!r} is not mine")
        return LaunchSpec(argv=("fakeagent", model), cwd=workspace.path, name=request.lane_id, task=task)

    def resume(self, handle):
        return None


class InboxAgentHarness:
    """Launches `inboxagent <model>` for the tiers mapped to inboxagent:<model>, a program that reads its
    lane's inbox (the optional `inbox` capability)."""

    def __init__(self, tiers=None):
        self.table = dict(tiers or {})

    def tiers(self):
        return {t: e.partition(":")[2] for t, e in self.table.items() if e.partition(":")[0] == "inboxagent"}

    def inbox(self, request, workspace):
        return True

    def launch(self, request, persona, task, workspace):
        return LaunchSpec(argv=("inboxagent", self.tiers()[request.tier]), cwd=workspace.path,
                          name=request.lane_id, task=task)

    def resume(self, handle):
        return None


class QueueAgentHarness(InboxAgentHarness):
    """inboxagent whose reader queues a claimed message until a turn starts, then marks it seen."""

    inbox_queues = True

    def tiers(self):
        return {t: e.partition(":")[2] for t, e in self.table.items() if e.partition(":")[0] == "queueagent"}


class BareHarness:
    """Only the required methods: no default_tiers, requires or skill_dirs."""

    def __init__(self, tiers=None):
        self.table = dict(tiers or {})

    def tiers(self):
        return {t: e.partition(":")[2] for t, e in self.table.items() if e.partition(":")[0] == "bareagent"}

    def launch(self, request, persona, task, workspace):
        return LaunchSpec(argv=("bareagent",), cwd=workspace.path, name=request.lane_id, task=task)

    def resume(self, handle):
        return None


class BadTiersHarness(BareHarness):
    """A default_tiers() that gives a tier table check_tiers rejects."""

    def default_tiers(self):
        return {"standard": "no-colon-here"}


ORCH = HeadlessOrchestrator()
ORCH2 = HeadlessOrchestrator()


class OtherOrchestrator:
    """`headless-other`: a second shared orchestrator (ORCH2), for a project that chooses its own. Never a
    machine's default; it needs `otherorch-bin` on PATH."""

    never_default = True

    @staticmethod
    def requires():
        return ["otherorch-bin"]

    def __new__(cls):
        return ORCH2


def reset(issues):
    global ORCH, ORCH2
    ORCH = HeadlessOrchestrator()
    ORCH2 = HeadlessOrchestrator()
    FakeTracker.issues = {i.id: i for i in issues}
    FakeTracker.log = []


def register(registry):
    registry.add("Tracker", "fake", FakeTracker)
    registry.add("Orchestrator", "headless-shared", lambda: ORCH)
    registry.add("Orchestrator", "headless-other", OtherOrchestrator)
    registry.add("Harness", "fakeagent", FakeAgentHarness)
    registry.add("Harness", "bareagent", BareHarness)
    registry.add("Harness", "inboxagent", InboxAgentHarness)
    registry.add("Harness", "queueagent", QueueAgentHarness)
    registry.add("Harness", "badtiers", BadTiersHarness)
