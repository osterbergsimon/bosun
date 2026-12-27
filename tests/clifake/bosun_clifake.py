"""A test-only extension for tests/test_cli.py: an in-memory tracker and one shared headless
orchestrator, so state survives between cli.main() calls in one test process, and a second harness
(`fakeagent`) for choosing the harness per tier."""

import time
from pathlib import Path

from bosun.builtin.headless import HeadlessOrchestrator
from bosun.errors import PortError
from bosun.model import AgentStatus, CommandResult, Event, Issue, LaunchSpec

API = {"Tracker": 1, "Orchestrator": 1, "Harness": 1, "Wrapper": 1}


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

    unreadable = None  # why `check` fails; None: it reads
    backup = None  # what `backup_problem` says; None: backed up

    def check(self):
        if self.unreadable:
            raise PortError(self.unreadable)

    def backup_problem(self):
        return self.backup

    prefix = None  # the database's issue prefix; None: no database yet

    def issue_prefix(self):
        return self.prefix

    def set_issue_prefix(self, prefix):
        if self.issues:
            return False
        FakeTracker.prefix = prefix
        return True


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


class MachinesOrchestrator(HeadlessOrchestrator):
    """`headless-machines`: lists two machines for `doctor`; `desk` opted in, `box` did not. Never a default."""

    never_default = True

    def capabilities(self):
        return frozenset({"remote", "remote_report"})

    def machines(self):
        return ["desk", "box"]

    def read_file(self, machine, path):
        return 'accept_lanes_from = ["hub"]\n' if machine == "desk" else None

    def run_command(self, machine, argv, timeout=60.0):
        return CommandResult(0, "", "")


class OtherOrchestrator:
    """`headless-other`: a second shared orchestrator (ORCH2), for a project that chooses its own. Never a
    machine's default; it needs `otherorch-bin` on PATH."""

    never_default = True

    @staticmethod
    def requires():
        return ["otherorch-bin"]

    def __new__(cls):
        return ORCH2


class ForgetfulOrchestrator:
    """`forgetful-a` and `forgetful-b`: terminals shared between builds (FORGETFUL[name], as a real
    multiplexer's are), but each build, one per bosun process, remembers what it saw only in memory, as an
    adapter does for a caller not in a terminal of its own kind. Its first look at a terminal is not news
    (unless blocked), so
    a terminal that exited between two `lane wait` processes gives no event."""

    never_default = True

    def __init__(self, base):
        self._base = base
        # A first look at a blocked terminal is news (as the adapters have it); at any other state it is not.
        self._seen = {s.handle.address: s.status for s in base.list() if s.status is not AgentStatus.BLOCKED}

    def __getattr__(self, name):
        return getattr(self._base, name)

    def capabilities(self):
        return self._base.capabilities()

    def spawn(self, spec):
        handle = self._base.spawn(spec)
        self._seen[handle.address] = AgentStatus.WORKING
        return handle

    def send(self, handle, text):
        self._base.send(handle, text)

    def list(self):
        return self._base.list()

    def stop(self, handle):
        self._base.stop(handle)

    def install_persona(self, role, tier, text, argv):
        return self._base.install_persona(role, tier, text, argv)

    def next_event(self, timeout=None):
        kinds = {AgentStatus.EXITED: "lane.exited", AgentStatus.BLOCKED: "lane.asked"}
        for s in self._base.list():
            if self._seen.get(s.handle.address) != s.status:
                self._seen[s.handle.address] = s.status
                if s.status in kinds:
                    return Event(kinds[s.status], s.handle.lane_id, time.time(), {})
        return None


FORGETFUL = {}


class LoggedWrapper:
    """A wrapper that only logs what is asked of it, in WRAP_LOG, as "<name>.<step>"."""

    def __init__(self, name):
        self.name = name

    def prepare(self, request, workspace):
        WRAP_LOG.append(f"{self.name}.prepare")

    def wrap(self, spec, request, workspace):
        return spec

    def teardown(self, lane_id):
        WRAP_LOG.append(f"{self.name}.teardown")


WRAP_LOG = []
WRAPPERS = ("wrap-a", "wrap-b")  # the ones registered; a test drops one to unregister it


def reset(issues):
    global ORCH, ORCH2
    ORCH = HeadlessOrchestrator()
    ORCH2 = HeadlessOrchestrator()
    FORGETFUL.clear()
    FORGETFUL.update({"forgetful-a": HeadlessOrchestrator(), "forgetful-b": HeadlessOrchestrator()})
    FakeTracker.issues = {i.id: i for i in issues}
    FakeTracker.log = []
    FakeTracker.prefix = None
    FakeTracker.unreadable = FakeTracker.backup = None
    WRAP_LOG.clear()


def register(registry):
    registry.add("Tracker", "fake", FakeTracker)
    registry.add("Orchestrator", "headless-shared", lambda: ORCH)
    registry.add("Orchestrator", "headless-other", OtherOrchestrator)
    registry.add("Orchestrator", "headless-machines", MachinesOrchestrator)
    for name in ("forgetful-a", "forgetful-b"):
        registry.add("Orchestrator", name, lambda name=name: ForgetfulOrchestrator(FORGETFUL[name]))
    registry.add("Harness", "fakeagent", FakeAgentHarness)
    registry.add("Harness", "bareagent", BareHarness)
    registry.add("Harness", "inboxagent", InboxAgentHarness)
    registry.add("Harness", "queueagent", QueueAgentHarness)
    registry.add("Harness", "badtiers", BadTiersHarness)
    for name in WRAPPERS:
        registry.add("Wrapper", name, lambda name=name: LoggedWrapper(name))
