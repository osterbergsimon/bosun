"""Configuration: the machine file and the project file, merged into one frozen Config.

Machine: ~/.config/bosun/config.toml. Project: <repo>/.bosun/project.toml. See docs/architecture.md
(Extensions). A project's list fields use "+name" (add) and "-name" (remove) against the machine list;
a project can never remove a gate the machine marks `required`. `[roles.<role>]` gives a lane role
the skills and tools its brief names; a project's table for a role replaces the machine's list per key,
or edits it when every entry is "+name" or "-name". `lessons` (a project's own lessons store) is set
only in the project file: the machine file may leave it empty, never give it a value. `shared_lessons`
(one shared store beside each project's own) is machine-only: the project file never sets it. `checks` (the
project's own local checks, each a command line run without a shell) and `checks_timeout` (seconds per
check) are project-only too: a ratchet item merges into the away branch only when every check passes.
`max_lanes` (the machine-wide lane cap across every registered project) is machine-only; unset means off.
`orchestrator` and `workspace` may be set in either file; a project's value wins. A project that names its
own orchestrator but no workspace gets the workspace that orchestrator declares, not the machine's.
A role's `[roles.<role>.policy]` layers over the built-in role defaults (src/bosun/policy_defaults.toml):
allows and write globs replace when given plain, or edit the lower layer with +x/-x; denies are a union
across layers and only an explicit -x removes one. The coordinator takes only a policy table. `policy`
(machine-only, false by default) records whether lanes turn policy on; a harness reads it at launch.
"""

from __future__ import annotations

import os
import shlex
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .model import NET_COMMAND_DENIES, ROLES, TIERS, Policy, split_model
from .registry import Registry

LIST_FIELDS = ("gates", "wrappers", "hooks")
DEFAULTED_LISTS = ("gates", "hooks")  # machine keys a machine file without them still gets the default of
MACHINE_KEYS = {"orchestrator", "harness", "tracker", "workspace", "gates", "wrappers", "hooks", "lessons",
                "shared_lessons", "extensions", "gate", "machine", "accept_lanes_from", "roles", "send_timeout",
                "environment", "max_lanes", "policy", "tiers"}
# Where another machine's bosun config is read from (relative to the home folder there) for its opt-in.
REMOTE_CONFIG_PATH = ".config/bosun/config.toml"
PROJECT_KEYS = {"key", "orchestrator", "workspace", "tiers", "gates", "wrappers", "hooks", "lessons", "gate", "roles", "checks", "away_checks", "checks_timeout", "reuse_checks", "away_ci", "merge", "environment"}
CHECKS_TIMEOUT = 1800.0  # seconds a project check may run before it counts as failed
# Seconds `lane send` waits for an inbox lane to take a message before it types it instead. An idle agent
# takes one in about a second and a busy one at its next step, seconds for most steps; 30 s covers those
# and still bounds the sender's wait. A lane inside a longer step gets the message typed, as before.
SEND_TIMEOUT = 30.0
LANE_ROLES = tuple(r for r in ROLES if r != "coordinator")  # the coordinator gets no brief to carry them
ROLE_KEYS = ("skills", "tools", "policy")
POLICY_KEYS = ("write", "read_deny", "web", "web_deny", "bash_allow", "bash_deny", "net_commands")
POLICY_LIST_FIELDS = ("write", "read_deny", "web_deny", "bash_allow", "bash_deny")
POLICY_DENY_FIELDS = ("read_deny", "web_deny", "bash_deny")
POLICY_DEFAULTS = Path(__file__).with_name("policy_defaults.toml")


class ConfigError(Exception):
    """The configuration is wrong. The message names the file and the key."""


@dataclass(frozen=True)
class ExtensionSpec:
    name: str
    module: str
    path: str | None = None


