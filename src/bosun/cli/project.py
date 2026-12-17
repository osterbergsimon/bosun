"""`bosun project init` and `bosun project list`."""

from __future__ import annotations

import argparse
import json
import re

from pathlib import Path
from typing import Mapping, Sequence

from ..config import ConfigError, _checks, check_tiers, load_config
from ..model import TIERS
from ..state import check_name
from . import core
from .core import (CliError, EXIT_OK, _git, default_tiers, load, make_registry, print_json, projects_path,
                   write_projects)


def parse_tiers(items: Sequence[str] | None, defaults: Mapping[str, str]) -> dict[str, str]:
    tiers = dict(defaults)
    for item in items or ():
        for part in item.split(","):
            tier, sep, value = part.strip().partition("=")
            if not sep or tier not in TIERS:
                raise CliError(f"--tiers {part!r}: want tier=harness:model or tier=none ({', '.join(TIERS)})")
            try:
                value.encode()  # an undecodable argv byte is a lone surrogate, which no TOML file can hold
                tiers.update(check_tiers({tier: value}, "--tiers"))
            except (ConfigError, UnicodeEncodeError):
                raise CliError(f"--tiers {part!r}: want tier=harness:model or tier=none") from None
    return tiers


def parse_checks(items: Sequence[str] | None) -> list[str]:
    checks = list(items or ())
    for line in checks:
        try:
            line.encode()  # a lone surrogate, as in parse_tiers
            _checks({"checks": [line]}, "--check")  # the loader's own rule
        except (ConfigError, UnicodeEncodeError):
            raise CliError(f"--check {line!r}: want a command line, quotes closed") from None
    return checks


def toml_str(value: str) -> str:
    # TOML rejects JSON's surrogate pairs, so write characters as they are; a raw DEL it rejects too.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def cmd_project_init(args: argparse.Namespace) -> int:
    start = Path(args.repo or ".").expanduser().resolve()
    top = _git(["rev-parse", "--show-toplevel"], start) if start.is_dir() else None
    if top is None:
        raise CliError(f"{start} is not a git repository")
    repo = Path(top).resolve()
    name = args.name or re.sub(r"[^A-Za-z0-9._-]+", "-", repo.name).strip(".-")
    try:
        check_name("project", name)
    except ValueError as e:
        raise CliError(f"{e}; pass --name") from None
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,9}", args.key):
        raise CliError(f"--key {args.key!r}: want a short word of letters and digits, like ORC")
    projects = core.read_projects()
    if name in projects and projects[name].resolve() != repo:
        raise CliError(f"project {name!r} is already registered at {projects[name]}; pass --name")

    toml = repo / ".bosun" / "project.toml"
    if toml.exists() and not args.force:
        print(f"bosun: kept {toml} (exists; --force rewrites it)")
    else:
        cfg = load(None)
        tiers = parse_tiers(args.tiers, default_tiers(make_registry(cfg), cfg))
        checks = parse_checks(args.check)
        toml.parent.mkdir(parents=True, exist_ok=True)
        body = ", ".join(f"{t} = {toml_str(tiers[t])}" for t in TIERS)
        text = f"key = {json.dumps(args.key)}\ntiers = {{ {body} }}\n"
        if checks:
            text += f"checks = [{', '.join(map(toml_str, checks))}]\n"
        toml.write_text(text, encoding="utf-8")
        print(f"bosun: wrote {toml}")
    load_config(repo)  # validate what is there now

    gitignore = repo / ".gitignore"
    lines = gitignore.read_text().splitlines() if gitignore.exists() else []
    if not any(l.strip() in (".bosun/lanes/", ".bosun/lanes", "/.bosun/lanes/", "/.bosun/lanes") for l in lines):
        prefix = "" if not lines or gitignore.read_text().endswith("\n") else "\n"
        with open(gitignore, "a") as f:
            f.write(f"{prefix}# bosun: lane briefs and reports\n.bosun/lanes/\n")
        print(f"bosun: added .bosun/lanes/ to {gitignore}")

    projects[name] = repo
    write_projects(projects)
    print(f"bosun: registered {name} -> {repo} in {projects_path()}")
    print("bosun: commit .bosun/project.toml and .gitignore so lanes branch from them")
    return EXIT_OK


def cmd_project_list(args: argparse.Namespace) -> int:
    rows = []
    for n, repo in sorted(core.read_projects().items()):
        try:
            key = load_config(repo).project_key
        except ConfigError:
            key = ""
        rows.append({"name": n, "repo": str(repo), "key": key or None})
    if args.json:
        print_json(rows)
        return EXIT_OK
    if not rows:
        print("no bosun projects yet; run `bosun project init --key KEY` in a repo")
    for r in rows:
        print(f"{r['name']}  {r['key'] or '-'}  {r['repo']}")
    return EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    proj = sub.add_parser("project", help="register projects").add_subparsers(dest="sub", required=True,
                                                                              metavar="SUBCOMMAND")
    p = proj.add_parser("init", help="write <repo>/.bosun/project.toml and register the repo")
    p.add_argument("repo", nargs="?")
    p.add_argument("--key", required=True, help="short prefix for lane ids, e.g. ORC")
    p.add_argument("--name", help="project name (default: the repo folder's name)")
    p.add_argument("--tiers", action="append", metavar="TIER=HARNESS:MODEL",
                   help="set tiers, e.g. swift=none (repeatable, comma-separated); the rest come from "
                        "the machine's default harness")
    p.add_argument("--check", action="append", metavar="COMMAND",
                   help="a local check an away merge runs, without a shell (repeatable, kept in order)")
    p.add_argument("--force", action="store_true", help="rewrite an existing project.toml")
    p.set_defaults(fn=cmd_project_init)
    p = proj.add_parser("list", help="registered projects")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_project_list)

