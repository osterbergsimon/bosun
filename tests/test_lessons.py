"""bosun lessons search|read|add: each project's own store, through the Lessons port, with the basic-memory
extension behind it. The real basic-memory CLI never runs here: a stub `uvx` on PATH keeps notes in a
folder per Basic Memory project and logs every call."""

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
EXT = TESTS.parent / "extensions" / "basic-memory"
sys.path.insert(0, str(TESTS.parent / "src"))
sys.path.insert(0, str(EXT))
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(TESTS / "clifake"))

import bosun_basic_memory  # noqa: E402
import bosun_clifake  # noqa: E402
from bosun.config import ConfigError, load_config  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.lessons import (ABSOLUTE_PATH, HOME_PATH, HOST, KEY_BLOCK, PRIVATE_IP, PROJECT_NAME, TOKEN,  # noqa: E402
                           private_data, shared_data)
from bosun.model import Lesson  # noqa: E402
from bosun.ports import API, Lessons  # noqa: E402
from bosun.registry import Registry  # noqa: E402
from test_cli import CliCase, git  # noqa: E402

FAKE_UVX = r'''#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path
root = Path(os.environ["FAKE_BM"])
args = sys.argv[1:]
with open(root / "calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": args, "mcp_project": os.environ.get("BASIC_MEMORY_MCP_PROJECT"),
                        "overwrite": os.environ.get("BASIC_MEMORY_WRITE_NOTE_OVERWRITE_DEFAULT")}) + "\n")
assert args[:2] == ["basic-memory@1.0.0", "tool"], args
verb, rest = args[2], args[3:]
cut = rest.index("--")
opts, pos = {}, rest[cut + 1:]
for x in rest[:cut]:
    k, _, v = x.partition("=")
    opts.setdefault(k, []).append(v)
project = opts["--project"][0]
store = root / "projects" / project
def fail(kind, msg):
    print("Error: " + json.dumps({"error": kind, "message": msg}), file=sys.stderr)
    sys.exit(1)
def slug(t):
    return re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-")
def route(path):
    # `search --path` and `read` take a first part that names any project as the project, as 1.0.0 does;
    # `write --directory` is a folder name only.
    first, _, rest = path.partition("/")
    if first != project and not (root / "projects" / first).is_dir():
        return path
    if first != project:
        fail("INVALID_ARGUMENTS", f"path names project {first!r} but project {project!r} was passed")
    return rest
def shown(n):
    # `read` and `search` put the project before file_path; `write` does not.
    return {**n, "file_path": f"{project.lower()}/{n['file_path']}"}
if verb == "write":
    folder, title = opts["--directory"][0], opts["--title"][0]
    f = store / folder / (slug(title) + ".json")
    if f.exists():
        fail("ALREADY_EXISTS", "A note already exists. Nothing was written.")
    f.parent.mkdir(parents=True, exist_ok=True)
    n = {"title": title, "permalink": f"{project}/{folder}/{slug(title)}", "file_path": f"{folder}/{title}.md",
         "content": sys.stdin.read()}
    f.write_text(json.dumps(n))
    print(json.dumps({"action": "created", "title": title, "permalink": n["permalink"], "file_path": n["file_path"]}))
elif verb == "read":
    path = route(pos[0])
    first, _, rest = path.partition("/")
    f = store / (path + ".json")
    if not f.is_file() and first == project:
        f = store / (rest + ".json")  # no such path: the path is also a permalink, of a note elsewhere
    if not f.is_file():
        if first != project and (root / "projects" / first).is_dir():
            print("Error: Qualified project references must use /knowledge/links/resolve", file=sys.stderr)
            sys.exit(1)
        fail("NOT_FOUND", f"No note matches {pos[0]!r} in project {project!r}.")
    n = shown(json.loads(f.read_text()))
    print(json.dumps({**n, "content": "---\ntitle: " + n["title"] + "\ntype: lesson\n---\n\n" + n["content"]}))
elif verb == "search":
    folder = store / route(opts["--path"][0])
    words = pos[0].lower().split()
    hits = [shown(n) for n in (json.loads(f.read_text()) for f in sorted(folder.glob("*.json")) if folder.is_dir())
            if any(w in (n["title"] + " " + n["content"]).lower() for w in words)]
    print(json.dumps({"results": hits[:int(opts["--page-size"][0])]}))
else:
    fail("UNKNOWN", verb)
'''


