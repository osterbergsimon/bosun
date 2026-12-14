"""Lanes in Orca's sidebar: the worktree metadata bosun writes. Real git, a fake Orca, never `orca-ide`."""

import contextlib
import dataclasses
import io
import json
import time
import unittest

from test_orca_workspace import FakeOrca, Case as WorkspaceCase, request

from bosun import cli
from bosun.errors import PortError
from bosun.model import LaneHandle, LaunchSpec
from bosun.state import LaneRecord, StateStore
from bosun_orca import OrcaOrchestrator, OrcaResult, OrcaWorktreeProvider


class SidebarOrca(FakeOrca):
    """Adds `worktree show` and `set`. Like 1.4.308, `show` leaves out what is unset."""

    def __init__(self, repo, home):
        super().__init__(repo, home)
        self.meta = {}  # path -> fields
        self.lose = 0  # this many `set`s are applied but answered with a timeout

    def __call__(self, argv, timeout):
        res = super().__call__(argv, timeout)
        if argv[1:3] == ["worktree", "set"] and self.lose and json.loads(res.stdout)["ok"]:
            self.lose -= 1
            return OrcaResult(1, json.dumps({"ok": False, "error": {"code": "runtime_timeout", "message": "slow"}}))
        return res

    def worktree_create(self, flags, argv):
        made = super().worktree_create(flags, argv)
        self.meta[made["worktree"]["path"]] = {"displayName": flags["--name"]}
        return made

    def worktree_show(self, flags, argv):
        path = flags["--worktree"].removeprefix("path:")
        return {"worktree": {"path": path, **self.meta.get(path, {})}}

    def worktree_set(self, flags, argv):
        path = flags["--worktree"].removeprefix("path:")
        fields = self.meta.setdefault(path, {})
        for flag, key in (("--display-name", "displayName"), ("--comment", "comment"),
                          ("--workspace-status", "workspaceStatus")):
            if flag in flags:
                fields[key] = flags[flag]
        if "--pr" in flags:
            fields["linkedPR"] = int(flags["--pr"])
        return {"worktree": {"path": path, **fields}}

    def agent_list(self, flags, argv):
        return {"agents": [], "truncated": False}

    def terminal_close(self, flags, argv):
        return {"closed": True}

    def terminal_create(self, flags, argv):
        return {"terminal": {"handle": "term-9"}}


class Case(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.orca = SidebarOrca(self.repo, self.tmp / "orca-workspaces")
        self.store = StateStore(self.tmp / "state")
        self.provider = OrcaWorktreeProvider(self.repo, runner=self.orca, store=self.store)
        self.orch = OrcaOrchestrator(runner=self.orca, store=self.store, sleep=lambda s: None)
        err = io.StringIO()
        redirect = contextlib.redirect_stderr(err)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        self.err = err

    def open(self, **kw):
        """Make the lane's worktree and its record, as `lane open` does."""
        self.request = request(**kw)
        self.ws = self.provider.create(self.request)
        self.record("started", {"requested": time.time(), "started": time.time()})
        return self.ws

    def record(self, phase, times=None, outcome=None):
        self.store.write_lane(LaneRecord(self.request, self.ws, LaneHandle(self.request.lane_id, "term-1"), phase,
                                         times or {}, outcome, orchestrator="orca",
                                         workspace_provider="orca-worktree"))

    def report(self, pr="12"):
        folder = self.ws.path / ".bosun" / "lanes" / self.request.lane_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "report.md").write_text(f"## Result\nstatus: done\npr: {pr}\n\n## Notes\npr: 999\n")

    def sets(self):
        return self.orca.commands("worktree", "set")

    def set_argv(self, *flags):
        return ["worktree", "set", "--worktree", f"path:{self.ws.path}", *flags]

    def fields(self):
        return self.orca.meta[str(self.ws.path)]

    def sync(self):
        before = len(self.sets())
        self.orch.list()
        return self.sets()[before:]