@dataclass(frozen=True)
class RoleKit:
    """What a lane role is told to use: skill names (folders in a harness's skill dirs) and tool names
    (free text: an MCP server, a program). Only config names them; the core passes them on as words."""
    skills: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    orchestrator: str = ""
    harness: str = ""
    tracker: str = ""  # "" means the CLI's default (beads)
    workspace: str = ""  # "" means the CLI's default (the orchestrator's, else git-worktree)
    gates: tuple[str, ...] = ()
    wrappers: tuple[str, ...] = ()
    hooks: tuple[str, ...] = ()
    lessons: str = ""
    shared_lessons: str = ""  # the machine's one shared store ("<store>:<where>"), beside each project's own
    extensions: tuple[ExtensionSpec, ...] = ()
    gate_options: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)  # without `required`
    required_gates: frozenset[str] = frozenset()
    project_key: str = ""
    tiers: Mapping[str, str] = field(default_factory=dict)  # tier -> "harness:model" or "none"; the machine's wins
    machine_tiers: Mapping[str, str] = field(default_factory=dict)  # the machine file's `tiers` (already in `tiers`)
    machine: str = ""  # this machine's name, as the machines it places lanes on know it; "" = unnamed
    accept_lanes_from: tuple[str, ...] = ()  # remote homes whose lanes may be placed here (opt-in)
    roles: Mapping[str, RoleKit] = field(default_factory=dict)  # lane role -> its skills and tools
    policies: Mapping[str, Policy] = field(default_factory=dict)  # every role -> its layered lane policy
    policy: bool = False  # machine: whether lanes turn policy on; off by default until a harness reads it
    checks: tuple[tuple[str, ...], ...] = ()  # the project's local checks, each an argv (no shell)
    away_checks: tuple[tuple[str, ...], ...] | None = None  # lighter checks for item merges and drop; None: `checks`
    checks_timeout: float = CHECKS_TIMEOUT  # seconds per check
    reuse_checks: bool = False  # an away merge may take a matching `bosun ratchet checks` pass; off: always runs them
    away_ci: str = "none"  # what item-PR CI an away merge needs: none, delta (no new red) or full (all green)
    merge: str = "squash"  # how `lane merge` merges a PR: squash, or merge (a merge commit)
    send_timeout: float = SEND_TIMEOUT  # machine: seconds an inbox lane has to take a message before it is typed
    max_lanes: int | None = None  # machine: cap on active lanes across every registered project; None = off
    # The environment the orchestrator drives (an opaque name, e.g. which server of the adapter's). Its
    # meaning lives in the adapter: the core passes it through, as it does `workspace`. "" means unset
    # (the adapter's default).
    environment: str = ""
    # Machine keys among DEFAULTED_LISTS whose value is the default: the machine file does not set them.
    defaulted: frozenset[str] = frozenset()


def default_machine_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "bosun" / "config.toml"


def _read(path: Path) -> dict[str, Any]:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: invalid TOML: {e}") from None


def _check_keys(data: Mapping[str, Any], allowed: set[str], path: Path) -> None:
    for k in data:
        if k not in allowed:
            raise ConfigError(f"{path}: unknown key {k!r}; one of {', '.join(sorted(allowed))}")


def _str(data: Mapping[str, Any], k: str, path: Path) -> str:
    v = data.get(k, "")
    if not isinstance(v, str):
        raise ConfigError(f"{path}: {k} must be a string")
    return v


def _names(data: Mapping[str, Any], k: str, path: Path) -> list[str]:
    v = data.get(k, [])
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        raise ConfigError(f"{path}: {k} must be a list of names")
    return v


def _checks(data: Mapping[str, Any], path: Path, key: str = "checks") -> tuple[tuple[str, ...], ...]:
    """`checks = ["python3 -m unittest", ...]`: each a command line, split as a POSIX shell would split
    words (shlex) but never run through one."""
    v = data.get(key, [])
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        raise ConfigError(f"{path}: {key} must be a list of command lines")
    out = []
    for line in v:
        try:
            out.append(tuple(shlex.split(line)))
        except ValueError as e:
            raise ConfigError(f"{path}: {key}: {line!r}: {e}") from None
    return tuple(out)


def _away_checks(data: Mapping[str, Any], path: Path) -> tuple[tuple[str, ...], ...] | None:
    """`away_checks`: the lighter list for an item's away merge and `drop`; unset is None (they use
    `checks`); empty is refused, since a merge must be gated by something."""
    if "away_checks" not in data:
        return None
    out = _checks(data, path, "away_checks")
    if not out:
        raise ConfigError(f"{path}: away_checks must name at least one command line; remove it to use checks")
    return out


