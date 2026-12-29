import contextlib
import dataclasses
import io
import json
import os
import shlex
import subprocess
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from support import GIT_ENV, TESTS, seed_repo  # noqa: E402  (first: puts src and tests/clifake on sys.path)

import bosun_clifake  # noqa: E402
from bosun import cli, reports, scan  # noqa: E402
from bosun.config import load_config  # noqa: E402
from bosun.model import TIERS, AgentStatus, Issue, Policy  # noqa: E402
from bosun.state import StateStore  # noqa: E402
from bosun.cli import lane as lane_module  # noqa: E402
from bosun.cli import wait as wait_module  # noqa: E402

PR_URL = "https://github.com/example/orchard/pull/41"
GH_JSON = json.dumps([{"number": 41, "state": "OPEN", "isDraft": False, "url": PR_URL,
                       "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"},
                                             {"status": "IN_PROGRESS", "conclusion": ""}]}])

MACHINE = """
orchestrator = "headless-shared"
tracker = "fake"
harness = "claude"
gates = ["clean-checkout", "lane-cap"]
hooks = ["ledger"]

[extensions]
clifake = {{ module = "bosun_clifake", path = "{path}" }}
"""

STATUSES = {s.value for s in AgentStatus}


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class CliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bosun-cli-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        fakebin = self.tmp / "fakebin"
        fakebin.mkdir()
        self.fakebin = fakebin
        (fakebin / "gh").write_text(
            f"#!/bin/sh\necho \"$@\" >> '{fakebin}/gh.log'\n"
            f"case \"$1 $2\" in\n"
            f"'pr view') if [ -f '{fakebin}/pr-view.json' ]; then cat '{fakebin}/pr-view.json'; "
            f"else echo 'no pull requests found for branch' >&2; exit 1; fi;;\n"
            f"'pr merge') if [ -f '{fakebin}/merge-fail' ]; then cat '{fakebin}/merge-fail' >&2; exit 1; fi;;\n"
            f"*) cat <<'X'\n{GH_JSON}\nX\n;;\nesac\n")
        (fakebin / "gh").chmod(0o755)
        env = {"HOME": str(self.tmp / "home"), "XDG_CONFIG_HOME": str(self.tmp / "config"),
               "XDG_STATE_HOME": str(self.tmp / "state"), "XDG_DATA_HOME": str(self.tmp / "data"),
               "PATH": f"{fakebin}{os.pathsep}{os.environ.get('PATH', '')}", **GIT_ENV}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The away merge's names scan: made-up names, never the real machine's.
        patcher = mock.patch.object(scan, "machine_names", lambda: {"quillon": scan.USER_NAME})
        patcher.start()
        self.addCleanup(patcher.stop)
        for k in ("BOSUN_LANE", "BOSUN_DEBUG", "HC_TERMINAL_ID", "CLAUDE_CONFIG_DIR"):
            os.environ.pop(k, None)
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)

        (self.tmp / "config" / "bosun").mkdir(parents=True)
        (self.tmp / "config" / "bosun" / "config.toml").write_text(MACHINE.format(path=TESTS / "clifake"))
        bosun_clifake.reset([Issue("orchard-abc.1", "Faster import of large CSV files"),
                             Issue("orchard-abc.2", "Second thing", type="task"),
                             Issue("orchard-abc.3", "Crash on empty file", type="bug", priority=0),
                             Issue("orchard-abc.4", "Import overhaul", type="epic", priority=1),
                             Issue("orchard-abc.5", "Pick a parser", type="decision", priority=1)])

        self.repo = seed_repo(self.tmp, "orchard", origin="origin.git", set_head=True)

    def gh_log(self):
        log = self.fakebin / "gh.log"
        return log.read_text().splitlines() if log.exists() else []

    def pr_body(self):
        return (self.fakebin / "pr-body.txt").read_text()

    def run_cli(self, *argv, cwd=None):
        os.chdir(cwd or self.repo)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def ok(self, *argv, cwd=None):
        rc, out, err = self.run_cli(*argv, cwd=cwd)
        self.assertEqual(rc, 0, f"bosun {' '.join(argv)} -> {rc}\nstdout: {out}\nstderr: {err}")
        return out

    def init_project(self, *init_args):
        self.ok("project", "init", "--key", "ORC", *init_args)
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "bosun", cwd=self.repo)
        git("push", "-q", cwd=self.repo)

    def head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True,
                              text=True, check=True).stdout.strip()

    def status(self):
        data = json.loads(self.ok("status", "--json"))
        check_status_contract(self, data)
        return data


def check_status_contract(t, data):
    """Every key docs/status-json.md lists, with its type."""
    t.assertEqual(data["version"], 1)
    t.assertIsInstance(data["generated_at"], float)
    t.assertEqual(set(data["machine_lanes"]), {"used", "cap", "profile"})
    names = [p["name"] for p in data["projects"]]
    t.assertEqual(names, sorted(names))
    for p in data["projects"]:
        t.assertEqual(set(p), {"name", "repo", "ready_count", "ready", "queue", "ratchet", "capacity", "coordinator",
                                  "lanes", "parked"})
        t.assertTrue(Path(p["repo"]).is_absolute())
        t.assertIsInstance(p["ready_count"], int)
        t.assertLessEqual(len(p["ready"]), p["ready_count"])
        for r in p["ready"]:
            t.assertEqual(set(r), {"id", "title", "priority", "type"})
        t.assertEqual(set(p["queue"]), {"ready", "in_progress", "waiting"})
        for part in p["queue"].values():
            for r in part:
                t.assertEqual(set(r), {"id", "title", "priority", "type", "on_done", "lane_work"})
                t.assertIn(r["on_done"], ("merge", "stop-and-ask"))
        t.assertEqual(set(p["capacity"]), {"builders", "reviewers", "tiers"})
        t.assertLessEqual(set(p["capacity"]["tiers"]), set(TIERS))
        for kind in (p["capacity"]["builders"], p["capacity"]["reviewers"], *p["capacity"]["tiers"].values()):
            t.assertEqual(set(kind), {"used", "cap", "profile"})
            t.assertTrue(kind["profile"] is None or isinstance(kind["profile"], str))
            t.assertIsInstance(kind["used"], int)
            t.assertTrue(kind["cap"] is None or isinstance(kind["cap"], int))
        for kind in p["capacity"]["tiers"].values():
            t.assertIsInstance(kind["cap"], int)
        if p["ratchet"] is not None:
            t.assertEqual(set(p["ratchet"]), {"on", "phase", "until"})
        if p["coordinator"] is not None:
            t.assertEqual(set(p["coordinator"]), {"lane_id", "address", "status", "model", "pending"})
            t.assertIn(p["coordinator"]["status"], STATUSES)
            t.assertTrue(p["coordinator"]["model"] is None or isinstance(p["coordinator"]["model"], str))
        for lane in p["lanes"] + p["parked"]:
            t.assertEqual(set(lane), {"lane_id", "issue", "issue_title", "role", "tier", "model", "branch", "pr",
                                      "phase", "address", "machine", "parent", "status", "report", "report_path",
                                      "doc", "pending", "unseen"})
            t.assertTrue(lane["model"] is None or isinstance(lane["model"], str))
            t.assertTrue(lane["pending"] is None or isinstance(lane["pending"], int))
            t.assertTrue(lane["unseen"] is None or isinstance(lane["unseen"], int))
            t.assertTrue(lane["doc"] is None or (set(lane["doc"]) == {"name", "path"} and lane["doc"]["name"] in ("report", "brief")))
            t.assertTrue(lane["report_path"] is None or Path(lane["report_path"]).is_absolute())
            if lane["report"] is not None:
                t.assertEqual(set(lane["report"]), {"status", "verdict", "counts", "summary"})
            t.assertIn(lane["role"], ("builder", "frontend-builder", "team-lead", "reviewer", "design-reviewer", "debugger", "scout"))
            t.assertIn(lane["tier"], ("swift", "standard", "deep", "top", "team"))
            t.assertIn(lane["phase"], ("requested", "started", "reported", "merged", "closed", "failed"))
            t.assertIn(lane["status"], STATUSES)
            if lane["pr"] is not None:
                t.assertEqual(set(lane["pr"]), {"number", "state", "checks", "url"})
                t.assertIn(lane["pr"]["state"], ("open", "draft", "merged", "closed"))
                t.assertIn(lane["pr"]["checks"], ("pending", "passing", "failing", "none"))


class InstallTest(CliCase):
    def test_install_links_and_is_idempotent(self):
        bindir = self.tmp / "bin"
        self.ok("install", "--bin-dir", str(bindir))
        link = bindir / "bosun"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), (cli.ROOT / "bin" / "bosun").resolve())
        self.assertIn("already installed", self.ok("install", "--bin-dir", str(bindir)))

    def test_install_refuses_a_regular_file(self):
        bindir = self.tmp / "bin"
        bindir.mkdir()
        (bindir / "bosun").write_text("mine\n")
        rc, _, err = self.run_cli("install", "--bin-dir", str(bindir))
        self.assertEqual(rc, 1)
        self.assertIn("not a symlink", err)
        self.assertEqual((bindir / "bosun").read_text(), "mine\n")

    def test_install_refuses_to_repoint_a_users_own_bin_link(self):
        bindir = self.tmp / "bin"
        bindir.mkdir()
        mine = self.tmp / "my-tools" / "bin" / "bosun"  # exists, and looks like <checkout>/bin/bosun
        mine.parent.mkdir(parents=True)
        mine.write_text("#!/bin/sh\n")
        (bindir / "bosun").symlink_to(mine)
        rc, _, err = self.run_cli("install", "--bin-dir", str(bindir))
        self.assertEqual(rc, 1)
        self.assertIn("bosun did not make", err)
        self.assertEqual(os.readlink(bindir / "bosun"), str(mine))

    def test_install_relinks_a_bin_link_from_a_moved_bosun_checkout(self):
        bindir = self.tmp / "bin"
        bindir.mkdir()
        (bindir / "bosun").symlink_to(self.tmp / "old-checkout" / "bin" / "bosun")  # dangling
        self.assertIn(f"relinked {bindir / 'bosun'}", self.ok("install", "--bin-dir", str(bindir)))
        self.assertEqual((bindir / "bosun").resolve(), (cli.ROOT / "bin" / "bosun").resolve())

    def skill_links(self):
        home = Path(os.environ["HOME"])
        return [home / base / "skills" / name for base in (".claude", ".agents")
                for name in ("bosun-lanes", "coordinator", "lanes", "bosun-ratchet", "ratchet")]

    def test_install_links_the_skills_for_both_skill_folders(self):
        self.ok("install", "--bin-dir", str(self.tmp / "bin"))
        for link in self.skill_links():
            with self.subTest(link=str(link)):
                self.assertTrue(link.is_symlink())
                self.assertEqual(link.resolve(), (cli.ROOT / "skills" / link.name).resolve())
                self.assertTrue((link / "SKILL.md").is_file())
        out = self.ok("install", "--bin-dir", str(self.tmp / "bin"))
        self.assertEqual(out.count("already installed"), 11)

    def test_install_relinks_a_skill_from_a_moved_bosun_checkout(self):
        link = self.skill_links()[0]
        link.parent.mkdir(parents=True)
        link.symlink_to(self.tmp / "old-checkout" / "skills" / link.name)  # dangling: the checkout moved
        self.assertIn(f"relinked {link}", self.ok("install", "--bin-dir", str(self.tmp / "bin")))
        self.assertEqual(link.resolve(), (cli.ROOT / "skills" / link.name).resolve())

    def test_install_relinks_a_skill_from_another_bosun_checkout(self):
        other = self.tmp / "other-bosun"
        (other / "bin").mkdir(parents=True)
        (other / "bin" / "bosun").write_text("#!/bin/sh\n")
        (other / "skills" / "lanes").mkdir(parents=True)
        link = self.skill_links()[2]
        link.parent.mkdir(parents=True)
        link.symlink_to(other / "skills" / "lanes")
        self.assertIn(f"relinked {link}", self.ok("install", "--bin-dir", str(self.tmp / "bin")))
        self.assertEqual(link.resolve(), (cli.ROOT / "skills" / "lanes").resolve())

    def test_install_refuses_a_link_to_the_users_own_skill(self):
        home = Path(os.environ["HOME"])
        mine = home / "mine" / "lanes"
        mine.mkdir(parents=True)
        (mine / "SKILL.md").write_text("mine\n")
        link = home / ".claude" / "skills" / "lanes"
        link.parent.mkdir(parents=True)
        link.symlink_to(mine)
        rc, _, err = self.run_cli("install", "--bin-dir", str(self.tmp / "bin"))
        self.assertEqual(rc, 1)
        self.assertIn(str(link), err)
        self.assertIn(str(mine), err)
        self.assertEqual(os.readlink(link), str(mine))
        self.assertFalse((self.tmp / "bin" / "bosun").is_symlink())

    def test_install_refuses_a_link_to_a_skills_folder_that_is_not_bosun(self):
        theirs = self.tmp / "dotfiles" / "skills" / "lanes"  # right name, but no bosun checkout around it
        theirs.mkdir(parents=True)
        link = self.skill_links()[2]
        link.parent.mkdir(parents=True)
        link.symlink_to(theirs)
        rc, _, err = self.run_cli("install", "--bin-dir", str(self.tmp / "bin"))
        self.assertEqual(rc, 1)
        self.assertIn(str(theirs), err)
        self.assertEqual(os.readlink(link), str(theirs))

    def test_install_keeps_a_users_file_named_like_the_temporary_link(self):
        link = self.skill_links()[2]
        link.parent.mkdir(parents=True)
        link.symlink_to(self.tmp / "old-checkout" / "skills" / "lanes")
        keep = link.with_name(".lanes.tmp")
        keep.write_text("keep\n")
        self.ok("install", "--bin-dir", str(self.tmp / "bin"))
        self.assertEqual(keep.read_text(), "keep\n")
        self.assertEqual(link.resolve(), (cli.ROOT / "skills" / "lanes").resolve())
        self.assertEqual(sorted(p.name for p in link.parent.iterdir()),
                         [".lanes.tmp", "bosun-lanes", "bosun-ratchet", "coordinator", "lanes", "ratchet"])

    def test_install_changes_nothing_when_a_skills_folder_cannot_be_made(self):
        home = Path(os.environ["HOME"])
        (home / ".agents").mkdir(parents=True)
        for case, make in (("a dangling link", lambda p: p.symlink_to(self.tmp / "nowhere")),
                           ("a file", lambda p: p.write_text("mine\n"))):
            with self.subTest(case=case):
                skills = home / ".agents" / "skills"
                make(skills)
                rc, out, err = self.run_cli("install", "--bin-dir", str(self.tmp / "bin"))
                self.assertEqual(rc, 1)
                self.assertNotIn("internal error", err)
                self.assertIn(str(skills), err)
                self.assertEqual(out, "")
                self.assertFalse((self.tmp / "bin" / "bosun").is_symlink())
                self.assertFalse(any(l.is_symlink() for l in self.skill_links()[:5]))
                skills.unlink()

    def test_install_changes_nothing_when_a_skill_folder_is_in_the_way(self):
        mine = self.skill_links()[-1]  # the last one, so a link-as-you-go install would leave the others
        mine.mkdir(parents=True)
        (mine / "SKILL.md").write_text("mine\n")
        rc, _, err = self.run_cli("install", "--bin-dir", str(self.tmp / "bin"))
        self.assertEqual(rc, 1)
        self.assertEqual(err.count("\n"), 1)
        self.assertIn(str(mine), err)
        self.assertEqual((mine / "SKILL.md").read_text(), "mine\n")
        self.assertFalse((self.tmp / "bin" / "bosun").is_symlink())
        self.assertFalse(any(l.is_symlink() for l in self.skill_links()))

    def test_install_when_one_skills_folder_links_to_the_other(self):
        home = Path(os.environ["HOME"])
        (home / ".agents" / "skills").mkdir(parents=True)
        (home / ".claude").mkdir()
        (home / ".claude" / "skills").symlink_to(home / ".agents" / "skills")
        self.ok("install", "--bin-dir", str(self.tmp / "bin"))
        for link in self.skill_links():
            self.assertEqual(link.resolve(), (cli.ROOT / "skills" / link.name).resolve())

    def test_launcher_runs_through_a_symlink(self):
        bindir = self.tmp / "bin"
        self.ok("install", "--bin-dir", str(bindir))
        p = subprocess.run([str(bindir / "bosun"), "project", "list"], capture_output=True, text=True,
                           env=os.environ.copy(), cwd=self.tmp)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("no bosun projects yet", p.stdout)


class MadeByBosunTest(unittest.TestCase):
    def test_a_bin_link_into_a_checkout_with_the_core_in_either_shape_is_bosuns(self):
        from bosun.cli.doctor import _made_by_bosun
        for shape, core in (("package", "cli/__init__.py"), ("pre-split module", "cli.py"), ("none", None)):
            with self.subTest(shape), tempfile.TemporaryDirectory() as d:
                checkout = Path(d)
                (checkout / "bin").mkdir()
                (checkout / "bin" / "bosun").write_text("")
                if core:
                    (checkout / "src" / "bosun" / core).parent.mkdir(parents=True)
                    (checkout / "src" / "bosun" / core).write_text("")
                self.assertEqual(_made_by_bosun(checkout / "bin" / "bosun", "bosun", "bin"), core is not None)


