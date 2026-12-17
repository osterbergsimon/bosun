"""The brief a lane is given: placeholders filled, the kit line, and the workspace placers."""

from __future__ import annotations

import re
import shutil
import sys

from pathlib import Path
from typing import Any

from .. import away, scan
from ..config import RoleKit
from ..errors import PortError
from ..model import LaneRequest, Workspace
from ..pipeline import LANE_DIR
from .core import REPORT_TEMPLATE, ROOT, optional, warn


CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)", re.S)  # may span lines of one paragraph


PLACEHOLDER = re.compile(r"(branch <branch>(?: from <base>)?)|<(report path|lane|branch|base|commit)>")


BLOCK_START = re.compile(r" {0,3}(?:[-*+]|\d+[.)])(?:\s|$)| {0,3}#{1,6}(?:\s|$)"
                         r"| {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")  # list item, heading, thematic break


FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")


def fill_brief(text: str, report: Path, lane: str, ws: Workspace) -> str:
    """Fill <report path>, <lane>, <branch>, <base> and <commit>, except in text that is quoted: lines
    starting with `>` (and the unprefixed text lines right after one, a lazy continuation; a blank line,
    list item, heading, thematic break or fence ends it), fenced code blocks and inline code spans (which
    may wrap across lines of a paragraph, not across list items) stay word for word. A header phrase
    `branch <branch> from <base>` of a lane with no branch reads `commit <sha> from <base>` (a review
    lane) or `no branch, base <base>` (a lane in the main checkout), never "branch none"."""
    values = {"report path": str(report), "lane": lane, "branch": ws.branch or "none", "base": ws.base,
              "commit": ws.commit or "none"}
    hit = False

    def sub(m: re.Match) -> str:
        nonlocal hit
        if m.group(1):  # the header phrase
            if ws.branch:
                return m.group(1).replace("<branch>", ws.branch).replace("<base>", ws.base)
            if ws.commit:
                return f"commit {ws.commit}" + (f" from {ws.base}" if "from" in m.group(1) else "")
            return "no branch" + (f", base {ws.base}" if "from" in m.group(1) else "")
        hit = hit or m.group(2) == "report path"
        return values[m.group(2)]

    def fill_line(line: str) -> str:
        parts, at = [], 0
        for span in CODE_SPAN.finditer(line):
            parts += [PLACEHOLDER.sub(sub, line[at:span.start()]), span.group()]
            at = span.end()
        return "".join(parts) + PLACEHOLDER.sub(sub, line[at:])

    def closes(line: str, fence: str) -> bool:
        f = FENCE.match(line.rstrip("\n"))
        return bool(f) and f.group(1)[0] == fence[0] and len(f.group(1)) >= len(fence) and not f.group(2).strip()

    lines = text.splitlines(keepends=True)
    out, fence, plain, quoted = [], "", [], False

    def flush() -> None:  # a paragraph's plain lines, filled as one so a code span may wrap
        if plain:
            out.append(fill_line("".join(plain)))
            plain.clear()

    for i, line in enumerate(lines):
        f = FENCE.match(line.rstrip("\n"))
        opens = (f and not (f.group(1)[0] == "`" and "`" in f.group(2))
                 and any(closes(l, f.group(1)) for l in lines[i + 1:]))  # an opener needs a closer
        if fence:
            out.append(line)
            if closes(line, fence):
                fence = ""
        elif line.lstrip().startswith(">") or (
                quoted and line.strip() and not opens and not BLOCK_START.match(line)):
            flush()
            quoted = True
            out.append(line)
        elif opens:
            flush()
            fence, quoted = f.group(1), False
            out.append(line)
        else:
            quoted = False
            if line.strip():
                if BLOCK_START.match(line):  # a list item or heading starts a new block: no span across it
                    flush()
                plain.append(line)
            else:
                flush()
                out.append(line)
    flush()
    result = "".join(out)
    if not hit:
        result = result.rstrip("\n") + f"\n\nReport to: {report}\n"
    return result


WORKSPACE_WORDS = {  # the default brief's workspace line and where the lane works, by workspace mode
    "branch": ("branch <branch> from <base>", "in this worktree only"),
    "commit": ("commit <commit> (detached, no branch)", "in this checkout of the commit, read-only"),
    "none": ("no worktree: the main checkout", "read-only"),
}


def default_brief(request: LaneRequest) -> str:
    where, how = WORKSPACE_WORDS[request.workspace]
    return (f"# Brief: {request.issue}\n\n"
            f"Lane <lane> · role {request.role} · tier {request.tier} · issue {request.issue} · "
            f"{where}\nReport to: <report path>\n\n"
            f"Read AGENTS.md and `bd show {request.issue}`, then do what the issue asks, {how}. "
            f"When you stop, for any reason, write your report to <report path> in the "
            f"shape of the report template (`{REPORT_TEMPLATE}`, next to this brief), then end your turn.\n")