def _reuse_checks(data: Mapping[str, Any], path: Path) -> bool:
    """`reuse_checks`: off unless the project says true (docs/ratchet.md: why it is off by default)."""
    v = data.get("reuse_checks", False)
    if not isinstance(v, bool):
        raise ConfigError(f"{path}: reuse_checks must be true or false")
    return v


AWAY_CI = ("none", "delta", "full")


def _away_ci(data: Mapping[str, Any], path: Path) -> str:
    """`away_ci`: what CI on an item's PR must show for its away merge (docs/ratchet.md, Checks); default none."""
    v = data.get("away_ci", "none")
    if v not in AWAY_CI:
        raise ConfigError(f"{path}: away_ci must be one of {', '.join(AWAY_CI)}")
    return v


MERGE = ("squash", "merge")


def _merge(data: Mapping[str, Any], path: Path) -> str:
    """`merge`: how `bosun lane merge` merges a lane's PR (docs/architecture.md, The CLI); default squash."""
    v = data.get("merge", "squash")
    if v not in MERGE:
        raise ConfigError(f"{path}: merge must be one of {', '.join(MERGE)}")
    return v


def missing_checks(checks: tuple[tuple[str, ...], ...], repo: Path) -> list[str]:
    """The checks (as command lines) whose first word is not found: on PATH, or, when it holds a `/`, as
    an executable file relative to `repo`. Best-effort: it looks at the repo folder as it is now, not at
    the trial checkout of the integration branch that the away merge runs the check in. A warning's input,
    never a gate."""
    def found(word: str) -> bool:
        if "/" not in word:
            return shutil.which(word) is not None
        path = repo / word
        return path.is_file() and os.access(path, os.X_OK)
    return [shlex.join(argv) for argv in checks if not found(argv[0])]


def _checks_timeout(data: Mapping[str, Any], path: Path) -> float:
    v = data.get("checks_timeout", CHECKS_TIMEOUT)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        raise ConfigError(f"{path}: checks_timeout must be a number of seconds above 0")
    return float(v)


def _send_timeout(data: Mapping[str, Any], path: Path) -> float:
    v = data.get("send_timeout", SEND_TIMEOUT)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 3600:
        raise ConfigError(f"{path}: send_timeout must be a number of seconds from 0 to 3600")
    return float(v)


def _max_lanes(data: Mapping[str, Any], path: Path) -> int | None:
    if "max_lanes" not in data:
        return None
    v = data["max_lanes"]
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise ConfigError(f"{path}: max_lanes must be a positive integer")
    return v


def _policy_flag(data: Mapping[str, Any], path: Path) -> bool:
    v = data.get("policy", False)
    if not isinstance(v, bool):
        raise ConfigError(f"{path}: policy must be true or false")
    return v


def _check_gate_option_names(tables: Mapping[str, Mapping[str, Any]], path: Path) -> None:
    """`max_lanes` is a top-level machine setting and `projects` is not configurable: neither is a
    [gate.lane-cap] option."""
    for name, opts in tables.items():
        if name != "lane-cap":
            continue
        bad = sorted(set(opts) & {"max_lanes", "projects"})
        if bad:
            raise ConfigError(f"{path}: gate.{name}: {', '.join(bad)} cannot be set as gate options; "
                              "max_lanes is a top-level machine setting")


LANE_CAP_DEFAULTS: Mapping[str, Any] = {"max": 3, "reviewers": 2}


def _whole_caps(opts: Mapping[str, Any], path: Path) -> None:
    """A required lane-cap's machine `max`, `reviewers` and `per_tier` caps are whole numbers."""
    tiers = opts.get("per_tier", {})
    checks = [(n, opts[n]) for n in LANE_CAP_DEFAULTS if n in opts]
    checks += [(f"per_tier.{t}", v) for t, v in tiers.items()] if isinstance(tiers, Mapping) else [("per_tier", None)]
    for name, value in checks:
        if not (type(value) is int and value >= 0):
            raise ConfigError(f"{path}: gate.lane-cap: {name} must be a whole number of 0 or more")