class RoleKitTest(CliCase):
    """A role's skills and tools from config reach its brief, and doctor finds missing skills (bosun-a8k.10)."""

    def machine_roles(self, text):
        path = self.tmp / "config" / "bosun" / "config.toml"
        path.write_text(path.read_text() + "\n" + text)

    def placed_brief(self, lane):
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / lane
        return (ws / ".bosun" / "lanes" / lane / "brief.md").read_text(), ws / ".bosun" / "lanes" / lane / "report.md"

    def test_the_brief_names_the_roles_skills_and_tools(self):
        self.machine_roles('[roles.builder]\nskills = ["house-style", "ui-kit"]\ntools = ["browser"]\n')
        self.init_project()
        brief = self.tmp / "brief.md"
        brief.write_text("# Brief\n\nLane <lane>\nReport to: <report path>\n\n## Goal\n\nIt works.\n")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--brief", str(brief))
        text, report = self.placed_brief("abc-1")
        self.assertIn(f"Report to: {report}\nUse these skills: house-style, ui-kit; tools: browser.\n\n## Goal", text)
        self.assertEqual(text.count("Use these"), 1)

    def test_a_frontend_builder_lane_gets_a_branch_and_its_kit(self):
        self.machine_roles('[roles.frontend-builder]\nskills = ["ui-kit"]\ntools = ["browser"]\n')
        self.init_project()
        out = self.ok("lane", "open", "orchard-abc.1", "--role", "frontend-builder")
        self.assertEqual(out.split()[0], "abc-1")
        self.assertNotEqual(out.split()[2], "-")  # a branch, as a builder's
        text, report = self.placed_brief("abc-1")
        self.assertIn(f"Report to: {report}\nUse these skills: ui-kit; tools: browser.\n", text)
        self.assertIn("role frontend-builder", text)

    def test_the_default_brief_gets_the_line_too_and_only_skills_or_tools(self):
        self.machine_roles('[roles.builder]\ntools = ["browser"]\n')
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        text, report = self.placed_brief("abc-1")
        self.assertIn(f"Report to: {report}\nUse these tools: browser.\n", text)

    def test_no_line_when_the_role_has_none(self):
        self.machine_roles('[roles.reviewer]\nskills = ["house-style"]\n')
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        text, _ = self.placed_brief("abc-1")
        self.assertNotIn("Use these", text)
        self.assertNotIn("house-style", text)

    def test_the_project_overrides_the_machine(self):
        self.machine_roles('[roles.builder]\nskills = ["house-style"]\ntools = ["browser"]\n')
        self.ok("project", "init", "--key", "ORC")
        with open(self.repo / ".bosun" / "project.toml", "a") as f:
            f.write('\n[roles.builder]\nskills = ["orchard-style"]\ntools = ["-browser"]\n')
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "bosun", cwd=self.repo)
        git("push", "-q", cwd=self.repo)
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        text, report = self.placed_brief("abc-1")
        self.assertIn(f"Report to: {report}\nUse these skills: orchard-style.\n", text)
        self.assertNotIn("house-style", text)
        self.assertNotIn("browser", text)

    def test_doctor_names_missing_skills_and_uninstalled_bosun_skills(self):
        self.machine_roles('[roles.builder]\nskills = ["house-style", "ui-kit"]\ntools = ["browser"]\n')
        home = Path(os.environ["HOME"])
        (home / ".agents" / "skills" / "ui-kit").mkdir(parents=True)
        _, out, _ = self.run_cli("doctor")
        self.assertIn(f"skill folders: {home / '.claude' / 'skills'}, {home / '.agents' / 'skills'}\n", out)
        self.assertIn("bosun skills not installed (run bosun install): ", out)
        self.assertIn(f"lanes in {home / '.agents' / 'skills'}", out)
        self.assertIn("  builder: skills house-style, ui-kit; tools browser\n", out)
        self.assertIn("    skills not found in any skill folder: house-style\n", out)
        (home / ".claude" / "skills" / "house-style").mkdir(parents=True)
        (home / ".claude" / "skills" / "ui-kit").mkdir()
        self.ok("install", "--bin-dir", str(self.tmp / "bin"))
        _, out, _ = self.run_cli("doctor")
        self.assertNotIn("not installed", out)
        self.assertNotIn("not found", out)

    def test_doctor_shows_a_projects_own_roles(self):
        self.machine_roles('[roles.builder]\nskills = ["house-style"]\n')
        self.ok("project", "init", "--key", "ORC")
        with open(self.repo / ".bosun" / "project.toml", "a") as f:
            f.write('\n[roles.builder]\nskills = ["orchard-style"]\n')
        _, out, _ = self.run_cli("doctor")
        self.assertIn("  builder: skills house-style; tools none\n", out)
        self.assertIn("  [orchard] builder: skills orchard-style; tools none\n", out)
        self.assertIn("    skills not found in any skill folder: orchard-style\n", out)

    def test_doctor_finds_a_skill_kept_in_the_projects_own_skill_folder(self):
        self.ok("project", "init", "--key", "ORC")
        with open(self.repo / ".bosun" / "project.toml", "a") as f:
            f.write('\n[roles.builder]\nskills = ["orchard-style", "ghost"]\n')
        (self.repo / ".claude" / "skills" / "orchard-style").mkdir(parents=True)
        _, out, _ = self.run_cli("doctor")
        self.assertIn("    skills not found in any skill folder: ghost\n", out)
        self.assertNotIn("not found for", out)

    def test_doctor_checks_a_harness_against_the_folders_it_reads(self):
        self.machine_roles('[roles.builder]\nskills = ["only-agents"]\n')
        (Path(os.environ["HOME"]) / ".agents" / "skills" / "only-agents").mkdir(parents=True)
        _, out, _ = self.run_cli("doctor")
        self.assertIn("    skills not found for claude: only-agents\n", out)
        self.assertNotIn("not found in any skill folder", out)

    def test_every_lane_gets_the_report_template_beside_its_brief(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        text, report = self.placed_brief("abc-1")
        template = report.parent / "report-template.md"
        self.assertEqual(template.read_text(), (cli.ROOT / "templates" / "report.md").read_text())
        self.assertIn("`report-template.md`", text)
        self.assertNotIn("templates/report.md", text)
        self.assertFalse(report.exists())  # the template is never taken for the lane's report

    def test_a_frontend_builder_persona_carries_every_builder_rule(self):
        load = cli.persona_loader()
        self.assertIn(load("builder"), load("frontend-builder"))
        self.assertIn("## What a user sees", load("frontend-builder"))
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "frontend-builder")
        spec = bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle)
        self.assertIn("Never `git stash`", bosun_clifake.ORCH.templates[spec.template])

    def test_doctor_marks_gates_and_hooks_default_or_set(self):
        config = self.tmp / "config" / "bosun" / "config.toml"
        config.write_text('gates = ["clean-checkout"]\n')
        _, out, _ = self.run_cli("doctor")
        self.assertIn("gates: clean-checkout (set)", out)
        self.assertIn("hooks: ledger (default)", out)
        config.write_text("hooks = []\n")
        _, out, _ = self.run_cli("doctor")
        self.assertIn("gates: clean-checkout, lane-cap (default)", out)
        self.assertIn("hooks: none (set)", out)

    def test_doctor_shows_the_active_machine_profile_and_why(self):
        os.environ.pop("BOSUN_MACHINE_TOML", None)
        path = self.tmp / "config" / "bosun" / "machine.toml"
        _, out, _ = self.run_cli("doctor")
        self.assertIn(f"machine profile: none (no machine.toml at {path})", out)
        gaming = self.tmp / "gaming"
        path.write_text(f'[profiles.gaming]\nwhen_file = "{gaming}"\n[profiles.day]\n')
        _, out, _ = self.run_cli("doctor")
        self.assertIn(f"machine profile: day (no condition) from {path}", out)
        gaming.touch()
        _, out, _ = self.run_cli("doctor")
        self.assertIn(f"machine profile: gaming (when_file {gaming} exists) from {path}", out)
        path.write_text("[profiles.day]\nfloor_gib = 6\n")
        rc, out, _ = self.run_cli("doctor")
        self.assertIn(f"machine profile error: {path}: profiles.day.floor_gib", out)
        self.assertEqual(rc, 1)

    def test_doctor_shows_the_active_profiles_lane_limits(self):
        path = self.tmp / "config" / "bosun" / "machine.toml"
        path.write_text("[profiles.gaming]\nlanes_max = 1\nlanes_max_machine = 2\nlanes_per_tier = { deep = 1, top = 0 }\n"
                        "room_floor_gib = 12\n")
        _, out, _ = self.run_cli("doctor")
        self.assertIn(f"from {path}\n  lane limits: lanes_max 1, lanes_max_machine 2, lanes_per_tier deep 1 top 0, "
                      "room_floor_gib 12\n", out)
        path.write_text("[profiles.day]\nslots = { lanes = 1 }\n")
        _, out, _ = self.run_cli("doctor")
        self.assertNotIn("lane limits", out)

    def test_doctor_notes_each_limit_without_effect_in_every_profile(self):
        config = self.tmp / "config" / "bosun" / "config.toml"
        config.write_text("max_lanes = 4\n" + config.read_text()
                          + "\n[gate.lane-cap]\nmax = 2\nper_tier = { deep = 1, top = 1 }\nrequired = true\n")
        path = config.with_name("machine.toml")
        path.write_text("[profiles.day]\nlanes_max = 1\nlanes_per_tier = { top = 0, swift = 9 }\n"
                        "[profiles.night]\nlanes_max = 3\nlanes_max_machine = 4\nlanes_per_tier = { deep = 2 }\n")
        _, out, _ = self.run_cli("doctor")
        self.assertIn("  lane limits: lanes_max 1, lanes_per_tier top 0 swift 9\n"
                      "  note: profiles.night.lanes_max_machine 4 has no effect on the configured 4\n"
                      "  note: profiles.night.lanes_max 3 has no effect on the configured 2\n"
                      "  note: profiles.night.lanes_per_tier.deep 2 has no effect on the configured 1\n", out)
        self.assertEqual(out.count("has no effect"), 3)
        self.assertNotIn("machine profile error", out)

    def test_doctor_calls_a_wrong_gate_option_a_gate_error(self):
        config = self.tmp / "config" / "bosun" / "config.toml"
        config.with_name("machine.toml").write_text("[profiles.day]\nlanes_max = 1\n")
        for opts, error in (("per_tier = { huge = 1 }", "gate.lane-cap: per_tier must be"), ("bogus = 1", "Gate 'lane-cap'")):
            config.write_text(config.read_text().split("\n[gate.lane-cap]")[0] + f"\n[gate.lane-cap]\n{opts}\n")
            rc, out, _ = self.run_cli("doctor")
            with self.subTest(opts):
                self.assertEqual(rc, 1)
                self.assertRegex(out, f"(?m)^gate lane-cap error: .*{error}")
                self.assertNotIn("machine profile error", out)

    def test_doctor_with_no_roles_names_none(self):
        _, out, _ = self.run_cli("doctor")
        self.assertNotIn("skills not found", out)
        self.assertNotIn("builder:", out)


class PolicyRequestTest(CliCase):
    """bosun-ero.58.2: lane open and coordinator start build the role policy onto the request, while the
    machine has `policy = true` (bosun-ero.58.3); with it off the request carries the empty policy."""

    def test_lane_open_and_coordinator_start_carry_the_layered_role_policy(self):
        config = self.tmp / "config" / "bosun" / "config.toml"
        config.write_text("policy = true\n" + config.read_text())
        seen = self.open_and_start()
        cfg = cli.load(self.repo)
        self.assertEqual([r.role for r in seen], ["builder", "coordinator"])
        self.assertEqual(seen[0].policy, cfg.policies["builder"])
        self.assertEqual(seen[1].policy, cfg.policies["coordinator"])
        self.assertNotEqual(seen[0].policy, seen[1].policy)

    def test_policy_off_carries_the_empty_policy(self):
        self.assertEqual([r.policy for r in self.open_and_start()], [Policy(), Policy()])

    def open_and_start(self):
        from bosun.builtin.claude import ClaudeHarness
        self.init_project()
        seen = []
        orig = ClaudeHarness.launch

        def launch(harness, request, persona, task, workspace):
            seen.append(request)
            return orig(harness, request, persona, task, workspace)

        with mock.patch.object(ClaudeHarness, "launch", launch):
            self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
            self.ok("coordinator", "start", "orchard")
        return seen


class ProjectTest(CliCase):
    def test_init_writes_registers_and_ignores(self):
        out = self.ok("project", "init", "--key", "ORC", "--tiers", "swift=claude:haiku")
        self.assertIn("registered orchard", out)
        toml = (self.repo / ".bosun" / "project.toml").read_text()
        self.assertIn('key = "ORC"', toml)
        self.assertIn('swift = "claude:haiku"', toml)
        self.assertIn('deep = "claude:opus"', toml)
        self.assertIn(".bosun/lanes/", (self.repo / ".gitignore").read_text())
        self.assertEqual(cli.read_projects(), {"orchard": self.repo.resolve()})
        self.ok("project", "init", "--key", "ORC")  # again: no change
        self.assertEqual((self.repo / ".gitignore").read_text().count(".bosun/lanes/"), 1)
        self.assertIn("orchard  ORC", self.ok("project", "list"))
        rows = json.loads(self.ok("project", "list", "--json"))
        self.assertEqual(rows, [{"name": "orchard", "repo": str(self.repo.resolve()), "key": "ORC"}])

    def test_init_check_writes_checks_in_order(self):
        checks = ["python3 -m unittest discover -s tests", "node --test x"]
        self.ok("project", "init", "--key", "ORC", "--check", checks[0], "--check", checks[1])
        toml = self.repo / ".bosun" / "project.toml"
        self.assertEqual(tomllib.loads(toml.read_text(encoding="utf-8"))["checks"], checks)
        self.assertEqual(load_config(self.repo).checks,
                         (("python3", "-m", "unittest", "discover", "-s", "tests"), ("node", "--test", "x")))

    def test_init_check_with_quotes_non_ascii_and_del_reads_back(self):
        check = 'sh -c "echo \'h\u00e9 \U0001F600 a\x7fb \\ done\'"'
        self.ok("project", "init", "--key", "ORC", "--check", check)
        toml = self.repo / ".bosun" / "project.toml"
        self.assertEqual(tomllib.loads(toml.read_text(encoding="utf-8"))["checks"], [check])
        self.assertEqual(load_config(self.repo).checks, (tuple(shlex.split(check)),))

    def test_init_refuses_an_invalid_check_before_writing(self):
        toml = self.repo / ".bosun" / "project.toml"
        for bad in ('echo "open', "", "   ", "echo \udcff"):
            with self.subTest(check=bad):
                rc, _, err = self.run_cli("project", "init", "--key", "ORC", "--check", "true", "--check", bad)
                self.assertEqual(rc, 1)
                self.assertEqual(err.count("\n"), 1, err)
                self.assertIn("--check", err)
                self.assertFalse(toml.exists())
                self.assertEqual(cli.read_projects(), {})

    def test_init_without_check_writes_the_file_as_before(self):
        self.ok("project", "init", "--key", "ORC")
        self.assertEqual((self.repo / ".bosun" / "project.toml").read_text(encoding="utf-8"),
                         'key = "ORC"\ntiers = { swift = "none", standard = "claude:sonnet", '
                         'deep = "claude:opus", top = "claude:opus", team = "none" }\n')

    def test_init_sets_the_prefix_of_an_empty_database(self):
        bosun_clifake.FakeTracker.issues = {}
        bosun_clifake.FakeTracker.prefix = "orchard"
        rc, _, err = self.run_cli("project", "init", "--key", "ORC")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(bosun_clifake.FakeTracker.prefix, "orc")

    def test_init_without_a_database_says_nothing(self):
        rc, _, err = self.run_cli("project", "init", "--key", "ORC")
        self.assertEqual((rc, err, bosun_clifake.FakeTracker.prefix), (0, "", None))

    def test_init_warns_and_keeps_a_database_with_issues(self):
        bosun_clifake.FakeTracker.prefix = "orchard"
        rc, _, err = self.run_cli("project", "init", "--key", "ORC")
        self.assertEqual(rc, 0)
        self.assertIn("'orchard', not the project key 'orc'", err)
        self.assertIn("bd rename-prefix orc-", err)
        self.assertEqual(bosun_clifake.FakeTracker.prefix, "orchard")

    def test_init_quiet_when_the_prefix_matches(self):
        bosun_clifake.FakeTracker.prefix = "orc"
        self.assertEqual(self.run_cli("project", "init", "--key", "ORC")[2], "")

    def test_doctor_warns_when_the_prefix_differs(self):
        self.ok("project", "init", "--key", "ORC")
        _, out, _ = self.run_cli("doctor")
        self.assertNotIn("issue prefix", out)
        bosun_clifake.FakeTracker.prefix = "orchard"
        _, out, _ = self.run_cli("doctor")
        self.assertIn("warning: the tracker's issue prefix is 'orchard', not the project key 'orc'", out)

    def test_doctor_shows_where_each_tier_comes_from(self):
        self.ok("project", "init", "--key", "ORC")
        _, out, _ = self.run_cli("doctor")
        self.assertIn("tiers: swift=none (project)", out)
        config = self.tmp / "config" / "bosun" / "config.toml"
        config.write_text(config.read_text(encoding="utf-8") + '\n[tiers]\ndeep = "claude:sonnet"\n', encoding="utf-8")
        _, out, _ = self.run_cli("doctor")
        self.assertIn("standard=claude:sonnet (project)  deep=claude:sonnet (machine)  top=claude:opus (project)", out)

    def test_doctor_marks_a_tier_the_project_does_not_set_as_default(self):
        self.ok("project", "init", "--key", "ORC")
        toml = self.repo / ".bosun" / "project.toml"
        toml.write_text('key = "ORC"\ntiers = { swift = "none" }\n', encoding="utf-8")
        _, out, _ = self.run_cli("doctor")
        self.assertIn("tiers: swift=none (project)  standard=claude:sonnet (default)", out)
        self.assertIn("deep=claude:opus (default)", out)

    def test_init_outside_a_repo_is_one_line(self):
        rc, _, err = self.run_cli("project", "init", str(self.tmp), "--key", "ORC", cwd=self.tmp)
        self.assertEqual(rc, 1)
        self.assertEqual(err.count("\n"), 1)
        self.assertIn("not a git repository", err)