class FakeBM:
    """The stub `uvx` in `bindir`, keeping its notes and call log under `root`."""

    def __init__(self, root: Path, bindir: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        (bindir / "uvx").write_text(FAKE_UVX)
        (bindir / "uvx").chmod(0o755)
        os.environ["FAKE_BM"] = str(root)

    def calls(self, verb=None):
        log = self.root / "calls.jsonl"
        calls = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
        return [c for c in calls if verb is None or c["argv"][2] == verb]

    def notes(self, project):
        folder = self.root / "projects" / project / "lessons"
        return sorted(f.stem for f in folder.glob("*.json")) if folder.is_dir() else []


class LessonsCliCase(CliCase):
    def setUp(self):
        super().setUp()
        cfg = self.tmp / "config" / "bosun" / "config.toml"
        cfg.write_text(cfg.read_text() + f'basic-memory = {{ module = "bosun_basic_memory", path = "{EXT}" }}\n')
        self.bm = FakeBM(self.tmp / "bm", self.fakebin)
        self.init_project()

    def set_lessons(self, repo, value):
        toml = repo / ".bosun" / "project.toml"
        toml.write_text(toml.read_text() + f'lessons = "{value}"\n')
        git("commit", "-q", "-am", "lessons", cwd=repo)
        git("push", "-q", cwd=repo)

    def set_shared(self, value):
        path = self.tmp / "config" / "bosun" / "config.toml"
        text = "\n".join(l for l in path.read_text().splitlines() if not l.startswith("shared_lessons"))
        path.write_text(text.replace("[extensions]", f'shared_lessons = "{value}"\n[extensions]'))

    def without_lessons(self, repo):
        toml = repo / ".bosun" / "project.toml"
        toml.write_text("\n".join(l for l in toml.read_text().splitlines()
                                  if not l.startswith("lessons =")) + "\n")

    def second_project(self, name="demo"):
        origin = self.tmp / f"{name}.git"
        git("init", "-q", "--bare", "-b", "main", str(origin), cwd=self.tmp)
        repo = self.tmp / name
        git("clone", "-q", str(origin), str(repo), cwd=self.tmp)
        git("checkout", "-q", "-b", "main", cwd=repo)
        (repo / "README.md").write_text(f"{name}\n")
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "init", cwd=repo)
        git("push", "-q", "-u", "origin", "main", cwd=repo)
        self.ok("project", "init", "--key", "DEM", cwd=repo)
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "bosun", cwd=repo)
        git("push", "-q", cwd=repo)
        return repo

    def add(self, title, body, cwd=None):
        return self.run_cli("lessons", "add", "--title", title, body, cwd=cwd)

    def add_shared(self, title, body, cwd=None):
        return self.run_cli("lessons", "add", "--shared", "--title", title, body, cwd=cwd)


class LessonsOffTest(LessonsCliCase):
    def test_every_command_says_lessons_are_off_when_unset(self):
        for argv in (("lessons", "search", "csv"), ("lessons", "read", "some-note"),
                     ("lessons", "add", "--title", "A lesson", "Pin the parser.")):
            rc, out, err = self.run_cli(*argv)
            self.assertEqual(rc, 1, argv)
            self.assertIn("lessons are off for orchard", err)
            self.assertEqual(out, "")
        self.assertEqual(self.bm.calls(), [])

    def test_a_machine_wide_store_is_refused(self):
        machine = self.tmp / "machine.toml"
        machine.write_text('lessons = "basic-memory:shared"\n')
        with self.assertRaisesRegex(ConfigError, "lessons is set per project"):
            load_config(machine_path=machine)
        machine.write_text('lessons = ""\n')  # empty: nothing set, as before
        self.assertEqual(load_config(machine_path=machine).lessons, "")

    def test_doctor_reports_two_projects_naming_the_same_store(self):
        demo = self.second_project()
        self.set_lessons(demo, "basic-memory:shared")
        self.set_lessons(self.repo, "basic-memory:shared")
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertRegex(out, r"(?m)^  orchard: .*\n    lessons: basic-memory:shared\n"
                              r"    lessons error: demo names the same store; each project needs its own$")

    def test_doctor_shows_each_projects_store_or_off(self):
        demo = self.second_project()
        self.set_lessons(demo, "basic-memory:demo-lessons")
        _, out, _ = self.run_cli("doctor")
        self.assertRegex(out, r"(?m)^  demo: .*\n    lessons: basic-memory:demo-lessons$")
        self.assertRegex(out, r"(?m)^  orchard: .*\n    lessons: off$")