def _check_tightens(machine: Mapping[str, Any], opts: Mapping[str, Any], path: Path) -> None:
    """A project's [gate.lane-cap] when the machine marks the gate required: `max`, `reviewers` and each
    `per_tier` cap at most the machine's (or the default), and every tier the machine caps still capped."""
    tiers, mine = machine.get("per_tier", {}), opts.get("per_tier", {})
    checks = [(n, opts[n], machine.get(n, default)) for n, default in LANE_CAP_DEFAULTS.items() if n in opts]
    if not isinstance(mine, Mapping):
        checks.append(("per_tier", None, None))  # not a table: refused
    elif "per_tier" in opts:
        checks += [(f"per_tier.{t}", mine.get(t), tiers.get(t)) for t in sorted({*mine, *tiers})]
    for name, value, limit in checks:  # a whole number, no higher than the machine's limit
        if not (type(value) is int and value >= 0 and (limit is None or value <= limit)):
            raise ConfigError(f"{path}: gate.lane-cap: {name} may only be lowered here: the machine config "
                              "marks the gate required")


def _gate_tables(data: Mapping[str, Any], path: Path) -> dict[str, dict[str, Any]]:
    gate = data.get("gate", {})
    if not isinstance(gate, dict) or not all(isinstance(v, dict) for v in gate.values()):
        raise ConfigError(f"{path}: [gate.<name>] must be tables")
    return {n: dict(v) for n, v in gate.items()}


def _extensions(data: Mapping[str, Any], path: Path) -> tuple[ExtensionSpec, ...]:
    table = data.get("extensions", {})
    if not isinstance(table, dict):
        raise ConfigError(f"{path}: [extensions] must be a table")
    out = []
    for name, spec in table.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"{path}: extensions.{name} must be a table with module (and path)")
        _check_keys(spec, {"module", "path"}, path)
        module = spec.get("module")
        ext_path = spec.get("path")
        if not isinstance(module, str) or not module:
            raise ConfigError(f"{path}: extensions.{name} needs a module")
        if ext_path is not None and not isinstance(ext_path, str):
            raise ConfigError(f"{path}: extensions.{name}.path must be a string")
        out.append(ExtensionSpec(name, module, ext_path))
    return tuple(out)


def _merge_list(field_name: str, machine: list[str], edits: list[str], required: frozenset[str],
                path: Path) -> list[str]:
    result = list(machine)
    for e in edits:
        op, name = e[:1], e[1:]
        if op not in ("+", "-") or not name:
            raise ConfigError(f"{path}: {field_name} entry {e!r} must be +name or -name")
        if op == "+":
            if name not in result:
                result.append(name)
        else:
            if field_name == "gates" and name in required:
                raise ConfigError(f"{path}: cannot remove gate {name!r}: the machine config marks it required")
            if name not in result:
                raise ConfigError(f"{path}: {field_name} -{name}: {name!r} is not in the machine list "
                                  f"({', '.join(result) or 'empty'})")
            result.remove(name)
    return result


def _role_tables(data: Mapping[str, Any], path: Path) -> dict[str, dict[str, Any]]:
    table = data.get("roles", {})
    if not isinstance(table, dict):
        raise ConfigError(f"{path}: [roles] must be a table")
    out = {}
    for role, spec in table.items():
        if role not in ROLES:
            raise ConfigError(f"{path}: unknown role {role!r} in [roles]; one of {', '.join(ROLES)}")
        if not isinstance(spec, dict):
            raise ConfigError(f"{path}: roles.{role} must be a table with skills, tools and policy")
        allowed = ("policy",) if role == "coordinator" else ROLE_KEYS
        for k in spec:
            if k not in allowed:
                if role == "coordinator":
                    raise ConfigError(f"{path}: roles.{role}: unknown key {k!r}; the coordinator takes only policy")
                raise ConfigError(f"{path}: roles.{role}: unknown key {k!r}; one of {', '.join(ROLE_KEYS)}")
        out[role] = {k: _names(spec, k, path) for k in ("skills", "tools") if k in spec}
        if "policy" in spec:
            out[role]["policy"] = _policy_layer(role, spec["policy"], path)
    return out