class FillBriefTest(unittest.TestCase):
    PLACEHOLDERS = "<report path> <lane> <branch> <base> <commit>"

    def fill(self, text):
        ws = cli.Workspace(path=Path("/w"), mode="commit", branch="", base="main", commit="abc123")
        return cli.fill_brief(text, Path("/w/report.md"), "r9", ws)

    def test_quoted_lines_and_code_stay_word_for_word(self):
        p = self.PLACEHOLDERS
        kept = (f"> ### m1 [minor] {p}\n"
                f"  > an indented quote {p}\n"
                f"> ```\n"
                f"Put `{p}` and ``a ` {p}`` in code.\n"
                f"```sh\n{p}\n```\n"
                f"~~~~\n~~~\n{p}\n~~~~\n")
        out = self.fill(f"Lane <lane>\n{kept}`x` <lane> `y`\nReport to: <report path>\n")
        self.assertEqual(out, f"Lane r9\n{kept}`x` r9 `y`\nReport to: /w/report.md\n")

    def test_places_outside_quotes_are_filled(self):
        out = self.fill(self.PLACEHOLDERS + "\nit's a stray ` then <lane>\n")
        self.assertEqual(out, "/w/report.md r9 none main abc123\nit's a stray ` then r9\n")

    def test_a_line_that_only_looks_like_a_fence_does_not_swallow_the_rest(self):
        for opener in ("```inline``` then <lane>", "    ```", "```x```", "``` not `closed"):
            out = self.fill(f"{opener}\nLane <lane>\nReport to: <report path>\n")
            self.assertEqual(out, f"{opener}\nLane r9\nReport to: /w/report.md\n".replace(
                "then <lane>", "then r9"), opener)

    def test_an_unclosed_fence_fills_nothing_less_than_before(self):
        out = self.fill("```\nLane <lane>\nReport to: <report path>\n")
        self.assertEqual(out, "```\nLane r9\nReport to: /w/report.md\n")

    def test_a_placeholder_in_backticks_stays_literal(self):
        out = self.fill("Report to: `<report path>`\nLane <lane>\n")
        self.assertEqual(out, "Report to: `<report path>`\nLane r9\n\nReport to: /w/report.md\n")

    def test_a_headerless_branch_reads_naturally(self):
        hdr = "Lane <lane> · branch <branch> from <base>\n"
        self.assertEqual(self.fill(hdr), "Lane r9 · commit abc123 from main\n\nReport to: /w/report.md\n")
        scout = cli.Workspace(path=Path("/w"), mode="none", branch="", base="main")
        out = cli.fill_brief(hdr, Path("/w/r.md"), "r9", scout)
        self.assertTrue(out.startswith("Lane r9 · no branch, base main\n"), out)
        built = cli.Workspace(path=Path("/w"), mode="branch", branch="b-1", base="main")
        self.assertTrue(cli.fill_brief(hdr, Path("/w/r.md"), "r9", built).startswith(
            "Lane r9 · branch b-1 from main\n"))
        self.assertNotIn("none", self.fill(hdr))

    def test_a_code_span_may_wrap_across_a_line_break(self):
        out = self.fill("a `multi\nline <lane>` span <lane>\n\nnext <lane>\n")
        self.assertEqual(out, "a `multi\nline <lane>` span r9\n\nnext r9\n\nReport to: /w/report.md\n")

    def test_a_lazy_quote_continuation_stays_quoted_until_a_blank_line(self):
        out = self.fill("> quote <lane>\ncontinued <lane>\n\nafter <lane>\n")
        self.assertEqual(out, "> quote <lane>\ncontinued <lane>\n\nafter r9\n\nReport to: /w/report.md\n")

    def test_a_lazy_quote_ends_at_a_list_item_heading_or_fence(self):
        out = self.fill("> q\n- item <lane>\n> q2\n# Head <lane>\n> q3\n1. n <lane>\n> q4\n```\nx\n```\n")
        self.assertEqual(out, "> q\n- item r9\n> q2\n# Head r9\n> q3\n1. n r9\n> q4\n```\nx\n```\n"
                         "\nReport to: /w/report.md\n")

    def test_a_thematic_break_ends_a_lazy_quote(self):
        for rule in ("---", "***", "___", "- - -", "  ----"):
            out = self.fill(f"> q\n{rule}\nafter <lane>\n")
            self.assertEqual(out, f"> q\n{rule}\nafter r9\n\nReport to: /w/report.md\n", rule)

    def test_a_code_span_does_not_cross_list_items(self):
        out = self.fill("- uses a ` char <lane>\n- lane <lane> here\n- another ` char\n")
        self.assertEqual(out, "- uses a ` char r9\n- lane r9 here\n- another ` char\n\nReport to: /w/report.md\n")

    def test_a_report_path_only_quoted_is_still_added(self):
        out = self.fill("> Report to: <report path>\n")
        self.assertEqual(out, "> Report to: <report path>\n\nReport to: /w/report.md\n")