class LessonsStoreTest(LessonsCliCase):
    def setUp(self):
        super().setUp()
        self.set_lessons(self.repo, "basic-memory:orchard-lessons")

    def test_add_search_and_read_reach_the_configured_store(self):
        out = self.ok("lessons", "add", "--title", "CSV import needs the streaming parser",
                      "Large CSV files run out of memory with the default parser.\n\nUse the streaming one.")
        self.assertEqual(out.strip(), "csv-import-needs-the-streaming-parser")
        self.assertEqual(self.bm.notes("orchard-lessons"), ["csv-import-needs-the-streaming-parser"])
        (write,) = self.bm.calls("write")
        self.assertIn("--project=orchard-lessons", write["argv"])
        self.assertIn("--directory=lessons", write["argv"])
        self.assertEqual((write["mcp_project"], write["overwrite"]), ("orchard-lessons", "false"))

        out = self.ok("lessons", "search", "csv", "memory")
        self.assertEqual(out.splitlines(), [
            "csv-import-needs-the-streaming-parser  CSV import needs the streaming parser",
            "    Large CSV files run out of memory with the default parser."])
        (search,) = self.bm.calls("search")
        self.assertIn("--path=orchard-lessons/lessons", search["argv"])
        self.assertIn("--page-size=5", search["argv"])
        self.assertEqual(search["argv"][-1], "csv memory")

        out = self.ok("lessons", "read", "csv-import-needs-the-streaming-parser")
        self.assertEqual(out, "# CSV import needs the streaming parser\n\nLarge CSV files run out of memory with "
                              "the default parser.\n\nUse the streaming one.\n")
        self.assertIn("no lessons in orchard match", self.ok("lessons", "search", "zebra"))
        rc, _, err = self.run_cli("lessons", "read", "no-such-note")
        self.assertEqual(rc, 1)
        self.assertIn("no lesson 'no-such-note' in orchard's lessons store", err)

    def test_a_basic_memory_project_named_like_the_folder_takes_nothing(self):
        (self.bm.root / "projects" / "lessons").mkdir(parents=True)
        self.ok("lessons", "add", "--title", "Pin the parser", "The new parser drops rows.")
        self.assertEqual(self.bm.notes("orchard-lessons"), ["pin-the-parser"])
        self.assertEqual(self.bm.notes("lessons"), [])
        self.assertIn("pin-the-parser  Pin the parser", self.ok("lessons", "search", "parser"))
        self.assertIn("The new parser drops rows.", self.ok("lessons", "read", "pin-the-parser"))
        rc, _, err = self.run_cli("lessons", "read", "no-such-note")
        self.assertEqual(rc, 1)
        self.assertIn("no lesson 'no-such-note' in orchard's lessons store", err)

    def test_a_store_in_a_project_named_like_the_folder_searches_only_the_folder(self):
        store = bosun_basic_memory.BasicMemoryLessons("lessons")
        lesson_id = store.record(Lesson("Pin the parser", "The new parser drops rows.", id=""))
        self.assertEqual([x.id for x in store.search("parser")], [lesson_id])
        self.assertEqual(store.read(lesson_id).body, "The new parser drops rows.")
        (self.bm.root / "projects" / "lessons" / "root-note.json").write_text(json.dumps(
            {"title": "Root note", "permalink": "lessons/root-note", "file_path": "Root note.md", "content": "x"}))
        self.assertIsNone(store.read("root-note"))

    def test_add_reads_the_body_from_stdin_and_refuses_a_taken_title(self):
        with mock.patch("sys.stdin", new=_Stdin("Retry the fetch once.\n")):
            self.ok("lessons", "add", "--title", "Flaky fetch")
        self.assertIn("Retry the fetch once.", self.ok("lessons", "read", "flaky-fetch"))
        rc, _, err = self.add("Flaky fetch", "Another body.")
        self.assertEqual(rc, 1)
        self.assertIn("a lesson titled 'Flaky fetch' exists; nothing was written", err)
        rc, _, err = self.add("two\nlines", "body")
        self.assertEqual(rc, 1)
        self.assertIn("--title is one line", err)

    def test_two_projects_have_two_stores_that_never_mix(self):
        demo = self.second_project()
        self.set_lessons(demo, "basic-memory:demo-lessons")
        self.ok("lessons", "add", "--title", "Orchard parser", "Use the streaming parser.")
        self.ok("lessons", "add", "--title", "Demo deploys", "Deploy after the parser check.", cwd=demo)
        self.assertEqual(self.bm.notes("orchard-lessons"), ["orchard-parser"])
        self.assertEqual(self.bm.notes("demo-lessons"), ["demo-deploys"])

        self.assertEqual(self.ok("lessons", "search", "parser").splitlines()[0], "orchard-parser  Orchard parser")
        self.assertNotIn("demo-deploys", self.ok("lessons", "search", "parser"))
        self.assertNotIn("orchard-parser", self.ok("lessons", "search", "parser", cwd=demo))
        self.assertEqual(self.run_cli("lessons", "read", "orchard-parser", cwd=demo)[0], 1)
        # a store is addressed by its project: --project reaches that project's own
        self.assertIn("demo-deploys", self.ok("lessons", "search", "parser", "--project", "demo"))
        for call in self.bm.calls():
            project = next(a for a in call["argv"] if a.startswith("--project="))[len("--project="):]
            self.assertEqual(call["mcp_project"], project)

    def test_add_cannot_reach_another_projects_store(self):
        demo = self.second_project()
        self.set_lessons(demo, "basic-memory:demo-lessons")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
            self.run_cli("lessons", "add", "--title", "Into demo", "From orchard.", "--project", "demo")
        self.assertEqual(e.exception.code, 2)  # usage: add has no --project
        self.assertEqual((self.bm.notes("demo-lessons"), self.bm.calls("write")), ([], []))
        self.ok("lessons", "add", "--title", "Orchard only", "Written to orchard's own store.")
        self.assertEqual((self.bm.notes("orchard-lessons"), self.bm.notes("demo-lessons")), (["orchard-only"], []))

    def test_a_project_without_a_store_never_reaches_another_projects(self):
        demo = self.second_project()
        self.ok("lessons", "add", "--title", "Orchard parser", "Use the streaming parser.")
        rc, _, err = self.run_cli("lessons", "search", "parser", cwd=demo)
        self.assertEqual(rc, 1)
        self.assertIn("lessons are off for demo", err)
        self.assertEqual(len(self.bm.calls()), 1)