def _merge_role(role: str, key: str, machine: list[str], project: list[str], path: Path) -> list[str]:
    """A project's list replaces the machine's, or edits it when every entry is +name or -name."""
    if not _edit_mode(f"roles.{role}.{key}", project, path):
        return list(project)
    return _merge_list(f"roles.{role}.{key}", machine, project, frozenset(), path)


def _policy_layer(role: str, table: object, path: Path) -> dict[str, Any]:
    """Validate one `[roles.<role>.policy]` table into its fields (list entries are kept raw for edits)."""
    if not isinstance(table, Mapping):
        raise ConfigError(f"{path}: roles.{role}.policy must be a table")
    for k in table:
        if k not in POLICY_KEYS:
            raise ConfigError(f"{path}: roles.{role}.policy: unknown key {k!r}; one of {', '.join(POLICY_KEYS)}")
    out: dict[str, Any] = {}
    for key in POLICY_LIST_FIELDS:
        if key not in table:
            continue
        v = table[key]
        if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
            raise ConfigError(f"{path}: roles.{role}.policy.{key} must be a list of globs")
        if key == "web_deny":  # a +x/-x edit names the entry after its mark
            from .builtin.domain_deny_hook import entry as web_deny_entry  # late: builtin imports config
            bad = [x for x in v if web_deny_entry(x[1:] if x[:1] in ("+", "-") else x) is None]
            if bad:
                raise ConfigError(f"{path}: roles.{role}.policy.web_deny: {bad[0]!r} is not a host name, "
                                  "*.host or http(s) URL")
        out[key] = list(v)
    if "web" in table:
        v = table["web"]
        if isinstance(v, str) and v in ("*", "none"):
            out["web"] = v
        elif isinstance(v, list) and all(isinstance(x, str) and x for x in v):
            out["web"] = list(v)
        else:
            raise ConfigError(f'{path}: roles.{role}.policy.web must be "*", "none" or a list of domains')
    if "net_commands" in table:
        v = table["net_commands"]
        if not isinstance(v, bool):
            raise ConfigError(f"{path}: roles.{role}.policy.net_commands must be true or false")
        out["net_commands"] = v
    return out


def _edit_mode(field_name: str, entries: list[str], path: Path) -> bool:
    """Whether a list edits the one below it (every entry +name or -name) rather than replacing it."""
    marks = [e[:1] in ("+", "-") for e in entries]
    if any(marks) and not all(marks):
        raise ConfigError(f"{path}: {field_name} mixes +/- edits and plain names; use one or the other")
    return bool(entries) and all(marks)


def _empty_policy_state() -> dict[str, Any]:
    return {"write": [], "read_deny": [], "web": "*", "web_deny": [], "bash_allow": [], "bash_deny": [],
            "net_commands": True}


def _apply_policy(state: dict[str, Any], layer: Mapping[str, Any], role: str, path: Path) -> None:
    """Apply one parsed policy layer to `state` in place: denies union (or +/- edit), allows and write
    replace (or +/- edit), web and net_commands override; net_commands off adds NET_COMMAND_DENIES."""
    if "net_commands" in layer:
        new = layer["net_commands"]
        if new != state["net_commands"]:
            if new:
                state["bash_deny"] = [p for p in state["bash_deny"] if p not in NET_COMMAND_DENIES]
            else:
                for p in NET_COMMAND_DENIES:
                    if p not in state["bash_deny"]:
                        state["bash_deny"].append(p)
            state["net_commands"] = new
    for key in POLICY_LIST_FIELDS:
        if key not in layer:
            continue
        entries = layer[key]
        if _edit_mode(f"roles.{role}.policy.{key}", entries, path):
            state[key] = _merge_list(f"roles.{role}.policy.{key}", state[key], entries, frozenset(), path)
        elif key in POLICY_DENY_FIELDS:
            for name in entries:  # a plain deny list is a union with the lower layers
                if name not in state[key]:
                    state[key].append(name)
        else:
            state[key] = list(entries)
    if "web" in layer:
        v = layer["web"]
        if isinstance(v, str):
            state["web"] = v
        elif _edit_mode(f"roles.{role}.policy.web", v, path):
            if isinstance(state["web"], str):
                raise ConfigError(f"{path}: roles.{role}.policy.web: +/- edits need a domain list, "
                                  f'not {state["web"]!r}')
            state["web"] = _merge_list(f"roles.{role}.policy.web", state["web"], v, frozenset(), path)
        else:
            state["web"] = list(v)