class LaneFlowTest(CliCase):
    """The lane flow with typed messages: lanes here are `terminal` lanes. A claude lane in a worktree reads
    its inbox (tests/test_claude_inbox.py, and InboxCli in tests/test_inbox.py); here it is told not to."""

    def setUp(self):
        super().setUp()
        patch = mock.patch("bosun.builtin.claude.ClaudeHarness.inbox", return_value=False)
        patch.start()
        self.addCleanup(patch.stop)

    def test_open_list_status_wait_send_close(self):
        self.init_project()
        brief = self.tmp / "brief.md"
        brief.write_text("# Brief\n\nLane <lane> · branch <branch> from <base>\nReport to: <report path>\n")
        out = self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--brief", str(brief))
        lane_id, address, branch = out.split()
        self.assertEqual((lane_id, address), ("abc-1", "h1"))

        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        report = ws / ".bosun" / "lanes" / "abc-1" / "report.md"
        placed = (ws / ".bosun" / "lanes" / "abc-1" / "brief.md").read_text()
        self.assertIn(f"Report to: {report}", placed)
        self.assertIn(f"Lane abc-1 · branch {branch} from main", placed)
        spec = bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle)
        self.assertIn(".bosun/lanes/abc-1/brief.md", spec.task)
        self.assertEqual(spec.cwd, ws)
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=ws, capture_output=True,
                                        text=True).stdout, "")  # the lane folder is ignored
        self.assertIn(("claim", "orchard-abc.1", "abc-1"), bosun_clifake.FakeTracker.log)

        listed = self.ok("lane", "list")
        self.assertIn("abc-1  started/working  builder·standard  orchard-abc.1", listed)

        data = self.status()
        (proj,) = data["projects"]
        self.assertEqual(proj["ready_count"], 2)  # the claimed issue, the epic and the decision are not workable
        self.assertEqual(proj["ready"], [
            {"id": "orchard-abc.3", "title": "Crash on empty file", "priority": 0, "type": "bug"},
            {"id": "orchard-abc.2", "title": "Second thing", "priority": 2, "type": "task"}])
        self.assertIsNone(proj["ratchet"])
        self.assertEqual(proj["capacity"], {"builders": {"used": 1, "cap": 3, "profile": None},
                                            "reviewers": {"used": 0, "cap": 2, "profile": None}, "tiers": {}})
        self.assertIsNone(proj["coordinator"])
        (lane,) = proj["lanes"]
        self.assertEqual(lane["issue_title"], "Faster import of large CSV files")
        self.assertEqual(lane["pr"], {"number": 41, "state": "open", "checks": "pending", "url": PR_URL})
        self.assertEqual((lane["status"], lane["phase"], lane["parent"]), ("working", "started", None))
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        self.assertEqual(lane["report_path"], str(ws / ".bosun" / "lanes" / "abc-1" / "report.md"))

        rc, out, _ = self.run_cli("lane", "wait", "--timeout", "0")
        self.assertEqual((rc, out), (2, ""))

        bosun_clifake.ORCH.emit("lane.asked", "abc-1")
        bosun_clifake.ORCH.emit("lane.asked", "not-ours")
        self.assertTrue(self.ok("lane", "wait", "--timeout", "0").startswith("lane.asked abc-1 orchard"))

        report.write_text("# Report\n\n## Result\nlane: abc-1\nstatus: done\npr: 41\nsummary: it works\n\n"
                          "Prose.\n\n## Verification\nnone\n")
        out = self.ok("lane", "wait", "--timeout", "0")
        self.assertTrue(out.startswith("lane.reported abc-1 orchard status=done lane=abc-1 pr=41"), out)
        rc, _, _ = self.run_cli("lane", "wait", "--timeout", "0")
        self.assertEqual(rc, 2)  # the same report is not reported twice
        report.write_text("# Report\n\n## Result\nlane: abc-1\nstatus: done\npr: 41\nsummary: it still works\n\n"
                          "Prose.\n\n## Verification\nnone\n")
        event = json.loads(self.ok("lane", "wait", "--timeout", "0", "--json"))
        self.assertEqual(event["data"]["result"]["status"], "done")
        self.assertEqual(event["data"]["result"]["summary"], "it still works")
        row = lambda: self.status()["projects"][0]["lanes"][0]  # noqa: E731
        self.assertEqual(row()["phase"], "reported")
        handle = bosun_clifake.ORCH.list()[0].handle
        self.assertEqual(row()["report"]["status"], "done")  # fresh, and the agent never stopped

        self.ok("lane", "send", "abc-1", "carry on")
        self.assertEqual(row()["phase"], "started")  # at work until its next report
        os.utime(report, (report.stat().st_atime, time.time() + 5))
        self.assertEqual(self.ok("lane", "wait", "--timeout", "0").split()[0], "lane.reported")
        self.assertEqual(row()["phase"], "reported")
        self.assertEqual(bosun_clifake.ORCH.sent(handle)[-1], "carry on")

        out = self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertIn("workspace removed", out)
        self.assertFalse(ws.exists())
        self.assertIn(("release", "orchard-abc.1"), bosun_clifake.FakeTracker.log)
        self.assertEqual(self.status()["projects"][0]["lanes"], [])
        self.assertIn("no open lanes", self.ok("lane", "list"))
        rc, _, err = self.run_cli("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertEqual(rc, 1)
        self.assertIn("already closed", err)

    def test_restart_runs_an_exited_lane_again_on_its_worktree_and_branch(self):
        self.init_project()
        out = self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        lane_id, address, branch = out.split()
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        rc, _, err = self.run_cli("lane", "restart", "abc-1")
        self.assertEqual(rc, 1)
        self.assertIn("still running", err)

        bosun_clifake.ORCH.set_status(bosun_clifake.ORCH.list()[0].handle, AgentStatus.EXITED)
        out = self.ok("lane", "restart", "abc-1")
        self.assertEqual(out.split()[0], "abc-1")
        self.assertEqual(out.split()[2], branch)
        new = out.split()[1]
        self.assertNotEqual(new, address)
        spec = bosun_clifake.ORCH.spec(next(s.handle for s in bosun_clifake.ORCH.list() if s.handle.address == new))
        self.assertEqual(spec.cwd, ws)
        self.assertIn(".bosun/lanes/abc-1/brief.md", spec.task)
        self.assertIn(f"Continue from your branch {branch}", spec.task)
        self.assertEqual(subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ws, capture_output=True,
                                        text=True).stdout.strip(), branch)
        (lane,) = self.status()["projects"][0]["lanes"]  # one open lane, at its new address
        self.assertEqual((lane["lane_id"], lane["address"], lane["branch"]), ("abc-1", new, branch))

        self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        rc, _, err = self.run_cli("lane", "restart", "abc-1")
        self.assertEqual(rc, 1)
        self.assertIn("closed", err)

    def test_a_close_that_does_not_finish_is_reported_as_not_closed(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        with mock.patch.object(bosun_clifake.FakeTracker, "close", side_effect=cli.PortError("bd down")):
            rc, out, err = self.run_cli("lane", "close", "abc-1", "--outcome", "merged")
        self.assertEqual(rc, 1)
        self.assertNotIn("abc-1 closed", out)
        self.assertIn("not closed", out)
        self.assertIn("tracker close: bd down", err)

    def test_a_close_whose_record_closed_never_says_not_closed(self):  # bosun-6q8
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        with mock.patch.object(bosun_clifake.ORCH.__class__, "stop", side_effect=cli.PortError("orca: stale")):
            rc, out, err = self.run_cli("lane", "close", "abc-1", "--outcome", "kept")
        self.assertIn("abc-1 closed (kept)", out)
        self.assertNotIn("not closed", out)
        self.assertIn("stop: orca: stale", err)
        self.assertEqual(self.status()["projects"][0]["lanes"], [])  # the record closed

    def test_the_ledger_line_says_what_ran_the_lane(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        (line,) = (self.tmp / "state" / "bosun" / "orchard" / "ledger.jsonl").read_text().splitlines()
        data = json.loads(line)["data"]
        self.assertEqual((data.get("role"), data.get("tier"), data.get("model")),
                         ("builder", "standard", "claude:sonnet"))
        self.assertRegex(data.get("persona_sha", ""), "^[0-9a-f]{40}$")

    def test_model_override_runs_that_harness_and_records_it(self):
        self.init_project()
        out = self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--model", "claude:opus")
        self.assertEqual(out.split()[0], "abc-1")
        spec = bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle)
        self.assertEqual(spec.argv[1:3], ("--model", "opus"))
        self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        (line,) = (self.tmp / "state" / "bosun" / "orchard" / "ledger.jsonl").read_text().splitlines()
        data = json.loads(line)["data"]
        self.assertEqual((data.get("tier"), data.get("model")), ("standard", "claude:opus"))
        rec = json.loads((self.tmp / "state" / "bosun" / "orchard" / "lanes" / "abc-1.json").read_text())
        self.assertEqual(rec["request"]["model"], "claude:opus")

    def test_model_override_on_a_none_tier_still_runs(self):
        self.init_project()
        out = self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "swift",
                      "--model", "claude:opus")
        self.assertEqual(out.split()[0], "abc-1")
        spec = bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle)
        self.assertEqual(spec.argv[1:3], ("--model", "opus"))
        self.assertEqual(spec.labels["bosun.tier"], "swift")  # the tier is still recorded
        self.assertEqual(spec.labels["bosun.model"], "opus")
        rec = json.loads((self.tmp / "state" / "bosun" / "orchard" / "lanes" / "abc-1.json").read_text())
        self.assertEqual(rec["request"]["model"], "claude:opus")

    def test_lane_carries_its_model_label_and_record(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        spec = bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle)
        self.assertEqual((spec.labels["bosun.tier"], spec.labels["bosun.model"]), ("standard", "sonnet"))
        rec = json.loads((self.tmp / "state" / "bosun" / "orchard" / "lanes" / "abc-1.json").read_text())
        self.assertEqual(rec["request"]["model"], "claude:sonnet")
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["model"], "sonnet")

    def test_model_override_label_shows_the_model_part_on_the_default_harness(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--model", "claude:opus")
        spec = bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle)
        self.assertEqual((spec.labels["bosun.tier"], spec.labels["bosun.model"]), ("standard", "opus"))

    def test_model_override_with_an_unregistered_harness_or_a_model_the_harness_rejects_is_refused(self):
        for model, message in (("codex:foo", "no Harness named 'codex'"),
                               ("opencode:big", "does not name a provider/model")):
            with self.subTest(model):
                self.setUp()
                self.init_project()
                rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder", "--model", model)
                self.assertEqual(rc, 1)
                self.assertIn(message, err)
                self.assertNotIn(("claim", "orchard-abc.1", "abc-1"), bosun_clifake.FakeTracker.log)

    def test_wait_wakes_once_per_report(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        orch = bosun_clifake.ORCH

        def turn_ends():
            orch.emit("lane.reported", "abc-1")
            return self.run_cli("lane", "wait", "--timeout", "0")[:2]

        rc, out = turn_ends()  # stopped without a report: still news
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("lane.reported abc-1 orchard"), out)

        report.write_text("## Result\nstatus: done\n")
        self.assertIn("status=done", self.ok("lane", "wait", "--timeout", "0"))
        self.assertEqual(turn_ends(), (2, ""))  # that report is taken
        self.ok("lane", "send", "abc-1", "fix round")
        for _ in range(2):  # that report answers an earlier round: every silent stop is news, without it
            self.assertEqual(turn_ends(), (0, "lane.reported abc-1 orchard\n"))

        for kind in ("lane.asked", "lane.stuck", "lane.exited"):
            orch.emit(kind, "abc-1")
            self.assertTrue(self.ok("lane", "wait", "--timeout", "0").startswith(f"{kind} abc-1 "))

        later = report.stat().st_mtime + 5
        os.utime(report, (later, later))  # rewritten: new, and the turn's end arrives with it
        self.assertIn("status=done", self.ok("lane", "wait", "--timeout", "0"))
        self.assertEqual(turn_ends(), (2, ""))

    def test_a_rewritten_report_with_the_same_result_is_not_delivered_again(self):  # bosun-u4a
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        first = "## Result\nstatus: done\nhead: " + "a" * 40 + "\n\n## Verification\n- 16 tests, 12 new\n"
        report.write_text(first)
        out = self.ok("lane", "wait", "--timeout", "0")
        self.assertIn("head=" + "a" * 40, out)
        reviewer = self.ok("lane", "open", "orchard-abc.1", "--role", "reviewer", "--commit", self.head())
        self.assertTrue(reviewer.startswith("abc-1-r1 "), reviewer)
        # The lane corrects prose outside ## Result while its reviewer opens: not a new report.
        report.write_text("## Result\nstatus: done\nhead: " + "a" * 40 + "\n\n## Verification\n- 16 tests, 11 new\n")
        later = report.stat().st_mtime + 5
        os.utime(report, (later, later))
        rc, out, _ = self.run_cli("lane", "wait", "--timeout", "0")
        self.assertEqual((rc, out), (2, ""))
        # A corrected Result is a new report.
        report.write_text("## Result\nstatus: done\nhead: " + "b" * 40 + "\n\n## Verification\nnone\n")
        later = report.stat().st_mtime + 5
        os.utime(report, (later, later))
        self.assertIn("head=" + "b" * 40, self.ok("lane", "wait", "--timeout", "0"))

    def test_two_overlapping_waits_deliver_a_report_once(self):  # bosun-mpu n1
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: done\n")
        real, inner = reports.read_result, []

        def read_then_let_a_second_wait_run(path):
            result = real(path)
            if not inner:  # the first wait has looked at the report and not yet recorded it
                inner.append(None)
                inner[0] = self.run_cli("lane", "wait", "--timeout", "0")[:2]
            return result

        with mock.patch.object(reports, "read_result", read_then_let_a_second_wait_run):
            rc, out, _ = self.run_cli("lane", "wait", "--timeout", "0")
        delivered = [r for r in ([(rc, out)] + inner) if r[0] == 0]
        self.assertEqual(len(delivered), 1, ((rc, out), inner))
        self.assertIn("status=done", delivered[0][1])

    def test_a_report_rewritten_unchanged_is_delivered_once(self):  # bosun-hjb
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        text = "## Result\nstatus: done\nsummary: it works\n\n## Verification\nnone\n"
        report.write_text(text)
        self.assertIn("status=done", self.ok("lane", "wait", "--timeout", "0"))
        report.write_text(text)  # the agent writes the same report again, after the first wait has exited
        later = report.stat().st_mtime + 5
        os.utime(report, (later, later))
        self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[:2], (2, ""))
        bosun_clifake.ORCH.emit("lane.reported", "abc-1")  # and its turn's end: no second report either
        self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[:2], (2, ""))

    def test_two_waits_at_once_deliver_a_report_rewritten_between_them_once(self):  # bosun-hjb
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        text = "## Result\nstatus: done\nsummary: it works\n"
        report.write_text(text)
        real, inner = reports.take_report, []

        def take_then_rewrite_and_let_a_second_wait_run(*args, **kwargs):
            taken = real(*args, **kwargs)
            if not inner:  # the first wait has taken the report; the agent writes it again, a second wait runs
                inner.append(None)
                report.write_text(text)
                later = report.stat().st_mtime + 5
                os.utime(report, (later, later))
                inner[0] = self.run_cli("lane", "wait", "--timeout", "0")[:2]
            return taken

        with mock.patch.object(reports, "take_report", take_then_rewrite_and_let_a_second_wait_run):
            first = self.run_cli("lane", "wait", "--timeout", "0")[:2]
        after = self.run_cli("lane", "wait", "--timeout", "0")[:2]  # and one more, once both are done
        delivered = [r for r in (first, inner[0], after) if r[0] == 0]
        self.assertEqual(len(delivered), 1, (first, inner, after))
        self.assertIn("status=done", delivered[0][1])

    def test_a_send_during_adopt_still_gives_the_turn_end(self):  # bosun-mpu review m1
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: done\n")
        bosun_clifake.ORCH.emit("lane.reported", "abc-1")
        real = reports.read_result

        def send_then_read(path):
            result = real(path)
            self.ok("lane", "send", "abc-1", "also do X")  # lands between adopt's look and the take
            return result

        with mock.patch.object(reports, "scan_reports", return_value=None), \
                mock.patch.object(reports, "read_result", send_then_read):
            rc, out, _ = self.run_cli("lane", "wait", "--timeout", "0")
        self.assertEqual((rc, out), (0, "lane.reported abc-1 orchard\n"))

    def test_wait_does_not_lose_a_report_it_could_not_deliver(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"

        report.write_text("## Result\nstatus: done\n")
        with mock.patch.object(reports, "parse_result", side_effect=KeyboardInterrupt):  # killed mid-read
            self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[0], 130)
        self.assertIn("status=done", self.ok("lane", "wait", "--timeout", "0"))

        report.write_bytes(b"## Result\nstatus: done\nsummary: \xe2")  # not UTF-8: announced, unparsed
        later = report.stat().st_mtime + 5
        os.utime(report, (later, later))
        out = self.ok("lane", "wait", "--timeout", "0")
        self.assertTrue(out.startswith("lane.reported abc-1 orchard report="), out)

    def test_wait_adopts_an_orchestrator_event_whose_report_is_not_utf8(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        report.write_bytes(b"## Result\nstatus: done\nsummary: \xe2\xff")
        bosun_clifake.ORCH.emit("lane.reported", "abc-1")  # the orchestrator's turn-end event: adopt reads the report
        out = self.ok("lane", "wait", "--timeout", "0")
        self.assertTrue(out.startswith("lane.reported abc-1 orchard report="), out)

    def set_gh(self, state):
        (self.fakebin / "gh").write_text(
            "#!/bin/sh\necho '[{\"number\": 41, \"state\": \"%s\", \"statusCheckRollup\": []}]'\n" % state)
        (self.tmp / "state" / "bosun" / "pr-cache.json").unlink(missing_ok=True)

    def parked(self):
        return self.status()["projects"][0]["parked"]

    def test_status_parks_a_kept_lane_while_its_pr_is_open(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.assertEqual(self.parked(), [])
        self.ok("lane", "close", "abc-1", "--outcome", "kept")
        proj = self.status()["projects"][0]
        self.assertEqual(proj["lanes"], [])
        (lane,) = proj["parked"]
        self.assertEqual((lane["lane_id"], lane["phase"], lane["status"], lane["report"]),
                         ("abc-1", "closed", "exited", None))
        self.assertEqual(lane["pr"], {"number": 41, "state": "open", "checks": "pending", "url": PR_URL})
        for state in ("MERGED", "CLOSED"):
            self.set_gh(state)
            self.assertEqual(self.parked(), [], state)
        self.set_gh("OPEN")
        self.assertEqual(len(self.parked()), 1)

    def test_status_parks_a_kept_team_lead_lane_while_its_pr_is_open(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "team-lead", "--tier", "standard")
        self.ok("lane", "close", "abc-1", "--outcome", "kept")
        (lane,) = self.parked()
        self.assertEqual((lane["lane_id"], lane["role"], lane["phase"], lane["status"]),
                         ("abc-1", "team-lead", "closed", "exited"))
        self.assertEqual(lane["pr"], {"number": 41, "state": "open", "checks": "pending", "url": PR_URL})

    def test_status_does_not_park_an_abandoned_lane(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertEqual(self.parked(), [])

    def test_status_does_not_park_a_kept_lane_recorded_before_outcomes(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.ok("lane", "close", "abc-1", "--outcome", "kept")
        path = self.tmp / "state" / "bosun" / "orchard" / "lanes" / "abc-1.json"
        rec = json.loads(path.read_text())
        del rec["outcome"]
        path.write_text(json.dumps(rec))
        self.assertEqual(self.parked(), [])

    def gh_calls(self):
        log = self.fakebin / "gh.log"
        return log.read_text().splitlines() if log.exists() else []

    def test_status_asks_gh_again_for_a_kept_lane_with_no_pr_only_after_ten_minutes(self):
        for age, again in ((120, False), (900, True)):  # past the 60 s cache; a PR may have been opened since
            with self.subTest(age=age):
                self.setUp()
                self.init_project()
                self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
                self.ok("lane", "close", "abc-1", "--outcome", "kept")
                (self.fakebin / "gh").write_text(f"#!/bin/sh\necho \"$@\" >> '{self.fakebin}/gh.log'\necho '[]'\n")
                self.assertEqual(self.parked(), [])
                asked = len(self.gh_calls())
                self.assertGreater(asked, 0)
                cache = self.tmp / "state" / "bosun" / "pr-cache.json"
                data = json.loads(cache.read_text())
                for hit in data.values():
                    hit["at"] -= age
                cache.write_text(json.dumps(data))
                self.assertEqual(self.parked(), [])
                if again:
                    self.assertGreater(len(self.gh_calls()), asked)
                else:
                    self.assertEqual(len(self.gh_calls()), asked)

    def test_parked_lane_carries_its_report_path_and_pr_url(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.ok("lane", "close", "abc-1", "--outcome", "kept")
        (lane,) = self.parked()
        self.assertTrue(lane["report_path"].endswith("/.bosun/lanes/abc-1/report.md"), lane["report_path"])
        self.assertEqual(lane["pr"]["url"], PR_URL)
        self.assertEqual(lane["model"], "sonnet")

    def test_status_says_null_for_the_url_of_a_pr_cached_before_urls_were_kept(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.status()
        cache = self.tmp / "state" / "bosun" / "pr-cache.json"
        data = json.loads(cache.read_text())
        for hit in data.values():
            hit["pr"].pop("url", None)
        cache.write_text(json.dumps(data))
        (lane,) = self.status()["projects"][0]["lanes"]
        self.assertEqual(lane["pr"]["number"], 41)
        self.assertIsNone(lane["pr"]["url"])

    def test_status_does_not_park_a_lane_whose_branch_is_gone(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.ok("lane", "close", "abc-1", "--outcome", "kept")
        self.assertEqual(len(self.parked()), 1)
        git("worktree", "remove", "--force", str(self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"),
            cwd=self.repo)
        branch = self.status()["projects"][0]["parked"][0]["branch"]
        git("branch", "-D", branch, cwd=self.repo)
        self.assertEqual(self.parked(), [])

    def test_status_asks_gh_for_parked_lanes_after_every_projects_open_lanes(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.ok("lane", "close", "abc-1", "--outcome", "kept")
        parked_branch = self.status()["projects"][0]["parked"][0]["branch"]
        from bosun.model import LaneRequest, Workspace
        from bosun.state import LaneRecord, StateStore
        StateStore().write_lane(LaneRecord(LaneRequest("zed", "zed-1", "builder", "standard", "z-1"),
                                           Workspace(self.repo, "zed-branch", "main"), None, "started"))
        (self.tmp / "state" / "bosun" / "pr-cache.json").unlink()
        (self.fakebin / "gh.log").unlink()
        with mock.patch.object(cli.core, "read_projects", return_value={"orchard": self.repo, "zed": self.repo}):
            cli.build_status(StateStore())
        asked = [c.split("--head ")[1].split()[0] for c in self.gh_calls() if "--head" in c]
        self.assertLess(asked.index("zed-branch"), asked.index(parked_branch))

    def test_status_text_lists_parked_lanes(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.ok("lane", "close", "abc-1", "--outcome", "kept")
        out = self.ok("status")
        self.assertIn("parked", out)
        self.assertRegex(out, r"abc-1 .*orchard-abc\.1 .*#41 open/")

    def test_status_shows_a_report_until_the_lane_gets_a_message(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"

        def shown():
            return self.status()["projects"][0]["lanes"][0]["report"]

        bosun_clifake.ORCH.set_status(bosun_clifake.ORCH.list()[0].handle, AgentStatus.BLOCKED)
        self.assertIsNone(shown())
        report.write_text("## Result\nstatus: blocked\nsummary: which parser?\n\n## Verification\nnone\n")
        self.assertEqual(shown(), {"status": "blocked", "verdict": None, "counts": None, "summary": "which parser?"})

        self.ok("lane", "send", "abc-1", "use the fast one")
        self.assertIsNone(shown())

        report.write_text("## Result\nstatus: done\nverdict: block\ncounts: blocker 0 · major 1\n")
        later = report.stat().st_mtime + 5
        os.utime(report, (later, later))  # a new report after the message
        self.assertEqual(shown(), {"status": "done", "verdict": "block", "counts": "blocker 0 · major 1",
                                   "summary": None})

    def test_status_doc_is_the_current_report_else_the_brief_and_never_a_link(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        folder = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1"
        report, brief = folder / "report.md", folder / "brief.md"
        doc = lambda: self.status()["projects"][0]["lanes"][0]["doc"]  # noqa: E731
        self.assertEqual(doc(), {"name": "brief", "path": str(brief)})
        report.write_text("## Result\nstatus: done\n")
        self.assertEqual(doc(), {"name": "report", "path": str(report)})
        self.ok("lane", "send", "abc-1", "fix round")  # the report is now from before the last message
        self.assertEqual(doc(), {"name": "brief", "path": str(brief)})
        later = report.stat().st_mtime + 5
        os.utime(report, (later, later))
        self.assertEqual(doc()["name"], "report")
        secret = self.tmp / "secret.txt"
        secret.write_text("private")
        report.unlink()
        report.symlink_to(secret)  # a link out of the lane folder is not shown
        self.assertEqual(doc(), {"name": "brief", "path": str(brief)})
        brief.unlink()
        brief.symlink_to(secret)
        self.assertIsNone(doc())
        brief.unlink()
        os.mkfifo(brief)  # nor is a pipe
        self.assertIsNone(doc())

    def test_status_doc_refuses_a_hard_link_and_a_symlinked_lane_folder(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        ws = self.tmp / "data/bosun/worktrees/orchard/abc-1"
        folder = ws / ".bosun/lanes/abc-1"
        report, brief = folder / "report.md", folder / "brief.md"
        doc = lambda: self.status()["projects"][0]["lanes"][0]["doc"]  # noqa: E731
        secret = self.tmp / "secret.txt"
        secret.write_text("private")
        report.unlink(missing_ok=True)
        os.link(secret, report)  # a hard link is a regular file to lstat, but not one the lane wrote
        self.assertEqual(doc(), {"name": "brief", "path": str(brief)})
        report.unlink()
        report.write_text("## Result\nstatus: done\n")
        self.assertEqual(doc()["name"], "report")
        other = self.tmp / "elsewhere"
        other.mkdir()
        (other / "report.md").write_text("## Result\nstatus: done\n")
        (other / "brief.md").write_text("brief")
        moved = ws / ".bosun/lanes/moved"
        folder.rename(moved)
        folder.symlink_to(other, target_is_directory=True)  # the lane folder itself is a link
        self.assertIsNone(doc())
        folder.unlink()
        moved.rename(folder)
        self.assertEqual(doc()["name"], "report")

    def test_status_report_is_not_read_through_a_link(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        secret = self.tmp / "secret.md"
        secret.write_text("## Result\nstatus: done\nsummary: leaked\n")
        shown = lambda: self.status()["projects"][0]["lanes"][0]["report"]  # noqa: E731
        report.unlink(missing_ok=True)
        report.symlink_to(secret)
        self.assertIsNone(shown())
        report.unlink()
        os.link(secret, report)
        self.assertIsNone(shown())

    def test_status_report_goes_when_the_lane_resumes_after_waiting(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: blocked\nsummary: which parser?\n")
        handle = bosun_clifake.ORCH.list()[0].handle
        lane = lambda: self.status()["projects"][0]["lanes"][0]  # noqa: E731
        self.assertEqual(lane()["report"]["status"], "blocked")  # fresh, agent still working: shown
        bosun_clifake.ORCH.set_status(handle, AgentStatus.BLOCKED)
        self.assertEqual(lane()["report"]["status"], "blocked")
        bosun_clifake.ORCH.set_status(handle, AgentStatus.WORKING)  # answered in its terminal
        self.assertIsNone(lane()["report"])
        later = report.stat().st_mtime + 5
        os.utime(report, (later, later))  # a new report is shown again
        self.assertEqual(lane()["report"]["status"], "blocked")

    def test_resumed_lane_phase_is_not_reported(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: blocked\n")
        handle = bosun_clifake.ORCH.list()[0].handle
        self.ok("lane", "wait", "--timeout", "0")
        lane = lambda: self.status()["projects"][0]["lanes"][0]  # noqa: E731
        self.assertEqual(lane()["phase"], "reported")
        bosun_clifake.ORCH.set_status(handle, AgentStatus.BLOCKED)
        lane()
        bosun_clifake.ORCH.set_status(handle, AgentStatus.WORKING)
        self.assertEqual(lane()["phase"], "started")

    def test_resumed_lane_list_says_started_too(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: blocked\n")
        handle = bosun_clifake.ORCH.list()[0].handle
        self.ok("lane", "wait", "--timeout", "0")
        bosun_clifake.ORCH.set_status(handle, AgentStatus.BLOCKED)
        self.status()
        bosun_clifake.ORCH.set_status(handle, AgentStatus.WORKING)
        self.status()
        rows = json.loads(self.ok("lane", "list", "--json"))
        self.assertEqual([r["phase"] for r in rows if r["lane_id"] == "abc-1"], ["started"])

    def test_hidden_report_that_shows_again_puts_the_phase_back_to_reported(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: blocked\n")
        handle = bosun_clifake.ORCH.list()[0].handle
        self.ok("lane", "wait", "--timeout", "0")
        for st in (AgentStatus.BLOCKED, AgentStatus.WORKING):
            bosun_clifake.ORCH.set_status(handle, st)
            lane = self.status()["projects"][0]["lanes"][0]
        self.assertEqual((lane["phase"], lane["report"]), ("started", None))
        bosun_clifake.ORCH.set_status(handle, AgentStatus.DONE)
        lane = self.status()["projects"][0]["lanes"][0]
        self.assertEqual((lane["phase"], lane["report"]["status"]), ("reported", "blocked"))
        rows = json.loads(self.ok("lane", "list", "--json"))
        self.assertEqual([r["phase"] for r in rows if r["lane_id"] == "abc-1"], ["reported"])

    def test_a_suppressed_same_result_rewrite_still_puts_the_phase_back_to_reported(self):  # bosun-eig
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: blocked\n")
        os.utime(report, (time.time() - 10, time.time() - 10))
        handle = bosun_clifake.ORCH.list()[0].handle
        self.ok("lane", "wait", "--timeout", "0")
        report.write_text("## Result\nstatus: blocked\n\n## Notes\nmore prose\n")  # same result, new prose
        os.utime(report, (time.time() - 5, time.time() - 5))  # in the past, so the status checks below see it
        self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[:2], (2, ""))  # not delivered again
        record = cli.StateStore().read_lane("orchard", "abc-1")
        self.assertEqual(record.times["reported"], report.stat().st_mtime)  # but seen: no later wait reads it
        for st in (AgentStatus.BLOCKED, AgentStatus.WORKING):
            bosun_clifake.ORCH.set_status(handle, st)
            self.status()
        bosun_clifake.ORCH.set_status(handle, AgentStatus.DONE)
        lane = self.status()["projects"][0]["lanes"][0]
        self.assertEqual((lane["phase"], lane["report"]["status"]), ("reported", "blocked"))
        rows = json.loads(self.ok("lane", "list", "--json"))
        self.assertEqual([r["phase"] for r in rows if r["lane_id"] == "abc-1"], ["reported"])

    def test_resumed_does_not_rewrite_an_idle_mark_another_status_wrote(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: blocked\n")
        store = cli.StateStore()
        stale = store.read_lane("orchard", "abc-1")  # read before the other status wrote its mark
        mark = report.stat().st_mtime + 1
        store.update_lane("orchard", "abc-1", lambda r: dataclasses.replace(r, times={**r.times, "idle": mark}))
        reports.resumed(store, "orchard", stale, AgentStatus.IDLE)
        self.assertEqual(store.read_lane("orchard", "abc-1").times["idle"], mark)

    def test_wait_ignores_a_report_older_than_the_last_send(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: blocked\n")
        os.utime(report, (time.time() - 10, time.time() - 10))
        self.ok("lane", "send", "abc-1", "use the fast one")  # before the wait scanned the report
        rc, _, _ = self.run_cli("lane", "wait", "--timeout", "0")
        self.assertEqual(rc, 2)
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["phase"], "started")

    def test_status_report_is_null_when_the_file_says_nothing_readable(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        for content in (b"# notes, no result heading\n", b"\xff\xfe## Result\n"):
            report.write_bytes(content)
            self.assertIsNone(self.status()["projects"][0]["lanes"][0]["report"])

    def test_a_failed_send_keeps_the_report_shown(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        report = self.tmp / "data/bosun/worktrees/orchard/abc-1/.bosun/lanes/abc-1/report.md"
        report.write_text("## Result\nstatus: failed\n")
        bosun_clifake.ORCH.set_status(bosun_clifake.ORCH.list()[0].handle, AgentStatus.DONE)
        with mock.patch.object(type(bosun_clifake.ORCH), "send", side_effect=cli.PortError("gone")):
            rc, _, _ = self.run_cli("lane", "send", "abc-1", "retry")
        self.assertEqual(rc, 1)
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["report"]["status"], "failed")

    def test_lanes_without_a_branch_report_branch_null_in_status_and_list_json(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.ok("lane", "open", "orchard-abc.1", "--role", "reviewer", "--commit", self.head())
        self.ok("lane", "open", "orchard-abc.2", "--role", "scout")
        by_id = {r["lane_id"]: r for r in json.loads(self.ok("lane", "list", "--json"))}
        self.assertIsInstance(by_id["abc-1"]["branch"], str)
        self.assertIsNone(by_id["abc-1-r1"]["branch"])
        self.assertIsNone(by_id["abc-2"]["branch"])
        lanes = {l["lane_id"]: l for l in self.status()["projects"][0]["lanes"]}
        self.assertIsInstance(lanes["abc-1"]["branch"], str)
        self.assertIsNone(lanes["abc-1-r1"]["branch"])
        self.assertIsNone(lanes["abc-2"]["branch"])

    def test_lane_open_json_gives_workspace_branch_null_without_a_branch(self):
        self.init_project()
        opened = json.loads(self.ok("lane", "open", "orchard-abc.1", "--role", "reviewer", "--commit", self.head(), "--json"))
        self.assertIsNone(opened["workspace"]["branch"])

    def test_second_lane_on_an_issue_gets_a_new_id(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        out = self.ok("lane", "open", "orchard-abc.1", "--role", "reviewer", "--commit", self.head(), "--json")
        result = json.loads(out)
        self.assertEqual(result["status"], "started")
        self.assertEqual(result["request"]["lane_id"], "abc-1-r1")
        self.assertEqual(result["request"]["tier"], "standard")  # the reviewer persona's default tier
        result = json.loads(self.ok("lane", "open", "orchard-abc.2", "--role", "scout", "--json"))
        self.assertEqual(result["request"]["tier"], "deep")  # the scout persona's default tier

    def test_reviewer_gets_a_detached_checkout_of_the_commit(self):
        self.init_project()
        sha = self.head()
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "reviewer")
        self.assertEqual(rc, 1)
        self.assertIn("pass --commit", err)
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder", "--commit", sha)
        self.assertEqual(rc, 1)
        self.assertIn("--commit is for review roles", err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])

        brief = self.tmp / "brief.md"
        brief.write_text("Review <commit> of <branch> from <base>.\nReport to: <report path>\n")
        out = self.ok("lane", "open", "orchard-abc.1", "--role", "design-reviewer", "--commit", sha[:10],
                      "--brief", str(brief))
        self.assertEqual(out.split(), ["abc-1", "h1", sha])
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        self.assertEqual(bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle).cwd, ws)
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ws, capture_output=True, text=True).stdout
        self.assertEqual(head.strip(), sha)
        self.assertNotEqual(subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=ws).returncode, 0)
        self.assertIn(f"Review {sha} of none from main.", (ws / ".bosun/lanes/abc-1/brief.md").read_text())
        branches = subprocess.run(["git", "branch", "--list"], cwd=self.repo, capture_output=True,
                                  text=True).stdout.split()
        self.assertEqual(branches, ["*", "main"])

        out = self.ok("lane", "close", "abc-1", "--outcome", "abandoned")
        self.assertIn("workspace removed", out)
        self.assertFalse(ws.exists())

    def test_review_checkout_with_changes_is_kept_on_close(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "reviewer", "--commit", self.head())
        ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"
        (ws / "README.md").write_text("edited by a reviewer\n")
        rc, out, err = self.run_cli("lane", "close", "abc-1", "--outcome", "merged", "--force")
        self.assertEqual(rc, 1)
        self.assertIn("uncommitted changes; it stays", err)
        self.assertEqual((ws / "README.md").read_text(), "edited by a reviewer\n")

    def test_scout_works_in_the_main_checkout_without_a_worktree(self):
        self.init_project()
        out = self.ok("lane", "open", "orchard-abc.2", "--role", "scout")
        self.assertEqual(out.split(), ["abc-2", "h1", "-"])
        self.assertEqual(bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle).cwd, self.repo)
        self.assertFalse((self.tmp / "data" / "bosun" / "worktrees" / "orchard").exists())
        brief = (self.repo / ".bosun" / "lanes" / "abc-2" / "brief.md").read_text()
        self.assertIn("no worktree: the main checkout", brief)
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=self.repo, capture_output=True,
                                        text=True).stdout, "")  # the brief is ignored; the checkout stays clean
        out = self.ok("lane", "close", "abc-2", "--outcome", "abandoned", "--force")
        self.assertNotIn("workspace removed", out)
        self.assertTrue((self.repo / "README.md").exists())
        self.assertTrue((self.repo / ".git").exists())

    def test_open_from_a_dirty_checkout_is_denied(self):
        self.ok("project", "init", "--key", "ORC")  # not committed: the checkout is dirty
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder")
        self.assertEqual(rc, 1)
        self.assertIn("lane abc-1 denied", err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])


SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


class MergeTest(CliCase):
    def open_lane(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.ws = self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1"

    def set_pr(self, **over):
        pr = {"number": 41, "state": "OPEN", "headRefOid": SHA, "isDraft": False, "mergeable": "MERGEABLE",
              "mergeStateStatus": "CLEAN", "baseRefName": "main",
              "statusCheckRollup": [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"},
                                    {"name": "lint", "status": "COMPLETED", "conclusion": "SKIPPED"}]}
        pr.update(over)
        (self.fakebin / "pr-view.json").write_text(json.dumps(pr))

    def refused(self, head=SHA):
        rc, out, err = self.run_cli("lane", "merge", "abc-1", "--head", head)
        self.assertEqual((rc, out), (1, ""))
        self.assertEqual(err.count("\n"), 1, err)
        log = (self.fakebin / "gh.log").read_text() if (self.fakebin / "gh.log").exists() else ""
        self.assertNotIn("pr merge", log)
        self.assertTrue(self.ws.exists())
        return err

    def test_refusals(self):
        self.open_lane()
        self.assertIn("bosun: no PR for ", self.refused())
        self.set_pr(state="MERGED")
        self.assertEqual(self.refused(), "bosun: abc-1: PR #41 is merged, not open\n")
        self.set_pr(isDraft=True)
        self.assertEqual(self.refused(), "bosun: abc-1: PR #41 is a draft\n")
        self.set_pr()
        err = self.refused(head="f" * 40)
        self.assertIn("head moved, review the new commit", err)
        self.assertIn(SHA[:12], err)
        self.assertIn("f" * 12, err)
        self.set_pr(statusCheckRollup=[{"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE"},
                                       {"name": "e2e", "status": "IN_PROGRESS", "conclusion": ""},
                                       {"context": "ci/legacy", "state": "PENDING"},
                                       {"name": "ok", "status": "COMPLETED", "conclusion": "NEUTRAL"}])
        self.assertEqual(self.refused(),
                         "bosun: abc-1: PR #41 checks not green: unit (failure), e2e (pending), ci/legacy (pending)\n")
        self.set_pr(mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        self.assertIn("merge conflicts with main", self.refused())
        self.set_pr(mergeStateStatus="BEHIND")
        self.assertIn("is behind main", self.refused())
        self.set_pr(mergeable="UNKNOWN")
        self.assertIn("not mergeable yet", self.refused())
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["phase"], "started")

    def test_merge_refuses_a_pr_with_no_successful_check(self):
        self.open_lane()
        no_success = "bosun: abc-1: PR #41 has no successful check yet; wait for CI and run merge again\n"
        for rollup in ([{"name": "unit", "status": "COMPLETED", "conclusion": "SKIPPED"}],
                       [{"name": "unit", "status": "COMPLETED", "conclusion": "NEUTRAL"},
                        {"name": "lint", "status": "COMPLETED", "conclusion": "SKIPPED"}],
                       [], None):
            with self.subTest(rollup=rollup):
                self.set_pr(statusCheckRollup=rollup)
                self.assertEqual(self.refused(), no_success)
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["phase"], "started")

    def test_ci_false_lets_a_pr_with_no_checks_merge_but_not_one_with_only_skipped(self):
        self.open_lane()
        with open(self.repo / ".bosun" / "project.toml", "a") as f:
            f.write("ci = false\n")
        self.set_pr(statusCheckRollup=[{"name": "unit", "status": "COMPLETED", "conclusion": "SKIPPED"}])
        self.assertIn("PR #41 has no successful check yet", self.refused())
        self.set_pr(statusCheckRollup=[])
        self.assertEqual(self.ok("lane", "merge", "abc-1", "--head", SHA), f"merged abc-1 PR #41 {SHA[:7]}\n")

    def test_a_bad_ci_value_merges_nothing(self):
        self.open_lane()
        self.set_pr()
        with open(self.repo / ".bosun" / "project.toml", "a") as f:
            f.write('ci = "no"\n')
        self.assertIn("ci must be true or false", self.refused())

    def test_merge_refuses_a_lane_with_no_branch(self):
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "reviewer", "--commit", self.head())
        self.set_pr()
        rc, out, err = self.run_cli("lane", "merge", "abc-1", "--head", SHA)
        self.assertEqual((rc, out), (1, ""))
        self.assertEqual(err, "bosun: lane abc-1 is a reviewer lane with no branch; merge the builder's lane\n")
        log = self.fakebin / "gh.log"
        self.assertNotIn("pr ", log.read_text() if log.exists() else "")
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["phase"], "started")

    def test_merge_closes_the_lane(self):
        self.open_lane()
        self.set_pr()
        out = self.ok("lane", "merge", "abc-1", "--head", SHA)
        self.assertEqual(out, f"merged abc-1 PR #41 {SHA[:7]}\n")
        log = (self.fakebin / "gh.log").read_text()
        self.assertIn(f"pr merge 41 --squash --delete-branch --match-head-commit {SHA}", log)
        self.assertNotIn("--admin", log)
        kinds = [json.loads(l)["kind"] for l in
                 (self.tmp / "state" / "bosun" / "orchard" / "ledger.jsonl").read_text().splitlines()]
        self.assertEqual(kinds, ["lane.merged", "lane.closed"])
        self.assertFalse(self.ws.exists())
        self.assertTrue(any(e[:2] == ("close", "orchard-abc.1") for e in bosun_clifake.FakeTracker.log))
        self.assertEqual(self.status()["projects"][0]["lanes"], [])

    def merged_for_real(self, method):
        """A lane whose branch origin's main took as GitHub would, by `method` (`merge` in project.toml when
        not squash); then `lane merge`. Gives the gh log."""
        self.open_lane()
        if method != "squash":
            with open(self.repo / ".bosun" / "project.toml", "a") as f:
                f.write(f'merge = "{method}"\n')
            git("commit", "-q", "-am", "merge method", cwd=self.repo)
            git("push", "-q", cwd=self.repo)
        ws = self.ws
        branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=ws)
        (ws / "feature.txt").write_text("feature\n")
        git("add", "feature.txt", cwd=ws)
        git("commit", "-q", "-m", "feature", cwd=ws)
        git("push", "-q", "origin", branch, cwd=ws)
        head = git("rev-parse", "HEAD", cwd=ws)
        other = self.tmp / "github"  # where the merge happens: not the main checkout, which must pull it
        git("clone", "-q", str(self.tmp / "origin.git"), str(other), cwd=self.tmp)
        git("fetch", "-q", "origin", branch, cwd=other)
        if method == "squash":
            git("merge", "-q", "--squash", "FETCH_HEAD", cwd=other)
            git("commit", "-q", "-m", "feature (#41)", cwd=other)
        else:
            git("merge", "-q", "--no-ff", "-m", "Merge pull request #41", "FETCH_HEAD", cwd=other)
        git("push", "-q", "origin", "HEAD:main", f":refs/heads/{branch}", cwd=other)  # as --delete-branch
        self.set_pr(headRefOid=head)
        self.assertEqual(self.ok("lane", "merge", "abc-1", "--head", head), f"merged abc-1 PR #41 {head[:7]}\n")
        self.assertFalse(ws.exists())
        self.assertEqual(git("branch", "--list", branch, cwd=self.repo), "")
        self.assertTrue(any(e[:2] == ("close", "orchard-abc.1") for e in bosun_clifake.FakeTracker.log))
        kinds = [json.loads(l)["kind"] for l in
                 (self.tmp / "state" / "bosun" / "orchard" / "ledger.jsonl").read_text().splitlines()]
        self.assertEqual(kinds, ["lane.merged", "lane.closed"])
        self.assertEqual(self.status()["projects"][0]["lanes"], [])
        self.assertTrue((self.repo / "feature.txt").exists())  # the main checkout pulled the merge
        log = (self.fakebin / "gh.log").read_text()
        self.assertIn(f"pr merge 41 --{method} --delete-branch --match-head-commit {head}", log)
        return log

    def test_merge_follows_the_project_method(self):
        for method, other, parents in (("squash", "--merge ", 2), ("merge", "--squash", 3)):
            with self.subTest(method):
                self.setUp()
                self.assertNotIn(other, self.merged_for_real(method))
                self.assertEqual(len(git("rev-list", "--parents", "-1", "HEAD", cwd=self.repo).split()), parents)

    def test_a_bad_merge_method_merges_nothing(self):
        self.open_lane()
        self.set_pr()
        with open(self.repo / ".bosun" / "project.toml", "a") as f:
            f.write('merge = "rebase"\n')
        self.assertIn("merge must be one of squash, merge", self.refused())

    def test_merge_json_and_reason(self):
        self.open_lane()
        self.set_pr()
        data = json.loads(self.ok("lane", "merge", "abc-1", "--head", SHA, "--reason", "owner said yes", "--json"))
        self.assertEqual((data["pr"], data["sha"], data["workspace_removed"]), (41, SHA, True))
        self.assertIn(("close", "orchard-abc.1", "owner said yes"), bosun_clifake.FakeTracker.log)

    def test_failed_merge_leaves_the_lane_open(self):
        self.open_lane()
        self.set_pr()
        (self.fakebin / "merge-fail").write_text("Pull request is not mergeable: base branch policy\n")
        rc, out, err = self.run_cli("lane", "merge", "abc-1", "--head", SHA)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("gh pr merge failed: Pull request is not mergeable: base branch policy", err)
        self.assertTrue(self.ws.exists())
        self.assertEqual(self.status()["projects"][0]["lanes"][0]["phase"], "started")
        self.assertFalse((self.tmp / "state" / "bosun" / "orchard" / "ledger.jsonl").exists())


class CoordinatorTest(CliCase):
    def test_help_lists_every_coordinator_command(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["coordinator", "--help"])
        for name in ("start", "attach", "stop", "send"):
            self.assertRegex(out.getvalue(), rf"(?m)^\s+{name}\s+\S")

    def test_start_refuse_parent_stop(self):
        self.init_project()
        self.assertEqual(self.ok("coordinator", "start", "orchard").split(), ["orchard-coord", "h1"])
        spec = bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle)
        self.assertEqual(spec.labels["bosun.role"], "coordinator")
        self.assertEqual(spec.labels["bosun.lane"], "orchard-coord")
        self.assertEqual(spec.cwd, self.repo.resolve())
        rc, _, err = self.run_cli("coordinator", "start", "orchard")
        self.assertEqual(rc, 1)
        self.assertIn("already has a coordinator", err)

        os.environ["BOSUN_LANE"] = "orchard-coord"
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        del os.environ["BOSUN_LANE"]
        (proj,) = self.status()["projects"]
        self.assertEqual(proj["coordinator"], {"lane_id": "orchard-coord", "address": "h1", "status": "working", "model": "opus", "pending": None})
        self.assertEqual(proj["lanes"][0]["parent"], "orchard-coord")
        spec = bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[1].handle)
        self.assertEqual(spec.parent.address, "h1")

        self.ok("coordinator", "stop", "orchard")
        self.assertIsNone(self.status()["projects"][0]["coordinator"])
        self.ok("coordinator", "start", "orchard")  # a stopped coordinator can be started again

    def test_undelivered_first_message_still_records_the_coordinator(self):
        self.init_project()
        bosun_clifake.ORCH.refuse_first_message = "blocked (permission)"
        rc, out, err = self.run_cli("coordinator", "start", "orchard")
        self.assertEqual((rc, out.split()), (0, ["orchard-coord", "h1"]))
        self.assertIn("did not reach orchard-coord", err)
        self.assertIn("bosun coordinator send orchard", err)
        coord = self.status()["projects"][0]["coordinator"]
        self.assertEqual(coord, {"lane_id": "orchard-coord", "address": "h1", "status": "blocked", "model": "opus", "pending": None})
        rc, _, err = self.run_cli("coordinator", "start", "orchard")
        self.assertIn("already has a coordinator", err)  # known, so never started twice

    def test_model_override_on_coordinator(self):
        for extra, tier in (((), "deep"), (("--tier", "swift"), "swift")):  # the second is a none-tier coordinator
            with self.subTest(extra):
                self.setUp()
                self.init_project()
                self.ok("coordinator", "start", "orchard", *extra, "--model", "claude:opus")
                spec = bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle)
                self.assertEqual(spec.argv[1:3], ("--model", "opus"))
                self.assertEqual((spec.labels["bosun.tier"], spec.labels["bosun.model"]), (tier, "opus"))
                coord = json.loads((self.tmp / "state" / "bosun" / "orchard" / "coordinator.json").read_text())
                self.assertEqual((coord.get("tier"), coord.get("model")), (tier, "claude:opus"))

    def test_coordinator_carries_its_model_label(self):
        self.init_project()
        self.ok("coordinator", "start", "orchard")
        spec = bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle)
        self.assertEqual((spec.labels["bosun.tier"], spec.labels["bosun.model"]), ("deep", "opus"))
        self.assertEqual(self.status()["projects"][0]["coordinator"]["model"], "opus")

    def test_send_and_list_know_the_coordinator(self):
        self.init_project()
        self.ok("coordinator", "start", "orchard")
        handle = bosun_clifake.ORCH.list()[0].handle
        self.assertEqual(self.ok("coordinator", "send", "orchard", "hello").strip(), "sent to orchard-coord")
        self.ok("lane", "send", "orchard-coord", "again")
        self.assertEqual(bosun_clifake.ORCH.sent(handle)[-2:], ["hello", "again"])
        rc, _, err = self.run_cli("lane", "close", "orchard-coord", "--outcome", "kept")
        self.assertIn("is a coordinator", err)

        listed = self.ok("lane", "list").splitlines()
        self.assertTrue(listed[0].startswith("orchard-coord  started/working  coordinator·deep  -  -  h1"), listed)
        self.assertEqual(listed[1], "no open lanes")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        rows = json.loads(self.ok("lane", "list", "--json"))
        self.assertEqual([(r["lane_id"], r["role"]) for r in rows], [("orchard-coord", "coordinator"), ("abc-1", "builder")])
        self.assertEqual(set(rows[0]), set(rows[1]))
        self.assertEqual((rows[0]["issue"], rows[0]["branch"], rows[0]["status"]), (None, None, "working"))
        self.assertNotIn("no open lanes", self.ok("lane", "list"))

    def test_wait_never_wakes_for_the_coordinator_itself(self):
        self.init_project()
        self.ok("coordinator", "start", "orchard")
        for kind in ("lane.reported", "lane.asked", "lane.stuck", "lane.exited"):
            bosun_clifake.ORCH.emit(kind, "orchard-coord")
            self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0")[:2], (2, ""), kind)

    def test_coordinator_send_without_one(self):
        self.init_project()
        rc, _, err = self.run_cli("coordinator", "send", "orchard", "hello")
        self.assertEqual(rc, 1)
        self.assertIn("no coordinator recorded", err)


class CoordinatorAttachTest(CliCase):
    """bosun-c36: a coordinator session resumed in a new terminal takes its record back explicitly
    (`coordinator attach`), and the project's lanes with a gone parent report to it again."""

    def caller(self, address):
        patcher = mock.patch.object(type(bosun_clifake.ORCH), "caller_address", create=True,
                                    new=lambda self: address)
        patcher.start()
        self.addCleanup(patcher.stop)

    def coord(self):
        return json.loads((self.tmp / "state" / "bosun" / "orchard" / "coordinator.json").read_text())

    def parents(self):
        return {r.request.lane_id: r.request.parent and r.request.parent.address
                for r in StateStore().list_lanes("orchard")}

    def start_with_a_lane(self):
        self.init_project()
        self.ok("coordinator", "start", "orchard")
        old = bosun_clifake.ORCH.list()[0].handle
        self.caller(old.address)
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.assertEqual(self.parents(), {"abc-1": old.address})
        return old

    def test_a_resumed_coordinator_attaches_and_its_lanes_follow(self):
        old = self.start_with_a_lane()
        bosun_clifake.ORCH.set_status(old, AgentStatus.EXITED)  # the crash; the session resumes elsewhere
        self.caller("term_new")
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.2", "--role", "builder")
        self.assertEqual(rc, 0)
        self.assertIn(f"orchard's coordinator is recorded at {old.address} and this caller is not it", err)
        self.assertIn("bosun coordinator attach orchard", err)
        self.assertEqual(self.parents(), {"abc-1": old.address, "abc-2": None})

        out = self.ok("coordinator", "attach", "orchard")
        self.assertEqual(out.splitlines(), ["orchard-coord term_new",
                                            "lanes now reporting to orchard-coord: abc-1, abc-2"])
        coord = self.coord()
        self.assertEqual((coord["address"], coord["delivery"], coord["tier"]), ("term_new", "terminal", "deep"))
        self.assertEqual(self.parents(), {"abc-1": "term_new", "abc-2": "term_new"})
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.3", "--role", "builder")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(self.parents()["abc-3"], "term_new")
        lanes = {r["lane_id"]: r["parent"] for r in self.status()["projects"][0]["lanes"]}
        self.assertEqual(set(lanes.values()), {"orchard-coord"})
        self.assertEqual(self.ok("coordinator", "attach", "orchard").splitlines(), ["orchard-coord term_new"])

    def test_the_owners_shell_never_becomes_the_coordinator_by_itself(self):
        old = self.start_with_a_lane()
        self.caller("term_owner")
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.2", "--role", "builder")
        self.assertIn("this caller is not it", err)
        self.assertEqual(self.coord()["address"], old.address)
        self.assertEqual(self.parents(), {"abc-1": old.address, "abc-2": None})
        rc, _, err = self.run_cli("coordinator", "attach", "orchard")  # the old one is still working
        self.assertEqual(rc, 1)
        self.assertIn(f"orchard-coord at {old.address} is still working", err)
        self.assertEqual(self.coord()["address"], old.address)

    def test_attach_refusals(self):
        old = self.start_with_a_lane()
        bosun_clifake.ORCH.set_status(old, AgentStatus.EXITED)
        lane = StateStore().read_lane("orchard", "abc-1")
        self.caller(lane.handle.address)
        rc, _, err = self.run_cli("coordinator", "attach", "orchard")
        self.assertEqual(rc, 1)
        self.assertIn("this terminal is lane abc-1", err)
        self.caller(None)
        rc, _, err = self.run_cli("coordinator", "attach", "orchard")
        self.assertEqual(rc, 1)
        self.assertIn("in no terminal orchestrator", err)
        self.caller("term_new")
        with mock.patch("bosun.cli.coordinator.shown", return_value={"phase": "on"}):
            rc, _, err = self.run_cli("coordinator", "attach", "orchard")
        self.assertEqual(rc, 1)
        self.assertIn("ratchet is on, draining or unreadable", err)
        self.assertEqual(self.coord()["address"], old.address)

    def test_attach_with_none_recorded_adopts_the_session(self):
        self.init_project()
        self.caller("term_owner")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")  # the owner's, before any coordinator
        lane = StateStore().read_lane("orchard", "abc-1")
        self.caller(lane.handle.address)
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")  # opened by a lane: keeps that parent
        self.caller("term_me")
        out = self.ok("coordinator", "attach", "orchard", "--tier", "standard").splitlines()
        self.assertEqual(out[:2], ["orchard-coord term_me", "lanes now reporting to orchard-coord: abc-1"])
        self.assertIn("personas/coordinator.md", out[2])
        self.assertEqual(self.parents(), {"abc-1": "term_me", "abc-2": lane.handle.address})
        self.assertEqual((self.coord()["tier"], self.coord()["lane_id"]), ("standard", "orchard-coord"))

    def attached(self):
        old = self.start_with_a_lane()
        bosun_clifake.ORCH.set_status(old, AgentStatus.EXITED)
        self.caller("term_new")
        self.ok("coordinator", "attach", "orchard")
        self.assertTrue(self.coord()["attached"])
        self.assertNotIn("term_new", [st.handle.address for st in bosun_clifake.ORCH.list()])
        return old

    def test_an_attached_coordinator_the_orchestrator_does_not_list_is_never_taken_over(self):
        """c36 review M1: a terminal bosun did not spawn may never be listed; that is no proof it is gone."""
        self.attached()
        self.caller("term_other")
        rc, _, err = self.run_cli("coordinator", "attach", "orchard")
        self.assertEqual(rc, 1)
        self.assertIn("orchard-coord at term_new is still unknown", err)
        tier = self.coord()["tier"]
        way_out = (f"If it is gone: `bosun coordinator stop orchard`, then `bosun coordinator attach orchard --tier "
                   f"{tier}` in the session that is to be it")  # bosun-3yx m3: the stop drops the tier
        self.assertIn(way_out, err)
        self.caller(None)
        rc, _, err = self.run_cli("coordinator", "start", "orchard")
        self.assertEqual(rc, 1)
        self.assertIn("already has a coordinator (orchard-coord at term_new, unknown)", err)
        self.assertIn(way_out, err)
        self.assertEqual(self.coord()["address"], "term_new")
        self.assertEqual(self.parents(), {"abc-1": "term_new"})
        self.assertEqual(len(bosun_clifake.ORCH.list()), 2)  # the first coordinator and abc-1: none started
        self.ok("coordinator", "stop", "orchard")  # the owner's way out
        self.caller("term_other")
        self.assertEqual(self.ok("coordinator", "attach", "orchard").splitlines()[0], "orchard-coord term_other")

    def test_attach_is_refused_when_the_orchestrator_cannot_list(self):
        """c36 review m1: a failed list proves nothing gone."""
        old = self.start_with_a_lane()  # still working
        self.caller("term_new")
        with mock.patch.object(type(bosun_clifake.ORCH), "list", side_effect=cli.PortError("server down")):
            rc, _, err = self.run_cli("coordinator", "attach", "orchard")
        self.assertEqual(rc, 1)
        self.assertIn(f"cannot tell whether orchard's coordinator orchard-coord at {old.address} still runs "
                      "(server down); nothing changed", err)
        self.assertEqual(self.coord()["address"], old.address)
        self.assertEqual(self.parents(), {"abc-1": old.address})

    def test_a_lane_opened_while_attach_runs_gets_the_coordinator(self):
        """c36 review m2: lane open resolved its parent before the attach; the attach adopted before the lane
        had a record."""
        old = self.start_with_a_lane()
        bosun_clifake.ORCH.set_status(old, AgentStatus.EXITED)
        self.caller("term_new")
        real = lane_module.open_lane

        def attach_meanwhile(*a, **kw):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(cli.main(["coordinator", "attach", "orchard"]), 0, err.getvalue())
            return real(*a, **kw)

        with mock.patch.object(lane_module, "open_lane", attach_meanwhile):
            rc, _, err = self.run_cli("lane", "open", "orchard-abc.2", "--role", "builder")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("this caller is not it", err)  # bosun-3yx n1: never warned, then given one
        self.assertIn("lane abc-2 reports to orchard-coord (attached meanwhile)", err)
        self.assertEqual(self.parents(), {"abc-1": "term_new", "abc-2": "term_new"})

    def test_a_new_coordinator_adopts_the_lanes_of_the_one_before(self):
        old = self.start_with_a_lane()
        self.caller(None)
        self.ok("coordinator", "stop", "orchard")
        _, err = self.run_cli("coordinator", "start", "orchard")[1:]
        new = self.coord()["address"]
        self.assertNotEqual(new, old.address)
        self.assertIn("lanes now reporting to orchard-coord: abc-1", err)
        self.assertEqual(self.parents(), {"abc-1": new})


class HarnessPerTierTest(CliCase):
    """Each tier runs on the harness its "harness:model" names; defaults, programs and skill folders come
    from the harnesses (bosun-eny.17). `fakeagent` is the second harness, in tests/clifake."""

    def init_tiers(self, *tiers):
        self.ok("project", "init", "--key", "ORC", "--force", *(a for t in tiers for a in ("--tiers", t)))
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "bosun", cwd=self.repo)
        git("push", "-q", cwd=self.repo)

    def argv_of(self, n):
        return bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[n].handle).argv

    def test_each_tier_runs_on_its_own_harness(self):
        self.init_tiers("deep=fakeagent:big")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "deep")
        self.assertEqual(self.argv_of(0), ("fakeagent", "big"))
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder", "--tier", "standard")
        self.assertEqual(self.argv_of(1)[0], "claude")
        self.ok("coordinator", "start", "orchard", "--tier", "deep")
        self.assertEqual(self.argv_of(2), ("fakeagent", "big"))

    def test_lane_and_coordinator_labels_carry_the_model_of_the_harness_that_ran_them(self):
        self.init_tiers("deep=fakeagent:big")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "standard")
        self.assertEqual(bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle).labels["bosun.model"],
                         "sonnet")  # the project's default harness: the model part only
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder", "--tier", "deep")
        self.assertEqual(bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[1].handle).labels["bosun.model"],
                         "fakeagent:big")  # another harness: harness:model
        self.ok("coordinator", "start", "orchard", "--tier", "deep")
        self.assertEqual(bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[2].handle).labels["bosun.model"],
                         "fakeagent:big")

    def test_a_none_tier_opens_no_lane(self):
        self.init_tiers("swift=none")
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "swift")
        self.assertEqual(rc, 1)
        self.assertIn('tier \'swift\' is "none"', err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])
        self.assertFalse((self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1").exists())
        self.assertNotIn(("claim", "orchard-abc.1", "abc-1"), bosun_clifake.FakeTracker.log)
        rc, _, err = self.run_cli("coordinator", "start", "orchard", "--tier", "swift")
        self.assertEqual(rc, 1)
        self.assertIn("no agent runs on it", err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])

    def test_a_team_lead_lane_on_a_none_team_tier_fails_before_anything_is_created(self):
        self.ok("project", "init", "--key", "ORC")
        self.assertIn('team = "none"', (self.repo / ".bosun" / "project.toml").read_text())
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "bosun", cwd=self.repo)
        git("push", "-q", cwd=self.repo)
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "team-lead")
        self.assertEqual(rc, 1)
        self.assertIn('tier \'team\' is "none"', err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])
        self.assertFalse((self.tmp / "data" / "bosun" / "worktrees" / "orchard" / "abc-1").exists())
        self.assertNotIn(("claim", "orchard-abc.1", "abc-1"), bosun_clifake.FakeTracker.log)
        self.assertEqual([e.kind for e, _ in cli.StateStore().read_events()], [])

    def test_a_team_tier_runs_the_team_lead_on_its_harness(self):
        self.init_tiers("team=fakeagent:big")
        self.ok("lane", "open", "orchard-abc.1", "--role", "team-lead")
        self.assertEqual(self.argv_of(0), ("fakeagent", "big"))
        rec = cli.StateStore().read_lane("orchard", "abc-1")
        self.assertEqual((rec.request.role, rec.request.tier), ("team-lead", "team"))

    def test_a_none_tier_leaves_no_event_and_skips_the_gates(self):
        path = self.tmp / "config" / "bosun" / "config.toml"
        path.write_text(path.read_text() + "\n[gate.lane-cap]\nmax = 0\n")
        self.init_tiers("swift=none")
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "swift")
        self.assertEqual(rc, 1)
        self.assertIn('is "none"', err)
        self.assertEqual([e.kind for e, _ in cli.StateStore().read_events()], [])

    def test_a_default_harness_nobody_registered_does_not_stop_commands_that_launch_nothing(self):
        self.init_project()
        self.use_default_harness("nosuch")
        rc, _, err = self.run_cli("status")
        self.assertEqual(rc, 0)
        self.assertIn("default harness: no Harness named 'nosuch'", err)
        rc, out, _ = self.run_cli("install", "--bin-dir", str(self.tmp / "bin"))
        self.assertEqual(rc, 0, out)
        self.assertTrue((Path(os.environ["HOME"]) / ".agents" / "skills" / "lanes" / "SKILL.md").is_file())
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertIn("harness error: no Harness named 'nosuch'", out)
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder")
        self.assertEqual(rc, 1)
        self.assertIn("no Harness named 'nosuch'", err)

    def test_a_harness_without_the_optional_methods_still_works(self):
        self.use_default_harness("bareagent")
        self.ok("project", "init", "--key", "ORC")
        toml = (self.repo / ".bosun" / "project.toml").read_text()
        for t in ("swift", "standard", "deep", "top"):
            self.assertIn(f'{t} = "none"', toml)
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "bosun", cwd=self.repo)
        self.ok("project", "init", "--key", "ORC", "--force", "--tiers", "deep=bareagent:m")
        _, out, _ = self.run_cli("doctor")
        self.assertIn("harnesses in use: bareagent\n", out)
        self.assertNotIn("harness error", out)  # rc also depends on bd and git being on this machine's PATH
        self.ok("install", "--bin-dir", str(self.tmp / "bin"))
        self.assertTrue((Path(os.environ["HOME"]) / ".agents" / "skills" / "lanes" / "SKILL.md").is_file())

    def test_an_invalid_default_tiers_table_only_stops_commands_that_start_an_agent(self):
        self.init_project()
        self.use_default_harness("badtiers")
        rc, out, err = self.run_cli("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("default harness:", err)
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder")
        self.assertEqual(rc, 1)
        self.assertIn("default_tiers()", err)
        _, out, _ = self.run_cli("doctor")
        self.assertIn("harness error", out)

    def test_lane_open_defers_a_tier_at_its_per_tier_cap(self):
        path = self.tmp / "config" / "bosun" / "config.toml"
        self.init_project()
        path.write_text(path.read_text() + "\n[gate.lane-cap]\nper_tier = { deep = 1 }\nrequired = true\n")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "deep")
        rc, out, err = self.run_cli("lane", "open", "orchard-abc.2", "--role", "builder", "--tier", "deep")
        self.assertEqual((rc, out), (3, ""))
        self.assertIn("1 deep lane active in orchard (deep cap 1) (retry after 300s)", err)
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder", "--tier", "standard")

    def test_lane_open_caps_the_capped_tiers_model_under_another_tier(self):
        path = self.tmp / "config" / "bosun" / "config.toml"
        self.init_tiers("deep=fakeagent:big")
        path.write_text(path.read_text() + "\n[gate.lane-cap]\nper_tier = { deep = 1 }\nrequired = true\n")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "deep")
        rc, out, err = self.run_cli("lane", "open", "orchard-abc.2", "--role", "builder", "--tier", "standard",
                                    "--model", "fakeagent:big")
        self.assertEqual((rc, out), (3, ""))
        self.assertIn("1 deep lane active in orchard (deep cap 1)", err)
        self.assertEqual(self.status()["projects"][0]["capacity"]["tiers"],
                         {"deep": {"used": 1, "cap": 1, "profile": None}})
        self.assertIn("\n  tier caps: deep 1/1\n", self.ok("status"))

    def test_status_capacity_follows_the_lane_cap_config(self):
        path = self.tmp / "config" / "bosun" / "config.toml"
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        path.write_text(path.read_text() + "\n[gate.lane-cap]\nmax = 1\nreviewers = 5\n")
        self.assertEqual(self.status()["projects"][0]["capacity"],
                         {"builders": {"used": 1, "cap": 1, "profile": None},
                          "reviewers": {"used": 0, "cap": 5, "profile": None}, "tiers": {}})
        path.write_text(path.read_text() + "per_tier = { standard = 2, top = 1 }\n")
        self.assertEqual(self.status()["projects"][0]["capacity"]["tiers"],
                         {"standard": {"used": 1, "cap": 2, "profile": None}, "top": {"used": 0, "cap": 1, "profile": None}})
        path.write_text(path.read_text().replace('"clean-checkout", "lane-cap"', '"clean-checkout"'))
        self.assertEqual(self.status()["projects"][0]["capacity"],
                         {"builders": {"used": 1, "cap": None, "profile": None},
                          "reviewers": {"used": 0, "cap": None, "profile": None}, "tiers": {}})

    def test_the_active_profile_caps_lane_open_and_shows_in_status(self):
        path = self.tmp / "config" / "bosun" / "config.toml"
        profiles = path.with_name("machine.toml")
        self.init_project()
        path.write_text(path.read_text() + "\n[gate.lane-cap]\nmax = 2\nper_tier = { top = 1 }\nrequired = true\n")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.assertNotIn("lane cap", self.ok("status"))
        profiles.write_text("[profiles.gaming]\nlanes_max = 1\nlanes_per_tier = { deep = 1 }\n")
        rc, out, err = self.run_cli("lane", "open", "orchard-abc.2", "--role", "builder")
        self.assertEqual((rc, out), (3, ""))
        self.assertIn("profile gaming: 1 lane at most (1 active in orchard) (retry after 300s)", err)
        self.assertEqual(self.status()["projects"][0]["capacity"],
                         {"builders": {"used": 1, "cap": 1, "profile": "gaming"},
                          "reviewers": {"used": 0, "cap": 2, "profile": None},
                          "tiers": {"top": {"used": 0, "cap": 1, "profile": None},
                                    "deep": {"used": 0, "cap": 1, "profile": "gaming"}}})
        self.assertIn("\n  lane cap: 1/1 (profile gaming)\n  tier caps: top 0/1, deep 0/1 (profile gaming)\n", self.ok("status"))
        profiles.write_text("[profiles.night]\nlanes_max = 3\n")  # looser than the config: without effect
        self.assertEqual(self.status()["projects"][0]["capacity"]["builders"], {"used": 1, "cap": 2, "profile": None})
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        profiles.write_text("[profiles.night]\nlanes_max = -1\n")
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.3", "--role", "builder")
        self.assertEqual(rc, 1)
        self.assertIn("profiles.night.lanes_max", err)
        rc, out, err = self.run_cli("status", "--json")
        self.assertEqual(rc, 0)
        self.assertIn("orchard: lane capacity: ", err)
        self.assertEqual(json.loads(out)["projects"][0]["capacity"]["builders"], {"used": 2, "cap": None, "profile": None})
        self.assertEqual(json.loads(out)["machine_lanes"], {"used": 2, "cap": None, "profile": None})

    def test_a_bad_lane_cap_option_does_not_break_status(self):
        path = self.tmp / "config" / "bosun" / "config.toml"
        self.init_project()
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        for opts in ('max = "x"', "bogus = 1"):
            path.write_text(path.read_text().split("\n[gate.lane-cap]")[0] + f"\n[gate.lane-cap]\n{opts}\n")
            proj = self.status()["projects"][0]
            self.assertEqual(proj["ready_count"], 2)
            self.assertEqual(proj["capacity"]["builders"]["cap"], None)

    def use_default_harness(self, name):
        path = self.tmp / "config" / "bosun" / "config.toml"
        path.write_text(path.read_text().replace('harness = "claude"', f'harness = "{name}"'))

    def test_default_tiers_come_from_the_default_harness(self):
        self.use_default_harness("fakeagent")
        self.init_tiers("swift=fakeagent:tiny")
        toml = (self.repo / ".bosun" / "project.toml").read_text()
        self.assertIn('swift = "fakeagent:tiny"', toml)
        self.assertIn('standard = "fakeagent:small"', toml)
        self.assertNotIn("claude", toml)
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")
        self.assertEqual(self.argv_of(0), ("fakeagent", "small"))

    def test_project_tiers_left_out_fall_back_to_the_default_harness(self):
        self.ok("project", "init", "--key", "ORC")
        (self.repo / ".bosun" / "project.toml").write_text('key = "ORC"\ntiers = { deep = "fakeagent:big" }\n')
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "bosun", cwd=self.repo)
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "standard")
        self.assertEqual(self.argv_of(0)[0], "claude")

    def doctor_line(self, out, program):
        return next(l for l in out.splitlines() if l.split()[:1] == [program])

    def test_doctor_checks_the_programs_of_the_harnesses_in_use(self):
        _, out, _ = self.run_cli("doctor")
        self.assertIn("harnesses in use: claude\n", out)
        self.assertNotIn("fakeagent-bin", out)
        self.init_tiers("deep=fakeagent:big")
        rc, out, _ = self.run_cli("doctor")
        self.assertIn("harnesses in use: claude, fakeagent\n", out)
        self.assertEqual(rc, 1)
        self.assertIn("MISSING", self.doctor_line(out, "fakeagent-bin"))
        (self.fakebin / "fakeagent-bin").write_text("#!/bin/sh\n")
        (self.fakebin / "fakeagent-bin").chmod(0o755)
        _, out, _ = self.run_cli("doctor")
        self.assertIn(str(self.fakebin / "fakeagent-bin"), self.doctor_line(out, "fakeagent-bin"))

    def test_doctor_shows_the_code_simplifier_per_harness(self):
        _, out, _ = self.run_cli("doctor")
        self.assertIn("code-simplifier: not enabled (claude)\n", out)
        settings = Path(os.environ["HOME"]) / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"enabledPlugins": {"code-simplifier@m": True}, "env": {"TOKEN": "s3cret"}}))
        _, out, _ = self.run_cli("doctor")
        self.assertIn("code-simplifier: enabled (claude)\n", out)
        self.assertNotIn("s3cret", out)
        self.init_tiers("deep=fakeagent:big")
        _, out, _ = self.run_cli("doctor")
        self.assertNotIn("(fakeagent)", out)  # a harness without the method shows nothing

    def test_doctor_names_a_harness_nobody_registered(self):
        self.init_tiers("deep=nosuch:big")
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertIn("harness error: no Harness named 'nosuch'", out)

    def test_install_links_skills_for_the_harnesses_in_use(self):
        self.init_tiers("deep=fakeagent:big")
        self.ok("install", "--bin-dir", str(self.tmp / "bin"))
        home = Path(os.environ["HOME"])
        for base in (".claude", ".fakeagent", ".agents"):
            with self.subTest(base=base):
                self.assertTrue((home / base / "skills" / "lanes" / "SKILL.md").is_file())

    def test_a_tier_set_to_opencode_with_a_provider_model_id(self):
        _, out, _ = self.run_cli("doctor")
        self.assertNotIn("opencode", out)
        self.init_tiers("deep=opencode:demo/big")
        self.assertIn('deep = "opencode:demo/big"', (self.repo / ".bosun" / "project.toml").read_text())
        _, out, _ = self.run_cli("doctor")
        self.assertIn("harnesses in use: claude, opencode\n", out)
        self.doctor_line(out, "opencode")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "deep")
        spec = bosun_clifake.ORCH.spec(bosun_clifake.ORCH.list()[0].handle)
        self.assertEqual(spec.argv[0], "python3")
        self.assertTrue(spec.argv[1].endswith("/opencode_launcher.py"), spec.argv[1])
        self.assertEqual(spec.argv[2:8], ("--model", "demo/big", "--", "opencode", "--standalone", "--session"))
        self.assertRegex(spec.argv[8], r"^ses_bosun_[0-9a-f]{32}$")
        self.assertEqual((len(spec.argv), dict(spec.env)), (9, {}))

    def test_init_tiers_takes_a_model_name_project_toml_takes(self):
        self.init_tiers("deep=claude:opus[1m]")
        self.assertIn('deep = "claude:opus[1m]"', (self.repo / ".bosun" / "project.toml").read_text())

    def test_init_tiers_writes_a_model_name_that_reads_back(self):
        toml = self.repo / ".bosun" / "project.toml"
        for model in ("\U0001F600", "a\x7fb"):
            with self.subTest(model=model):
                self.init_tiers(f"deep=claude:{model}")
                self.assertEqual(tomllib.loads(toml.read_text(encoding="utf-8"))["tiers"]["deep"], f"claude:{model}")

    def test_init_tiers_refuses_a_surrogate_before_writing(self):
        toml = self.repo / ".bosun" / "project.toml"
        argv = ("project", "init", "--key", "ORC", "--force", "--tiers", "deep=claude:\udcff")
        rc, _, err = self.run_cli(*argv)
        self.assertEqual(rc, 1)
        self.assertIn("want tier=harness:model", err)
        self.assertFalse(toml.exists())
        self.init_tiers("deep=claude:big")
        before = toml.read_bytes()
        self.assertEqual(self.run_cli(*argv)[0], 1)
        self.assertEqual(toml.read_bytes(), before)

    def test_opencode_without_a_model_is_a_clear_error(self):
        rc, _, err = self.run_cli("project", "init", "--key", "ORC", "--tiers", "deep=opencode")
        self.assertEqual(rc, 1)
        self.assertIn("want tier=harness:model", err)


