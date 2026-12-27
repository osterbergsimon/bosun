"""contrib/heavy/heavy: slots, named locks, the memory cap and the time limit.

Every test has its own state folder, machine.toml and PATH: PATH holds only links to a few plain commands
and, where a test wants systemd, a fake `systemd-run` and `systemctl`. The real ones are never reached.
"""

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HEAVY = [sys.executable, str(Path(__file__).resolve().parent.parent / "contrib" / "heavy" / "heavy")]
WAIT = 30  # how long a test waits for something that should happen; reached only when it fails

# Logs its arguments, then becomes the command after `--`, as the real one does with --scope. Like the real
# one it expands ${name} and $$ in that command unless told not to; an `old` one knows neither.
FAKE_RUN = """#!{python}
import json, os, re, sys
with open({log!r}, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if {broken}:
    sys.exit("Failed to connect to bus")
keep = "--expand-environment=no" in sys.argv
if {old} and keep:
    sys.exit("unrecognized option '--expand-environment=no'")
if "--version" in sys.argv:
    sys.exit()
cmd = sys.argv[sys.argv.index("--") + 1:]
if not keep and not {old}:
    cmd = [re.sub(r"[$][$]|[$][{{](\\w+)[}}]", lambda m: os.environ.get(m[1], "") if m[1] else "$", c) for c in cmd]
os.execvp(cmd[0], cmd)
"""


class HeavyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.state, self.limits, self.bin = self.tmp / "state", self.tmp / "machine.toml", self.tmp / "bin"
        self.bin.mkdir()
        for name in ("sh", "sleep", "true"):
            (self.bin / name).symlink_to(shutil.which(name))
        self.env = {"PATH": str(self.bin), "HOME": str(self.tmp), "HEAVY_DIR": str(self.state),
                    "BOSUN_MACHINE_TOML": str(self.limits)}
        self.set_limits(lanes=1)

    # helpers

    def set_limits(self, slot_mem="8G", **slots):
        """machine.toml with one profile that always holds."""
        lines = ["[profiles.test]", f'slot_mem = "{slot_mem}"', "[profiles.test.slots]",
                 *(f"{pool} = {n}" for pool, n in slots.items())]
        new = self.tmp / "limits.new"
        new.write_text("\n".join(lines) + "\n")
        new.replace(self.limits)

    def fake_systemd(self, broken=False, old=False):
        for name in ("systemd-run", "systemctl"):
            text = FAKE_RUN.format(python=sys.executable, log=str(self.tmp / name), broken=broken, old=old)
            if name == "systemctl":
                text = text.split("keep = ")[0]
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)

    def calls(self, name):
        return [json.loads(line) for line in (self.tmp / name).read_text().splitlines()]

    def heavy(self, *args, stdin=None):
        return subprocess.run([*HEAVY, *args], env=self.env, capture_output=True, text=True,
                              input=stdin, timeout=WAIT)

    def start(self, *args, **options):
        proc = subprocess.Popen([*HEAVY, *args], env=self.env, text=True, **options,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.reap, proc)
        return proc

    @staticmethod
    def reap(proc):
        if proc.poll() is None:
            proc.terminate()
        proc.communicate(timeout=WAIT)

    def until(self, check, what):
        end = time.monotonic() + WAIT
        while not check():
            self.assertLess(time.monotonic(), end, f"timed out waiting: {what}")
            time.sleep(0.02)

    def job(self, name, *options):
        """A running job that holds what it took until `release(name)`."""
        script = f"echo $$ > {self.tmp}/{name}.pid\n: > {self.tmp}/{name}.up; " \
                 f"while [ ! -e {self.tmp}/{name}.go ]; do sleep 0.05; done"
        proc = self.start(*options, "--", "sh", "-c", script)
        self.addCleanup(self.release, name)
        self.until((self.tmp / f"{name}.up").exists, f"{name} runs")
        return proc

    def release(self, name):
        (self.tmp / f"{name}.go").touch()

    def pid(self, name):
        return int((self.tmp / f"{name}.pid").read_text())

    def waiter(self, *args, **options):
        """A heavy that has said it is waiting."""
        proc = self.start(*args, **options)
        line = proc.stderr.readline()
        while "no memory cap" in line:
            line = proc.stderr.readline()
        self.assertIn("waiting", line)
        return proc

    def held(self, name):
        path = self.state / name
        if not path.exists():
            return False
        with open(path) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    # slots

    def test_a_job_over_the_limit_waits_for_a_slot(self):
        first = self.job("first")
        second = self.waiter("--", "true")
        self.assertIsNone(second.poll())
        self.release("first")
        self.assertEqual((first.wait(WAIT), second.wait(WAIT)), (0, 0))

    def test_pools_do_not_share_slots(self):
        self.job("lane")
        self.assertEqual(self.heavy("--pool", "ci", "--", "true").returncode, 0)

    def test_the_slot_outlives_a_killed_heavy_and_ends_with_the_job(self):
        first = self.job("first")
        first.kill()
        first.wait(WAIT)
        self.assertTrue(self.held("slot.lanes.0"))
        self.release("first")
        self.until(lambda: not self.held("slot.lanes.0"), "the slot is free once the job ends")

    def test_what_a_finished_job_leaves_behind_is_stopped_and_frees_the_slot(self):
        done = self.heavy("--", "sh", "-c", "sleep 60 &")
        self.assertEqual(done.returncode, 0)
        self.assertFalse(self.held("slot.lanes.0"))

    # machine.toml

    def test_limits_are_read_again_while_waiting(self):
        self.job("first")
        second = self.waiter("--", "true")
        self.set_limits(lanes=2)
        self.assertEqual(second.wait(WAIT), 0)

    def test_a_lowered_limit_counts_every_running_job(self):
        self.set_limits(lanes=2)
        self.job("a")
        self.job("b")
        self.release("a")
        self.until(lambda: not (self.held("slot.lanes.0") and self.held("slot.lanes.1")), "a ended")
        self.set_limits(lanes=1)  # b still runs, in whichever slot it has: the pool is full
        waiting = self.waiter("--", "true")
        self.release("b")
        self.assertEqual(waiting.wait(WAIT), 0)

    def test_zero_slots_pauses_the_pool(self):
        self.set_limits(lanes=0)
        waiting = self.waiter("--", "true")
        self.set_limits(lanes=1)
        self.assertEqual(waiting.wait(WAIT), 0)

    def test_a_missing_file_means_the_defaults(self):
        self.limits.unlink()
        self.job("a")
        self.job("b")
        third = self.waiter("--", "true")
        self.release("a")
        self.assertEqual(third.wait(WAIT), 0)

    def test_a_broken_file_is_an_error_at_the_start_and_ignored_while_waiting(self):
        self.job("first")
        waiting = self.waiter("--", "true")
        for text in ("[profiles", "[profiles.day.slots]\nlanes = -1", "[profiles.day]\nslot_mem = \"lots\"",
                     "slots = 3", "[profiles.day]\nfloor_gib = 6"):
            with self.subTest(text):
                self.limits.write_text(text)
                refused = self.heavy("--", "true")
                self.assertEqual(refused.returncode, 125)
                self.assertIn(str(self.limits), refused.stderr)
        self.assertIsNone(waiting.poll())
        self.release("first")
        self.assertEqual(waiting.wait(WAIT), 0)

    def test_a_condition_file_that_appears_while_waiting_applies_at_once(self):
        gaming = self.tmp / "gaming"
        self.limits.write_text(f'[profiles.gaming]\nwhen_file = "{gaming}"\nslots = {{ lanes = 2 }}\n'
                               "[profiles.day]\nslots = { lanes = 1 }\n")
        self.job("first")
        second = self.waiter("--", "true")
        gaming.touch()
        self.assertEqual(second.wait(WAIT), 0)

    def test_the_old_limits_file_is_not_read(self):
        old = self.tmp / "config" / "heavy" / "limits.toml"
        old.parent.mkdir(parents=True)
        old.write_text("[slots]\nlanes = 0\n")
        self.env.update(XDG_CONFIG_HOME=str(self.tmp / "config"), HEAVY_LIMITS=str(old))
        self.assertEqual(self.heavy("--", "true").returncode, 0)

    # memory

    def test_mem_takes_as_many_slots_as_it_needs(self):
        self.set_limits(lanes=3)
        self.job("big", "--mem", "12G")
        self.assertEqual(sum(self.held(f"slot.lanes.{i}") for i in range(3)), 2)
        self.assertEqual(self.heavy("--", "true").returncode, 0)
        waiting = self.waiter("--mem", "12G", "--", "true")
        self.assertEqual(sum(self.held(f"slot.lanes.{i}") for i in range(3)), 2, "a waiter holds no slot")
        self.release("big")
        self.assertEqual(waiting.wait(WAIT), 0)

    def test_a_job_larger_than_the_pool_gets_the_whole_pool(self):
        self.fake_systemd()
        self.set_limits(lanes=2)
        self.assertEqual(self.heavy("--mem", "100G", "--", "true").returncode, 0)
        self.assertIn(f"MemoryMax={16 * 2**30}", self.calls("systemd-run")[-1])

    def test_a_run_that_needs_several_slots_goes_before_later_ones(self):
        self.set_limits(lanes=2)
        self.job("a")
        self.job("b")
        big = self.waiter("--mem", "12G", "--", "sh", "-c", f": > {self.tmp}/big; exit 7")
        small = self.waiter("--", "sh", "-c", f"[ -e {self.tmp}/big ]")
        self.release("a")
        time.sleep(1.2)  # two tries each: the freed slot stays free for the big one
        self.assertEqual((big.poll(), small.poll()), (None, None))
        self.release("b")
        self.assertEqual((big.wait(WAIT), small.wait(WAIT)), (7, 0))

    def test_a_stream_of_one_slot_jobs_does_not_starve_a_larger_one(self):
        self.set_limits(lanes=2)
        stop = threading.Event()

        def stream():
            while not stop.is_set():
                self.heavy("--", "sleep", "0.7")

        streams = [threading.Thread(target=stream) for _ in range(3)]
        for thread in streams:
            thread.start()
        try:
            self.until(lambda: self.held("slot.lanes.0") and self.held("slot.lanes.1"), "the pool is full")
            self.assertEqual(self.start("--mem", "12G", "--", "true").wait(8), 0)
        finally:
            stop.set()
            for thread in streams:
                thread.join()

    def test_a_large_run_waiting_for_a_lock_holds_nobody_back(self):
        self.set_limits(lanes=2)
        self.job("locked", "--pool", "ci", "--lock", "orchard")
        big = self.waiter("--mem", "12G", "--lock", "orchard", "--", "true")
        self.assertEqual(self.heavy("--", "true").returncode, 0)
        self.release("locked")
        self.assertEqual(big.wait(WAIT), 0)

    def test_ctrl_z_does_not_suspend_a_waiting_run(self):
        """Suspended, it would keep the pool's turn, and no other job in the pool would start."""
        self.set_limits(lanes=2)
        self.job("a")
        ask = "import signal; raise SystemExit(signal.getsignal(signal.SIGTSTP) != signal.SIG_DFL)"
        # A process group of its own, as a shell gives it: the kernel drops SIGTSTP for an orphaned one.
        big = self.waiter("--mem", "12G", "--", sys.executable, "-c", ask, process_group=0)
        self.addCleanup(big.send_signal, signal.SIGCONT)
        big.send_signal(signal.SIGTSTP)
        self.release("a")
        self.assertEqual(big.wait(WAIT), 0, "it runs, and its job does not ignore the signal")

    # named locks

    def test_a_run_waiting_for_a_slot_does_not_hold_its_lock(self):
        """The deadlock: one run holds the project lock and waits for a slot, while every slot is held by
        runs that wait for that lock."""
        self.job("full")
        wants_slot = self.waiter("--lock", "orchard", "--", "true")
        self.assertFalse(self.held("lock.orchard"))
        # The lock is free for a run that has room, here in another pool, while the first still waits.
        self.assertEqual(self.heavy("--pool", "ci", "--lock", "orchard", "--", "true").returncode, 0)
        self.assertIsNone(wants_slot.poll())
        self.release("full")
        self.assertEqual(wants_slot.wait(WAIT), 0)

    def test_a_run_waiting_for_a_lock_does_not_hold_a_slot(self):
        self.job("locked", "--pool", "ci", "--lock", "orchard")
        wants_lock = self.waiter("--lock", "demo", "--lock", "orchard", "--", "true")
        self.assertEqual((self.held("slot.lanes.0"), self.held("lock.demo")), (False, False))
        self.assertEqual(self.heavy("--", "true").returncode, 0)
        self.release("locked")
        self.assertEqual(wants_lock.wait(WAIT), 0)

    def test_many_runs_over_one_lock_and_few_slots_all_finish(self):
        self.set_limits(lanes=2)
        inside = f"[ -s {self.tmp}/in ] && exit 9; echo in > {self.tmp}/in; sleep 0.05; : > {self.tmp}/in"
        runs = [self.start("--lock", "orchard", "--", "sh", "-c", inside) for _ in range(4)]
        runs += [self.start("--", "true") for _ in range(4)]
        self.assertEqual([run.wait(WAIT) for run in runs], [0] * 8)

    # systemd

    def test_the_job_runs_in_a_capped_scope_in_the_callers_slice(self):
        self.fake_systemd()
        done = self.heavy("--mem", "1G", "--max", "90m", "--", "sh", "-c", "exit 7")
        self.assertEqual((done.returncode, done.stderr), (7, ""))
        argv = self.calls("systemd-run")[-1]
        for flag in ("--user", "--scope", "--slice-inherit", f"MemoryMax={8 * 2**30}", "MemorySwapMax=0",
                     "CPUWeight=20", "IOWeight=20", "RuntimeMaxSec=5400"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--"):], ["--", "sh", "-c", "exit 7"])
        unit = next(a for a in argv if a.startswith("--unit=")).removeprefix("--unit=")
        self.assertIn(f"{unit}.scope", self.calls("systemctl")[-1])

    def test_the_jobs_arguments_arrive_unchanged(self):
        script = 'x=build; [ "${x}" = build ] && [ "$$" -gt 1 ]'
        for old in (False, True):
            with self.subTest(old=old):
                self.fake_systemd(old=old)
                done = self.heavy("--", "sh", "-c", script)
                self.assertEqual((done.returncode, done.stderr), (0, ""))
                argv = self.calls("systemd-run")[-1]
                self.assertEqual(argv[-1], script)
                self.assertEqual("--expand-environment=no" in argv, not old)

    def test_the_memory_cap_is_named_only_when_it_may_be_the_cause(self):
        self.fake_systemd()
        for sig, named in (("KILL", True), ("TERM", True), ("SEGV", False)):
            with self.subTest(sig):
                done = self.heavy("--", "sh", "-c", f"kill -{sig} $$")
                self.assertEqual("memory cap" in done.stderr, named, done.stderr)
        first = self.job("first")
        first.terminate()
        self.assertNotIn("memory cap", first.communicate(timeout=WAIT)[1])

    def test_the_time_limit_is_two_hours_unless_asked(self):
        self.fake_systemd()
        self.heavy("--", "true")
        self.assertIn("RuntimeMaxSec=7200", self.calls("systemd-run")[-1])

    def test_a_systemd_that_cannot_start_a_scope_is_no_systemd(self):
        self.fake_systemd(broken=True)
        done = self.heavy("--", "sh", "-c", "exit 7")
        self.assertEqual(done.returncode, 7)
        self.assertEqual(done.stderr.count("no memory cap"), 1)
        self.assertIn("Failed to connect to bus", done.stderr)

    # without systemd

    def test_without_systemd_it_says_so_once(self):
        done = self.heavy("--", "true")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(done.stderr.count("no memory cap"), 1)

    def test_without_systemd_max_kills_the_process_group(self):
        began = time.monotonic()
        done = self.heavy("--max", "1s", "--", "sh", "-c", f"sleep 60 & echo $! > {self.tmp}/child; wait")
        self.assertEqual(done.returncode, 128 + signal.SIGTERM)
        self.assertIn("--max", done.stderr)
        self.assertLess(time.monotonic() - began, 9, "a job that ends at SIGTERM is not given the whole grace time")
        child = int((self.tmp / "child").read_text())
        self.until(lambda: not alive(child), "the job's child is gone")

    def test_a_job_that_exits_0_when_its_time_is_up_exits_124(self):
        script = "trap 'exit {}' TERM; while :; do sleep 0.1; done"
        for code, seen in ((0, 124), (3, 3)):
            with self.subTest(code):
                done = self.heavy("--max", "1s", "--", "sh", "-c", script.format(code))
                self.assertEqual(done.returncode, seen)
                self.assertIn("--max", done.stderr)
        self.fake_systemd()  # it does not stop the job, which ends by itself just after its time
        done = self.heavy("--max", "1s", "--", "sleep", "1.1")
        self.assertEqual(done.returncode, 124)
        self.assertIn("--max", done.stderr)

    # nesting

    def test_a_nested_heavy_runs_in_the_slot_it_has(self):
        done = self.heavy("--lock", "orchard", "--", *HEAVY, "--lock", "orchard", "--mem", "99G", "--",
                          "sh", "-c", "exit 7")
        self.assertEqual(done.returncode, 7)

    def test_a_nested_heavy_refuses_a_new_lock(self):
        done = self.heavy("--lock", "orchard", "--", *HEAVY, "--lock", "demo", "--", "true")
        self.assertEqual(done.returncode, 125)
        self.assertIn("demo", done.stderr)

    # status

    def test_status_shows_each_slot_and_its_holder(self):
        self.set_limits(lanes=2, ci=1)
        self.job("first", "--lock", "orchard")  # its script has a newline
        status = self.heavy("--status")
        self.assertEqual(status.returncode, 0)
        rows = {tuple(line.split()[:2]): line for line in status.stdout.splitlines()}
        for text in (str(self.pid("first")), "orchard", "sh -c"):
            self.assertIn(text, rows["lanes", "0"])
        self.assertEqual(len(status.stdout.splitlines()), 5)
        self.assertEqual(status.stdout.splitlines()[0], "profile: test (no condition)")
        self.assertIn("free", rows["lanes", "1"])
        self.assertIn("free", rows["ci", "0"])

    def test_status_says_why_a_profile_holds_or_that_none_does(self):
        away = self.tmp / "away"
        self.limits.write_text(f'[profiles.away]\nwhen_file = "{away}"\n')
        self.assertEqual(self.heavy("--status").stdout.splitlines()[0], "profile: none (no profile holds)")
        away.touch()
        self.assertEqual(self.heavy("--status").stdout.splitlines()[0], f"profile: away (when_file {away} exists)")
        self.limits.unlink()
        self.assertEqual(self.heavy("--status").stdout.splitlines()[0], "profile: none (no machine.toml)")

    def test_status_shows_who_holds_the_turn(self):
        self.set_limits(lanes=2)
        self.job("a")
        big = self.waiter("--mem", "12G", "--lock", "orchard", "--", "sh", "-c", "exit 7")
        small = self.waiter("--", "true")

        def turns():
            return [line.split() for line in self.heavy("--status").stdout.splitlines() if " turn " in line]

        [[pool, _, pid, age, _, locks, *command]] = turns()
        self.assertEqual((pool, pid, locks), ("lanes", str(big.pid), "orchard"))
        self.assertEqual(" ".join(command), "waiting: sh -c exit 7")
        self.assertRegex(age, r"^0:00:\d\d$")
        self.release("a")
        self.assertEqual((big.wait(WAIT), small.wait(WAIT)), (7, 0))
        self.assertEqual(turns(), [])

    # exit codes and signals

    def test_the_exit_code_is_the_jobs_own(self):
        for script, code in (("exit 0", 0), ("exit 3", 3), ("kill -9 $$", 137), ("kill -35 $$", 163)):
            with self.subTest(script):
                self.assertEqual(self.heavy("--", "sh", "-c", script).returncode, code)

    def test_the_job_reads_heavys_stdin(self):
        self.assertEqual(self.heavy("--", "sh", "-c", 'read x; [ "$x" = hello ]', stdin="hello\n").returncode, 0)

    def test_its_own_errors_exit_125(self):
        for args in ((), ("--",), ("true",), ("--wat", "--", "true"), ("--mem", "0G", "--", "true"),
                     ("--mem", "big", "--", "true"), ("--max", "soon", "--", "true"), ("--max", "721h", "--", "true"),
                     ("--pool", "../x", "--", "true"), ("--lock", "a/b", "--", "true"),
                     ("--", "no-such-command")):
            with self.subTest(args):
                done = self.heavy(*args)
                self.assertEqual(done.returncode, 125)
                self.assertTrue(done.stderr.startswith("heavy: "), done.stderr)

    def test_a_command_that_is_not_a_program_exits_125(self):
        (self.bin / "blank").write_text("no shebang\n")
        (self.bin / "blank").chmod(0o755)
        for args in (("--", "blank"), ("--", *HEAVY, "--", "blank")):
            with self.subTest(args):
                done = self.heavy(*args)
                self.assertEqual(done.returncode, 125)
                self.assertNotIn("Traceback", done.stderr)

    def test_a_signal_to_heavy_reaches_the_job(self):
        first = self.job("first")
        first.terminate()
        self.assertEqual(first.wait(WAIT), 128 + signal.SIGTERM)
        self.assertFalse(self.held("slot.lanes.0"))


def alive(pid):
    """Whether `pid` runs (a zombie nobody has reaped yet does not)."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except FileNotFoundError:
        return False


if __name__ == "__main__":
    unittest.main()
