"""`bosun doctor`'s readiness lines (lessons store runs, tracker readable and backed up, orchestrator knows the
repo, git and gh ready) and `coordinator start`'s tracker warning. Fakes only: no real bd, gh, orca or uvx."""

import subprocess
import unittest
from unittest import mock

from support import git as run_git, seed_repo  # noqa: E402  (first: puts src and tests/clifake on sys.path)
from test_cli import CliCase  # noqa: E402
from test_lessons import EXT, FakeBM  # noqa: E402

import bosun_clifake  # noqa: E402


class Machine(CliCase):
    def setUp(self):
        super().setUp()
        for program in ("bd", "claude"):  # doctor wants them on PATH; CI has neither
            (self.fakebin / program).write_text("#!/bin/sh\n")
            (self.fakebin / program).chmod(0o755)


class DoctorReadyTest(Machine):
    def setUp(self):
        super().setUp()
        self.init_project()

    def doctor(self):
        rc, out, _ = self.run_cli("doctor")
        return rc, out

    def test_a_ready_project_has_no_readiness_lines(self):
        rc, out = self.doctor()
        self.assertEqual(rc, 0, out)
        for word in ("tracker error", "backup", "orchestrator error", "origin", "not signed in"):
            self.assertNotIn(word, out)

    def test_an_unreadable_tracker_is_one_line_and_exit_1(self):
        bosun_clifake.FakeTracker.unreadable = "bd list failed (1): no beads database found"
        rc, out = self.doctor()
        self.assertEqual(rc, 1)
        self.assertEqual(out.count("tracker error"), 1)
        self.assertIn("    tracker error: cannot read it: bd list failed (1): no beads database found\n", out)

    def test_a_tracker_without_a_backup_is_a_warning(self):
        bosun_clifake.FakeTracker.backup = "the tracker has no backup remote"
        rc, out = self.doctor()
        self.assertEqual(rc, 0, out)
        self.assertIn("    warning: the tracker has no backup remote\n", out)

    def test_an_orchestrator_that_does_not_know_the_repo_is_one_line_and_exit_1(self):
        with mock.patch.object(bosun_clifake.ORCH, "repo_problem", create=True,
                               side_effect=lambda repo: f"add it: orca repo add --path {repo}"):
            rc, out = self.doctor()
        self.assertEqual(rc, 1)
        self.assertEqual(out.count("orchestrator error"), 1)
        self.assertIn(f"orchestrator error: add it: orca repo add --path {self.repo}", out)

    def test_git_without_origin_is_one_line(self):
        run_git(self.repo, "remote", "remove", "origin")
        _, out = self.doctor()
        self.assertIn("warning: no origin remote", out)
        self.assertNotIn("origin/HEAD", out)

    def test_origin_head_unset_is_one_line(self):
        run_git(self.repo, "remote", "set-head", "origin", "-d")
        _, out = self.doctor()
        self.assertIn("warning: origin/HEAD is unset", out)

    def test_project_toml_not_on_origin_is_one_line(self):
        run_git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD~1")  # origin from before the commit
        _, out = self.doctor()
        self.assertIn("warning: .bosun/project.toml is not on origin/main", out)

    def test_gh_not_signed_in_is_a_warning(self):
        gh = self.fakebin / "gh"
        gh.write_text("#!/bin/sh\nexit 1\n")
        rc, out = self.doctor()
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("gh is not signed in"), 1)

    def test_coordinator_start_warns_when_the_tracker_is_unreadable(self):
        bosun_clifake.FakeTracker.unreadable = "no beads database found"
        _, _, err = self.run_cli("coordinator", "start", "orchard")
        self.assertIn("the tracker of orchard cannot be read", err)
        self.assertIn("no beads database found", err)

    def test_coordinator_start_is_quiet_when_the_tracker_reads(self):
        _, _, err = self.run_cli("coordinator", "start", "orchard")
        self.assertNotIn("cannot be read", err)


class DoctorLessonsTest(Machine):
    def setUp(self):
        super().setUp()
        self.bm = FakeBM(self.tmp / "bm", self.fakebin)
        self.init_project()

    def set_lessons(self):
        toml = self.repo / ".bosun" / "project.toml"
        toml.write_text(toml.read_text() + 'lessons = "basic-memory:orchard"\n')

    def load_extension(self):
        cfg = self.tmp / "config" / "bosun" / "config.toml"
        cfg.write_text(cfg.read_text() + f'basic-memory = {{ module = "bosun_basic_memory", path = "{EXT}" }}\n')

    def test_a_store_that_does_not_run_gives_its_first_error_line(self):
        self.load_extension()
        self.set_lessons()
        (self.fakebin / "uvx").write_text(
            "#!/bin/sh\necho 'Traceback (most recent call last):' >&2\n"
            "echo 'ImportError: no onnxruntime wheel for cp315' >&2\nexit 1\n")
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertIn("lessons error: the store does not run: ", out)
        self.assertIn("no onnxruntime wheel for cp315", out)
        self.assertEqual(out.count("the store does not run"), 1)

    def test_a_store_that_runs_is_quiet(self):
        self.load_extension()
        self.set_lessons()
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("does not run", out)

    def test_a_store_two_projects_name_is_probed_once(self):
        self.load_extension()
        self.set_lessons()
        demo = seed_repo(self.tmp, "demo")
        self.ok("project", "init", "--key", "DEM", cwd=demo)
        toml = demo / ".bosun" / "project.toml"
        toml.write_text(toml.read_text() + 'lessons = "basic-memory:orchard"\n')
        self.run_cli("doctor")
        self.assertEqual(len(self.bm.calls("search")), 1)

    def test_the_missing_store_error_names_the_config_file_and_the_readme(self):
        self.set_lessons()
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        line = next(l for l in out.splitlines() if "no Lessons store named 'basic-memory'" in l)
        self.assertIn(str(self.tmp / "config" / "bosun" / "config.toml"), line)
        self.assertIn("extensions/basic-memory/README.md", line)


if __name__ == "__main__":
    unittest.main()
