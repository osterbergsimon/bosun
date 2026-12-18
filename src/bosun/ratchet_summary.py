"""The ratchet's summary PR: its body, its generated regions, and opening and refreshing it.
Rules: docs/architecture.md (The ratchet, The CLI: `bosun ratchet`).
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any, Mapping, Sequence

from .ratchet import counted

SUMMARY_MAX = 8000  # the coordinator's summary region, as in docs/research/ratchet-port.md
BODY_MAX = 60000  # the whole body; generated content is shortened to fit, never refused
SUMMARY_PLACEHOLDER = "(no summary from the coordinator yet)"


def _shorten(text: str, limit: int, note: str = "\n... (shortened to fit)") -> str:
    if len(text) <= limit:
        return text
    if limit <= len(note):
        return text[:max(0, limit)]
    return text[:limit - len(note)] + note


def _digest(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _region_text(name: str, content: str) -> str:
    content = content.replace("\r\n", "\n")
    return f"<!-- bosun:{name} digest={_digest(content)} -->\n{content}\n<!-- /bosun:{name} -->"


def _summary_intro(project: str, st: Mapping[str, Any]) -> str:
    g = st["git"]
    return (f"The ratchet's work on {project} since {st['period']['started']}, on `{g['branch']}`.\n\n"
            "For the owner: it lands only on their typed yes for this PR (`bosun ratchet land`), as a merge "
            "commit; no agent closes it. Each item is one squash commit here: drop one with "
            "`bosun ratchet drop <pr>`, which reverts it, runs the checks and reopens its issue.")


def _summary_region_content(summary: str | None) -> str:
    if summary is None or not summary.strip():
        return SUMMARY_PLACEHOLDER
    text = summary.strip().replace("\r\n", "\n").replace("<!--", "&lt;!--")
    return _shorten(text, SUMMARY_MAX)


def _code(text: Any) -> str:
    """`text` as one markdown code span on one line, fenced with more backticks than it holds."""
    text = " ".join(str(text).split())
    fence = "`" * (max((len(r) for r in re.findall(r"`+", text)), default=0) + 1)
    return f"{fence} {text} {fence}" if "`" in text else f"`{text}`"


def _paths(m: Mapping[str, Any]) -> set[str]:
    paths = m.get("paths")
    return {p for p in paths if isinstance(p, str)} if isinstance(paths, list) else set()


def _shares(merges: Sequence[Mapping[str, Any]]) -> list[list[Any]]:
    """For each merge, the PRs of the earlier merges that changed a file it changes (none without paths)."""
    seen = [_paths(m) for m in merges]
    return [[merges[j].get("pr") for j in range(i) if seen[i] & seen[j]] for i in range(len(merges))]


def shared_after(merges: Sequence[Mapping[str, Any]], index: int) -> list[Any]:
    """The PRs of the later merges, not dropped, that changed a file merge `index` changes."""
    mine = _paths(merges[index])
    return [m.get("pr") for m in merges[index + 1:] if not m.get("dropped") and mine & _paths(m)]


def _prs(prs: Sequence[Any]) -> str:
    return ", ".join(f"#{pr}" for pr in prs[:5]) + (f" and {len(prs) - 5} more" if len(prs) > 5 else "")


def _took(check: Mapping[str, Any]) -> str:
    s = check.get("seconds")
    return f" {s:.0f}s" if isinstance(s, (int, float)) and not isinstance(s, bool) else ""


def _item_line(m: Mapping[str, Any], shares: Sequence[Any] = (), after: Sequence[Any] = ()) -> str:
    title = " ".join(str(m.get("item", "")).split()).replace("<!--", "&lt;!--")
    title = _shorten(title, 240)
    sha = str(m.get("sha", ""))[:12]
    issue = m.get("issue")
    extra = f", issue {issue}" if isinstance(issue, str) and issue else ""
    ran = m.get("checks")
    checks = ", ".join(f"{_code(c.get('command', ''))} {c.get('result')}{_took(c)}"
                       for c in (ran if isinstance(ran, list) else ()) if isinstance(c, Mapping))
    profile = next((c.get("profile") for c in (ran if isinstance(ran, list) else ()) if isinstance(c, Mapping)), None)
    label = f" ({_code(str(profile))})" if profile else ""
    extra += f"; checks{label}: {checks}" if checks else ""
    drop = m.get("dropped")
    if isinstance(drop, Mapping):
        tail = f" dropped: reverted as `{str(drop.get('revert', ''))[:12]}`"
        if after:
            tail += f"; shares files with {_prs(after)} after it"
        return f"- #{m.get('pr')} {title} (`{sha}`{extra}){tail}"
    if shares:
        extra += f"; shares files with {_prs(shares)}"
    return f"- #{m.get('pr')} {title} (`{sha}`{extra})"


def _items_region_content(st: Mapping[str, Any], limit: int) -> str:
    """The merged-items region: counts and one line per merge, shortened to fit `limit`."""
    merges = st.get("merges") or []
    most = (st.get("caps") or {}).get("max_items")
    header = f"## Merged items\nitems {counted(st)}/{most if most is not None else '-'}"
    if not merges:
        return _shorten(header + "\n\n- nothing merged yet", limit)
    lines = [_item_line(m, s, shared_after(merges, i) if m.get("dropped") else ())
             for i, (m, s) in enumerate(zip(merges, _shares(merges)))]

    def render(kept: list[str], omitted: int) -> str:
        block = "\n".join(kept)
        if omitted:
            note = f"- ... {omitted} earlier item(s) not shown (shortened to fit)"
            block = note + ("\n" + block if block else "")
        return header + "\n\n" + block

    full = render(lines, 0)
    if len(full) <= limit:
        return full
    lo, hi = 0, len(lines)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        kept = lines[len(lines) - mid:]
        if len(render(kept, len(lines) - mid)) <= limit:
            lo = mid
        else:
            hi = mid - 1
    text = render(lines[len(lines) - lo:], len(lines) - lo)
    return _shorten(text, limit)


def _held_block(held: Sequence[Any], st: Mapping[str, Any]) -> str:
    """The queued items that wait on the owner, one line each, and a line when the queue could not be read
    during the period; empty when there is neither."""
    unread = st.get("queue_unreadable")
    lines = [f"- {i.id} {_shorten(' '.join(i.title.split()).replace('<!--', '&lt;!--'), 120)}" for i in held[:20]]
    if len(held) > 20:
        lines.append(f"- ... and {len(held) - 20} more")
    if isinstance(unread, Mapping) and isinstance(unread.get("at"), str):
        lines.append(f"- The owner's queue could not be read at {unread['at']}; it held nothing, "
                     "so work of yours may have waited.")
    if not lines:
        return ""
    return "\n\n## Held back for the owner\nQueued items that wait on you; they held nothing.\n\n" + "\n".join(lines)


def summary_body(project: str, st: Mapping[str, Any], summary: str | None = None, held: Sequence[Any] = ()) -> str:
    """The summary PR's body: fixed intro, the coordinator's summary region, and the merged-items region.
    Both generated regions carry a digest of what bosun wrote, so a refresh can leave a human edit alone."""
    intro = _summary_intro(project, st)
    summary_content = _summary_region_content(summary)
    summary_region = _region_text("away-summary", summary_content)
    items_base = _region_text("away-items", "")
    held_block = _held_block(held, st)
    items_limit = max(0, BODY_MAX - len(intro) - len(summary_region) - len(items_base) - len(held_block) - 5)
    items_content = _items_region_content(st, items_limit) + held_block
    return intro + "\n\n" + summary_region + "\n\n" + _region_text("away-items", items_content) + "\n"


def _find_region(body: str, name: str) -> tuple[str, Any]:
    """(state, match): state is ok, missing or malformed; the match has digest and content groups.
    Line endings are normalised first: GitHub's web editor saves a whole body with CRLF."""
    body = body.replace("\r\n", "\n")
    start_re = re.compile(rf"<!-- bosun:{re.escape(name)} digest=([0-9a-f]{{64}}) -->")
    starts = list(start_re.finditer(body))
    if not starts:
        return "missing", None
    if len(starts) > 1:
        return "malformed", None
    m = re.search(rf"<!-- bosun:{re.escape(name)} digest=([0-9a-f]{{64}}) -->\n(.*?)\n"
                  rf"<!-- /bosun:{re.escape(name)} -->", body, re.S)
    if not m:
        return "malformed", None
    return "ok", m