class LessonsAddFromALaneTest(LessonsCliCase):
    def setUp(self):
        super().setUp()
        self.set_lessons(self.repo, "basic-memory:orchard-lessons")

    def refused(self, why, cwd=None):
        rc, out, err = self.add("From a lane", "Lanes put lessons in their report.", cwd=cwd)
        self.assertEqual(rc, 1)
        self.assertIn("not written: lanes never write lessons", err)
        self.assertIn(why, err)
        self.assertEqual(self.bm.calls("write"), [])

    def test_refused_when_bosun_lane_names_a_lane(self):
        os.environ["BOSUN_LANE"] = "orc-abc-1"
        self.refused("BOSUN_LANE is orc-abc-1")

    def test_refused_in_an_open_lanes_worktree(self):
        out = self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        lane = out.split()[0]
        (rec,) = [r for r in cli_store().list_lanes("orchard") if r.request.lane_id == lane]
        self.refused(f"this folder is lane {lane}'s workspace", cwd=Path(rec.workspace.path))

    def test_refused_from_an_open_lanes_terminal(self):
        out = self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        lane, address = out.split()[:2]
        with mock.patch.object(type(bosun_clifake.ORCH), "caller_address", create=True, new=lambda self: address):
            self.refused(f"this terminal is lane {lane}")

    def test_a_lane_of_one_project_cannot_write_another_projects_store(self):
        demo = self.second_project()
        self.set_lessons(demo, "basic-memory:demo-lessons")
        out = self.ok("lane", "open", "orchard-abc.2", "--role", "builder")
        lane, address = out.split()[:2]
        with mock.patch.object(type(bosun_clifake.ORCH), "caller_address", create=True, new=lambda self: address):
            self.refused(f"this terminal is lane {lane}", cwd=demo)
        os.environ["BOSUN_LANE"] = "orchard-coord"  # another project's coordinator is no coordinator of demo
        self.refused("BOSUN_LANE is orchard-coord", cwd=demo)
        self.assertEqual(self.bm.notes("demo-lessons"), [])

    def test_the_coordinator_and_the_owner_may_add(self):
        self.ok("lessons", "add", "--title", "By the owner", "Written from the main checkout.")
        os.environ["BOSUN_LANE"] = "orchard-coord"
        self.ok("coordinator", "start", "orchard")
        self.ok("lessons", "add", "--title", "By the coordinator", "Written by the coordinator.")
        self.assertEqual(self.bm.notes("orchard-lessons"), ["by-the-coordinator", "by-the-owner"])


