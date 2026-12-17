"""Harness for Claude Code: an interactive session, never print mode, never a permission bypass."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Mapping, Sequence

from ..errors import PortError
from ..model import LaneHandle, LaneRequest, LaunchSpec, Policy, Workspace, resolve_model, tiers_of
from ..pipeline import LANE_DIR, inbox_dir
from .domain_deny_hook import entry


HOOK_SCRIPT = Path(__file__).with_name("claude_inbox_hook.py")  # placed in the lane folder by spec.files
DOMAIN_HOOK = Path(__file__).with_name("domain_deny_hook.py")  # placed like the inbox hook, for web_deny
WAIT_TIMEOUT = 3600  # seconds Claude Code lets the Stop waiter run; the script stops itself before
SIMPLIFIER_PLUGIN = "code-simplifier"  # Claude Code's plugin that gives the code-simplifier agent
SIMPLIFY_ROLES = ("builder", "frontend-builder", "team-lead")  # builder and the roles extending it
SIMPLIFIER_LINE = ("For the simplification pass before you push for a PR, start the code-simplifier agent "
                   "(code-simplifier:code-simplifier) on this lane's own diff against its base branch: it may "
                   "edit only files that diff already changes. Check what it changed, then rerun the checks.")


def inbox_settings(script: Path, inbox: Path) -> dict:
    """The `--settings` hooks that make Claude Code read a lane's inbox with the hook script at `script`
    (both paths as seen where the lane runs). They add to the owner's own hooks, never replace them."""
    def cmd(*args: str) -> str:
        return shlex.join(["python3", str(script), *args])
    drain = lambda event: {"type": "command", "command": cmd("drain", event, str(inbox)), "timeout": 30}  # noqa: E731
    return {"hooks": {
        "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": cmd("mark", str(inbox)),
                                                   "timeout": 30}]}],
        "PostToolUse": [{"matcher": "*", "hooks": [drain("PostToolUse")]}],
        "UserPromptSubmit": [{"hooks": [drain("UserPromptSubmit")]}],
        "Stop": [{"hooks": [{"type": "command", "command": cmd("wait", str(inbox)), "asyncRewake": True,
                             "timeout": WAIT_TIMEOUT}]}],
    }}


def merge_hooks(a: dict, b: dict) -> dict:
    """Two `--settings` "hooks" tables as one: each event's matcher groups, a's first."""
    return {event: [*a.get(event, []), *b.get(event, [])] for event in dict.fromkeys([*a, *b])}


def policy_permissions(policy: Policy, tokens: Mapping[str, str], protect: Sequence[str] = ()) -> dict:
    """A lane policy as Claude Code `permissions` (docs/research/claude-permissions.md); {} for the empty
    policy, which is what a lane carries while the machine has policy off. `tokens` maps `{workspace}`,
    `{lane}` and `{tmp}` to absolute paths; `protect` lists absolute paths the file tools may never change
    (the placed domain deny hook). Never `ask` and never a mode: the owner's mode decides the rest, and a
    lane denies instead of stopping at a prompt. Raises PortError for a policy these rules cannot hold:
    a domain list in `web` (nothing would deny the other domains) or a `web_deny` entry that is not a
    host name, `*.host` or URL."""
    if policy == Policy():
        return {}
    if isinstance(policy.web, tuple):
        raise PortError("claude: a domain list in web is not enforced; use web = \"*\" or \"none\", "
                        "and web_deny for the domains to keep out")
    bad = [d for d in policy.web_deny if entry(d) is None]
    if bad:
        raise PortError(f"claude: web_deny entries {bad} are not a host name, *.host or URL")

    def path(glob: str) -> str:  # a rule path: `//abs`, `~/x` and relative as written
        for token, value in tokens.items():
            glob = glob.replace(token, value)
        return "/" + glob if glob.startswith("/") else glob

    write = [w if any(c in w for c in "*?[") else w.rstrip("/") + "/**" for w in map(path, policy.write)]
    domains = [d for d in map(entry, policy.web_deny) if "/" not in d]  # URLs are the hook's alone
    allow = [*(f"Edit({w})" for w in write), *(f"Bash({c})" for c in policy.bash_allow)]
    deny = [*(f"{tool}({path(g)})" for g in policy.read_deny for tool in ("Read", "Edit")),
            *(f"Edit({path(p)})" for p in protect),
            *(["WebFetch", "WebSearch"] if policy.web == "none" else []),
            *(f"WebFetch(domain:{d})" for domain in domains for d in (domain, f"*.{domain}")),
            *(f"Bash({c})" for c in policy.bash_deny)]
    roots = (w.split("*")[0].rstrip("/").removeprefix("/") for w in write)  # write roots outside the workspace
    outside = [r for r in roots if r.startswith("/") and not Path(r).is_relative_to(tokens["{workspace}"])]
    out = {"allow": allow, "deny": deny, "denyInsteadOfPrompting": True,
           "blockWritesOutsideWorkingDirectories": bool(write), "additionalDirectories": outside}
    return {k: list(dict.fromkeys(v)) if isinstance(v, list) else v for k, v in out.items() if v}