class TrustTest(CliCase):
    """Claude Code's folder trust is checked (read-only), never accepted by bosun."""

    def claude_json(self, trusted):
        home = Path(os.environ["HOME"])
        home.mkdir(parents=True, exist_ok=True)
        (home / ".claude.json").write_text(json.dumps(
            {"projects": {str(self.repo): {"hasTrustDialogAccepted": trusted}}}))
        return home / ".claude.json"

    def test_doctor_names_the_untrusted_checkout(self):
        self.init_project()
        path = self.claude_json(False)
        before = path.read_text()
        rc, out, _ = self.run_cli("doctor")
        self.assertIn(f"UNTRUSTED: Claude Code has not trusted {self.repo}", out)
        self.assertIn(f"run `claude` in {self.repo}", out)
        self.assertEqual(path.read_text(), before)  # read, never written
        self.claude_json(True)
        _, out, _ = self.run_cli("doctor")
        self.assertNotIn("UNTRUSTED", out)

    def test_doctor_names_a_check_not_on_path(self):
        self.init_project("--check", "true")
        toml = self.repo / ".bosun" / "project.toml"
        toml.write_text(toml.read_text().replace('checks = ["true"]', 'checks = ["true", "no-such-tool-556 --x"]'))
        self.assertIn("no-such-tool-556", toml.read_text())
        _, out, _ = self.run_cli("doctor")
        self.assertIn("warning: check `no-such-tool-556 --x` is not found on PATH", out)
        self.assertNotIn("check `true`", out)
        toml.write_text(toml.read_text() + 'away_checks = ["no-such-tool-1yo"]\n')
        _, out, _ = self.run_cli("doctor")
        self.assertIn("warning: check `no-such-tool-1yo` is not found on PATH", out)

    def test_open_and_start_warn_on_an_untrusted_checkout(self):
        self.init_project()
        self.claude_json(False)
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder")
        self.assertEqual(rc, 0)
        self.assertIn("has not trusted", err)
        rc, _, err = self.run_cli("coordinator", "start", "orchard")
        self.assertEqual(rc, 0)
        self.assertIn("has not trusted", err)


