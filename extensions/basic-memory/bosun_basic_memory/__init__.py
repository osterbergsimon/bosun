"""A project's lessons in a Basic Memory project: the `basic-memory` Lessons store (bosun-ero.4).

A project turns it on in its own `.bosun/project.toml` with `lessons = "basic-memory:<Basic Memory
project>"`, and the machine config loads this extension (README.md). Notes go in the `lessons/` folder of
that Basic Memory project; search and read reach only that folder of that project, and a note is
never replaced. Every call runs the pinned CLI, `uvx basic-memory@1.0.0 tool ...`, with a timeout.
"""

from __future__ import annotations

import json
import os
import re
import subprocess

from bosun.errors import PortError
from bosun.model import Lesson

API = {"Lessons": 2}

PIN = "basic-memory@1.0.0"
PROBE_TIMEOUT = 120.0  # seconds `check` waits: an installed package answers at once
TIMEOUT = 900.0  # seconds: a first run downloads the package and its search models
FOLDER = "lessons"
PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
LESSON_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,199}")  # a note's permalink in the folder
# `read`'s answer for a path that holds no note and starts with another project's name: `lessons/<id>`,
# once the CLI has taken our project off, on a machine with a project called `lessons`.
OTHER_PROJECT_MISS = "Qualified project references must use /knowledge/links/resolve"


class BasicMemoryLessons:
    def __init__(self, target: str = "", timeout: float = TIMEOUT) -> None:
        if not PROJECT.fullmatch(target):
            raise PortError('basic-memory: the lessons setting is "basic-memory:<Basic Memory project>" '
                            "(letters, digits, . _ -)")
        self.target = target
        self.timeout = timeout

    def _run(self, verb: str, options: list[str], args: list[str] = (), text: str = "") -> tuple[dict | None, str]:
        """One `tool` verb held to the configured project, whatever the owner's Basic Memory settings
        say: the JSON it printed (None when it failed), else its error message."""
        env = {**os.environ, "BASIC_MEMORY_MCP_PROJECT": self.target,  # the CLI's own one-project limit
               "BASIC_MEMORY_WRITE_NOTE_OVERWRITE_DEFAULT": "false"}  # a same-titled note is refused
        argv = ["uvx", PIN, "tool", verb, f"--project={self.target}", "--json", *options, "--", *args]
        try:
            r = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=self.timeout, env=env)
        except FileNotFoundError:
            raise PortError(f"basic-memory: uvx is not on PATH (it runs {PIN})") from None
        except subprocess.TimeoutExpired:
            raise PortError(f"basic-memory: {PIN} did not finish in {self.timeout:.0f} s") from None
        except OSError as e:
            raise PortError(f"basic-memory: cannot run uvx: {e}") from None
        if r.returncode == 0:
            try:
                return json.loads(r.stdout), ""
            except json.JSONDecodeError:
                raise PortError(f"basic-memory: {verb} printed no JSON") from None
        return None, _error(r.stderr, verb, r.returncode)

    def check(self) -> None:
        """A cheap search, for `bosun doctor`: PortError with the first error line when the store does not run."""
        keep, self.timeout = self.timeout, min(self.timeout, PROBE_TIMEOUT)
        try:
            self.search("bosun", 1)
        except PortError as e:
            line = next((l.strip() for l in e.reason.splitlines() if l.strip()), "no output")
            raise PortError(line) from None
        finally:
            self.timeout = keep

    def _folder(self) -> str:
        """The lessons folder as `search --path` and `read` must spell it: they take a first part that
        names any Basic Memory project (one called `lessons`, say) as the project, so ours comes first.
        `write --directory` is only ever a folder name."""
        return f"{self.target}/{FOLDER}"

    def search(self, query: str, limit: int = 5) -> list[Lesson]:
        data, err = self._run("search", [f"--path={self._folder()}", f"--page-size={max(1, min(limit, 100))}"], [query])
        if data is None:
            raise PortError(f"basic-memory: {err}")
        out = []
        for hit in data.get("results", []):
            lesson_id = _lesson_id(hit)
            if lesson_id:
                out.append(Lesson(str(hit.get("title", "")), str(hit.get("content") or hit.get("matched_chunk") or ""),
                                  id=lesson_id))
        return out[:limit]

    def read(self, lesson_id: str) -> Lesson | None:
        if not LESSON_ID.fullmatch(lesson_id):
            return None  # not a note of the folder: never reach outside it
        data, err = self._run("read", [], [f"{self._folder()}/{lesson_id}"])
        if data is None:
            if err.startswith("NOT_FOUND") or OTHER_PROJECT_MISS in err:
                return None
            raise PortError(f"basic-memory: {err}")
        if _lesson_id(data) != lesson_id:
            return None
        return Lesson(str(data.get("title", "")), _without_frontmatter(str(data.get("content", ""))), id=lesson_id)

    def record(self, lesson: Lesson) -> str:
        tags = [f"--tags={t}" for t in lesson.tags]
        data, err = self._run("write", [f"--title={lesson.title}", f"--directory={FOLDER}", "--note-type=lesson",
                                        *tags], [], lesson.body)
        if data is None:
            if err.startswith("ALREADY_EXISTS"):
                raise PortError(f"basic-memory: a lesson titled {lesson.title!r} exists; nothing was written "
                                "(search for it, or pick another title)")
            raise PortError(f"basic-memory: {err}")
        lesson_id = _lesson_id(data, written=True)
        if not lesson_id:
            raise PortError("basic-memory: write gave no permalink in the lessons folder")
        return lesson_id


EXCEPTION = re.compile(r"[A-Za-z_][\w.]*(?:Error|Exception): ")


def _error(stderr: str, verb: str, code: int) -> str:
    """The CLI's `Error: {"error": KIND, "message": ...}` line as `KIND: message`. Anything else (the CLI
    crashed, say) as `<verb> failed (exit N): <line>`, the line being the last that names an exception,
    else the last line."""
    lines = [x.strip() for x in stderr.splitlines() if x.strip()]
    for line in reversed(lines):
        if line.startswith("Error: {"):
            try:
                e = json.loads(line[len("Error: "):])
                return f"{e.get('error', 'ERROR')}: {e.get('message', '')}"
            except json.JSONDecodeError:
                pass
    line = next((x for x in reversed(lines) if EXCEPTION.match(x)), lines[-1] if lines else "")
    return f"{verb} failed (exit {code})" + (f": {line}" if line else "")


def _lesson_id(note: dict, written: bool = False) -> str:
    """A note's id: the last part of its permalink, when it is a note in the lessons folder. `file_path`
    says where it is: `write` gives it from the project's root, `read` and `search` put the project first."""
    path, perm = str(note.get("file_path", "")), str(note.get("permalink", ""))
    if not written:
        path = path.partition("/")[2]
    parts = perm.split("/")
    if not path.startswith(f"{FOLDER}/") or len(parts) < 2 or parts[-2] != FOLDER or not LESSON_ID.fullmatch(parts[-1]):
        return ""
    return parts[-1]


def _without_frontmatter(content: str) -> str:
    if content.startswith("---\n"):
        end = content.find("\n---\n", 4)
        if end != -1:
            return content[end + 5:].lstrip("\n")
    return content


def register(registry) -> None:
    registry.add("Lessons", "basic-memory", BasicMemoryLessons)
