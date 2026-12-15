"""What an away merge refuses to publish: secrets, private data and, in a public repo, private names
(docs/architecture.md, The ratchet: Away merge; `drained`).

The away branch and its summary PR are pushed to the project's repo, which may be public, so before a
ratchet item lands bosun scans what it adds: the lines the item adds against the away branch, the messages
of the commits it carries, its title, its PR's body and the wrap-up summary. A ratchet lane's own pushes
are scanned the same way, before they leave the machine, by a pre-push hook set for its worktree only
(`install_push_scan`, `push_hits`). The secret scan is lessons' private-data scan (home paths, private
IPs, tokens, private key blocks), run line by line. The names scan looks for this machine's user and host
name and the other registered projects' names, as whole words in any case. A hit names its kind and
where (file and line, or title, PR body, summary), never the value. A scan is no proof.
"""

from __future__ import annotations

import codecs
import getpass
import os
import re
import shlex
import socket
import subprocess
from pathlib import Path
from typing import Iterable, Iterator, Sequence

from .away import GIT_TIMEOUT, AwayError
from .lessons import private_data

USER_NAME = "this machine's user name"
HOST_NAME = "this machine's host name"
PROJECT_NAME = "another registered project's name"

# Names that say nothing about this machine (and are ordinary words): never scanned for.
_NOT_PRIVATE = frozenset(("root", "user", "admin", "localhost", "localdomain", "local", "runner"))
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def machine_names() -> dict[str, str]:
    """This machine's user name and host name (and the host's first label), each -> its kind."""
    names: dict[str, str] = {}
    try:
        user = getpass.getuser()
    except (OSError, KeyError, ImportError):
        user = ""
    host = socket.gethostname().strip()
    label = host.split(".", 1)[0]
    for name, kind in ((host, HOST_NAME), (label, HOST_NAME), (user.strip(), USER_NAME)):
        if _private(label if kind == HOST_NAME else name) and name:
            names[name] = kind
    return names


def _private(name: str) -> bool:
    return len(name) >= 3 and name.lower() not in _NOT_PRIVATE


def private_names(project: str, projects: Iterable[str]) -> dict[str, str]:
    """Every name the names scan looks for, -> its kind: this machine's, and every registered project's
    name but `project`'s own (a repo may name itself)."""
    names = {p: PROJECT_NAME for p in projects if p.lower() != project.lower() and _private(p)}
    names.update(machine_names())
    return names


def _name_kinds(text: str, names: dict[str, str]) -> list[str]:
    found: list[str] = []
    for name, kind in names.items():
        if kind not in found and re.search(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", text,
                                           re.IGNORECASE):
            found.append(kind)
    return found


def kinds(text: str, names: dict[str, str] | None) -> list[str]:
    """What `text` holds: private data, then (when `names` is not None) private names; each kind once."""
    return private_data(text) + (_name_kinds(text, names) if names is not None else [])


def text_hits(where: str, text: str, names: dict[str, str] | None) -> list[str]:
    """One line per hit in a piece of published text (`where`: title, PR body, summary): kind and line."""
    if len(text.splitlines()) <= 1:
        return [f"{kind} in the {where}" for kind in kinds(text, names)]
    return [f"{kind} in the {where}, line {n}" for n, line in enumerate(text.splitlines(), 1)
            for kind in kinds(line, names)]


def _git_text(repo: Path, *args: str) -> str:
    """git's output as text; bytes that are not UTF-8 are replaced, never an error."""
    try:
        p = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=repo, capture_output=True,
                           timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        raise AwayError(f"git {args[0]} failed: {e}") from None
    if p.returncode != 0:
        lines = p.stderr.decode("utf-8", "replace").strip().splitlines()
        raise AwayError(f"git {args[0]} failed: {lines[0] if lines else f'exit {p.returncode}'}")
    return p.stdout.decode("utf-8", "replace")


def added_paths(repo: Path, base: str, head: str) -> list[str]:
    """Every path `head` adds or changes against `base` (the new side; renames not followed)."""
    out = _git_text(repo, "diff", "--name-only", "--no-renames", "--diff-filter=d", "-z", base, head)
    return [p for p in out.split("\0") if p]