def kit_line(kit: RoleKit | None) -> str:
    """The brief's line naming the skills and tools config gives the lane's role; "" when none."""
    if kit is None or not (kit.skills or kit.tools):
        return ""
    if not kit.tools:
        return f"Use these skills: {', '.join(kit.skills)}."
    if not kit.skills:
        return f"Use these tools: {', '.join(kit.tools)}."
    return f"Use these skills: {', '.join(kit.skills)}; tools: {', '.join(kit.tools)}."


def add_kit_line(brief: str, report: Path, line: str) -> str:
    """The filled brief with `line` right after its `Report to: <report>` line, else at the end."""
    if not line:
        return brief
    lines = brief.splitlines(keepends=True)
    for i, l in enumerate(lines):
        if l.rstrip("\n") == f"Report to: {report}":
            return "".join([*lines[:i + 1], f"{line}\n", *lines[i + 1:]])
    return brief.rstrip("\n") + f"\n\n{line}\n"


class _WorkspaceAround:
    """A Workspace provider around another (`inner`), which does the work; a subclass adds to create."""

    inner: Any

    def requires(self) -> list[str]:
        return optional(self.inner, "requires")

    def remove(self, workspace: Workspace, force: bool = False) -> None:
        self.inner.remove(workspace, force=force)

    def list(self) -> list[Workspace]:
        return self.inner.list()

    def undo_create(self, ws: Workspace, failed: str) -> None:
        """Remove a workspace this create made before `failed` raised: the pipeline never sees a workspace
        whose create raised, so it cannot undo it."""
        if ws.created:
            try:
                self.inner.remove(ws, force=False)
            except Exception as e:  # noqa: BLE001 - the first failure is the one to report
                warn(f"could not remove the workspace {ws.path} after {failed} failed: {e}")


class BriefPlacer(_WorkspaceAround):
    """A Workspace provider around another: after create, writes the lane's brief (report path filled
    in, and the role's skills and tools line when config sets one) to <workspace>/.bosun/lanes/<lane>/brief.md,
    with the report template beside it.
    The folder ignores itself. A workspace on another
    machine gets both files through the orchestrator's optional `write_file`."""

    def __init__(self, inner: Any, brief_text: str | None, orchestrator: Any = None, kit: str = ""):
        self.inner, self.brief_text, self.orchestrator, self.kit = inner, brief_text, orchestrator, kit

    def create(self, request: LaneRequest) -> Workspace:
        ws = self.inner.create(request)
        folder = ws.path / LANE_DIR / request.lane_id
        text = self.brief_text if self.brief_text is not None else default_brief(request)
        report = folder / "report.md"
        brief = add_kit_line(fill_brief(text, report, request.lane_id, ws), report, self.kit)
        try:
            if ws.machine is not None:
                write = getattr(self.orchestrator, "write_file", None)
                if not callable(write):
                    raise PortError(f"the orchestrator cannot write the brief on {ws.machine}")
                write(ws.machine, str(ws.path / LANE_DIR / ".gitignore"), "*\n")
                write(ws.machine, str(folder / "brief.md"), brief)
                write(ws.machine, str(folder / REPORT_TEMPLATE), (ROOT / "templates" / "report.md").read_text())
                return ws
            try:
                folder.mkdir(parents=True, exist_ok=True)
                ignore = ws.path / LANE_DIR / ".gitignore"
                if not ignore.exists():
                    ignore.write_text("*\n")
                (folder / "brief.md").write_text(brief)
                (folder / REPORT_TEMPLATE).write_text((ROOT / "templates" / "report.md").read_text())
            except OSError as e:
                raise PortError(f"could not write the brief into {ws.path}: {e}") from None
        except Exception:
            self.undo_create(ws, "the brief")
            raise
        return ws


class PushScanPlacer(_WorkspaceAround):
    """A Workspace provider around another, for a ratchet lane: after create, every push from the lane's
    worktree first runs `bosun ratchet push-scan`, through a pre-push hook set for that worktree only
    (scan.install_push_scan). A push that would publish a secret, private data or (in a public repo) a
    private name is refused before it leaves the machine. Not for a workspace on another machine."""

    def __init__(self, inner: Any, project: str):
        self.inner, self.project = inner, project

    def create(self, request: LaneRequest) -> Workspace:
        ws = self.inner.create(request)
        try:
            if ws.machine is not None or ws.mode != "branch":
                raise PortError(f"the push scan is set up for a new branch on this machine only, not for a "
                                f"{ws.mode} workspace on {ws.machine or 'this machine'}")
            try:
                scan.install_push_scan(ws.path, push_scan_command(self.project))
            except (away.AwayError, OSError) as e:
                raise PortError(f"could not set up the push scan in {ws.path}: {e}") from None
        except Exception:
            self.undo_create(ws, "the push scan")
            raise
        return ws


def push_scan_command(project: str) -> list[str]:
    """How a ratchet lane's pre-push hook runs `bosun ratchet push-scan`: this checkout's launcher by this
    Python, else `bosun` from PATH."""
    launcher = ROOT / "bin" / "bosun"
    found = [sys.executable, str(launcher)] if launcher.is_file() else [shutil.which("bosun") or ""]
    if not found[-1]:
        raise PortError("cannot find the bosun launcher for the push scan hook")
    return [*found, "ratchet", "push-scan", "--project", project]
