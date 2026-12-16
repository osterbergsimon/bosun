"""bosun's teammate guard for a Claude Code agent team: a PreToolUse hook script, standard library only.

The claude-team harness places this file in the lane folder (`spec.files`) and runs it, with no arguments, on
every PreToolUse. A team's teammates share the lane's one worktree, branch and git index; only the lead writes
git state (personas/team-lead.md, "Teammate rules"). Personas ask; this hook enforces.

Input that carries `agent_id` is a teammate's (or a subagent's: hook input cannot tell them apart). For it the
hook denies a git write, branch, stash, worktree, push or PR, an Agent call that asks for isolation, the
worktree tools, and a file tool or shell write into a `.git` folder. Input without `agent_id` is the lead's
and passes untouched. A pass prints nothing; a deny prints the PreToolUse JSON decision, with a reason that
tells the teammate to hand the step to the lead.

Shell commands are read as a shell would split them: every part of a chain (`;`, `&&`, `||`, `|`, `&`,
newlines, subshells, `$(...)` and backticks, also inside double quotes), each `sh -c` / `bash -c` script and
`eval` text, behind wrappers such as `env`, `sudo`, `timeout` or `xargs`. git is allowed only the subcommands
known to read (an unknown one, such as an alias, is denied); `gh` may read but not open, change or merge a PR.
A command that cannot be split (an unclosed quote) is denied: deny when unsure. Not seen: what a script file
run by a shell or an interpreter does.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys

REASON = ("bosun: teammates make no git writes ({what}): no commits, branches, stashes, worktrees, pushes or "
          "PRs. Hand this step to the lead: tell the lead what you changed and what it should do.")

SEPARATORS = set(";&|()")
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "fish"}
INTERPRETERS = {"python", "python3", "node", "perl", "ruby", "deno", "bun"}
WRITERS = {"rm", "mv", "cp", "ln", "tee", "touch", "truncate", "chmod", "chown", "install", "rsync", "dd",
           "sed", "unlink", "rmdir", "mkdir"}
PREFIXES = {"!", "{", "}", "if", "then", "else", "elif", "do", "while", "until", "time", "exec", "command",
            "builtin", "nohup", "noglob", "setsid", "chronic"}
# wrapper -> its options that take a separate value; the wrapper's own options are skipped
WRAPPERS = {
    "env": {"-u", "--unset", "-C", "--chdir"},
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-U", "-r", "-t", "-T"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "-t"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "xargs": {"-I", "-i", "-n", "-P", "-L", "-l", "-d", "-E", "-e", "-s", "-a", "--arg-file", "--delimiter",
              "--max-args", "--max-procs", "--max-lines", "--max-chars", "--replace", "--eof"},
    "stdbuf": set(), "doas": {"-u", "-C"}, "nsenter": set(), "flock": {"-w", "--timeout", "-E"},
}

GIT_READS = {"status", "log", "diff", "show", "blame", "annotate", "grep", "ls-files", "ls-tree", "ls-remote",
             "rev-parse", "rev-list", "describe", "shortlog", "cat-file", "merge-base", "name-rev", "for-each-ref",
             "show-ref", "check-ignore", "check-attr", "check-ref-format", "var", "version", "help",
             "count-objects", "diff-tree", "diff-files", "diff-index", "whatchanged", "range-diff", "format-patch",
             "archive", "cherry", "show-branch", "verify-commit", "verify-tag", "fsck", "difftool",
             "get-tar-commit-id"}
GIT_VALUED = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix",
              "--list-cmds", "--attr-source"}
REF_VALUED = {"--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort", "--format",
              "--color", "--column", "--abbrev"}
BRANCH_WRITES = {"-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "-f", "--force", "-u",
                 "--set-upstream-to", "--unset-upstream", "--edit-description", "-t", "--track", "--no-track",
                 "--create-reflog", "--recurse-submodules"}
TAG_WRITES = {"-d", "--delete", "-a", "--annotate", "-s", "--sign", "-u", "--local-user", "-f", "--force",
              "-m", "--message", "-F", "--file", "-e", "--edit"}
GH_READS = {"pr": {"view", "list", "diff", "checks", "status"}, "repo": {"view", "list"},
            "release": {"view", "list", "download"}}
CODE_HINT = re.compile(r"\b(git|gh)\b")
CODE_WRITE = re.compile(r"\b(commit|push|checkout|switch|stash|rebase|reset|worktree|merge|pull|cherry-pick|"
                        r"revert|tag|branch|add|am|pr|update-ref)\b")


class Unsure(Exception):
    """The command cannot be read with confidence."""


def decision(data: object) -> str | None:
    """None to let the tool call pass, or why it is denied."""
    if not isinstance(data, dict) or not data.get("agent_id"):
        return None  # the lead's own call (or no hook input at all): never touched
    tool = data.get("tool_name") or ""
    args = data.get("tool_input")
    args = args if isinstance(args, dict) else {}
    if tool in ("EnterWorktree", "ExitWorktree"):
        return f"the {tool} tool"
    if tool in ("Agent", "Task") and args.get("isolation"):
        return f"an agent with isolation {args.get('isolation')!r}"
    for key in ("file_path", "notebook_path", "path"):
        if tool not in ("Read", "Glob", "Grep") and isinstance(args.get(key), str) and in_git_dir(args[key]):
            return f"{tool} into a .git folder"
    command = args.get("command")
    if isinstance(command, str):
        try:
            return shell(command)
        except (Unsure, ValueError, RecursionError) as e:
            return f"a command that cannot be checked ({e or 'unclear quoting'})"
    return None


def in_git_dir(path: str) -> bool:
    return ".git" in re.split(r"[/\\]", path)


def shell(text: str, depth: int = 0) -> str | None:
    """Why a shell command line is denied, or None."""
    if depth > 8:
        raise Unsure("nested too deep")
    text = _backticks(text).replace("\n", " ; ")
    lexer = shlex.shlex(text, posix=False, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""  # a `#` mid-word is not a comment to the shell; read the whole line
    words: list[str] = []
    redirect = False
    for token in lexer:
        if token and set(token) <= SEPARATORS | set("<>"):
            if set(token) & SEPARATORS:
                why = simple(words, depth)
                if why:
                    return why
                words = []
            redirect = ">" in token or "<" in token
            continue
        if not token.startswith("'"):
            for inner in substitutions(token):
                why = shell(inner, depth + 1)
                if why:
                    return why
        if redirect:
            redirect = False
            if in_git_dir(_unquote(token)):
                return "a shell write into a .git folder"
            continue
        words.append(_unquote(token))
    return simple(words, depth)


def _backticks(text: str) -> str:
    """`cmd` as $(cmd), so one rule reads both."""
    out, opened = [], False
    for ch in text:
        if ch == "`":
            out.append(")" if opened else "$(")
            opened = not opened
        else:
            out.append(ch)
    if opened:
        raise Unsure("an unclosed backtick")
    return "".join(out)


def substitutions(token: str) -> list[str]:
    """The text of each $(...) in a bare or double-quoted word."""
    found, start = [], token.find("$(")
    while start != -1:
        depth, i = 1, start + 2
        while i < len(token) and depth:
            depth += {"(": 1, ")": -1}.get(token[i], 0)
            i += 1
        found.append(token[start + 2:i - 1] if depth == 0 else token[start + 2:])
        start = token.find("$(", i)
    return found


def _unquote(token: str) -> str:
    if token == "\\":
        return ""  # the escape of an escaped separator (`find -exec ... \;`), split off by the lexer
    try:
        parts = shlex.split(token)
    except ValueError:
        raise Unsure("unclear quoting")
    return " ".join(parts) if parts else ""


def simple(words: list[str], depth: int) -> str | None:
    """Why one simple command (its words, unquoted) is denied, or None."""
    words = _strip(words)
    if not words:
        return None
    prog, args = os.path.basename(words[0].lstrip("\\")), words[1:]
    if prog == "git":
        return git(args)
    if prog == "gh":
        return gh(args)
    if prog == "eval":
        return shell(" ".join(args), depth + 1)
    if prog in SHELLS:
        for i, arg in enumerate(args):
            if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
                if i + 1 >= len(args):
                    raise Unsure(f"{prog} -c without a script")
                return shell(args[i + 1], depth + 1)
        return None
    if prog.rstrip("0123456789.") in INTERPRETERS:
        for i, arg in enumerate(args[:-1]):
            if arg in ("-c", "-e", "--eval", "-p", "--print") or (arg.startswith("-") and arg[-1:] in "ce"
                                                                     and not arg.startswith("--")):
                code = args[i + 1]
                if CODE_HINT.search(code) and CODE_WRITE.search(code):
                    return f"{prog} code that runs git or gh"
        return None
    if prog == "find":
        for i, arg in enumerate(args):
            if arg in ("-exec", "-execdir", "-ok", "-okdir"):
                end = next((j for j in range(i + 1, len(args)) if args[j] in (";", "+")), len(args))
                why = simple(args[i + 1:end], depth)
                if why:
                    return why
        return None
    if prog == "watch":
        rest = [a for a in args if not a.startswith("-")]
        return shell(" ".join(rest[1:] if rest and re.fullmatch(r"[0-9.]+", rest[0]) else rest), depth + 1)
    if prog in WRITERS and any(in_git_dir(a) for a in args):
        return f"{prog} in a .git folder"
    return None


def _strip(words: list[str]) -> list[str]:
    """Drop what runs before the real program: keywords, VAR=value, and wrappers with their options."""
    i = 0
    while i < len(words):
        word = words[i]
        name = os.path.basename(word)
        if word in PREFIXES or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word):
            i += 1
        elif name in WRAPPERS:
            valued = WRAPPERS[name]
            i += 1
            while i < len(words) and (words[i].startswith("-") or (name == "env" and "=" in words[i])):
                if name == "env" and words[i] in ("-S", "--split-string") or words[i].startswith("--split-string"):
                    raise Unsure("env -S")
                i += 2 if words[i] in valued else 1
            if name == "timeout" and i < len(words):
                i += 1  # the duration
        else:
            break
    return words[i:]


def git(args: list[str]) -> str | None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in GIT_VALUED else 1
    if i >= len(args):
        return None
    sub, rest = args[i], args[i + 1:]
    first = rest[0] if rest else ""
    allowed = {
        "branch": lambda: _listing(rest, BRANCH_WRITES, ("-l", "--list", "-a", "--all", "-r", "--remotes")),
        "tag": lambda: _listing(rest, TAG_WRITES, ("-l", "--list")),
        "stash": lambda: first in ("list", "show"),
        "worktree": lambda: first == "list",
        "remote": lambda: first in ("", "-v", "--verbose", "show", "get-url"),
        "config": lambda: first in ("get", "list") or bool(set(rest) & {"--get", "--get-all", "--get-regexp",
                                                                       "--list", "-l", "--get-urlmatch"}),
        "reflog": lambda: first in ("", "show", "exists") or first.startswith("-"),
        "notes": lambda: first in ("", "list", "show"),
        "submodule": lambda: first in ("", "status", "summary"),
        "sparse-checkout": lambda: first == "list",
        "restore": lambda: not set(rest) & {"-S", "--staged"},
        "apply": lambda: not set(rest) & {"--index", "--cached", "-3", "--3way"},
        "fetch": lambda: not any(":" in a for a in rest if not a.startswith("-")),  # a:b writes branch b
        "checkout": lambda: "--" in rest and not set(rest) & {"-b", "-B", "--orphan", "--detach"},
    }
    if sub in GIT_READS or (sub in allowed and allowed[sub]()):
        return None
    return f"git {sub}"


def _listing(rest: list[str], writes: set[str], listing: tuple[str, ...]) -> bool:
    """`git branch` / `git tag`: True when it only lists. A name given without a list flag creates one."""
    if any(a in writes or a.split("=")[0] in writes for a in rest):
        return False
    names, i = [], 0
    while i < len(rest):
        if rest[i] in REF_VALUED:
            i += 2
            continue
        if not rest[i].startswith("-"):
            names.append(rest[i])
        i += 1
    return not names or any(a in listing for a in rest)


def gh(args: list[str]) -> str | None:
    words = [a for a in args if not a.startswith("-")]
    if not words:
        return None
    group, sub = words[0], (words[1] if len(words) > 1 else "")
    if group in GH_READS and sub and sub not in GH_READS[group]:
        return f"gh {group} {sub}"
    if group == "api":
        method, fields = None, False
        for i, arg in enumerate(args):
            if arg in ("-X", "--method") and i + 1 < len(args):
                method = args[i + 1].upper()
            elif arg.startswith("--method="):
                method = arg.split("=", 1)[1].upper()
            elif arg.startswith("-X") and len(arg) > 2:
                method = arg[2:].upper()
            elif arg in ("-f", "-F", "--field", "--raw-field", "--input") or arg.startswith(("--field=",
                                                                                             "--raw-field=")):
                fields = True
        if (method or ("POST" if fields else "GET")) != "GET":
            return "gh api with a write method"
    return None


def main() -> int:
    try:
        raw = sys.stdin.read()
    except (OSError, ValueError):
        return 0
    try:
        data = json.loads(raw)
    except ValueError:
        return 0  # not hook input: nothing marks it a teammate's
    try:
        why = decision(data)
    except Exception as e:  # a bug here must not let a teammate's git write through
        why = None if not (isinstance(data, dict) and data.get("agent_id")) else f"a guard error ({e})"
    if why:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": REASON.format(what=why)}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
