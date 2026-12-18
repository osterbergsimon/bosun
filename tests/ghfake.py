"""A fake `gh` for tests: logs every call, keeps the summary PR's body in `pr-body.txt`, gives the repo's
visibility from `repo-visibility` (absent: unreadable), and supports the markers the ratchet tests use to make
a call fail."""

from pathlib import Path

SCRIPT = r'''#!/usr/bin/env python3
import json
import sys
from pathlib import Path

b = Path(__file__).resolve().parent
argv = sys.argv[1:]
with (b / "gh.log").open("a") as f:
    f.write(" ".join(argv) + "\n")


def fail(text):
    print(text, file=sys.stderr)
    sys.exit(1)


def marker(name):
    return (b / name).exists()


if marker("gh-fail"):
    fail("gh: failed")

cmd = argv[:2]
if cmd == ["pr", "comment"]:
    if marker("gh-comment-fail"):
        fail("gh: comment failed")
elif cmd == ["pr", "create"]:
    if marker("made"):
        fail("a pull request for branch already exists")
    body = ""
    if "--body" in argv:
        body = argv[argv.index("--body") + 1]
    (b / "pr-body.txt").write_text(body)
    (b / "made").write_text("")
    if marker("create-no-url"):
        fail("gh: could not add a pull request url")
    print("https://github.com/example/orchard/pull/50")
elif cmd == ["pr", "list"]:
    print('[{"number": 50}]' if marker("made") else "[]")
elif cmd == ["pr", "view"]:
    body = (b / "pr-body.txt").read_text() if (b / "pr-body.txt").exists() else ""
    view = b / "pr-view.json"
    if view.exists():
        data = json.loads(view.read_text())
        data.setdefault("body", body)
        print(json.dumps(data))
    else:
        print(json.dumps({"body": body}))
elif cmd == ["pr", "edit"]:
    if marker("edit-fail"):
        fail("gh: edit failed")
    if "--body" in argv:
        (b / "pr-body.txt").write_text(argv[argv.index("--body") + 1])
elif cmd == ["pr", "close"]:
    if marker("close-fail"):
        fail("gh: close failed")
elif cmd == ["pr", "ready"]:
    if marker("ready-fail"):
        fail("gh: ready failed")
elif cmd == ["pr", "merge"]:
    if marker("merge-fail"):
        fail("gh: base branch policy prohibits the merge")
elif cmd == ["repo", "view"]:
    if not (b / "repo-visibility").exists():
        fail("gh: could not read the repository")
    print((b / "repo-visibility").read_text().strip())
elif argv[:1] == ["api"]:
    if marker("api-fail"):
        fail("gh: api failed")
    if "--method" in argv and "PATCH" in argv:
        for i, arg in enumerate(argv):
            if arg == "-f" and i + 1 < len(argv) and argv[i + 1].startswith("body="):
                (b / "pr-body.txt").write_text(argv[i + 1][len("body="):])
        print("{}")
    elif "/commits/" in argv[1] or "/actions/runs" in argv[1]:  # a commit's CI (absent: "[]")
        name = ("commit-check-runs.json" if "/check-runs" in argv[1] else "commit-status.json"
                if "/status" in argv[1] else "actions-runs.json")
        print((b / name).read_text() if (b / name).exists() else "[]")
    else:
        print("[]")
else:
    print("[]")
'''


def write_gh(fakebin: Path) -> None:
    """Install the fake `gh` at fakebin/gh (executable)."""
    path = fakebin / "gh"
    path.write_text(SCRIPT)
    path.chmod(0o755)