class ErrorTest(CliCase):
    def test_port_error_is_one_line(self):
        self.init_project()
        rc, out, err = self.run_cli("lane", "open", "orchard-nope", "--role", "builder")
        self.assertEqual((rc, out), (1, ""))
        self.assertEqual(err, "bosun: lane nope failed: no such issue: orchard-nope\n")

    def test_unknown_project_and_lane(self):
        rc, _, err = self.run_cli("lane", "open", "x-1", "--role", "builder", "--project", "nope")
        self.assertEqual(rc, 1)
        self.assertEqual(err.count("\n"), 1)
        self.assertIn("no project named 'nope'", err)
        self.init_project()
        rc, _, err = self.run_cli("lane", "send", "ghost", "hi")
        self.assertEqual((rc, err), (1, "bosun: no lane 'ghost' in orchard\n"))

    def test_missing_orchestrator_has_a_hint(self):
        self.init_project()
        cfg = self.tmp / "config" / "bosun" / "config.toml"
        cfg.write_text(MACHINE.format(path=TESTS / "clifake").replace('orchestrator = "headless-shared"\n', ""))
        with mock.patch.object(cli.shutil, "which", return_value=None):
            rc, _, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder")
        self.assertEqual(rc, 1)
        self.assertIn("no Orchestrator configured", err)
        self.assertIn("orchestrator =", err)
        self.assertNotIn("Traceback", err)

    def test_default_orchestrator_comes_from_registration(self):
        class Needs:
            @staticmethod
            def requires():
                return ["fake-orch-bin"]

        class Plain:  # declares nothing: never the default
            pass

        reg = cli.Registry()
        reg.add("Orchestrator", "aaa-plain", Plain)
        reg.add("Orchestrator", "zzz-needs", Needs)
        with mock.patch.object(cli.shutil, "which", return_value=None):
            self.assertEqual(cli.default_orchestrator(reg), "")
        with mock.patch.object(cli.shutil, "which", side_effect=lambda p: "/bin/x" if p == "fake-orch-bin" else None):
            self.assertEqual(cli.default_orchestrator(reg), "zzz-needs")

        class OptedOut(Needs):
            never_default = True

        reg.add("Orchestrator", "bbb-opted-out", OptedOut)  # earlier by name than zzz-needs
        with mock.patch.object(cli.shutil, "which", return_value="/bin/x"):
            self.assertEqual(cli.default_orchestrator(reg), "zzz-needs")

    def test_machine_default_is_the_adapter_usable_here(self):
        with mock.patch.object(cli.shutil, "which", return_value="/bin/x"):
            default = cli.machine_defaults()["orchestrator"]
        self.assertIn(default, cli.adapter_registry().names("Orchestrator"))
        self.assertNotEqual(default, "headless")
        with mock.patch.object(cli.shutil, "which", return_value=None):
            self.assertEqual(cli.machine_defaults()["orchestrator"], "")

    def test_an_unset_workspace_follows_what_the_orchestrator_declares(self):
        """Also for an orchestrator from a configured extension; a configured workspace wins."""
        (self.tmp / "bosun_picky.py").write_text(
            "class Picky:\n"
            "    @staticmethod\n"
            "    def workspaces():\n"
            "        return ['elsewhere', 'git-worktree']\n\n"
            "API = {'Orchestrator': 1}\n\n"
            "def register(registry):\n"
            "    registry.add('Orchestrator', 'picky', Picky)\n")
        path = self.tmp / "config" / "bosun" / "config.toml"
        machine = ('orchestrator = "picky"\n{}[extensions]\n'
                   f'picky = {{{{ module = "bosun_picky", path = "{self.tmp}" }}}}\n')
        path.write_text(machine.format(""))
        self.assertEqual(cli.load(self.repo).workspace, "elsewhere")
        path.write_text(machine.format('workspace = "git-worktree"\n'))
        self.assertEqual(cli.load(self.repo).workspace, "git-worktree")

    def test_internal_error_is_one_line_unless_debug(self):
        with mock.patch.object(cli.core, "read_projects", side_effect=RuntimeError("boom")):
            rc, _, err = self.run_cli("project", "list")
            self.assertEqual((rc, err.count("\n")), (1, 1))
            self.assertIn("internal error: RuntimeError: boom", err)
            os.environ["BOSUN_DEBUG"] = "1"
            rc, _, err = self.run_cli("project", "list")
            self.assertIn("Traceback", err)

    def test_status_survives_a_broken_tracker(self):
        self.init_project()
        with mock.patch.object(bosun_clifake.FakeTracker, "ready", side_effect=cli.PortError("bd broke")):
            rc, out, err = self.run_cli("status", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["projects"][0]["ready_count"], 0)
        self.assertEqual(json.loads(out)["projects"][0]["ready"], [])
        self.assertIn("bd broke", err)