def _gap(text: str) -> str:
    """What to put after `text` so a blank line follows it."""
    if text.endswith("\n\n"):
        return ""
    if text.endswith("\n"):
        return "\n"
    return "\n\n"


def _insert_region(body: str, name: str, block: str) -> str:
    if name == "away-summary":
        idx = body.find("<!-- bosun:away-items ")
        if idx >= 0:
            prefix = body[:idx]
            return prefix + _gap(prefix) + block + "\n\n" + body[idx:]
    if not body:
        return block + "\n"
    return body + _gap(body) + block + "\n"


def _refresh_region(body: str, name: str, content: str) -> tuple[str, str]:
    """Rewrite one generated region only when its digest still matches what bosun wrote. Gives
    (new body, status), status updated|same|added|edited|malformed."""
    body = body.replace("\r\n", "\n")
    content = content.replace("\r\n", "\n")
    state, m = _find_region(body, name)
    if state == "missing":
        return _insert_region(body, name, _region_text(name, content)), "added"
    if state == "malformed":
        return body, "malformed"
    stored, old = m.group(1), m.group(2)
    if _digest(old) != stored:
        return body, "edited"
    if old == content:
        return body, "same"
    return body[:m.start()] + _region_text(name, content) + body[m.end():], "updated"


def _read_pr_body(pr: int, repo: Path) -> tuple[str | None, str]:
    from .cli.core import run_tool

    rc, out = run_tool(["gh", "pr", "view", str(pr), "--json", "body"], repo)
    if rc:
        return None, out
    try:
        data = json.loads(out)
    except ValueError:
        return None, "gh pr view gave no JSON"
    if not isinstance(data, dict) or "body" not in data:
        return None, "gh pr view gave no body"
    body = data.get("body")
    if body is None:
        return "", ""
    return (body, "") if isinstance(body, str) else (None, "gh pr view gave a body that is not text")


