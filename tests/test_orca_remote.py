"""The Orca adapter's run_command, read_file and write_file on a paired machine, through its helper terminal.

The fake stands in for the Orca CLI (never `orca-ide` itself): it keeps each helper terminal's output as
lines, and runs what is typed into it with a real `sh` in a temp home, so the quoting is tested end to end."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "adapters" / "orca")]

from bosun.errors import PortError
from bosun.state import StateStore
from bosun_orca import OrcaOrchestrator, OrcaResult
from bosun_orca import remote

HOSTILE = ["it's", 'a "quoted" word', "back\\slash", "two\nlines", "$(touch pwned)", "`touch pwned`", "tab\there",
           "esc\x1b[31m", "%s %d", "-n", "BOSUN-END-0123456789abcdef", "ünïcødé", "", " ", "*", ";|&<>"]


def ok(result, code=0):
    return OrcaResult(code, json.dumps({"id": "1", "ok": True, "result": result}))


def failed(code):
    return OrcaResult(1, json.dumps({"id": "1", "ok": False, "error": {"code": code, "message": "no"}}))


class FakeOrca:
    """`repo list`, `terminal create/read/send/close` of a paired Orca, with an output line buffer per
    terminal. `hang`: what is typed is echoed and never run (`hang_after`: once that many lines more have
    run). `page`: lines one read gives at most. A line over 4095 bytes is refused: a pty in canonical mode
    keeps no more, and a shell with no line editor (dash) is left waiting for the rest. Output starts with
    the escape bash (5.1+) as /bin/sh prints after a typed line; `tty` is text a program writes straight to
    the terminal, inside the output."""

    LINE_MAX = 4095
    PASTE_OFF = "\x1b[?2004l\r"

    def __init__(self, home: Path, page: int = 2000) -> None:
        self.home, self.page = home, page
        self.folder = home / ".local/share/bosun"
        self.folder.mkdir(parents=True)
        self.terminals: dict[str, list[str]] = {}
        self.calls: list[list[str]] = []
        self.sent: list[str] = []
        self.hang = False
        self.hang_after: int | None = None
        self.tty = ""
        self.drop = 0  # lines typed before the shell is up: echoed, then lost
        self.repos = [{"id": "r1", "displayName": "bosun", "path": str(self.folder), "kind": "folder"}]
        self.running = 0
        self.most_running = 0
        self.mutex = threading.Lock()

    def __call__(self, argv, timeout):
        assert argv[0] == "orca-ide" and argv[-3:-1] == ["--environment", "desk"] and argv[-1] == "--json", argv
        args = argv[1:-3]
        with self.mutex:
            self.calls.append(args)
        opt = lambda name: args[args.index(name) + 1] if name in args else None
        if args[:2] == ["repo", "list"]:
            return ok({"repos": self.repos})
        if args[:2] == ["terminal", "create"]:
            assert opt("--worktree") == f"path:{self.folder}" and opt("--command") == "exec /bin/sh", args
            assert opt("--title") == "bosun-exec" and "--keep-open" in args
            handle = f"term_{len(self.terminals) + 1}"
            self.terminals[handle] = ["$ "]
            return ok({"terminal": {"handle": handle}})
        handle = opt("--terminal")
        if handle not in self.terminals:
            return failed("terminal_not_found")
        lines = self.terminals[handle]
        if args[:2] == ["terminal", "close"]:
            assert "--tab" in args
            del self.terminals[handle]
            return ok({"close": {"handle": handle}})
        if args[:2] == ["terminal", "read"]:
            limit = int(opt("--limit"))
            cursor = opt("--cursor")
            if cursor is None:
                return ok({"terminal": {"handle": handle, "status": "running", "tail": lines[-limit:],
                                        "truncated": False, "nextCursor": len(lines), "latestCursor": len(lines)}})
            start = int(cursor)
            got = lines[start:start + min(limit, self.page)]
            return ok({"terminal": {"handle": handle, "status": "running", "tail": got, "truncated": False,
                                    "limited": start + len(got) < len(lines), "nextCursor": start + len(got),
                                    "latestCursor": len(lines)}})
        if args[:2] == ["terminal", "send"]:
            assert "--enter" in args
            text = next(a[len("--text="):] for a in args if a.startswith("--text="))
            assert len(text.encode()) <= self.LINE_MAX, f"a typed line of {len(text.encode())} bytes"
            with self.mutex:
                self.sent.append(text)
            lines[-1] += text  # the echo, on the prompt line
            lines.append("")
            if self.drop:
                self.drop -= 1
                return ok({"send": {"handle": handle, "accepted": True}})
            if self.hang_after is not None:
                self.hang, self.hang_after = self.hang_after <= 0, self.hang_after - 1
            if not self.hang:
                self._run(lines, text)
            return ok({"send": {"handle": handle, "accepted": True}})
        raise AssertionError(f"unexpected call {args}")

    def _run(self, lines, text):
        with self.mutex:
            self.running += 1
            self.most_running = max(self.most_running, self.running)
        time.sleep(0.01)  # room for another call to come in
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "TMPDIR": str(self.home)}
        out = subprocess.run(["sh", "-c", text], cwd=self.folder, env=env, capture_output=True, check=False).stdout
        with self.mutex:
            self.running -= 1
        lines.pop()
        out = out.decode().split("\n")
        if self.tty:
            out.insert(1, self.tty)
        out[0] = self.PASTE_OFF + out[0]
        lines.extend(out)
        lines[-1] = "$ " + lines[-1]


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class RemoteTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.fake = FakeOrca(self.home)
        self.store = StateStore(self.tmp / "state")
        self.clock = Clock()
        self.orch = self.make()

    def make(self):
        return OrcaOrchestrator(self.fake, store=self.store, sleep=self.clock.sleep, clock=self.clock,
                                program="orca-ide")

    def creates(self):
        return [c for c in self.fake.calls if c[:2] == ["terminal", "create"]]

    def test_runs_in_the_home_folder_with_exit_code(self):
        res = self.orch.run_command("desk", ["sh", "-c", 'pwd; echo err >&2; exit 3'])
        self.assertEqual((res.returncode, res.stdout), (3, f"{self.home}\nerr\n"))
        self.assertEqual(self.orch.run_command("desk", ["no-such-program-here"]).returncode, 127)
        self.assertEqual(len(self.creates()), 1, "the helper is kept open between calls")
        self.assertEqual(json.loads((self.store.root / "orca" / "exec-desk.json").read_text()), {"handle": "term_1"})

    def test_hostile_argv_arrives_word_for_word(self):
        res = self.orch.run_command("desk", ["printf", "[%s]", *HOSTILE])
        self.assertEqual(res.stdout, "".join(f"[{w}]" for w in HOSTILE))
        self.assertFalse((self.home / "pwned").exists() or (self.fake.folder / "pwned").exists())

    def test_typed_lines_hold_only_base64_and_never_a_marker(self):
        self.orch.run_command("desk", ["printf", "%s", *HOSTILE])
        self.orch.write_file("desk", "f.txt", "".join(HOSTILE))
        for line in self.fake.sent:
            self.assertNotIn("\n", line)
            self.assertNotRegex(line, r"BOSUN-(BEGIN|END|READY)-")
            self.assertTrue(line.isascii() and line.isprintable(), line)

    def test_a_marker_in_the_output_is_only_output(self):
        with mock.patch.object(remote.secrets, "token_hex", return_value="0123456789abcdef"):
            res = self.orch.run_command("desk", ["printf", "BOSUN-END-0123456789abcdef\nBOSUN-BEGIN-0123456789abcdef\nafter"])
        self.assertEqual(res.stdout, "BOSUN-END-0123456789abcdef\nBOSUN-BEGIN-0123456789abcdef\nafter")

    def test_files_round_trip_hostile_content_in_chunks(self):
        text = "".join(HOSTILE) + "\x00\r\n\x07" + "".join(chr(c) for c in range(1, 0x3000) if not 0xD800 <= c < 0xE000)
        text += os.urandom(60000).hex()  # incompressible enough for several chunks
        self.orch.write_file("desk", "/" + str(self.home / "a dir/it's" / "f 'x'.txt").lstrip("/"), text)
        self.assertEqual((self.home / "a dir/it's" / "f 'x'.txt").read_bytes().decode(), text)
        self.assertEqual(self.orch.read_file("desk", str(self.home / "a dir/it's" / "f 'x'.txt")), text)
        self.assertGreater(len(self.fake.sent), 3, "the content went in more than one line")
        self.assertTrue(all(len(s) < 20000 for s in self.fake.sent))
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), [".local", "a dir"], "no temporary file is left")
        self.assertEqual(list(self.fake.folder.iterdir()), [])

    def test_relative_paths_are_from_home_and_a_missing_file_is_none(self):
        self.orch.write_file("desk", ".config/bosun/config.toml", "machine = 'desk'\n")
        self.assertEqual((self.home / ".config/bosun/config.toml").read_text(), "machine = 'desk'\n")
        self.assertEqual(self.orch.read_file("desk", ".config/bosun/config.toml"), "machine = 'desk'\n")
        self.assertIsNone(self.orch.read_file("desk", "no/such/file"))
        (self.home / "dir").mkdir()
        with self.assertRaisesRegex(PortError, "cannot read dir"):
            self.orch.read_file("desk", "dir")
        self.assertEqual(remote._why(b"\xffno such file\n"), "\ufffdno such file")  # an error not in UTF-8 still says why

    def test_long_output_pages_while_limited(self):
        self.fake.page = 3
        text = os.urandom(20000).hex()
        res = self.orch.run_command("desk", ["printf", "%s", text])
        self.assertEqual(res.stdout, text)
        reads = [c for c in self.fake.calls if c[:2] == ["terminal", "read"] and "--cursor" in c]
        self.assertGreater(len(reads), 10)

    def test_a_timeout_closes_the_helper_and_the_next_call_makes_a_new_one(self):
        self.orch.run_command("desk", ["true"])
        self.fake.hang = True
        with self.assertRaisesRegex(PortError, "no answer from the helper on desk in time; it was closed"):
            self.orch.run_command("desk", ["sleep", "1000"], timeout=5)
        self.assertIn(["terminal", "close", "--terminal", "term_1", "--tab"], self.fake.calls)
        self.assertLessEqual(self.clock.now, 6)
        self.fake.hang = False
        self.assertEqual(self.orch.run_command("desk", ["echo", "hi"]).stdout, "hi\n")
        self.assertEqual(len(self.creates()), 2)

    def test_the_timeout_is_capped(self):
        self.orch.run_command("desk", ["true"])
        self.fake.hang = True
        self.clock.now = 0.0
        with self.assertRaises(PortError):
            self.orch.run_command("desk", ["sleep", "1000"], timeout=10_000)
        self.assertAlmostEqual(self.clock.now, remote.EXEC_MAX + remote.POLL, delta=1)

    def test_a_lost_helper_is_replaced(self):
        self.orch.run_command("desk", ["true"])
        del self.fake.terminals["term_1"]  # closed by hand, or Orca restarted
        self.assertEqual(self.orch.run_command("desk", ["echo", "back"]).stdout, "back\n")
        self.assertEqual(len(self.creates()), 2)

    def test_a_new_helper_is_pinged_until_its_shell_answers(self):
        self.fake.drop = 1
        self.assertEqual(self.orch.run_command("desk", ["echo", "up"]).stdout, "up\n")
        self.assertEqual(len([s for s in self.fake.sent if "BOSUN-READY" in s]), 2)

    def test_a_helper_that_never_answers_is_closed(self):
        self.fake.hang = True
        with self.assertRaisesRegex(PortError, "did not answer; it was closed"):
            self.orch.run_command("desk", ["true"])
        self.assertEqual(self.fake.terminals, {})

    def test_no_folder_workspace_says_how_to_add_it(self):
        self.fake.repos = []
        with self.assertRaisesRegex(PortError, r"repo add --path <its absolute path> --kind folder --environment desk"):
            self.orch.run_command("desk", ["true"])

    def test_every_typed_line_fits_a_terminal_line(self):
        """M1: a line over 4095 bytes is cut by the pty, and dash waits for the rest."""
        long_argv = ["printf", "%s", "x" * 30000]
        self.assertEqual(self.orch.run_command("desk", long_argv).stdout, "x" * 30000)
        text = os.urandom(30000).hex()
        self.orch.write_file("desk", "brief.md", text)
        self.assertEqual(self.orch.read_file("desk", "brief.md"), text)
        self.assertEqual(self.orch.read_file("desk", "/" + "a/" * 2500 + "x"), None)
        self.assertTrue(all(len(line.encode()) <= 4000 for line in self.fake.sent))

    def test_markers_are_found_after_an_escape_on_their_line(self):
        """m1: bash as /bin/sh puts `ESC[?2004l CR` before the first line of output (the fake always does)."""
        self.assertEqual(self.orch.run_command("desk", ["echo", "hi"]).stdout, "hi\n")

    def test_a_spooled_write_cut_short_leaves_nothing_others_can_read(self):
        """m2: content on its way is kept where only the user can read it, and is removed when a step fails."""
        self.orch.run_command("desk", ["true"])
        text = os.urandom(20000).hex()
        self.fake.hang_after = 2
        with self.assertRaisesRegex(PortError, "it was closed"):
            self.orch.write_file("desk", "brief.md", text)
        left = [p for p in self.home.rglob("*") if p.is_file()]
        self.assertTrue(left, "the part sent is left behind, for the next helper to clear")
        for p in left:
            self.assertEqual(p.stat().st_mode & 0o077, 0, p)
        self.fake.hang, self.fake.hang_after = False, None
        with self.assertRaisesRegex(PortError, "cannot write"):
            (self.home / "file").write_text("")
            self.orch.write_file("desk", "file/x", text)  # its folder cannot be made
        self.assertEqual([p.name for p in self.fake.folder.iterdir()], [left[0].name])
        old = time.time() - 7200
        os.utime(left[0], (old, old))
        self.fake.terminals.clear()  # the next helper clears what was left over an hour ago
        self.orch.run_command("desk", ["true"])
        self.assertEqual(list(self.fake.folder.iterdir()), [])

    def test_a_write_onto_a_directory_is_refused(self):
        """bosun-bt7.4.5 m1: `mv` into an existing directory (or a link to one) exits 0 having put the file inside."""
        (self.home / "adir").mkdir(parents=True)
        (self.home / "alink").symlink_to(self.home / "adir")
        for name in ("adir", "alink"):
            with self.subTest(name=name), self.assertRaisesRegex(PortError, "is a directory"):
                self.orch.write_file("desk", name, "hello")
        self.assertEqual(list((self.home / "adir").iterdir()), [])

    def test_a_failed_unpack_leaves_no_temporary_file(self):
        """bosun-bt7.4.5 n1: an unpack that fails part-way removes its `<target>.bosun-tmp`."""
        stubs = self.tmp / "stubs"
        stubs.mkdir()
        (stubs / "gunzip").write_text("#!/bin/sh\nprintf partial\nexit 1\n")
        (stubs / "gunzip").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"}), \
                self.assertRaisesRegex(PortError, "cannot write"):
            self.orch.write_file("desk", "f.txt", "hello")
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), [".local"])

    def test_a_new_helper_gets_its_own_time_to_start(self):
        """m3: the core's 15 s steps must still get a helper whose shell takes longer than that to start."""
        self.fake.drop = 3  # about 15 s of pings go unanswered
        self.assertEqual(self.orch.run_command("desk", ["echo", "late"], timeout=15).stdout, "late\n")

    def test_a_nul_is_refused_not_dropped(self):
        """m4: a shell drops NUL from a command substitution, so the word would arrive changed."""
        for call in (lambda: self.orch.run_command("desk", ["printf", "[%s]", "a\x00b"]),
                     lambda: self.orch.read_file("desk", "a\x00b"),
                     lambda: self.orch.write_file("desk", "a\x00b", "x")):
            with self.assertRaisesRegex(PortError, "NUL"):
                call()
        self.assertEqual(self.fake.sent, [])

    def test_text_written_to_the_terminal_is_named(self):
        """m5: a prompt on /dev/tty lands between the markers; say so, and git is told not to ask."""
        self.assertEqual(self.orch.run_command("desk", ["sh", "-c", "echo $GIT_TERMINAL_PROMPT"]).stdout, "0\n")
        self.fake.tty = "Password: "
        with self.assertRaisesRegex(PortError, "written to the terminal"):
            self.orch.run_command("desk", ["true"])

    def test_two_calls_at_once_take_turns_on_one_helper(self):
        results, errors = {}, []
        others = [self.make() for _ in range(4)]  # as separate bosun processes would, sharing the state folder

        def call(n, orch):
            try:
                results[n] = orch.run_command("desk", ["printf", f"call {n}"]).stdout
            except Exception as e:  # noqa: BLE001 - reported below
                errors.append(e)

        threads = [threading.Thread(target=call, args=(n, o)) for n, o in enumerate([self.orch, *others])]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(results, {n: f"call {n}" for n in range(5)})
        self.assertEqual(self.fake.most_running, 1)
        self.assertEqual(len(self.creates()), 1)


if __name__ == "__main__":
    unittest.main()