class MachineLaneCapTest(CliCase):
    def setUp(self):
        super().setUp()
        self.init_project()
        self.plum = seed_repo(self.tmp, "plum", set_head=True)
        self.ok("project", "init", "--key", "PLM", cwd=self.plum)
        git("add", ".", cwd=self.plum)
        git("commit", "-q", "-m", "bosun", cwd=self.plum)
        git("push", "-q", cwd=self.plum)

    def test_lane_open_defers_past_the_machine_cap_across_projects(self):
        path = self.tmp / "config" / "bosun" / "config.toml"
        path.write_text(path.read_text().replace('hooks = ["ledger"]', 'hooks = ["ledger"]\nmax_lanes = 2'))
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--project", "orchard")
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder", "--project", "plum")
        rc, out, err = self.run_cli("lane", "open", "orchard-abc.3", "--role", "builder", "--project", "plum")
        self.assertEqual((rc, out), (3, ""))
        self.assertEqual(err, "bosun: lane abc-3 deferred: 2 lanes active across 2 projects "
                             "(machine cap 2) (retry after 300s)\n")
        self.assertEqual(len(bosun_clifake.ORCH.list()), 2)
        self.assertEqual(bosun_clifake.FakeTracker.issues["orchard-abc.3"].status, "open")

    def test_a_profile_caps_lanes_across_projects_and_status_names_it(self):
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--project", "orchard")
        self.assertEqual(self.status()["machine_lanes"], {"used": 1, "cap": None, "profile": None})
        self.assertNotIn("machine lanes", self.ok("status"))
        (self.tmp / "config" / "bosun" / "machine.toml").write_text("[profiles.gaming]\nlanes_max_machine = 1\n")
        rc, out, err = self.run_cli("lane", "open", "orchard-abc.2", "--role", "builder", "--project", "plum")
        self.assertEqual((rc, out), (3, ""))
        self.assertIn("profile gaming: 1 lane at most on this machine (1 active across 2 projects)", err)
        self.assertEqual(self.status()["machine_lanes"], {"used": 1, "cap": 1, "profile": "gaming"})
        self.assertTrue(self.ok("status").startswith("machine lanes: 1/1 (profile gaming)\n"))

    def test_project_cannot_override_machine_cap_with_gate_options(self):
        path = self.tmp / "config" / "bosun" / "config.toml"
        path.write_text(path.read_text().replace('hooks = ["ledger"]', 'hooks = ["ledger"]\nmax_lanes = 1'))
        toml = self.repo / ".bosun" / "project.toml"
        toml.write_text(toml.read_text() + '[gate.lane-cap]\nmax_lanes = 999\nprojects = []\n')
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "override cap", cwd=self.repo)
        git("push", "-q", cwd=self.repo)
        rc, out, err = self.run_cli("lane", "open", "orchard-abc.1", "--role", "builder", "--project", "orchard")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("max_lanes, projects cannot be set as gate options", err)
        self.assertEqual(bosun_clifake.ORCH.list(), [])

    def test_machine_cap_survives_project_removing_lane_cap_gate(self):
        path = self.tmp / "config" / "bosun" / "config.toml"
        path.write_text(path.read_text().replace('hooks = ["ledger"]', 'hooks = ["ledger"]\nmax_lanes = 1'))
        toml = self.repo / ".bosun" / "project.toml"
        toml.write_text(toml.read_text() + 'gates = ["-lane-cap"]\n')
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "remove lane-cap", cwd=self.repo)
        git("push", "-q", cwd=self.repo)
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--project", "orchard")
        rc, out, err = self.run_cli("lane", "open", "orchard-abc.2", "--role", "builder", "--project", "orchard")
        self.assertEqual((rc, out), (3, ""))
        self.assertEqual(err, "bosun: lane abc-2 deferred: 1 lane active across 2 projects "
                             "(machine cap 1) (retry after 300s)\n")