class PhaseTest(Case):
    def test_a_default_lane_opens_with_the_model_its_tier_mapped_to(self):
        from bosun.builtin.headless import HeadlessOrchestrator
        from bosun.model import Issue, LaunchSpec
        from bosun.pipeline import Ports, open_lane

        class Tracker:
            def get(self, issue_id): return Issue(issue_id, "Do it")
            def claim(self, issue_id, lane_id): pass
            def release(self, issue_id): pass
            def close(self, issue_id, reason): pass
            def comment(self, issue_id, text): pass

        class Harness:
            def tiers(self): return {}
            def resume(self, handle): return None
            def launch(self, request, persona, task, workspace):
                return LaunchSpec(("agent",), workspace.path, request.lane_id)

        ports = Ports(tracker=Tracker(), workspace=self.provider, harness=Harness(),
                      orchestrator=HeadlessOrchestrator(), model="claude:sonnet", default_harness="claude")
        res = open_lane(request(), ports, self.store, lambda role: "persona")  # no --model override
        self.assertTrue(res.ok, res.reason)
        self.ws = res.workspace
        self.assertEqual(self.sets(), [self.set_argv("--display-name", "hka-3 · builder",
                                                     "--comment", "bosun-hka.3 · claude:sonnet · opened",
                                                     "--workspace-status", "in-progress")])

    def test_opened(self):
        self.open()
        self.assertEqual(self.sets(), [self.set_argv("--display-name", "hka-3 · builder",
                                                     "--comment", "bosun-hka.3 · standard · opened",
                                                     "--workspace-status", "in-progress")])

    def test_comment_shows_the_model_in_place_of_the_tier(self):
        self.open(model="claude:opus")
        self.assertEqual(self.sets(), [self.set_argv("--display-name", "hka-3 · builder",
                                                     "--comment", "bosun-hka.3 · claude:opus · opened",
                                                     "--workspace-status", "in-progress")])

    def test_reviewer_worktree(self):
        self.ws = self.review()
        self.assertEqual(self.sets(), [self.set_argv("--display-name", "hka-3-r1 · reviewer",
                                                     "--comment", "bosun-hka.3 · standard · opened",
                                                     "--workspace-status", "in-progress")])

    def test_reported_with_a_pr_is_in_review(self):
        self.open()
        self.report()
        self.record("reported", {"reported": 2.0})
        self.assertEqual(self.sync(), [self.set_argv("--comment", "bosun-hka.3 · standard · in review",
                                                     "--workspace-status", "in-review", "--pr", "12")])

    def test_reported_without_a_pr(self):
        self.open()
        self.report("none")
        self.record("reported", {"reported": 2.0})
        self.assertEqual(self.sync(), [self.set_argv("--comment", "bosun-hka.3 · standard · reported",
                                                     "--workspace-status", "in-review")])

    def test_sent_back_is_working_and_keeps_the_pr(self):
        self.open()
        self.report()
        self.record("reported", {"reported": 2.0})
        self.sync()
        self.record("started", {"reported": 2.0, "sent": 3.0})
        self.assertEqual(self.sync(), [self.set_argv("--comment", "bosun-hka.3 · standard · working",
                                                     "--workspace-status", "in-progress")])
        self.assertEqual(self.fields()["linkedPR"], 12)

    def test_merged(self):
        self.open()
        self.record("merged")
        self.assertEqual(self.sync(), [self.set_argv("--comment", "bosun-hka.3 · standard · merged",
                                                     "--workspace-status", "completed")])

    def test_closed_and_kept(self):
        self.open()
        self.record("closed", outcome="kept")
        self.assertEqual(self.sync(), [self.set_argv("--comment", "bosun-hka.3 · standard · closed",
                                                     "--workspace-status", "completed")])

    def test_nothing_new_asks_orca_nothing(self):
        self.open()
        before = len(self.orca.commands("worktree"))
        self.orch.list()
        self.orch.list()
        self.assertEqual(len(self.orca.commands("worktree")), before)

    def test_the_record_of_an_earlier_lane_of_the_same_id_is_not_written_on_the_new_worktree(self):
        self.open()
        self.provider.remove(self.ws)
        self.record("closed", {"requested": 1.0}, outcome="abandoned")
        self.ws = self.provider.create(self.request)  # opening again: no new record yet
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.fields()["comment"], "bosun-hka.3 · standard · opened")

    def test_removed_worktree_is_forgotten(self):
        self.open()
        self.provider.remove(self.ws)
        self.record("closed", outcome="abandoned")
        self.assertEqual(self.sync(), [])
        self.assertEqual(list((self.store.root / "orca" / "meta").glob("*/*.json")), [])

    def test_a_pr_line_that_is_not_a_number_is_ignored(self):
        self.open()
        self.report("12; rm -rf /")
        self.record("reported", {"reported": 2.0})
        self.assertNotIn("--pr", self.sync()[0])

    def test_scout_has_no_worktree_of_its_own(self):
        self.provider.create(request("hka-3-s", role="scout", workspace="none"))
        self.assertEqual(self.orca.commands("worktree"), [])

    def test_a_worktree_without_a_record_of_ours_is_not_touched(self):
        self.provider = OrcaWorktreeProvider(self.repo, runner=self.orca)  # no store: nothing to compare with
        self.open()
        self.record("merged")
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.orca.commands("worktree", "show"), [])


