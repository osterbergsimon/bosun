"""Helpers the test files share. Importing this module puts `src/`, `tests/` and `tests/clifake` on sys.path."""

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

TESTS = Path(__file__).resolve().parent
for _path in (TESTS / "clifake", TESTS, TESTS.parent / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from bosun import ratchet  # noqa: E402

# The git identity as `-c` flags (for `git`) and as environment (for the CLI under test).
ENV = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_NOSYSTEM": "1"}

TZ = timezone(timedelta(hours=1))
T0 = datetime(2026, 12, 11, 22, 0, tzinfo=TZ)


def git(cwd, *args):
    """Run git in `cwd` with the test identity; return stdout, raise on a nonzero exit."""
    return subprocess.run(["git", *ENV, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def seed_repo(tmp, name, origin=None, files=None, message="init", upstream=True, set_head=False):
    """A bare origin and a clone of it under `tmp`, with one commit of `files` on main, pushed. Return the clone."""
    tmp = Path(tmp)
    origin_path, repo = tmp / (origin or f"{name}.git"), tmp / name
    git(tmp, "init", "-q", "--bare", "-b", "main", str(origin_path))
    git(tmp, "clone", "-q", str(origin_path), str(repo))
    git(repo, "checkout", "-q", "-b", "main")
    for path, text in (files or {"README.md": f"{name}\n"}).items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", message)
    git(repo, "push", "-q", *(["-u"] if upstream else []), "origin", "main")
    if set_head:
        git(repo, "remote", "set-head", "origin", "main")
    return repo


def settings_of(spec):
    """The `--settings` JSON a launch spec passes to claude."""
    argv = list(spec.argv)
    return json.loads(argv[argv.index("--settings") + 1])


def fresh(max_items=None, end=None):
    """A new ratchet state at T0."""
    return ratchet.start(T0, "main", "abc1234", end, max_items)