def _policy_from_state(state: Mapping[str, Any]) -> Policy:
    web = state["web"]
    return Policy(write=tuple(state["write"]), read_deny=tuple(state["read_deny"]),
                  web=web if isinstance(web, str) else tuple(web),
                  web_deny=tuple(state["web_deny"]),
                  bash_allow=tuple(state["bash_allow"]), bash_deny=tuple(state["bash_deny"]),
                  net_commands=state["net_commands"])


def _builtin_policy_states() -> dict[str, dict[str, Any]]:
    """Each role's built-in policy state, read from the shipped defaults data file."""
    path = POLICY_DEFAULTS
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: invalid built-in policy defaults: {e}") from None
    _check_keys(data, {"common", "roles"}, path)
    common, roles = data.get("common", {}), data.get("roles", {})
    if not isinstance(common, Mapping):
        raise ConfigError(f"{path}: [common] must be a table")
    if not isinstance(roles, Mapping) or not all(isinstance(v, Mapping) for v in roles.values()):
        raise ConfigError(f"{path}: [roles] must map each role to a table")
    if set(roles) != set(ROLES):
        missing, extra = sorted(set(ROLES) - set(roles)), sorted(set(roles) - set(ROLES))
        raise ConfigError(f"{path}: [roles] must have one table per role (missing: {', '.join(missing) or 'none'}; "
                          f"unknown: {', '.join(extra) or 'none'})")
    base = _empty_policy_state()
    _apply_policy(base, _policy_layer("common", common, path), "common", path)
    out = {}
    for role in ROLES:
        state = {k: (list(v) if isinstance(v, list) else v) for k, v in base.items()}
        _apply_policy(state, _policy_layer(role, roles[role], path), role, path)
        out[role] = state
    return out


def check_tiers(table: object, path: str | Path) -> dict[str, str]:
    """A tier table: each tier maps to "harness:model" or "none". ConfigError names `path` otherwise."""
    if not isinstance(table, Mapping):
        raise ConfigError(f"{path}: tiers must be a table")
    out = {}
    for tier, value in table.items():
        if tier not in TIERS:
            raise ConfigError(f"{path}: unknown tier {tier!r}; one of {', '.join(TIERS)}")
        if value != "none" and not all(split_model(value)):
            raise ConfigError(f'{path}: tier {tier} = {value!r} must be "harness:model" or "none"')
        out[tier] = value
    return out


def tier_harness(tiers: Mapping[str, str], tier: str) -> str | None:
    """The harness a tier runs on: the prefix of its "harness:model", or None for "none" (no lane on it)."""
    entry = tiers.get(tier, "none")
    return None if entry == "none" else entry.partition(":")[0]


def check_model(value: object, path: str) -> tuple[str, str]:
    """The "harness:model" `bosun lane open --model` gives -> (harness, model); ConfigError names `path`
    otherwise."""
    harness, model = split_model(value)
    if not harness:
        raise ConfigError(f'{path}: {value!r} must be "harness:model"')
    return harness, model