def _write_pr_body(pr: int, body: str, repo: Path) -> tuple[bool, str]:
    """REST PATCH through `gh api` first (gh pr edit fails on organisations with classic Projects), then
    `gh pr edit` as fallback."""
    from .cli.core import run_tool

    rc, why = run_tool(["gh", "api", "--method", "PATCH", f"repos/{{owner}}/{{repo}}/pulls/{pr}",
                        "-f", f"body={body}"], repo)
    if rc == 0:
        return True, ""
    rc, why2 = run_tool(["gh", "pr", "edit", str(pr), "--body", body], repo)
    if rc == 0:
        return True, ""
    return False, why2 or why


def _update_summary_body(project: str, repo: Path, st: Mapping[str, Any], summary: str | None = None,
                         strict: bool = False, held: Sequence[Any] = ()) -> bool:
    """Bring the summary PR's generated regions up to date. A human-edited region is left alone and warns.
    `strict` (drained): read/write failures raise so the wrap-up stays draining; otherwise they warn."""
    from .cli import CliError, warn

    pr = st["git"].get("pr")

    def fail_if_strict_or_warn(message: str) -> bool:
        if strict:
            raise CliError(message)
        warn(message)
        return False

    if not isinstance(pr, int) or isinstance(pr, bool):
        return fail_if_strict_or_warn(f"{project}: no draft summary PR is recorded; the body was not refreshed")
    tail = "; still draining, run `drained` again" if strict else "; it will catch up on the next merge or drained"
    raw, why = _read_pr_body(pr, repo)
    if raw is None:
        return fail_if_strict_or_warn(f"{project}: reading the summary PR #{pr} failed ({why}){tail}")
    old = raw.replace("\r\n", "\n")
    body = old
    edited = False

    def note(status: str, name: str) -> None:
        nonlocal edited
        if status == "edited":
            edited = True
            warn(f"{project}: PR #{pr}'s generated {name} region was edited by hand; left as it is")
        elif status == "malformed":
            edited = True
            warn(f"{project}: PR #{pr}'s generated {name} region has malformed markers; left as it is")

    # Leave an existing summary region alone on an ordinary refresh unless a new summary is given.
    if summary is not None:
        new_summary = _summary_region_content(summary)
        body, status = _refresh_region(body, "away-summary", new_summary)
        note(status, "away-summary")
    else:
        state, m = _find_region(body, "away-summary")
        if state == "missing":
            body, status = _refresh_region(body, "away-summary", _summary_region_content(None))
        elif state == "malformed":
            note("malformed", "away-summary")
        elif _digest(m.group(2)) != m.group(1):
            note("edited", "away-summary")
    # Size the items region from the actual body: text outside the markers counts too.
    state_items, m_items = _find_region(body, "away-items")
    if state_items == "ok":
        fixed = len(body) - len(m_items.group(0))
    elif state_items == "missing":
        fixed = len(body) + (len(_gap(body)) if body else 0) + 1
    else:
        fixed = len(body)
    held_block = _held_block(held, st)
    items_limit = max(0, BODY_MAX - fixed - len(_region_text("away-items", "")) - len(held_block))
    items_content = _items_region_content(st, items_limit) + held_block
    body, status = _refresh_region(body, "away-items", items_content)
    note(status, "away-items")
    if body == old:
        if raw == old or edited:
            return True
        body = old  # normalise CRLF when the regions themselves did not change
    ok, why = _write_pr_body(pr, body, repo)
    if not ok:
        return fail_if_strict_or_warn(f"{project}: writing the summary into PR #{pr} failed ({why}){tail}")
    return True