class EnvironmentTest(Case):
    def test_only_the_lanes_own_environment_writes_its_worktree(self):
        self.open()
        rec = self.store.read_lane(self.request.project, self.request.lane_id)
        self.store.write_lane(dataclasses.replace(rec, phase="reported", environment="box"))
        before = len(self.sets())
        self.orch.list()  # drives `local`: the lane's worktree is not on it
        self.assertEqual(len(self.sets()), before)
        def on_box(argv, timeout):  # the fake answers for `local` only
            self.assertEqual(argv[-3:], ["--environment", "box", "--json"])
            return self.orca([*argv[:-2], "local", "--json"], timeout)

        OrcaOrchestrator(runner=on_box, store=self.store, sleep=lambda s: None, environment="box").list()
        self.assertEqual(len(self.sets()), before + 1)


class OwnerTest(Case):
    def test_a_field_the_owner_changed_is_left_alone(self):
        self.open()
        self.fields()["comment"] = "mine"
        self.record("merged")
        self.assertEqual(self.sync(), [self.set_argv("--workspace-status", "completed")])
        self.assertEqual(self.fields()["comment"], "mine")
        self.record("closed", outcome="merged")
        self.assertEqual(self.sync(), [])

    def test_a_pr_link_that_was_there_already_is_left_alone(self):
        self.open()
        self.fields()["linkedPR"] = 7
        self.report()
        self.record("reported", {"reported": 2.0})
        self.assertNotIn("--pr", self.sync()[0])
        self.assertEqual(self.fields()["linkedPR"], 7)

    def test_a_write_orca_applied_but_did_not_confirm_is_still_bosuns(self):
        self.open()
        self.orca.lose = 1
        self.record("reported", {"reported": 2.0})
        self.orch.list()
        self.record("merged")
        self.assertEqual(self.sync(), [self.set_argv("--comment", "bosun-hka.3 · standard · merged",
                                                     "--workspace-status", "completed")])


    def test_an_owners_value_that_matches_bosuns_next_one_stays_the_owners(self):
        self.open()
        self.fields()["workspaceStatus"] = "in-review"  # moved before bosun got there
        self.record("reported", {"reported": 2.0})
        self.sync()
        self.record("started", {"reported": 2.0, "sent": 3.0})
        self.assertEqual(self.sync(), [self.set_argv("--comment", "bosun-hka.3 · standard · working")])
        self.assertEqual(self.fields()["workspaceStatus"], "in-review")

    def test_a_pr_the_owner_linked_first_stays_the_owners(self):
        self.open()
        self.fields()["linkedPR"] = 12
        self.report()
        self.record("reported", {"reported": 2.0})
        self.sync()
        self.report("13")
        self.record("reported", {"reported": 4.0})
        self.record("merged", {"reported": 4.0})
        self.assertNotIn("--pr", self.sync()[0])
        self.report("13")
        self.record("reported", {"reported": 5.0})
        self.assertNotIn("--pr", self.sync()[0])
        self.assertEqual(self.fields()["linkedPR"], 12)

    def test_an_unanswered_value_is_forgotten_once_show_settles_the_field(self):
        self.open()
        self.report("none")
        self.orca.fail[("worktree", "set")] = ("runtime_timeout", "slow")
        self.record("reported", {"reported": 2.0})
        self.sync()  # `in-review` sent, never answered, not applied
        del self.orca.fail[("worktree", "set")]
        self.record("started", {"reported": 2.0, "sent": 3.0})
        self.assertEqual(self.sync(), [self.set_argv("--comment", "bosun-hka.3 · standard · working")])
        self.fields()["workspaceStatus"] = "in-review"  # the owner moves the card
        self.record("merged", {"reported": 2.0, "sent": 3.0})
        self.assertEqual(self.sync(), [self.set_argv("--comment", "bosun-hka.3 · standard · merged")])
        self.assertEqual(self.fields()["workspaceStatus"], "in-review")