def load_config(repo: str | Path | None = None, machine_path: str | Path | None = None,
                defaults: Mapping[str, Any] | None = None, default_orchestrator: str = "") -> Config:
    """Load the machine file and, when `repo` is given, its .bosun/project.toml.

    A missing machine file reads as `defaults` (machine-file keys; empty when not given). A machine file
    that does not set `gates` or `hooks` gets `defaults`' value for that key; an explicit empty list
    turns it off. Its other keys have no default.
    `default_orchestrator` is what a machine file without `orchestrator` resolves to: a project naming
    that one keeps the machine's workspace, as one naming the machine's set orchestrator does."""
    mpath = Path(machine_path) if machine_path is not None else default_machine_path()
    mdata = _read(mpath)
    defaults = defaults or {}
    if not mdata and not mpath.exists():
        mdata = dict(defaults)
    defaulted = frozenset(k for k in DEFAULTED_LISTS if k in defaults and k not in mdata)
    mdata = {**mdata, **{k: defaults[k] for k in defaulted}}
    if not mpath.exists():
        defaulted = frozenset(k for k in DEFAULTED_LISTS if k in defaults)
    _check_keys(mdata, MACHINE_KEYS, mpath)

    gate_tables = _gate_tables(mdata, mpath)
    _check_gate_option_names(gate_tables, mpath)
    required = set()
    for name, opts in gate_tables.items():
        flag = opts.pop("required", False)
        if not isinstance(flag, bool):
            raise ConfigError(f"{mpath}: gate.{name}.required must be true or false")
        if flag:
            required.add(name)
    if "lane-cap" in required:
        _whole_caps(gate_tables.get("lane-cap", {}), mpath)
    gates = _names(mdata, "gates", mpath)
    for name in sorted(required):
        if name not in gates:
            raise ConfigError(f"{mpath}: gate {name!r} is marked required but is not in gates")

    lists = {f: _names(mdata, f, mpath) for f in LIST_FIELDS}
    orchestrator, harness, tracker, workspace = (
        _str(mdata, k, mpath) for k in ("orchestrator", "harness", "tracker", "workspace"))
    environment = _str(mdata, "environment", mpath)
    if _str(mdata, "lessons", mpath):
        # Each project has its own store: one machine-wide value would make every project share it.
        raise ConfigError(f"{mpath}: lessons is set per project, in <repo>/.bosun/project.toml, never "
                          "machine-wide (projects never share a lessons store)")
    lessons = ""
    shared_lessons = _str(mdata, "shared_lessons", mpath)
    if shared_lessons:
        kind, sep, target = (part.strip() for part in shared_lessons.partition(":"))
        if not (sep and kind and target):
            raise ConfigError(f'{mpath}: shared_lessons = {shared_lessons!r} must be "<store>:<where>"')
        shared_lessons = f"{kind}:{target}"
    project_key, tiers = "", {}
    machine_tiers = check_tiers(mdata.get("tiers", {}), mpath)
    checks: tuple[tuple[str, ...], ...] = ()
    away_checks: tuple[tuple[str, ...], ...] | None = None
    checks_timeout = CHECKS_TIMEOUT
    reuse_checks = False
    away_ci, merge = "none", "squash"
    policy_states = _builtin_policy_states()
    roles = _role_tables(mdata, mpath)
    for role, spec in roles.items():
        if "policy" in spec:
            _apply_policy(policy_states[role], spec["policy"], role, mpath)
        for key, names in spec.items():
            if key == "policy":
                continue
            if any(n[:1] in ("+", "-") for n in names):
                raise ConfigError(f"{mpath}: roles.{role}.{key}: only a project's table can use +name or -name")

    if repo is not None:
        ppath = Path(repo) / ".bosun" / "project.toml"
        pdata = _read(ppath)
        _check_keys(pdata, PROJECT_KEYS, ppath)
        project_key = _str(pdata, "key", ppath)
        own_orchestrator, own_workspace = _str(pdata, "orchestrator", ppath), _str(pdata, "workspace", ppath)
        own_environment = _str(pdata, "environment", ppath)
        if own_orchestrator and own_orchestrator != (orchestrator or default_orchestrator):
            # The machine's workspace goes with the machine's orchestrator: an unset one follows this one's.
            # So does the machine's environment.
            orchestrator, workspace, environment = own_orchestrator, own_workspace, own_environment
        else:
            workspace, environment = own_workspace or workspace, own_environment or environment
        tiers = check_tiers(pdata.get("tiers", {}), ppath)
        for f in LIST_FIELDS:
            lists[f] = _merge_list(f, lists[f], _names(pdata, f, ppath), frozenset(required), ppath)
        lessons = _str(pdata, "lessons", ppath)
        checks, checks_timeout = _checks(pdata, ppath), _checks_timeout(pdata, ppath)
        away_checks, reuse_checks = _away_checks(pdata, ppath), _reuse_checks(pdata, ppath)
        away_ci, merge = _away_ci(pdata, ppath), _merge(pdata, ppath)
        project_gates = _gate_tables(pdata, ppath)
        _check_gate_option_names(project_gates, ppath)
        for name, opts in project_gates.items():
            if "required" in opts:
                raise ConfigError(f"{ppath}: gate.{name}.required can only be set in the machine config")
            if name == "lane-cap" and name in required:
                _check_tightens(gate_tables.get(name, {}), opts, ppath)
            gate_tables.setdefault(name, {}).update(opts)
        for role, spec in _role_tables(pdata, ppath).items():
            mine = roles.setdefault(role, {})
            for key, value in spec.items():
                if key == "policy":
                    _apply_policy(policy_states[role], value, role, ppath)
                else:
                    mine[key] = _merge_role(role, key, mine.get(key, []), value, ppath)

    return Config(
        machine=_str(mdata, "machine", mpath), accept_lanes_from=tuple(_names(mdata, "accept_lanes_from", mpath)),
        orchestrator=orchestrator, harness=harness, tracker=tracker, workspace=workspace,
        gates=tuple(lists["gates"]), wrappers=tuple(lists["wrappers"]), hooks=tuple(lists["hooks"]),
        lessons=lessons, shared_lessons=shared_lessons, extensions=_extensions(mdata, mpath),
        gate_options={k: dict(v) for k, v in gate_tables.items()},
        required_gates=frozenset(required), project_key=project_key,
        tiers={**tiers, **machine_tiers}, machine_tiers=dict(machine_tiers),
        roles={r: RoleKit(tuple(spec.get("skills", ())), tuple(spec.get("tools", ())))
               for r, spec in roles.items() if spec.get("skills") or spec.get("tools")},
        policies={r: _policy_from_state(state) for r, state in policy_states.items()},
        checks=checks, away_checks=away_checks, checks_timeout=checks_timeout,
        reuse_checks=reuse_checks, away_ci=away_ci, merge=merge, send_timeout=_send_timeout(mdata, mpath),
        max_lanes=_max_lanes(mdata, mpath), environment=environment, policy=_policy_flag(mdata, mpath),
        defaulted=defaulted,
    )