def write_scope(request: LaneRequest, tokens: Mapping[str, str]) -> list[str]:
    """A lane's `write` globs with their tokens filled in, when they leave out part of its workspace (a
    readonly role's `{lane}`): rules cannot hold that, a hook does. [] when the scope covers the workspace,
    when `write` is empty, and for the coordinator, whose lane folder is not a lane's."""
    write = request.policy.write
    for token, value in tokens.items():
        write = [w.replace(token, value) for w in write]
    roots = [w.split("*")[0].rstrip("/") or "/" for w in write]
    if request.role == "coordinator" or any(Path(tokens["{workspace}"]).is_relative_to(r) for r in roots):
        return []
    return list(write)


def lane_tokens(request: LaneRequest, workspace: Workspace) -> dict[str, str]:
    """The paths `{workspace}`, `{lane}` and `{tmp}` stand for in a lane's policy, as seen where it runs."""
    return {"{workspace}": str(workspace.path), "{lane}": str(Path(workspace.path) / LANE_DIR / request.lane_id),
            "{tmp}": tempfile.gettempdir() if workspace.machine is None else "/tmp"}


def pretool_hooks(matcher: str, script: Path, *args: str) -> dict:
    """The `--settings` hooks that run `python3 <script> <args>` before every tool call `matcher` names:
    the domain deny hook (`Bash|WebFetch`, the lane's `web_deny` on argv) and the teammate guard (`*`)."""
    command = shlex.join(["python3", str(script), *args])
    return {"PreToolUse": [{"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": 30}]}]}


def claude_config_path() -> Path:
    """Where Claude Code keeps its own state, including folder trust: `$CLAUDE_CONFIG_DIR/.claude.json`
    when that is set, else `~/.claude.json`."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(base).expanduser() / ".claude.json" if base else Path.home() / ".claude.json"


def plugin_enabled(plugin: str) -> bool | None:
    """Is a Claude Code plugin (`<plugin>@<marketplace>`, any marketplace) enabled in the owner's user
    settings, `$CLAUDE_CONFIG_DIR/settings.json` or `~/.claude/settings.json`? Reads `enabledPlugins` only.
    False: no settings file, or not enabled there. None: unknown (an unreadable or malformed file)."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    path = (Path(base).expanduser() if base else Path.home() / ".claude") / "settings.json"
    try:
        plugins = json.loads(path.read_text()).get("enabledPlugins", {})
        return any(k.partition("@")[0] == plugin and v is True for k, v in plugins.items())
    except FileNotFoundError:
        return False
    except (OSError, ValueError, AttributeError):
        return None


def folder_trusted(repo: Path, config: Path | None = None) -> bool | None:
    """Has the owner accepted Claude Code's folder-trust dialog for this main checkout? Read-only.

    Claude Code keys trust on the git repository root and uses the main checkout's root for a worktree,
    so trusting the main checkout once covers every lane worktree; trusting a parent folder does not
    cover a repository inside it (docs/research/folder-trust.md). Trust accepted in the home directory
    is never saved. None: unknown (no or unreadable config)."""
    path = config or claude_config_path()
    try:
        projects = json.loads(path.read_text()).get("projects")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(projects, dict):
        return None
    repo = Path(repo).expanduser()
    if repo.resolve() == Path.home().resolve():
        return False
    for key in dict.fromkeys((str(repo), str(repo.resolve()))):
        entry = projects.get(key)
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
            return True
    return False