class FailureTest(Case):
    def retry_now(self):
        path = self.store.root / "orca" / "meta" / "orchard" / "hka-3.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "retry_at": 0}))

    def test_an_unanswered_write_is_remembered_past_a_later_failure(self):
        for code in ("boom", "runtime_timeout"):  # the second write: refused, or unanswered too
            with self.subTest(code):
                lane = f"hka-{len(code)}"
                self.open(lane=lane)
                self.orca.lose = 1
                self.record("reported", {"reported": 2.0})
                self.sync()  # applied, never confirmed
                self.orca.fail[("worktree", "set")] = (code, "no")
                self.record("merged")
                self.sync()
                del self.orca.fail[("worktree", "set")]
                path = self.store.root / "orca" / "meta" / "orchard" / f"{lane}.json"
                path.write_text(json.dumps({**json.loads(path.read_text()), "retry_at": 0}))
                self.sync()
                self.assertEqual(self.fields()["comment"], "bosun-hka.3 · standard · merged")
                self.assertEqual(self.fields()["workspaceStatus"], "completed")

    def test_a_value_orca_refused_is_not_bosuns(self):
        self.open()
        self.orca.fail[("worktree", "set")] = ("boom", "no")
        self.record("reported", {"reported": 2.0})
        self.sync()
        del self.orca.fail[("worktree", "set")]
        self.fields()["comment"] = "bosun-hka.3 · standard · reported"  # the owner's own
        self.record("merged")
        self.assertEqual(self.sync(), [self.set_argv("--workspace-status", "completed")])

    def test_a_timeout_orca_reports_itself_also_stops_the_loop(self):
        for lane in ("hka-3", "hka-4"):
            self.open(lane=lane)
            self.record("merged")
        self.orca.fail[("worktree", "show")] = ("runtime_timeout", "slow")
        before = len(self.orca.commands("worktree", "show"))
        self.orch.list()
        self.assertEqual(len(self.orca.commands("worktree", "show")), before + 1)

    def test_a_failed_set_never_fails_the_open_and_is_tried_again_later(self):
        self.orca.fail[("worktree", "set")] = ("boom", "no")
        ws = self.open()
        self.assertTrue(ws.path.is_dir())
        self.assertIn("bosun: warning: orca sidebar: hka-3: ", self.err.getvalue())
        del self.orca.fail[("worktree", "set")]
        self.assertEqual(self.sync(), [])  # not at once: a minute later
        path = self.store.root / "orca" / "meta" / "orchard" / "hka-3.json"
        state = json.loads(path.read_text())
        path.write_text(json.dumps({**state, "retry_at": 0}))
        self.assertEqual(len(self.sync()), 1)
        self.assertEqual(self.fields()["comment"], "bosun-hka.3 · standard · opened")

    def test_without_a_first_look_the_worktree_is_never_written(self):
        self.orca.fail[("worktree", "show")] = ("boom", "no")
        self.open()
        del self.orca.fail[("worktree", "show")]
        self.record("merged")
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.sets(), [])

    def test_a_failure_never_fails_stop(self):
        self.open()
        self.record("merged")
        self.orca.fail[("worktree", "show")] = ("boom", "no")
        self.orch.stop(LaneHandle("hka-3", "term-1"))
        self.assertEqual(self.orca.commands("terminal", "close"),
                         [["terminal", "close", "--terminal", "term-1", "--tab"]])

    def test_an_orca_that_does_not_answer_is_asked_for_one_lane_only(self):
        for lane in ("hka-3", "hka-4"):
            self.open(lane=lane)
            self.record("merged")

        def silent(argv, timeout):
            asked.append(argv[1:3])
            raise PortError("orca: timed out")

        asked = []
        self.orch._runner = silent
        self.orch._sidebar.sync()
        self.assertEqual(asked, [["worktree", "show"]])

    def test_a_broken_state_file_never_fails_a_command(self):
        self.open()
        (self.store.root / "orca" / "meta" / "orchard" / "hka-3.json").write_text("[]")
        self.orch.list()


class EntryPointTest(Case):
    def merged(self):
        self.open()
        self.record("merged")
        return len(self.sets())

    def test_stop_marks_a_merge_before_the_worktree_goes(self):
        before = self.merged()
        self.orch.stop(LaneHandle("hka-3", "term-1"))
        self.assertEqual(len(self.sets()), before + 1)

    def test_next_event(self):
        before = self.merged()
        self.orch.next_event(timeout=0)
        self.assertEqual(len(self.sets()), before + 1)

    def test_spawn(self):
        before = self.merged()
        self.orch.spawn(LaunchSpec(argv=("claude",), cwd=self.repo, name="hka-4"))
        self.assertEqual(len(self.sets()), before + 1)

    def test_the_factories_get_the_store(self):
        reg = cli.adapter_registry()
        ctx = {"repo": self.repo, "base": "main", "root": self.tmp, "project": "orchard", "store": self.store}
        self.assertIs(cli.create(reg, "Workspace", "orca-worktree", ctx)._sidebar.store, self.store)


if __name__ == "__main__":
    unittest.main()
