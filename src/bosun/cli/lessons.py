"""`bosun lessons search|read|add`."""

from __future__ import annotations

import argparse
import sys

from pathlib import Path
from typing import Any

from ..config import Config
from ..lessons import private_data, shared_data
from ..model import Lesson
from ..state import StateStore
from . import core
from .core import CliError, EXIT_OK, create, lane_caller, load, make_registry, resolve_project


def lessons_off_error(name: str) -> CliError:
    return CliError(f"lessons are off for {name}: it has no lessons store "
                    f'(set lessons = "<store>:<where>" in its .bosun/project.toml)')


def _store_from(setting: str, name: str, repo: Path, cfg: Config) -> Any:
    """The Lessons implementation a `"<store>:<where>"` setting names, with <where> as `target`."""
    kind, _, target = setting.partition(":")
    return create(make_registry(cfg), "Lessons", kind, {"repo": repo, "project": name, "target": target})


def lessons_store(name: str, repo: Path, cfg: Config) -> Any:
    """The project's own lessons store, built from its `lessons` setting ("<store>:<where>"). Unset:
    lessons are off for the project, and every lessons command says so and fails."""
    if not cfg.lessons:
        raise lessons_off_error(name)
    return _store_from(cfg.lessons, name, repo, cfg)


def shared_store(name: str, repo: Path, cfg: Config) -> Any | None:
    """The machine's shared lessons store (its `shared_lessons` setting), or None when none is
    configured: then only the project's own store is reached, exactly as before."""
    if not cfg.shared_lessons:
        return None
    return _store_from(cfg.shared_lessons, name, repo, cfg)


def chosen_store(shared: bool, name: str, repo: Path, cfg: Config) -> Any:
    """The shared lessons store (`--shared`; CliError when none is configured), else the project's own."""
    if not shared:
        return lessons_store(name, repo, cfg)
    store = shared_store(name, repo, cfg)
    if store is None:
        raise CliError('no shared lessons store is configured '
                       '(set shared_lessons = "<store>:<where>" in the machine config)')
    return store


def first_line(text: str, width: int = 100) -> str:
    line = next((x.strip() for x in text.splitlines() if x.strip() and not x.startswith("#")), "")
    return line if len(line) <= width else line[:width - 1] + "…"


def cmd_lessons_search(args: argparse.Namespace) -> int:
    name, repo = resolve_project(args.project)
    query = " ".join(args.words).strip()
    if not query:
        raise CliError("lessons search needs words to search for")
    if args.limit < 1:
        raise CliError("--limit must be 1 or more")
    cfg = load(repo)
    own = lessons_store(name, repo, cfg) if cfg.lessons else None
    shared = shared_store(name, repo, cfg)
    if own is None and shared is None:
        raise lessons_off_error(name)
    hits = [(False, lesson) for lesson in (own.search(query, args.limit) if own else ())]
    if shared is not None:
        hits += [(True, lesson) for lesson in shared.search(query, args.limit)]
    if not hits:
        print(f"no lessons in {name} match: {query}")
        return EXIT_OK
    mark = shared is not None  # only when a shared store is set is each hit marked with its store
    for is_shared, lesson in hits:
        label = f"{'shared' if is_shared else 'own'}  " if mark else ""
        print(f"{label}{lesson.id}  {lesson.title}")
        excerpt = first_line(lesson.body)
        if excerpt:
            print(f"    {excerpt}")
    return EXIT_OK


def cmd_lessons_read(args: argparse.Namespace) -> int:
    name, repo = resolve_project(args.project)
    lesson = chosen_store(args.shared, name, repo, load(repo)).read(args.id)
    if lesson is None:
        where = "the shared lessons store" if args.shared else f"{name}'s lessons store"
        raise CliError(f"no lesson {args.id!r} in {where}")
    print(f"# {lesson.title}\n\n{lesson.body.strip()}")
    return EXIT_OK


def cmd_lessons_add(args: argparse.Namespace) -> int:
    name, repo = resolve_project(None)  # only the caller's own project: no --project (other stores are read only)
    cfg = load(repo)
    store = chosen_store(args.shared, name, repo, cfg)
    why = lane_caller(name, cfg, StateStore())
    if why:
        raise CliError(f"not written: lanes never write lessons ({why}). Put the lesson in your report; "
                       "the coordinator records it")
    title = args.title.strip()
    if not title or len(title.splitlines()) > 1:
        raise CliError("--title is one line of text")
    if args.body is not None:
        body = args.body
    elif sys.stdin.isatty():
        raise CliError("lessons add needs the note's body: give it after --title, or on stdin")
    else:
        body = sys.stdin.read()
    if not body.strip():
        raise CliError("the note's body is empty")
    hits = [f"{kind} in the {where}" for where, text in (("title", title), ("body", body))
            for kind in private_data(text)]
    if args.shared:
        names = tuple(core.read_projects())
        hits += [f"{kind} in the {where}" for where, text in (("title", title), ("body", body))
                 for kind in shared_data(text, names)]
    if hits:
        raise CliError(f"not written: the note holds {'; '.join(hits)} (not shown). Say it without them")
    print(store.record(Lesson(title, body.strip() + "\n")))
    return EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    les = sub.add_parser("lessons", help="search, read and add to this project's lessons store and the shared one").add_subparsers(
        dest="sub", required=True, metavar="SUBCOMMAND")
    p = les.add_parser("search", help="this project's and the shared store's lessons that match some words")
    p.add_argument("words", nargs="+")
    p.add_argument("--limit", type=int, default=5, help="at most this many from each store (default 5)")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_lessons_search)
    p = les.add_parser("read", help="one lesson in full, by the id search prints")
    p.add_argument("id")
    p.add_argument("--project")
    p.add_argument("--shared", action="store_true", help="read from the shared store, not this project's")
    p.set_defaults(fn=cmd_lessons_read)
    p = les.add_parser("add", help="record a new lesson (coordinators only; refused from a lane)")
    p.add_argument("--title", required=True, help="one line")
    p.add_argument("body", nargs="?", help="the note (Markdown); read from stdin when left out")
    p.add_argument("--shared", action="store_true", help="write to the shared store, not this project's")
    p.set_defaults(fn=cmd_lessons_add)