class PerProjectOrchestratorTest(CliCase):
    """A project's .bosun/project.toml may choose its own orchestrator: orchard runs on the machine's
    (headless-shared, ORCH), plum on headless-other (ORCH2). Both fakes number terminals from h1, so an
    address alone never tells two lanes apart."""

    def setUp(self):
        super().setUp()
        self.init_project()
        self.plum = seed_repo(self.tmp, "plum", set_head=True)
        self.ok("project", "init", "--key", "PLM", cwd=self.plum)
        self.set_orchestrator(self.plum, "headless-other")

    def set_orchestrator(self, repo, name):
        toml = repo / ".bosun" / "project.toml"
        lines = [l for l in toml.read_text().splitlines() if not l.startswith("orchestrator =")]
        toml.write_text((f'orchestrator = "{name}"\n' if name else "") + "\n".join(lines) + "\n")
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "orchestrator", cwd=repo)
        git("push", "-q", cwd=repo)

    def lane(self, project, lane_id):
        return cli.StateStore().read_lane(project, lane_id)

    def open_both(self):
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--project", "orchard")
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder", "--project", "plum")
        (h1,), (h2,) = ([s.handle for s in o.list()] for o in (bosun_clifake.ORCH, bosun_clifake.ORCH2))
        return h1, h2

    def test_each_project_opens_lanes_on_its_own_orchestrator(self):
        self.assertEqual(cli.load(self.plum).orchestrator, "headless-other")
        self.assertEqual(cli.load(self.repo).orchestrator, "headless-shared")
        h1, h2 = self.open_both()
        self.assertEqual((h1.lane_id, h2.lane_id), ("abc-1", "abc-2"))
        self.assertEqual(h1.address, h2.address)  # the same address, on two orchestrators
        self.assertEqual((self.lane("orchard", "abc-1").orchestrator, self.lane("plum", "abc-2").orchestrator),
                         ("headless-shared", "headless-other"))
        self.assertEqual(self.lane("plum", "abc-2").workspace_provider, "git-worktree")

        bosun_clifake.ORCH2.set_status(h2, AgentStatus.BLOCKED)
        rows = {r["lane_id"]: r["status"] for r in json.loads(self.ok("lane", "list", "--json", cwd=self.tmp))}
        self.assertEqual(rows, {"abc-1": "working", "abc-2": "blocked"})
        lanes = {l["lane_id"]: l["status"] for p in self.status()["projects"] for l in p["lanes"]}
        self.assertEqual(lanes, {"abc-1": "working", "abc-2": "blocked"})

        self.ok("lane", "send", "abc-2", "to plum", "--project", "plum", "--wait", "0")
        self.ok("lane", "send", "abc-1", "to orchard", "--project", "orchard", "--wait", "0")
        self.assertEqual((bosun_clifake.ORCH.sent(h1), bosun_clifake.ORCH2.sent(h2)), (["to orchard"], ["to plum"]))

        self.ok("lane", "close", "abc-2", "--outcome", "abandoned", "--project", "plum")
        self.assertEqual(bosun_clifake.ORCH2.list()[0].status, AgentStatus.EXITED)
        self.assertEqual(bosun_clifake.ORCH.list()[0].status, AgentStatus.WORKING)

    def test_wait_takes_events_from_every_orchestrator_in_use(self):
        self.open_both()
        wait = lambda: self.run_cli("lane", "wait", "--timeout", "0", cwd=self.tmp)[:2]  # noqa: E731
        self.assertEqual(wait(), (2, ""))
        bosun_clifake.ORCH2.emit("lane.asked", "abc-2")
        self.assertTrue(wait()[1].startswith("lane.asked abc-2 plum"))
        bosun_clifake.ORCH.emit("lane.asked", "abc-1")
        self.assertTrue(wait()[1].startswith("lane.asked abc-1 orchard"))
        # An event names the lane only by id: one from the orchestrator a lane does not run on is not its.
        bosun_clifake.ORCH.emit("lane.asked", "abc-2")
        self.assertEqual(wait(), (2, ""))
        bosun_clifake.ORCH2.emit("lane.asked", "abc-2")
        bosun_clifake.ORCH.emit("lane.asked", "abc-1")
        got = {wait()[1].split()[1], wait()[1].split()[1]}
        self.assertEqual(got, {"abc-1", "abc-2"})
        bosun_clifake.ORCH2.emit("lane.asked", "abc-2")
        out = self.ok("lane", "wait", "--timeout", "0", "--project", "plum")
        self.assertTrue(out.startswith("lane.asked abc-2 plum"), out)

    def test_a_changed_setting_never_strands_an_open_lane(self):
        h1, _ = self.open_both()
        self.set_orchestrator(self.repo, "headless-other")  # orchard moves; its open lane stays where it is
        self.ok("lane", "send", "abc-1", "still there", "--project", "orchard", "--wait", "0")
        self.assertEqual(bosun_clifake.ORCH.sent(h1), ["still there"])
        rows = {r["lane_id"]: r["status"] for r in json.loads(self.ok("lane", "list", "--json", cwd=self.tmp))}
        self.assertEqual(rows["abc-1"], "working")
        bosun_clifake.ORCH.emit("lane.asked", "abc-1")
        self.assertTrue(self.ok("lane", "wait", "--timeout", "0", cwd=self.tmp).startswith("lane.asked abc-1"))
        self.ok("lane", "close", "abc-1", "--outcome", "abandoned", "--project", "orchard")
        self.assertEqual(bosun_clifake.ORCH.list()[0].status, AgentStatus.EXITED)
        self.ok("lane", "open", "orchard-abc.3", "--role", "builder", "--project", "orchard")
        self.assertEqual(self.lane("orchard", "abc-3").orchestrator, "headless-other")
        self.assertEqual(len(bosun_clifake.ORCH2.list()), 2)

    def test_a_record_from_before_means_the_machines_orchestrator(self):
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder", "--project", "plum")
        store = cli.StateStore()
        store.update_lane("plum", "abc-2", lambda r: dataclasses.replace(r, orchestrator="", workspace_provider=""))
        # As bosun before this change recorded it: on the machine's orchestrator, where this fake has no lane.
        rc, _, err = self.run_cli("lane", "send", "abc-2", "hi", "--project", "plum", "--wait", "0")
        self.assertNotEqual(rc, 0)
        self.assertIn("headless: no lane at address", err)
        self.assertEqual(bosun_clifake.ORCH2.sent(bosun_clifake.ORCH2.list()[0].handle), [])

    def test_the_coordinator_runs_on_its_projects_orchestrator(self):
        self.ok("coordinator", "start", "plum")
        self.assertEqual((len(bosun_clifake.ORCH.list()), len(bosun_clifake.ORCH2.list())), (0, 1))
        handle = bosun_clifake.ORCH2.list()[0].handle
        self.ok("coordinator", "send", "plum", "hello", "--wait", "0")
        self.assertEqual(bosun_clifake.ORCH2.sent(handle), ["hello"])
        coords = {p["name"]: p["coordinator"] for p in self.status()["projects"]}
        self.assertEqual(coords["plum"]["status"], "working")
        self.set_orchestrator(self.plum, "")  # back to the machine's: the coordinator stays where it started
        self.ok("coordinator", "stop", "plum")
        self.assertEqual(bosun_clifake.ORCH2.list()[0].status, AgentStatus.EXITED)

    def test_the_forgetful_fake_loses_an_exit_between_two_waits(self):
        """Why a project never mixes orchestrators: a wait outside the adapter's own kind of terminal starts
        afresh each time, and an exit it did not watch is no event."""
        self.set_orchestrator(self.plum, "forgetful-b")
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder", "--project", "plum")
        base = bosun_clifake.FORGETFUL["forgetful-b"]
        base.set_status(base.list()[0].handle, AgentStatus.BLOCKED)
        self.assertTrue(self.ok("lane", "wait", "--timeout", "0", "--project", "plum").startswith("lane.asked abc-2"))
        base.set_status(base.list()[0].handle, AgentStatus.EXITED)  # while no wait runs
        self.assertEqual(self.run_cli("lane", "wait", "--timeout", "0", "--project", "plum")[:2], (2, ""))

    def test_lane_open_refuses_while_the_coordinator_runs_on_another_orchestrator(self):
        self.set_orchestrator(self.plum, "forgetful-a")
        self.ok("coordinator", "start", "plum")
        self.set_orchestrator(self.plum, "forgetful-b")
        rc, _, err = self.run_cli("lane", "open", "orchard-abc.2", "--role", "builder", "--project", "plum")
        self.assertEqual(rc, 1)
        self.assertIn("plum's coordinator runs on orchestrator forgetful-a, the project is now on forgetful-b", err)
        self.assertIn("bosun coordinator stop plum", err)
        self.assertEqual(bosun_clifake.FORGETFUL["forgetful-b"].list(), [])  # nothing started
        self.assertEqual(bosun_clifake.FakeTracker.issues["orchard-abc.2"].status, "open")
        self.ok("coordinator", "stop", "plum")
        self.ok("coordinator", "start", "plum")  # now on forgetful-b, with the lanes it opens
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder", "--project", "plum")
        self.assertEqual(self.lane("plum", "abc-2").orchestrator, "forgetful-b")

    def test_coordinator_start_refuses_while_lanes_run_on_another_orchestrator(self):
        self.set_orchestrator(self.plum, "forgetful-a")
        self.ok("lane", "open", "orchard-abc.2", "--role", "builder", "--project", "plum")
        self.set_orchestrator(self.plum, "forgetful-b")
        rc, _, err = self.run_cli("coordinator", "start", "plum")
        self.assertEqual(rc, 1)
        self.assertIn("plum is on orchestrator forgetful-b, but open lanes run on another (abc-2)", err)
        self.assertEqual(bosun_clifake.FORGETFUL["forgetful-b"].list(), [])
        self.assertIsNone(cli.StateStore().get_coordinator("plum"))
        self.ok("lane", "close", "abc-2", "--outcome", "abandoned", "--project", "plum")
        self.ok("coordinator", "start", "plum")
        self.assertEqual(len(bosun_clifake.FORGETFUL["forgetful-b"].list()), 1)

    def test_wait_goes_on_when_one_orchestrator_fails(self):
        self.open_both()
        broken = mock.patch.object(bosun_clifake.ORCH2, "next_event", side_effect=cli.PortError("app closed"))
        with broken:
            bosun_clifake.ORCH.emit("lane.asked", "abc-1")
            rc, out, err = self.run_cli("lane", "wait", "--timeout", "0", cwd=self.tmp)
            self.assertEqual(rc, 0)
            self.assertTrue(out.startswith("lane.asked abc-1 orchard"), out)
            rc, out, err = self.run_cli("lane", "wait", "--timeout", "0", cwd=self.tmp)
            self.assertEqual(rc, 2)  # nothing on the healthy one: a timeout, not a failure
            self.assertEqual(err.count("orchestrator headless-other: app closed; waiting on the others"), 1)
            with mock.patch.object(bosun_clifake.ORCH, "next_event", side_effect=cli.ConfigError("gone too")):
                rc, _, err = self.run_cli("lane", "wait", "--timeout", "0", cwd=self.tmp)
            self.assertEqual(rc, 1)  # every one failed, one for good: at once
            self.assertIn("gone too", err)

    class Clock:  # a clock `lane wait` sleeps on without waiting (bosun-e4l)
        def __init__(self):
            self.now = 1000.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    def wait_on_orchard(self, *extra, clock=None):
        with mock.patch.object(wait_module, "time", clock or self.Clock()):
            return self.run_cli("lane", "wait", "--project", "orchard", *extra, cwd=self.tmp)

    def test_wait_retries_a_brief_orchestrator_error(self):
        self.open_both()
        bosun_clifake.ORCH.emit("lane.asked", "abc-1")
        real = bosun_clifake.ORCH.next_event
        calls = []

        def flaky(timeout=0.0):
            calls.append(timeout)
            if len(calls) == 1:
                raise cli.PortError("listing failed")
            return real(timeout=timeout)

        with mock.patch.object(bosun_clifake.ORCH, "next_event", side_effect=flaky):
            rc, out, err = self.wait_on_orchard()
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.startswith("lane.asked abc-1 orchard"), out)
        self.assertEqual(err.count("listing failed; retrying for up to 60 s"), 1)
        self.assertNotIn("the others", err)

    def test_wait_fails_with_the_error_once_every_round_failed_past_the_grace_period(self):
        self.open_both()
        clock = self.Clock()
        with mock.patch.object(bosun_clifake.ORCH, "next_event", side_effect=cli.PortError("still down")):
            rc, out, err = self.wait_on_orchard(clock=clock)
        self.assertEqual(rc, 1)
        self.assertIn("still down", err)
        self.assertGreater(clock.now - 1000.0, wait_module.FAIL_GRACE)
        self.assertEqual(err.count("retrying for up to 60 s"), 1)  # once for the streak

    def test_wait_an_answer_ends_the_failure_streak(self):
        self.open_both()
        clock = self.Clock()
        answers = iter([cli.PortError("x")] * 20 + [None] * 5 + [cli.PortError("y")] * 20 + [cli.PortError("z")] * 40)

        def next_event(timeout=0.0):
            a = next(answers)
            if isinstance(a, Exception):
                raise a
            return a

        # 20 failing slices (40 s), 5 answering ones, then 20 more (40 s): neither streak passes 60 s.
        with mock.patch.object(bosun_clifake.ORCH, "next_event", side_effect=next_event):
            rc, out, err = self.wait_on_orchard("--timeout", "150", clock=clock)
        self.assertEqual(rc, 1)  # the third streak is the one that finally passes the grace period
        self.assertIn("z", err)
        self.assertGreater(clock.now - 1000.0, 40 + 10 + 60)  # the first two streaks did not count

    def test_wait_does_not_retry_an_orchestrator_that_cannot_be_used(self):
        self.open_both()
        for error in (cli.ConfigError("bad setting"), cli.ApiMismatch("old port")):
            clock = self.Clock()
            with mock.patch.object(bosun_clifake.ORCH, "next_event", side_effect=error):
                rc, _, err = self.wait_on_orchard(clock=clock)
            self.assertEqual(rc, 1)
            self.assertEqual(clock.now, 1000.0)  # at once

    def test_wait_timeout_during_a_failure_streak_is_a_timeout(self):
        self.open_both()
        with mock.patch.object(bosun_clifake.ORCH, "next_event", side_effect=cli.PortError("down")):
            rc, _, err = self.wait_on_orchard("--timeout", "10")
        self.assertEqual(rc, 2)
        self.assertIn("timeout", err)

    def test_doctor_lists_machines_and_a_warning_machine_leaves_the_exit_code(self):
        config = self.tmp / "config" / "bosun" / "config.toml"
        base_rc, base_out, _ = self.run_cli("doctor")
        self.assertNotIn("machines to place lanes on", base_out)  # headless-shared has no machines()
        config.write_text('machine = "hub"\n' + config.read_text().replace("headless-shared", "headless-machines"))
        rc, out, _ = self.run_cli("doctor")
        self.assertIn("machines to place lanes on: desk, box\n", out)
        self.assertIn("  desk: answers; accepts lanes from hub", out)
        self.assertIn("  box: answers; warning: it does not accept lanes from hub", out)
        self.assertEqual(rc, base_rc)  # a machine warning never fails doctor

    def test_doctor_shows_each_projects_orchestrator_and_checks_its_programs(self):
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertIn("orchestrator: headless-other   workspace: git-worktree   (the project's own)", out)
        self.assertIn("orchestrator: headless-shared   workspace: git-worktree\n", out)
        self.assertIn("MISSING", next(l for l in out.splitlines() if l.split()[:1] == ["otherorch-bin"]))
        (self.fakebin / "otherorch-bin").write_text("#!/bin/sh\n")
        (self.fakebin / "otherorch-bin").chmod(0o755)
        _, out, _ = self.run_cli("doctor")
        self.assertIn(str(self.fakebin / "otherorch-bin"), out)
        self.set_orchestrator(self.plum, "nosuch")
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertIn("config error: no Orchestrator named 'nosuch'", out)


class HelpersTest(unittest.TestCase):
    def test_parse_result(self):
        text = "## Result\nstatus: blocked\nlane: x\n\nWhy: prose\n## Notes\nkey: no\n"
        self.assertEqual(reports.parse_result(text), {"status": "blocked", "lane": "x"})
        self.assertEqual(reports.parse_result("no headings"), {})

    def test_optional_takes_one_string_as_one_item(self):
        class H:
            def requires(self):
                return "opencode"

            def skill_dirs(self):
                return ("a", "b")

        self.assertEqual(cli.optional(H(), "requires"), ["opencode"])
        self.assertEqual(cli.optional(H(), "skill_dirs"), ["a", "b"])
        self.assertEqual(cli.optional(object(), "requires"), [])

    def test_derive_lane_id(self):
        self.assertEqual(cli.derive_lane_id("bosun-hka.3", "BSN", "builder", set()), "hka-3")
        self.assertEqual(cli.derive_lane_id("BSN-3", "BSN", "builder", set()), "bsn-3")
        self.assertEqual(cli.derive_lane_id("bosun-556", "BSN", "builder", set()), "bosun-556")
        self.assertEqual(cli.derive_lane_id("bosun-556", "BSN", "builder", {"bosun-556"}), "bosun-556-2")
        self.assertEqual(cli.derive_lane_id("bosun-556", "BSN", "reviewer", {"bosun-556"}), "bosun-556-r1")
        self.assertEqual(cli.derive_lane_id("bosun-5a", "BSN", "builder", set()), "5a")
        self.assertEqual(cli.derive_lane_id("42", "ORC", "builder", set()), "orc-42")
        self.assertEqual(cli.derive_lane_id("bosun-hka.3", "BSN", "builder", {"hka-3"}), "hka-3-2")
        self.assertEqual(cli.derive_lane_id("bosun-hka.3", "BSN", "reviewer", {"hka-3", "hka-3-r1"}), "hka-3-r2")

    def test_pr_mapping(self):
        self.assertEqual(cli.pr_of({"number": 3, "state": "OPEN", "isDraft": True, "statusCheckRollup": []}),
                         {"number": 3, "state": "draft", "checks": "none", "url": None})
        self.assertEqual(cli.pr_of({"number": 3, "state": "OPEN", "url": "https://x.test/pull/3"})["url"],
                         "https://x.test/pull/3")
        self.assertEqual(cli.with_url({"number": 3, "state": "open", "checks": "none"})["url"], None)
        self.assertEqual(cli.checks_of([{"status": "COMPLETED", "conclusion": "FAILURE"}]), "failing")
        self.assertEqual(cli.checks_of([{"state": "SUCCESS"}]), "passing")
        self.assertEqual(cli.pr_of({"number": 3, "state": "MERGED"})["state"], "merged")

    def test_lane_config_and_orchestrators_keep_the_lanes_environment(self):
        from bosun.config import Config
        from bosun.model import LaneRequest
        from bosun.state import LaneRecord, StateStore

        rec = LaneRecord(LaneRequest("demo", "i", "builder", "standard", "L1"),
                         orchestrator="orca", workspace_provider="orca-worktree", environment="box")
        # A lane stays on the server that issued its terminal handles, even after the setting changes.
        cfg = Config(orchestrator="orca", workspace="orca-worktree", environment="other")
        self.assertEqual(cli.lane_config(cfg, rec).environment, "box")

        orchs = cli.Orchestrators(StateStore(tempfile.mkdtemp(prefix="bosun-env-")))
        self.assertEqual(orchs.environment_of(rec), "box")
        old = LaneRecord(LaneRequest("demo", "i", "builder", "standard", "L2"))
        self.assertEqual(orchs.environment_of(old), "")  # a record from before it: the adapter's default


if __name__ == "__main__":
    unittest.main()