def added_lines(repo: Path, base: str, head: str) -> Iterator[tuple[str, int, str]]:
    """(path, line number, text) for each line `head` adds against `base`. Renames are not followed, so a
    renamed file's lines are all added at its new path. Binary files and deletions add nothing."""
    out = _git_text(repo, "diff", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv",
                    "--src-prefix=a/", "--dst-prefix=b/", "-U0", base, head)
    path, n, header = None, 0, False
    for line in out.split("\n"):
        if line.startswith("diff --git "):
            path, header = None, True
        elif header and line.startswith("+++ "):
            target = line[4:]
            if target.startswith('"') and target.endswith('"'):
                target = codecs.escape_decode(target[1:-1].encode())[0].decode("utf-8", "replace")
            path = target[2:] if target.startswith("b/") else None
        elif line.startswith("@@"):
            m = _HUNK.match(line)
            n, header = (int(m.group(1)) if m else 0), False
        elif not header and path is not None and line.startswith("+"):
            yield path, n, line[1:]
            n += 1


def diff_hits(paths: Iterable[str], lines: Iterable[tuple[str, int, str]],
              names: dict[str, str] | None, suffix: str = "") -> list[str]:
    """One line per hit in the paths and lines the item adds: kind, file and line (then `suffix`). A file
    whose own path holds a hit is not named (its path is the value): it is said to be not shown."""
    hits: list[str] = []
    hidden: set[str] = set()
    for path in paths:
        found = kinds(path, names)
        if found:
            hidden.add(path)
            hits += [f"{kind} in the path of a file the item adds (not shown){suffix}" for kind in found]
    for path, n, text in lines:
        where = "a file whose path is not shown" if path in hidden else path
        hits += [f"{kind} in {where}, line {n}{suffix}" for kind in kinds(text, names)]
    return hits


def refusal(hits: Sequence[str], limit: int = 40) -> str:
    """The hits as refusal lines, at most `limit` of them, then how many more."""
    lines = [f"  {h}" for h in hits[:limit]]
    if len(hits) > limit:
        lines.append(f"  and {len(hits) - limit} more")
    return "\n".join(lines)


def commit_messages(repo: Path, head: str, *exclude: str) -> list[tuple[str, str]]:
    """(sha, message) of each commit reachable from `head` and from none of `exclude`."""
    out = _git_text(repo, "log", "-z", "--format=%H%n%B", head, "--not", *exclude, "--")
    found = []
    for entry in out.split("\0"):
        sha, _, message = entry.strip("\n").partition("\n")
        if sha:
            found.append((sha, message.strip("\n")))
    return found


def message_hits(messages: Iterable[tuple[str, str]], names: dict[str, str] | None) -> list[str]:
    """One line per hit in commit messages: kind, the commit (short sha) and the line."""
    return [h for sha, message in messages for h in text_hits(f"commit message of {sha[:12]}", message, names)]