class ClaudeHarness:
    name = "claude"  # the "harness" part of the tier entries and models this class launches

    def __init__(self, tiers: Mapping[str, str] | None = None, extra_args: Sequence[str] = (),
                 config: str | Path | None = None) -> None:
        self._table = dict(tiers or {})
        self._extra = tuple(extra_args)
        self._config = Path(config).expanduser() if config else None

    def simplifier(self) -> str:
        """Optional (not part of the port): whether lanes get a code-simplifier agent for the pre-PR
        simplification pass, as `bosun doctor` shows it."""
        return {True: "enabled", False: "not enabled",
                None: "unknown (unreadable Claude Code settings)"}[plugin_enabled(SIMPLIFIER_PLUGIN)]

    def trust_problem(self, repo: Path) -> str | None:
        """Optional (not part of the port): a one-line owner action when an interactive session in this
        main checkout (or any worktree of it) would stop at Claude Code's folder-trust prompt. bosun
        never accepts trust itself."""
        if folder_trusted(repo, self._config) is not False:
            return None
        if Path(repo).expanduser().resolve() == Path.home().resolve():
            return (f"Claude Code never saves trust for the home directory ({repo}); "
                    f"move the project into a subfolder")
        return (f"Claude Code has not trusted {repo}: every agent there and in its lane worktrees would stop "
                f"at the trust prompt. Once, run `claude` in {repo} and accept the dialog")

    def default_tiers(self) -> dict[str, str]:
        """Optional: the tiers a project gets when claude is the machine's default harness."""
        return {"swift": "none", "standard": "claude:sonnet", "deep": "claude:opus", "top": "claude:opus"}

    def requires(self) -> list[str]:
        """Optional: the programs `bosun doctor` checks for."""
        return ["claude"]

    def skill_dirs(self) -> list[Path]:
        """Optional: where Claude Code reads skills (`bosun install` links them there)."""
        return [Path.home() / ".claude" / "skills"]

    def tiers(self) -> dict[str, str]:
        return tiers_of(self._table, self.name)

    def inbox(self, request: LaneRequest, workspace: Workspace) -> bool:
        """Optional: the session reads its lane's inbox through hooks (`claude_inbox_hook.py`), placed
        with `spec.files`. Not for a lane in the main checkout, where the pipeline places no files, nor
        for the coordinator, whose start places none either, nor on this machine without python3 to run
        the script: their messages stay typed. On another machine python3 is not checked (see
        docs/architecture.md)."""
        if workspace.mode == "none" or request.role == "coordinator":
            return False
        if request.model is None and request.tier not in self.tiers():
            return False
        return workspace.machine is not None or shutil.which("python3") is not None

    def launch(self, request: LaneRequest, persona: str, task: str, workspace: Workspace) -> LaunchSpec:
        model = resolve_model(self._table, self.name, request)
        model, settings = self.model_settings(model)
        argv = ["claude", "--model", model, *self._extra]
        first = request.first_message(task)
        files = {}
        if self.inbox(request, workspace):
            rel = LANE_DIR / request.lane_id / HOOK_SCRIPT.name
            files[str(rel)] = HOOK_SCRIPT.read_text()
            settings = {**settings, **inbox_settings(Path(workspace.path) / rel,
                                                     inbox_dir(workspace.path, request.lane_id))}
        tokens = lane_tokens(request, workspace)
        scope = write_scope(request, tokens)
        for more_files, hooks in (self.lane_hooks(request, workspace), self.policy_hooks(request, workspace),
                                  self.scope_hooks(request, workspace, tokens["{lane}"], scope)):
            if hooks:
                files.update(more_files)
                settings = {**settings, "hooks": merge_hooks(settings.get("hooks", {}), hooks)}
        guards = {DOMAIN_HOOK.name, *([HOOK_SCRIPT.name] if scope else [])}  # placed hooks the file tools may not change
        protect = [str(Path(workspace.path) / f) for f in files if Path(f).name in guards]
        permissions = policy_permissions(request.policy, tokens, protect)
        if permissions:
            settings = {**settings, "permissions": permissions}
        if settings:
            argv += ["--settings", json.dumps(settings, separators=(",", ":"))]
        if request.role in SIMPLIFY_ROLES and workspace.machine is None and plugin_enabled(SIMPLIFIER_PLUGIN):
            persona = f"{persona.rstrip()}\n\n{SIMPLIFIER_LINE}".lstrip()
        if persona.strip():
            argv += ["--append-system-prompt", persona]
        return LaunchSpec(argv=tuple(argv), cwd=workspace.path, name=request.lane_id,
                          machine=workspace.machine, task=first, parent=request.parent, files=files)

    def policy_rules(self, request: LaneRequest, workspace: Workspace) -> dict:
        """Optional (not part of the port): the rules this harness would give the request's lane, as
        `bosun policy show` prints them: the `--settings` permissions, and the hooks that deny what rules
        cannot (the write scope, the denied domains). {} for the empty policy."""
        tokens = lane_tokens(request, workspace)
        scope = write_scope(request, tokens)
        placed = workspace.mode != "none" and request.role != "coordinator"  # the hooks `placed_hook` places
        names = [*([DOMAIN_HOOK.name] if request.policy.web_deny else []), *([HOOK_SCRIPT.name] if scope else [])]
        guarded = [str(Path(workspace.path) / LANE_DIR / request.lane_id / f) for f in names if placed]
        hooks = {"write scope hook (Edit|Write|NotebookEdit allowed only in)": scope,
                 "domain deny hook (Bash|WebFetch denied for)": list(request.policy.web_deny)}
        return {k: v for k, v in {"permissions": policy_permissions(request.policy, tokens, guarded),
                                  "hooks": {k: v for k, v in hooks.items() if v}}.items() if v}

    def model_settings(self, model: str) -> tuple[str, dict]:
        """For subclasses: the `--model` value for a model string, and the `--settings` keys it adds
        (besides the inbox hooks). Raises PortError for a string this harness cannot run."""
        return model, {}

    def lane_hooks(self, request: LaneRequest, workspace: Workspace) -> tuple[dict[str, str], dict]:
        """For subclasses: `spec.files` and `--settings` hooks the lane adds besides the inbox's."""
        return {}, {}

    def policy_hooks(self, request: LaneRequest, workspace: Workspace) -> tuple[dict[str, str], dict]:
        """The domain deny hook, when the lane's policy names `web_deny`, placed by `placed_hook`."""
        if not request.policy.web_deny:
            return {}, {}
        files, script = self.placed_hook(DOMAIN_HOOK, "domain deny hook", request, workspace)
        return files, pretool_hooks("Bash|WebFetch", script, *request.policy.web_deny)

    def scope_hooks(self, request: LaneRequest, workspace: Workspace, lane: str,
                    scope: Sequence[str]) -> tuple[dict[str, str], dict]:
        """The write scope hook (`claude_inbox_hook.py scope`), when `write_scope` gives one, placed by
        `placed_hook`: it denies Edit, Write and NotebookEdit outside the scope, which is on its argv."""
        if not scope:
            return {}, {}
        files, script = self.placed_hook(HOOK_SCRIPT, "write scope hook", request, workspace)
        return files, pretool_hooks("Edit|Write|NotebookEdit", script, "scope", lane, *scope)

    def placed_hook(self, script: Path, label: str, request: LaneRequest,
                    workspace: Workspace) -> tuple[dict[str, str], Path]:
        """`spec.files` and the path to run for a hook script bosun ships: placed in the lane folder like the
        inbox hook, or run from bosun's own copy here where no files are placed (the main checkout, the
        coordinator). A lane that cannot run it is refused rather than started without it: here without
        python3, or on another machine without a worktree."""
        if workspace.machine is None and shutil.which("python3") is None:
            raise PortError(f"{self.name}: the {label} needs python3 on this machine")
        if workspace.mode != "none" and request.role != "coordinator":
            rel = LANE_DIR / request.lane_id / script.name
            return {str(rel): script.read_text()}, Path(workspace.path) / rel
        if workspace.machine is None:
            return {}, script
        raise PortError(f"{self.name}: a lane on {workspace.machine} needs a worktree for its {label}")

    def resume(self, handle: LaneHandle) -> LaunchSpec | None:
        # Not supported yet: `claude --resume` needs the Claude session id, which bosun does not
        # record (the handle is orchestrator-opaque). The core falls back to a fresh launch.
        return None