class LessonsPrivateDataTest(LessonsCliCase):
    def setUp(self):
        super().setUp()
        self.set_lessons(self.repo, "basic-memory:orchard-lessons")

    def test_add_refuses_each_shape_of_private_data_naming_what_it_found(self):
        # Private-looking values built here, so no private-shaped text sits in the repo.
        token = "ghp_" + "A1b2C3d4" * 5
        block = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----"
        home = "/ho" + "me/someone"
        ip4 = "192.168." + "1.20"
        ip6 = "fd12:" + "3456:789a::1"
        sample_key = "Zq81m" + "Px0Lt73"
        cases = [
            (f"The fixtures live in {home}/code/orchard/tests.", "a path under a home folder"),
            ("Clone it to " + "~" + "/code/orchard first.", "a path under a home folder"),
            (f"Open file://{home}/report.html.", "a path under a home folder"),
            (f"On Silverblue it is /var{home}/x.", "a path under a home folder"),
            ("Connect with postgres://app:" + "s3cr3tpw@db.example.com/x.", "a token"),
            ("Push to https://someone:" + "gh5ecret123@github.com once.", "a token"),
            ("Run it with --token " + "abc123def456ghi789.", "a token"),
            ("Export DB_PASS=" + "abc123def456 first.", "a token"),
            (f"The box answers on {ip4} only.", "a private IP address"),
            (f"Ask {ip6} for the mirror.", "a private IP address"),
            (f"Log in with {token} once.", "a token"),
            (f"Set api_key={sample_key} in the env.", "a token"),
            (f"The deploy key:\n{block}", "a private key block"),
        ]
        for body, kind in cases:
            with self.subTest(kind=kind, body=body[:30]):
                rc, out, err = self.add("A lesson", body)
                self.assertEqual(rc, 1)
                self.assertIn(f"not written: the note holds {kind} in the body (not shown)", err)
                for secret in (token, ip4, sample_key, "someone"):
                    self.assertNotIn(secret, err)
        rc, _, err = self.add("Mirror at " + "10." + "0.0.7", "A body.")
        self.assertIn("a private IP address in the title", err)
        self.assertEqual(self.bm.calls("write"), [])

    def test_what_is_not_private_passes(self):
        texts = ["Edit ~/.config/bosun/config.toml, then rerun.", "Bind to 127.0.0.1, never 0.0.0.0.",
                 "Examples use 192.0.2.10.", "The token: never print it.", "See https://example.com/home/docs.",
                 "Tests write into $TMPDIR and src/root/main.py.", "sk-learn-demo is a package name.",
                 "Use postgres://user:password@localhost/db as the template.", "Pass --token <your token>.",
                 "Use --password-file to pass it.", "See https://example.com/var/home/docs."]
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(private_data(text), [])
        self.assertEqual(private_data("a " + "~" + "/notes/x path at " + "100." + "100.1.2"),
                         [HOME_PATH, PRIVATE_IP])
        self.assertEqual(private_data("Bearer " + "abcdef" + "0123456789"), [TOKEN])
        self.assertEqual(private_data("-----BEGIN " + "RSA PRIVATE KEY-----"), [KEY_BLOCK])


