"""The teammate guard (bosun-qcf.5): a PreToolUse hook that denies a teammate's git writes, branches, stashes,
worktrees, pushes and PRs, and passes the lead's calls untouched. Inputs follow the hook input recorded in
docs/research/agent-teams.md: a teammate's carries `agent_id` and `agent_type` (its name), the lead's neither."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))

from bosun.builtin import claude_team_guard as guard  # noqa: E402
from bosun.builtin.claude_team import GUARD_SCRIPT  # noqa: E402


def lead(tool="Bash", **tool_input):
    """The lead's PreToolUse input: no agent_id, no agent_type."""
    return {"session_id": "<session-id>", "transcript_path": "<projects>/<session-id>.jsonl", "cwd": "<repo>",
            "permission_mode": "auto", "hook_event_name": "PreToolUse", "tool_name": tool,
            "tool_input": tool_input, "tool_use_id": "<tool-use-id>"}


def teammate(tool="Bash", **tool_input):
    """A teammate's: the lead's session fields plus agent_id (`a<name>-<hex>`) and agent_type (its name)."""
    return {**lead(tool, **tool_input), "agent_id": "aalpha-0123456789abcdef", "agent_type": "alpha"}


def run(data) -> str:
    """Run the script as Claude Code does: the JSON on stdin, the decision (if any) on stdout."""
    out = subprocess.run([sys.executable, str(GUARD_SCRIPT)], input=json.dumps(data) if not isinstance(data, str)
                         else data, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out
    return out.stdout


DENIED = [
    "git commit -m 'part one'",
    "git push",
    "git push origin HEAD",
    "git checkout -b mine",
    "git checkout main",
    "git switch other",
    "git switch -c other",
    "git branch mine",
    "git branch -D main",
    "git stash",
    "git stash push -m wip",
    "git stash pop",
    "git rebase origin/main",
    "git reset --hard HEAD~1",
    "git reset",
    "git worktree add ../x -b x",
    "git merge origin/main",
    "git pull",
    "git cherry-pick abc",
    "git add src/a.py",
    "git tag v1",
    "git fetch origin main:main",
    "git ci -m x",  # an alias, or anything unknown: denied when unsure
    "gh pr create --fill",
    "gh pr merge 12",
    "gh api repos/o/r/pulls -f title=x -f head=b",
    "gh api -X POST repos/o/r/git/refs",
    # chained, nested and wrapped
    "cd sub && git commit -am x",
    "make test; git push",
    "pytest || git stash",
    "git log | head -1 && git push",
    "(cd sub; git switch -c x)",
    "{ git add .; }",
    "echo \"$(git commit -m x)\"",
    "echo `git push`",
    "x=$(git rev-parse HEAD) git push",
    "bash -c 'git push'",
    "sh -lc \"git status && git commit -m x\"",
    "eval 'git rebase main'",
    "env GIT_EDITOR=true git commit",
    "/usr/bin/git push",
    "git -C ../other commit -m x",
    "git -c user.name=x commit -m x",
    "timeout 60 git push",
    "nohup git push &",
    "xargs -n1 git add < files",
    "find . -name '*.py' -exec git add {} \\;",
    "timeout 60 bash -c \"git commit -m x\"",
    "env sh -c 'git push'",
    "nohup bash -c 'git push' &",
    "xargs -I{} sh -c 'git add {}'",
    "find . -name x -exec sh -c 'git add \"$1\"' _ {} \\;",
    "env -S 'git push'",
    "nice python3 -c \"import subprocess; subprocess.run(['git','push'])\"",
    "cat <(git push)",
    "git branch --edit-description",
    "true\ngit push",
    "echo a#b; git push",
    "python3 -c 'import subprocess; subprocess.run([\"git\", \"push\"])'",
    "echo x > .git/HEAD",
    "rm -rf .git/index.lock",
    "echo \"unclosed",  # cannot be split: denied when unsure
    # a shell string run by a wrapper (bosun-qcf.11 m1)
    "watch -n1 'git push'",
    "flock /tmp/l -c 'git push'",
    "flock --command 'git push' /tmp/l",
    "timeout 5 watch 'git commit -m x'",
    # a shell that reads its script from stdin, or takes -- after -c (m2)
    "echo 'git push' | sh",
    "echo 'git push' | bash -s",
    "bash <<< 'git push'",
    "bash -c -- 'git push'",
    "xargs sh",
    "bash -o pipefail < s",
    # a program word from a variable or $(...) (m3)
    "$(echo git) push",
    "x=git; $x push",
    "\"$x\" push",
    # round-1 review of PR #216
    "env $x push",  # M1: a variable program behind a wrapper
    "sudo $(echo git) push",
    "timeout 5 \"$GIT\" push",
    "xargs $x push",
    "watch -n1 'git\tpush'",  # m2: a tab splits words too
    "flock /tmp/l -c 'git\tpush'",
    "flock /tmp/l --command='git push'",
    "find \"$d\" -name x -exec git add {} \\;",
    # bosun-qcf.12: more wrappers, shells the guard does not read, ${IFS}, a second -exec
    "parallel 'git push' ::: a",
    "parallel -j 4 'cd sub && git' push ::: a",
    "script -c 'git push' /dev/null",
    "script -qc 'git push' /dev/null",
    "su -c 'git push'",
    "su bob --command='git push'",
    "runuser -u bob -- git push",
    "setsid git push",
    "ionice -c3 git push",
    "chrt 10 git push",
    "taskset 1 git push",
    "strace -f git push",
    "unbuffer git push",
    "busybox sh -c 'git push'",
    "time -p git push",
    "exec -a x git push",
    "command git push",
    "fish -c 'git push'",
    "echo 'git push' | fish",
    "timeout 5 csh -c 'git push'",
    "tcsh -c 'git push'",
    "pwsh -Command 'git push'",
    "git${IFS}push",
    "/usr/bin/git$IFS'push'",
    "find . -exec echo {} \\; -exec git add {} \\;",
    "find . -exec echo {} \\; -name x -execdir git add {} \\;",
    # bosun-qcf.13
    "flock -oc 'git push' /tmp/l",  # m2
    "watch -n 1 git push",
    "watch -d 'cd sub && git' push",
    # round-1 review of PR #219
    "parallel ::: 'git push'",  # M1: commands after :::
    "parallel -j2 ::: ls 'git push'",
    "watch -s /tmp 'git push'",  # m1: a valued watch option
    "git --no-pager${IFS}push",  # m2: ${IFS} splits any word
    "nice -n1${IFS}git push",
    "parallel git ::: push",  # m3: the subcommand from the input
    "echo push | xargs git",
    "ash -c 'git push'",  # m5
    "busybox ash -c 'git push'",
    "coproc git push",
    "builtin exec git push",
    "sg grp -c 'git push'",
    "sg grp 'git push'",
    "xvfb-run git push",
    "valgrind git push",
    "perf stat git push",
    "systemd-run git push",
    "firejail git push",
    "torsocks git push",
    "gdb -batch -ex run --args git push",
    "parallel -S host 'git push'",  # n1
]

ALLOWED = [
    "git status",
    "git status --short && git diff",
    "git log --oneline -5 | cat",
    "git diff HEAD~1 -- src/a.py",
    "git show HEAD:src/a.py",
    "git branch",
    "git branch --show-current",
    "git branch -a --contains HEAD",
    "git branch --list 'qcf-*'",
    "git stash list",
    "git reflog",
    "git var GIT_EDITOR",
    "git worktree list",
    "git remote -v",
    "git config --get user.name",
    "git rev-parse HEAD",
    "git fetch origin",
    "git checkout -- src/a.py",
    "git restore src/a.py",
    "gh pr view 12 --json state",
    "gh pr checks 12",
    "gh api repos/o/r/pulls/12",
    "gh -R o/r pr view 1",  # bosun-qcf.11 n1
    "gh --repo o/r pr list",
    "gh pr list -R o/r",
    "python3 -m unittest discover -s tests",
    "grep -rn 'git push' docs",
    "echo 'git commit is the lead job'",
    "pwd && pwd > alpha.txt && cat alpha.txt",  # the research note's teammate command
    "ls .git",
    "cat .git/HEAD",
    "watch -n1 'git status'",
    "flock /tmp/l -c 'make test'",
    "sh script.sh",
    "bash -o pipefail script.sh",
    "bash -c -- 'git status'",
    "timeout 30 grep -rn 'git push' docs",  # m1: data words behind a wrapper are not commands
    "find . -exec grep -l 'git push' {} +",
    "nice echo 'git commit is the lead job'",
    "$HOME/.local/bin/tool --help",  # m3: a path on a variable names its program
    "\"$VENV/bin/python\" -m unittest",
    "find \"$d\" -name '*.py'",
    # bosun-qcf.13 m1: a `$` data word behind a wrapper is data, not the program
    "nice echo \"$HOME\"",
    "timeout 300 pytest \"$TEST_DIR\"",
    "xargs -I{} grep -l \"$pat\" {}",
    "timeout 10 grep '$PATH' file",
    "find . -name '*.py' -exec grep -l \"$pat\" {} +",
    "watch -n1 echo 'git push is fun'",  # n1: watch joins its words
    # bosun-qcf.12
    "parallel 'grep -l x' ::: a b",
    "time -p python3 -m unittest",
    "command -v git",
    "fish script.fish",
    "timeout 30 grep -rn fish docs",
    "find . -exec echo {} \\; -exec grep -l x {} \\;",
    # round-1 review of PR #219
    "parallel echo ::: 'git push'",
    "grep x f | xargs grep -l fish",  # m4: a shell name as data behind a wrapper
    "xargs grep -w nu -r .",
    "timeout 30 grep -rn fish",
    "./tool-$VER --help",  # n2
    "echo push | xargs git status",
]


class TeammateGuardTest(unittest.TestCase):
    def test_teammate_git_writes_are_denied(self):
        for command in DENIED:
            with self.subTest(command=command):
                self.assertIsNotNone(guard.decision(teammate(command=command)))

    def test_teammate_reads_and_edits_pass(self):
        for command in ALLOWED:
            with self.subTest(command=command):
                self.assertIsNone(guard.decision(teammate(command=command)))

    def test_the_lead_is_never_touched(self):
        for command in DENIED:
            with self.subTest(command=command):
                self.assertIsNone(guard.decision(lead(command=command)))
        self.assertIsNone(guard.decision(lead("Agent", prompt="x", isolation="worktree")))
        self.assertIsNone(guard.decision(lead("EnterWorktree")))
        self.assertIsNone(guard.decision({**teammate(command="git push"), "agent_id": ""}))

    def test_agent_isolation_and_worktree_tools(self):
        self.assertIsNotNone(guard.decision(teammate("Agent", prompt="x", isolation="worktree")))
        self.assertIsNotNone(guard.decision(teammate("Task", prompt="x", isolation="worktree")))
        self.assertIsNone(guard.decision(teammate("Agent", prompt="look around", subagent_type="Explore")))
        self.assertIsNotNone(guard.decision(teammate("EnterWorktree", name="x")))

    def test_file_tools_into_git_folder(self):
        self.assertIsNotNone(guard.decision(teammate("Write", file_path="/r/.git/HEAD", content="x")))
        self.assertIsNotNone(guard.decision(teammate("Edit", file_path=".git/config", old_string="a",
                                                     new_string="b")))
        self.assertIsNone(guard.decision(teammate("Write", file_path="/r/alpha.txt", content="x")))
        self.assertIsNone(guard.decision(teammate("Read", file_path="/r/.git/HEAD")))
        self.assertIsNone(guard.decision(teammate("Write", file_path="/r/.github/workflows/ci.yml", content="")))

    def test_other_tools_with_a_command_are_read_too(self):
        self.assertIsNotNone(guard.decision(teammate("Monitor", command="sleep 5; git push")))


class GuardScriptTest(unittest.TestCase):
    def test_teammate_push_gets_a_deny_decision_that_points_at_the_lead(self):
        out = json.loads(run(teammate(command="git push origin HEAD")))["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("git push", out["permissionDecisionReason"])
        self.assertIn("lead", out["permissionDecisionReason"])

    def test_teammate_commit_denied_and_lead_passes(self):
        self.assertIn('"deny"', run(teammate(command="git commit -m x")))
        self.assertEqual(run(lead(command="git commit -m x")), "")
        self.assertEqual(run(lead(command="git push")), "")

    def test_teammate_read_passes_silently(self):
        self.assertEqual(run(teammate(command="git status")), "")

    def test_bad_input_passes(self):
        self.assertEqual(run("not json"), "")
        self.assertEqual(run(""), "")
        self.assertEqual(run([1, 2]), "")

    def test_a_guard_error_on_teammate_input_denies(self):
        old = guard.decision
        guard.decision = lambda data: 1 / 0
        try:
            import io
            stdin, stdout = sys.stdin, sys.stdout
            sys.stdin, sys.stdout = io.StringIO(json.dumps(teammate(command="ls"))), io.StringIO()
            try:
                guard.main()
                text = sys.stdout.getvalue()
            finally:
                sys.stdin, sys.stdout = stdin, stdout
        finally:
            guard.decision = old
        self.assertIn('"deny"', text)


if __name__ == "__main__":
    unittest.main()