def _empty_tree(repo: Path) -> str:
    try:
        p = subprocess.run(["git", "hash-object", "-t", "tree", "--stdin"], cwd=repo, input=b"",
                           capture_output=True, timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        raise AwayError(f"git hash-object failed: {e}") from None
    if p.returncode != 0:
        raise AwayError("git hash-object failed")
    return p.stdout.decode().strip()


def commit_hits(repo: Path, sha: str, parents: Sequence[str], names: dict[str, str] | None) -> list[str]:
    """The hits in what one commit adds: against its parent; a merge, only what it adds against every
    parent (lines a parent already has were scanned with that parent); a root commit, all of it."""
    suffix = f" (commit {sha[:12]})"
    sides = [diff_hits(added_paths(repo, p, sha), added_lines(repo, p, sha), names, suffix)
             for p in (parents or [_empty_tree(repo)])]
    return [h for h in sides[0] if all(h in other for other in sides[1:])]


def push_hits(repo: Path, heads: Iterable[str], names: dict[str, str] | None) -> list[str]:
    """What a ratchet lane's push would publish, as hits: every commit it carries that no remote-tracking
    branch has yet, each scanned on its own (the lines and paths it adds, and its message), so text added
    in one commit and removed in a later one is still found: a push publishes the whole history."""
    hits: list[str] = []
    for head in heads:
        out = _git_text(repo, "rev-list", "--parents", head, "--not", "--remotes", "--")
        for line in out.splitlines():
            sha, *parents = line.split()
            hits += commit_hits(repo, sha, parents, names)
        hits += message_hits(commit_messages(repo, head, "--remotes"), names)
    return list(dict.fromkeys(hits))


def pushed_heads(lines: Iterable[str]) -> list[str]:
    """The local shas a pre-push hook's input asks to push (`<local ref> <sha> <remote ref> <sha>`);
    deletions push nothing."""
    heads = []
    for line in lines:
        parts = line.split()
        if len(parts) == 4 and parts[1].strip("0"):
            heads.append(parts[1])
    return heads


# The hooks git runs from a worktree on its own: the lane's hooks folder hands each the project has on.
HOOKS = ("applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit", "pre-merge-commit",
         "prepare-commit-msg", "commit-msg", "post-commit", "pre-rebase", "post-checkout", "post-merge",
         "pre-push", "pre-auto-gc", "post-rewrite", "reference-transaction", "post-index-change",
         "push-to-checkout", "sendemail-validate")
_HEAD = "#!/bin/sh\n# Written by bosun for one ratchet lane's worktree (docs/ratchet.md, The push scan).\n"


def _git_ok(repo: Path, *args: str) -> tuple[int, str]:
    try:
        p = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        raise AwayError(f"git {args[0]} failed: {e}") from None
    return p.returncode, p.stdout.strip()


def install_push_scan(worktree: Path, command: Sequence[str]) -> Path:
    """Make every push from `worktree` run `command` first (fed the pre-push input; a non-zero exit
    refuses the push), and only from it: a hooks folder `bosun-hooks` in the worktree's own git dir (out
    of reach of `git clean`; it goes with the worktree), whose pre-push runs `command`, then the project's
    own pre-push, and which runs each other hook the project has at install time; set as core.hooksPath
    in the worktree's own config (extensions.worktreeConfig, turned on in the shared config and left on).
    The project's hooks and its other worktrees are left as they were. Returns the folder."""
    common = Path(_git_text(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    shared = str(common / "config")
    # With worktreeConfig on, these two in the shared config would apply to every worktree (git-worktree(1)).
    for key in ("core.worktree", "core.bare"):
        rc, value = _git_ok(worktree, "config", "--file", shared, "--get", key)
        if rc == 0 and (key == "core.worktree" or value.lower() == "true"):
            raise AwayError(f"the repo's shared config sets {key}; per-worktree hooks would change every "
                            f"worktree (move it to the main worktree's config.worktree first)")
    own = Path(_git_text(worktree, "rev-parse", "--path-format=absolute", "--git-path", "hooks").strip())
    folder = Path(_git_text(worktree, "rev-parse", "--path-format=absolute", "--git-dir").strip()) / "bosun-hooks"
    folder.mkdir(parents=True, exist_ok=True)
    for name in HOOKS:
        if name != "pre-push" and not os.access(own / name, os.X_OK):
            continue  # no hook of the project's to hand on: git forks nothing for it
        hook = shlex.quote(str(own / name))
        if name == "pre-push":
            body = ("input=$(cat)\n"
                    f"printf '%s\\n' \"$input\" | {shlex.join(command)} || exit 1\n"
                    f"hook={hook}\n"
                    "if [ -x \"$hook\" ]; then printf '%s\\n' \"$input\" | \"$hook\" \"$@\"; fi\n")
        else:
            body = f'hook={hook}\n[ -x "$hook" ] || exit 0\nexec "$hook" "$@"\n'
        (folder / name).write_text(_HEAD + body)
        (folder / name).chmod(0o755)
    rc, value = _git_ok(worktree, "config", "--file", shared, "--bool", "--get", "extensions.worktreeConfig")
    if value != "true":
        _git_text(worktree, "config", "--file", shared, "extensions.worktreeConfig", "true")
    _git_text(worktree, "config", "--worktree", "core.hooksPath", str(folder))
    return folder