class SharedDataTest(unittest.TestCase):
    def test_it_names_the_kind_it_found(self):
        names = ("orchard", "demo")
        for text, kind in (("The orchard parser drops rows.", PROJECT_NAME),
                           ("See the DEMO deploy.", PROJECT_NAME),
                           ("Run /usr/local/bin/tool.", ABSOLUTE_PATH),
                           ("Point it at --file=/etc/hosts.", ABSOLUTE_PATH),
                           ("See file:///etc/passwd for details.", ABSOLUTE_PATH),
                           ("Use path:/etc/hosts.", ABSOLUTE_PATH),
                           ("Check C:\\Users\\bob\\notes.txt.", ABSOLUTE_PATH),
                           ("Open \\\\server\\share\\file.", ABSOLUTE_PATH),
                           ("Open //server/share/file.", ABSOLUTE_PATH),
                           ("Keep builds in /tmp.", ABSOLUTE_PATH),
                           ("Deploy to box1.internal.", HOST),
                           ("The API lives at api.example.com.", HOST),
                           ("Run it on gpu01.ai.", HOST),
                           ("Mail admin@uni.example.edu.", HOST),
                           ("Run on localhost.", HOST)):
            with self.subTest(text=text):
                self.assertEqual(shared_data(text, names), [kind])
        self.assertEqual(shared_data("orchard, /etc/hosts and db.lan", names),
                         [PROJECT_NAME, ABSOLUTE_PATH, HOST])

    def test_an_ordinary_url_is_not_an_absolute_path(self):
        # The host is still refused, but the path in a URL with a host is no path of this machine.
        self.assertEqual(shared_data("See https://example.com/home/docs.", ()), [HOST])

    def test_single_segment_common_roots_are_absolute_paths(self):
        for root in ("/tmp", "/home", "/etc", "/var", "/opt", "/srv", "/mnt", "/root", "/Users"):
            with self.subTest(root=root):
                self.assertEqual(shared_data(f"Keep builds in {root}.", ()), [ABSOLUTE_PATH])
                self.assertEqual(shared_data(f"Keep builds in {root}/work.", ()), [ABSOLUTE_PATH])

    def test_standalone_common_filenames_pass(self):
        names = ("orchard", "demo")
        for text in ("Edit app.ts and run npm test.", "Unzip release.zip and check config.env.",
                     "Open notes.markdown in the viewer.", "Run notebook.ipynb in the kernel.",
                     "Build Program.cs with main.swift and app.kt.", "Try script.lua before paper.tex.",
                     "Attach report.docx, sheet.xlsx and deck.pptx.", "Load cert.pem and apply fix.patch.",
                     "Review changes.diff and install package.whl and app.jar.",
                     "Read docs.rs and run foo.sh and notes.pl."):
            with self.subTest(text=text):
                self.assertEqual(shared_data(text, names), [])

    def test_generic_text_passes(self):
        names = ("orchard", "demo")
        for text in ("Pin the parser.", "Write the README.md first.", "Run python3 -m unittest.",
                     "See version 1.2.3.", "Edit ~/.config/bosun/config.toml, then rerun.",
                     "orchardist picks apples.", "Use the /compact command to shorten context.",
                     "Run </p> to close the tag.", "Run on buildserver."):
            with self.subTest(text=text):
                self.assertEqual(shared_data(text, names), [])


