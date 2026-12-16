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
from ..model import NET_COMMAND_DENIES, LaneHandle, LaneRequest, LaunchSpec, Policy, Workspace
from ..pipeline import LANE_DIR, inbox_dir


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


def policy_permissions(policy: Policy, tokens: Mapping[str, str]) -> dict:
    """A lane policy as Claude Code `permissions` (docs/research/claude-permissions.md); {} for the empty
    policy, which is what a lane carries while the machine has policy off. `tokens` maps `{workspace}`,
    `{lane}` and `{tmp}` to absolute paths. Never `ask` and never a mode: the owner's mode decides the rest,
    and a lane denies instead of stopping at a prompt."""
    if policy == Policy():
        return {}

    def path(glob: str) -> str:  # a rule path: `//abs`, `~/x` and relative as written
        for token, value in tokens.items():
            glob = glob.replace(token, value)
        return "/" + glob if glob.startswith("/") else glob

    write = [w if any(c in w for c in "*?[") else w.rstrip("/") + "/**" for w in map(path, policy.write)]
    web = policy.web
    domains = [d.lower().removeprefix("*.") for d in policy.web_deny if "/" not in d]  # URLs: the hook's
    bash_deny = [*policy.bash_deny, *(() if policy.net_commands else NET_COMMAND_DENIES)]
    allow = [*(f"Edit({w})" for w in write), *(f"Bash({c})" for c in policy.bash_allow),
             *(f"WebFetch(domain:{d})" for d in (web if isinstance(web, tuple) else ()))]
    deny = [*(f"{tool}({path(g)})" for g in policy.read_deny for tool in ("Read", "Edit")),
            *(["WebFetch", "WebSearch"] if web == "none" else []),
            *(f"WebFetch(domain:{d})" for domain in domains for d in (domain, f"*.{domain}")),
            *(f"Bash({c})" for c in bash_deny)]
    roots = (w.split("*")[0].rstrip("/").removeprefix("/") for w in write)  # write roots outside the workspace
    outside = [r for r in roots if r.startswith("/") and not Path(r).is_relative_to(tokens["{workspace}"])]
    out = {"allow": allow, "deny": deny, "denyInsteadOfPrompting": True,
           "blockWritesOutsideWorkingDirectories": bool(write), "additionalDirectories": outside}
    return {k: list(dict.fromkeys(v)) if isinstance(v, list) else v for k, v in out.items() if v}


def domain_hooks(script: Path, deny: Sequence[str]) -> dict:
    """The `--settings` hooks that run the domain deny hook (at `script`) on every Bash and WebFetch call,
    with the lane's `web_deny` list on its argv."""
    command = shlex.join(["python3", str(script), *deny])
    return {"PreToolUse": [{"matcher": "Bash|WebFetch",
                            "hooks": [{"type": "command", "command": command, "timeout": 30}]}]}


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
        out = {}
        for tier, entry in self._table.items():
            harness, _, model = entry.partition(":")
            if harness == self.name and model:
                out[tier] = model
        return out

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
        if request.model is not None:
            harness, _, model = request.model.partition(":")
            if harness != self.name or not model:
                raise PortError(f"{self.name}: {request.model!r} is not a {self.name} model")
        else:
            entry = self._table.get(request.tier, "none")
            model = self.tiers().get(request.tier)
            if model is None:
                raise PortError(f"{self.name}: tier {request.tier!r} is mapped to {entry!r}, "
                                f"not a {self.name} model")
        model, settings = self.model_settings(model)
        argv = ["claude", "--model", model, *self._extra]
        first = f"Read {request.brief} and do what it says." if request.brief else task
        files = {}
        if self.inbox(request, workspace):
            rel = LANE_DIR / request.lane_id / HOOK_SCRIPT.name
            files[str(rel)] = HOOK_SCRIPT.read_text()
            settings = {**settings, **inbox_settings(Path(workspace.path) / rel,
                                                     inbox_dir(workspace.path, request.lane_id))}
        for more_files, hooks in (self.lane_hooks(request, workspace), self.policy_hooks(request, workspace)):
            if hooks:
                files.update(more_files)
                settings = {**settings, "hooks": merge_hooks(settings.get("hooks", {}), hooks)}
        tokens = {"{workspace}": str(workspace.path), "{lane}": str(Path(workspace.path) / LANE_DIR / request.lane_id),
                  "{tmp}": tempfile.gettempdir() if workspace.machine is None else "/tmp"}
        permissions = policy_permissions(request.policy, tokens)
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

    def model_settings(self, model: str) -> tuple[str, dict]:
        """For subclasses: the `--model` value for a model string, and the `--settings` keys it adds
        (besides the inbox hooks). Raises PortError for a string this harness cannot run."""
        return model, {}

    def lane_hooks(self, request: LaneRequest, workspace: Workspace) -> tuple[dict[str, str], dict]:
        """For subclasses: `spec.files` and `--settings` hooks the lane adds besides the inbox's."""
        return {}, {}

    def policy_hooks(self, request: LaneRequest, workspace: Workspace) -> tuple[dict[str, str], dict]:
        """The domain deny hook, when the lane's policy names `web_deny`: placed in the lane folder like
        the inbox hook, or run from bosun's own copy here where no files are placed (the main checkout,
        the coordinator). A lane that cannot run it is refused rather than started without it."""
        deny = request.policy.web_deny
        if not deny:
            return {}, {}
        if workspace.machine is None and shutil.which("python3") is None:
            raise PortError(f"{self.name}: the domain deny hook needs python3 on this machine")
        if workspace.mode != "none" and request.role != "coordinator":
            rel = LANE_DIR / request.lane_id / DOMAIN_HOOK.name
            return {str(rel): DOMAIN_HOOK.read_text()}, domain_hooks(Path(workspace.path) / rel, deny)
        if workspace.machine is None:
            return {}, domain_hooks(DOMAIN_HOOK, deny)
        raise PortError(f"{self.name}: a lane on {workspace.machine} with web_deny needs a worktree for its "
                        f"domain deny hook")

    def resume(self, handle: LaneHandle) -> LaunchSpec | None:
        # Not supported yet: `claude --resume` needs the Claude session id, which bosun does not
        # record (the handle is orchestrator-opaque). The core falls back to a fresh launch.
        return None