def _ensure_summary_pr(project: str, repo: Path, st: Mapping[str, Any],
                       summary: str | None = None) -> dict[str, Any]:
    """Open the draft summary PR if none is recorded yet (a failed refresh only warns) and return the
    state, with `git.pr` filled when it was just opened. Never raises for a best-effort refresh."""
    from .cli import warn

    pr = st["git"].get("pr")
    if not isinstance(pr, int) or isinstance(pr, bool):
        opened, why = open_summary_pr(project, repo, st, summary)
        if opened is None:
            warn(f"{project}: could not open the draft summary PR ({why}); the next sync, away merge or drained opens it")
            return st
        return {**st, "git": {**st["git"], "pr": opened}}  # opened with the current body
    try:
        _update_summary_body(project, repo, st, summary=summary)
    except Exception as e:  # a refresh must never fail or undo a merge/sync
        warn(f"{project}: refreshing the summary PR body failed ({e})")
    return st


def open_summary_pr(project: str, repo: Path, st: Mapping[str, Any],
                    summary: str | None = None) -> tuple[int | None, str]:
    """The draft summary PR from the away branch into the integration branch: (number, "") or (None, why)."""
    from .cli.core import run_tool

    if shutil.which("gh") is None:
        return None, "gh is not installed"
    g = st["git"]
    title = f"away: {g['branch'].split('/', 1)[1]} ({project})"
    rc, out = run_tool(["gh", "pr", "create", "--draft", "--base", g["integration"], "--head", g["branch"],
                        "--title", title, "--body", summary_body(project, st, summary)], repo)
    m = re.search(r"/pull/(\d+)", out) if rc == 0 else None
    if m:
        return int(m.group(1)), ""
    # gh may have made it and still failed (a timeout, no url), or an earlier run made it: look it up.
    found_rc, found = run_tool(["gh", "pr", "list", "--head", g["branch"], "--base", g["integration"],
                                "--state", "open", "--json", "number"], repo)
    try:
        numbers = [int(p["number"]) for p in json.loads(found)] if found_rc == 0 else []
    except (ValueError, KeyError, TypeError):
        numbers = []
    if len(numbers) == 1:
        return numbers[0], ""
    return None, out or "gh pr create gave no PR url"


def cut_away_branch(repo: Path, integration: str, branch: str, at: Any) -> str:
    """Push `branch` to origin: the integration branch plus one empty commit `away: start <date>` (so the
    draft PR can open). The main checkout is not touched. Gives the start commit's sha."""
    from .cli.core import CliError, run_tool

    rc, why = run_tool(["git", "fetch", "-q", "origin", integration], repo)
    if rc:
        raise CliError(f"git fetch origin {integration} failed: {why}")
    rc, taken = run_tool(["git", "ls-remote", "--heads", "origin", branch], repo)
    if rc:
        raise CliError(f"git ls-remote origin failed: {taken}")
    if taken:
        tip = taken.split()[0]
        fetched = run_tool(["git", "fetch", "-q", "origin", f"refs/heads/{branch}"], repo)[0] == 0
        parent = run_tool(["git", "rev-parse", f"{tip}^"], repo)[1] if fetched else ""
        subject = run_tool(["git", "log", "-1", "--format=%s", tip], repo)[1] if fetched else ""
        if parent == run_tool(["git", "rev-parse", f"origin/{integration}"], repo)[1] and \
                subject == f"away: start {at.date().isoformat()}" and \
                run_tool(["git", "diff", "--quiet", parent, tip], repo)[0] == 0:
            raise CliError(f"origin has {branch} holding only the start commit of an `on` that did not finish "
                           f"(no ratchet state); delete it (git push origin --delete {branch}) and run `on` again")
        raise CliError(f"origin already has {branch} (an earlier period today); the owner settles its "
                       "summary PR and deletes the branch first")
    rc, sha = run_tool(["git", "commit-tree", f"origin/{integration}^{{tree}}", "-p", f"origin/{integration}",
                        "-m", f"away: start {at.date().isoformat()}"], repo)
    if rc:
        raise CliError(f"git commit-tree failed: {sha}")
    rc, why = run_tool(["git", "push", "-q", "origin", f"{sha}:refs/heads/{branch}"], repo)
    if rc:
        raise CliError(f"git push origin {branch} failed: {why}")
    return sha