class SharedLessonsTest(LessonsCliCase):
    def setUp(self):
        super().setUp()
        self.set_lessons(self.repo, "basic-memory:orchard-lessons")
        self.set_shared("basic-memory:lessons")

    def test_search_reads_both_and_marks_each_hit(self):
        self.ok("lessons", "add", "--title", "CSV import needs the streaming parser",
                "Large CSV files run out of memory.")
        self.ok("lessons", "add", "--shared", "--title", "Pin the parser", "The new parser drops rows.")
        self.assertEqual(self.bm.notes("orchard-lessons"), ["csv-import-needs-the-streaming-parser"])
        self.assertEqual(self.bm.notes("lessons"), ["pin-the-parser"])
        self.assertEqual(self.ok("lessons", "search", "parser").splitlines(), [
            "own  csv-import-needs-the-streaming-parser  CSV import needs the streaming parser",
            "    Large CSV files run out of memory.",
            "shared  pin-the-parser  Pin the parser",
            "    The new parser drops rows.",
        ])

    def test_read_shared_reads_from_the_shared_store(self):
        self.ok("lessons", "add", "--shared", "--title", "Pin the parser", "The new parser drops rows.")
        self.assertEqual(self.ok("lessons", "read", "pin-the-parser", "--shared"),
                         "# Pin the parser\n\nThe new parser drops rows.\n")
        rc, _, err = self.run_cli("lessons", "read", "pin-the-parser")
        self.assertEqual(rc, 1)
        self.assertIn("no lesson 'pin-the-parser' in orchard's lessons store", err)

    def test_add_shared_writes_only_to_the_shared_store(self):
        out = self.ok("lessons", "add", "--shared", "--title", "Lanes stall", "A lane stalls on a missing tool.")
        self.assertEqual(out.strip(), "lanes-stall")
        self.assertEqual(self.bm.notes("lessons"), ["lanes-stall"])
        self.assertEqual(self.bm.notes("orchard-lessons"), [])
        (write,) = self.bm.calls("write")
        self.assertIn("--project=lessons", write["argv"])

    def test_add_shared_refuses_project_names_paths_and_hosts(self):
        for body, kind in (("The orchard parser drops rows.", "a registered project's name"),
                           ("Run /usr/local/bin/tool.", "an absolute path"),
                           ("See file:///etc/passwd.", "an absolute path"),
                           ("Check C:\\Users\\bob\\notes.txt.", "an absolute path"),
                           ("Open //server/share/file.", "an absolute path"),
                           ("Keep builds in /tmp.", "an absolute path"),
                           ("Run it on gpu01.ai.", "a host"),
                           ("Mail admin@uni.example.edu.", "a host"),
                           ("Run on localhost.", "a host")):
            with self.subTest(body=body):
                rc, out, err = self.add_shared("A lesson", body)
                self.assertEqual(rc, 1)
                self.assertIn(f"not written: the note holds {kind} in the body (not shown)", err)
        self.assertEqual(self.bm.calls("write"), [])

    def test_only_the_shared_store_works_when_the_projects_own_is_off(self):
        self.ok("lessons", "add", "--shared", "--title", "Probe lesson", "A shared note.")
        self.without_lessons(self.repo)
        self.assertEqual(self.ok("lessons", "search", "probe").splitlines(),
                         ["shared  probe-lesson  Probe lesson", "    A shared note."])
        self.assertEqual(self.ok("lessons", "read", "probe-lesson", "--shared").splitlines()[0], "# Probe lesson")
        self.ok("lessons", "add", "--shared", "--title", "Another lesson", "Another note.")
        rc, _, err = self.run_cli("lessons", "add", "--title", "Own", "A lesson.")
        self.assertEqual(rc, 1)
        self.assertIn("lessons are off for orchard", err)

    def test_add_shared_still_refuses_private_data(self):
        rc, _, err = self.add_shared("A lesson", "The fixtures live in " + "/ho" + "me/someone/code.")
        self.assertEqual(rc, 1)
        self.assertIn("a path under a home folder in the body", err)
        self.assertEqual(self.bm.calls("write"), [])

    def test_doctor_shows_the_shared_store_and_errors_when_unregistered(self):
        _, out, _ = self.run_cli("doctor")
        self.assertIn("shared lessons: basic-memory:lessons\n", out)
        self.assertNotIn("shared lessons error", out)
        self.set_shared("nope:lessons")
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertIn("shared lessons error: no Lessons store named 'nope'", out)

    def test_doctor_rejects_a_malformed_shared_setting(self):
        self.set_shared("basic-memory")
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertIn('must be "<store>:<where>"', out)


class BasicMemoryExtensionTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="bosun-bm-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        bindir = self.tmp / "bin"
        bindir.mkdir()
        patcher = mock.patch.dict(os.environ, {"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bm = FakeBM(self.tmp / "bm", bindir)

    def test_it_speaks_lessons_v2_and_registers_by_name(self):
        self.assertEqual(API["Lessons"], 2)
        reg = Registry()
        reg.load_extension("bosun_basic_memory", EXT)
        store = reg.create("Lessons", "basic-memory", target="demo-lessons")
        self.assertIsInstance(store, Lessons)

    def test_the_setting_must_name_a_project(self):
        for target in ("", "../x", "a b", "x" * 65):
            with self.subTest(target=target), self.assertRaisesRegex(PortError, "basic-memory:<Basic Memory project>"):
                bosun_basic_memory.BasicMemoryLessons(target=target)

    def test_record_search_read_and_a_read_outside_the_folder(self):
        store = bosun_basic_memory.BasicMemoryLessons(target="demo-lessons")
        self.assertEqual(store.record(Lesson("Pin the tool", "Pin it.\n", tags=("tooling",))), "pin-the-tool")
        self.assertIn("--tags=tooling", self.bm.calls("write")[0]["argv"])
        (hit,) = store.search("pin", limit=3)
        self.assertEqual((hit.id, hit.title), ("pin-the-tool", "Pin the tool"))
        self.assertEqual(store.read("pin-the-tool"), Lesson("Pin the tool", "Pin it.\n", id="pin-the-tool"))
        self.assertIsNone(store.read("missing"))
        n = len(self.bm.calls())
        for bad in ("../other/x", "decisions/x", "demo::x", "Pin"):
            self.assertIsNone(store.read(bad))
        self.assertEqual(len(self.bm.calls()), n)  # never asked the CLI

    def test_cli_failures_are_port_errors(self):
        store = bosun_basic_memory.BasicMemoryLessons(target="demo-lessons", timeout=5)
        with mock.patch.dict(os.environ, {"PATH": str(self.tmp / "empty")}):
            with self.assertRaisesRegex(PortError, "uvx is not on PATH"):
                store.search("x")
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["uvx"], 5)):
            with self.assertRaisesRegex(PortError, "did not finish in 5 s"):
                store.search("x")
        with mock.patch.dict(os.environ, {"FAKE_BM": str(self.tmp / "nowhere")}):
            with self.assertRaisesRegex(PortError, r"basic-memory: search failed \(exit 1\): FileNotFoundError: "):
                store.search("x")

    def test_a_crashed_cli_says_which_verb_failed_and_names_the_exception(self):
        crash = ("Traceback (most recent call last):\n  File \"x.py\", line 1\n"
                 "ImportError: The SQLAlchemy asyncio module requires that the Python 'greenlet'\n"
                 "library is installed.  use the\n'sqlalchemy[asyncio]' install target\n")
        done = subprocess.CompletedProcess([], 1, "", crash)
        store = bosun_basic_memory.BasicMemoryLessons(target="demo-lessons")
        with mock.patch("subprocess.run", return_value=done):
            with self.assertRaisesRegex(PortError, r"^basic-memory: search failed \(exit 1\): ImportError: The SQLAlchemy"):
                store.search("x")


class _Stdin:
    def __init__(self, text):
        self.text = text

    def isatty(self):
        return False

    def read(self):
        return self.text


def cli_store():
    from bosun.state import StateStore
    return StateStore()


if __name__ == "__main__":
    unittest.main()