def accepted_homes(text: str, source: str) -> tuple[str, ...]:
    """The remote homes a machine's config text (`accept_lanes_from`) lets place lanes on it.
    ConfigError names `source` when the text is not a valid machine config."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{source}: invalid TOML: {e}") from None
    _check_keys(data, MACHINE_KEYS, Path(source))
    return tuple(_names(data, "accept_lanes_from", Path(source)))


def _lessons_name(value: str) -> str:
    return value.partition(":")[0]


def check_names(config: Config, registry: Registry) -> None:
    """Raise ConfigError for any configured name the registry does not have."""
    wanted = [("Gate", config.gates), ("Wrapper", config.wrappers), ("Hook", config.hooks),
              ("Orchestrator", [config.orchestrator] if config.orchestrator else []),
              ("Harness", [config.harness] if config.harness else []),
              ("Tracker", [config.tracker] if config.tracker else []),
              ("Workspace", [config.workspace] if config.workspace else []),
              ("Lessons", [_lessons_name(config.lessons)] if config.lessons else []),
              ("Lessons", [_lessons_name(config.shared_lessons)] if config.shared_lessons else [])]
    for port, names in wanted:
        known = registry.names(port)
        for n in names:
            if n not in known:
                raise ConfigError(f"no {port} named {n!r} (registered: {', '.join(known) or 'none'})")


def build_registry(config: Config, registry: Registry | None = None, check: bool = False) -> Registry:
    """Load the configured extensions into `registry` (a new one by default).

    With check=True, every configured name must then be registered (register built-ins first).
    """
    reg = registry if registry is not None else Registry()
    for ext in config.extensions:
        try:
            reg.load_extension(ext.module, ext.path)
        except ImportError as e:
            raise ConfigError(f"extension {ext.name!r}: cannot import {ext.module!r}: {e}") from None
    if check:
        check_names(config, reg)
    return reg
