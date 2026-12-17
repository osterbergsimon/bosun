"""bosun's teammate guard for a Claude Code agent team: a PreToolUse hook script, standard library only.

The claude-team harness places this file in the lane folder and runs it on every PreToolUse. Teammates share
the lane's worktree, so only the lead writes git state. Input with `agent_id` is a teammate's (as in
claude_inbox_hook.subagent_call; this script runs alone, so it cannot import it): for it the hook denies git
writes, branches, stashes, worktrees, pushes, PRs, an isolated Agent and writes into `.git`, and reads every
part of a shell command to find them. git may run only subcommands known to read; a command that cannot be
split is denied. The lead's input passes untouched. A pass prints nothing; a deny prints the JSON decision.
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
PREFIXES = {"!", "{", "}", "if", "then", "else", "elif", "do", "while", "until", "builtin"}
# a command run by one of these: check its arguments from the first word that runs something we read
WRAPPERS = {"env", "sudo", "doas", "nice", "nohup", "timeout", "xargs", "stdbuf", "find", "watch", "flock", "time",
            "exec", "command", "parallel", "script", "su", "runuser", "setsid", "ionice", "chrt", "taskset", "strace",
            "ltrace", "unbuffer", "busybox", "chroot", "unshare", "nsenter", "prlimit", "numactl", "fakeroot", "coproc",
            "sg", "xvfb-run", "valgrind", "perf", "systemd-run", "firejail", "torsocks", "gdb"}
COMMAND_OPTION = {"flock", "script", "su", "runuser", "sg"}  # these run the shell string after -c or --command
WATCH_VALUED = {"-n", "--interval", "-q", "--equexit", "-s", "--shotsdir"}
FIND_EXEC = {"-exec", "-execdir", "-ok", "-okdir"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "yash", "ash"}
OTHER_SHELLS = {"fish", "csh", "tcsh", "pwsh", "powershell", "nu", "xonsh", "elvish"}  # their syntax is not read
INTERPRETERS = {"python", "python3", "node", "perl", "ruby"}
CODE = re.compile(r"\b(git|gh)\b.*\b(commit|push|checkout|switch|stash|rebase|reset|worktree|merge|pull|add|"
                  r"cherry-pick|branch|tag|pr)\b", re.S)
WRITERS = {"rm", "mv", "cp", "ln", "tee", "touch", "truncate", "chmod", "dd", "sed"}

GIT_READS = {"status", "log", "diff", "show", "blame", "grep", "ls-files", "ls-tree", "ls-remote", "rev-parse",
             "rev-list", "describe", "shortlog", "cat-file", "merge-base", "name-rev", "for-each-ref", "show-ref",
             "check-ignore", "version", "help", "diff-tree", "range-diff", "format-patch", "cherry", "var",
             "annotate", "check-attr", "check-ref-format", "show-branch", "count-objects", "archive", "fsck",
             "verify-commit", "verify-tag", "whatchanged", "diff-files", "diff-index", "get-tar-commit-id"}
GIT_VALUED = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
GIT_SUBS = {"stash": {"list", "show"}, "worktree": {"list"}, "remote": {"", "-v", "show", "get-url"},
            "reflog": {"", "show", "exists"}}
LISTING = {"-l", "--list", "-a", "--all", "-r", "--remotes", "--contains", "--merged", "--no-merged",
           "--points-at", "--show-current"}
REF_WRITES = {"branch": {"-d", "-D", "--delete", "-m", "-M", "-c", "-C", "-f", "--force", "-u",
                         "--set-upstream-to", "--unset-upstream", "-t", "--track", "--edit-description"},
              "tag": {"-d", "--delete", "-a", "-s", "-u", "-f", "--force", "-m", "-F"}}
GH_READS = {"", "view", "list", "diff", "checks", "status", "download"}


class Unsure(Exception):
    """The command cannot be read with confidence."""


def decision(data: object) -> str | None:
    """None to let the tool call pass, or why it is denied."""
    if not isinstance(data, dict) or not data.get("agent_id"):
        return None  # the lead's own call: never touched
    tool, args = data.get("tool_name") or "", data.get("tool_input")
    args = args if isinstance(args, dict) else {}
    if tool in ("EnterWorktree", "ExitWorktree"):
        return f"the {tool} tool"
    if tool in ("Agent", "Task") and args.get("isolation"):
        return f"an agent with isolation {args['isolation']!r}"
    if tool not in ("Read", "Glob", "Grep") and any(
            isinstance(args.get(k), str) and in_git_dir(args[k]) for k in ("file_path", "notebook_path", "path")):
        return f"{tool} into a .git folder"
    if isinstance(args.get("command"), str):
        try:
            return shell(args["command"])
        except (Unsure, ValueError, RecursionError) as e:
            return f"a command that cannot be checked ({e or 'unclear quoting'})"
    return None


def in_git_dir(path: str) -> bool:
    return ".git" in re.split(r"[/\\]", path)


def shell(text: str, depth: int = 0) -> str | None:
    """Why a shell command line is denied, or None: each simple command and each $(...) in it is checked."""
    if depth > 8:
        raise Unsure("nested too deep")
    if text.count("`") % 2:
        raise Unsure("an unclosed backtick")
    lexer = shlex.shlex(re.sub(r"`([^`]*)`", r"$(\1)", text).replace("\n", " ; "), posix=False,
                        punctuation_chars=True)
    lexer.whitespace_split, lexer.commenters = True, ""  # `a#b; git push` runs git push
    words: list[str] = []
    redirect = False
    for token in [*lexer, ";"]:
        if set(token) <= SEPARATORS | set("<>"):
            if set(token) & SEPARATORS:
                why = simple(words, depth)
                if why:
                    return why
                words = []
            redirect = bool(set(token) & set("<>")) and "(" not in token  # <(...) runs a command
            continue
        if not token.startswith("'"):
            if re.search(r"\$\{?IFS\b", token):
                raise Unsure("a word split by $IFS")
            for inner in re.findall(r"\$\(([^()]*(?:\([^()]*\)[^()]*)*)\)?", token):
                why = shell(inner, depth + 1)
                if why:
                    return why
        word = _unquote(token)
        if redirect and in_git_dir(word):
            return "a shell write into a .git folder"
        if not redirect:
            words.append(word)
        redirect = False
    return None


def _unquote(token: str) -> str:
    if token == "\\":
        return ""  # the escape of `\;` (find -exec), split off by the lexer
    try:
        return " ".join(shlex.split(token))
    except ValueError:
        raise Unsure("unclear quoting")


def simple(words: list[str], depth: int) -> str | None:
    """Why one simple command (its words, unquoted) is denied, or None."""
    while words and (words[0] in PREFIXES or re.match(r"[A-Za-z_]\w*=", words[0])):
        words = words[1:]
    if not words:
        return None
    if words[0].startswith("-"):  # find's next -exec, after a `\;` the lexer split off
        words = ["find", *words]
    if _named(words[0]):
        raise Unsure("a program named by a variable")
    prog, args = os.path.basename(words[0].lstrip("\\")), words[1:]
    if prog in WRAPPERS:
        if prog == "env" and any(a == "-S" or a.startswith("--split-string") for a in args):
            raise Unsure(f"{prog} -S")
        if prog == "find":  # its command follows -exec; what comes before is data such as "$dir"
            args = args[next((i + 1 for i, a in enumerate(args) if a in FIND_EXEC), len(args)):]
        inputs: list[str] = []
        if prog == "parallel":  # what follows ::: is data, or the commands when none comes before it
            cut = next((i for i, a in enumerate(args) if a.startswith(":::")), len(args))
            args, inputs = args[:cut], args[cut + 1:]
            inputs = inputs[:next((i for i, a in enumerate(inputs) if a.startswith(":::")), len(inputs))]
        # a `$` word or an unread shell is the program only where a program word can be: after options,
        # numbers and assignments
        at = next((i for i, a in enumerate(args) if _runs(os.path.basename(a)) or (
            (_named(a) or os.path.basename(a) in OTHER_SHELLS) and all(map(_leading, args[:i])))), len(args))
        strings = []
        if prog in ("watch", "parallel"):  # they join their words and run them through sh -c
            start = 0
            while start < len(args) and _leading(args[start]):
                start += 2 if prog == "watch" and args[start] in WATCH_VALUED else 1
            strings = [" ".join(args[start:])] + (args if prog == "parallel" else [])
            if prog == "parallel" and start >= len(args):
                strings += inputs
        if prog in COMMAND_OPTION:
            strings = [b for a, b in zip(args, args[1:]) if re.fullmatch(r"-[a-zA-Z]*c|--(session-)?command", a)]
            strings += [a.split("=", 1)[1] for a in args if re.match(r"--(session-)?command=", a)]
        if prog == "sg":  # sg runs its command with or without -c
            strings += args[1:]
        for text in strings:
            if why := shell(text, depth + 1):
                return why
        rest = args[at:]
        if (prog in ("xargs", "parallel") and rest and os.path.basename(rest[0]) in ("git", "gh")
                and all(a.startswith("-") for a in rest[1:])):
            raise Unsure(f"{rest[0]} with its subcommand from {prog}'s input")
        return simple(rest, depth)
    if prog == "git":
        return git(args)
    if prog == "gh":
        return gh(args)
    if prog == "eval":
        return shell(" ".join(args), depth + 1)
    if prog in SHELLS:
        return sh(prog, args, depth)
    if prog in OTHER_SHELLS and (not args or args[0].startswith("-")):
        raise Unsure(f"{prog}, a shell whose commands are not read")
    if prog.rstrip("0123456789.") in INTERPRETERS and any(CODE.search(a) for a in args):
        return f"{prog} code that runs git or gh"
    if prog in WRITERS and any(in_git_dir(a) for a in args):
        return f"{prog} in a .git folder"
    return None


def sh(prog: str, args: list[str], depth: int) -> str | None:
    """A shell runs its -c script, a script file, or what it reads from stdin (unseen: denied)."""
    i = 0
    while i < len(args) and args[i][:1] in "-+" and args[i] != "--":
        if re.fullmatch(r"-[a-z]*c[a-z]*", args[i]):
            script = args[i + 2:] if args[i + 1:i + 2] == ["--"] else args[i + 1:]
            if not script:
                raise Unsure(f"{prog} -c without a script")
            return shell(script[0], depth + 1)
        if re.fullmatch(r"-[a-z]*s[a-z]*", args[i]):
            break
        i += 2 if args[i] in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file") else 1
    i += i < len(args) and args[i] == "--"
    if i >= len(args) or args[i].startswith("-"):
        raise Unsure(f"{prog} reading its script from stdin")
    return None  # a script file: what it does is not seen


def _named(word: str) -> bool:
    """A program word named by a variable or $(...): `$x`, `"$GIT"`, but not the path `$HOME/bin/tool`."""
    return os.path.basename(word).startswith("$") or "$(" in word


def _leading(word: str) -> bool:
    """A word that can come before a wrapper's program: an option, a number or duration, an assignment."""
    return word.startswith("-") or bool(re.fullmatch(r"[\d.]+[smhd]?|[A-Za-z_]\w*=.*", word))


def _runs(prog: str) -> bool:
    """A program whose arguments this guard reads."""
    return (prog in ("git", "gh", "eval") or prog in SHELLS or prog in WRITERS or prog in WRAPPERS
            or prog.rstrip("0123456789.") in INTERPRETERS)


def git(args: list[str]) -> str | None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in GIT_VALUED else 1
    if i >= len(args):
        return None
    sub, rest = args[i], args[i + 1:]
    flags = set(rest)
    ok = (sub in GIT_READS or (rest[0] if rest else "") in GIT_SUBS.get(sub, ())
          or (sub in REF_WRITES and not flags & REF_WRITES[sub]
              and (bool(flags & LISTING) or all(a.startswith("-") for a in rest)))
          or (sub == "config" and bool(flags & {"--get", "--get-all", "--list", "-l"}))
          or (sub == "restore" and not flags & {"-S", "--staged"})
          or (sub == "fetch" and not any(":" in a for a in rest))  # a:b writes branch b
          or (sub == "checkout" and "--" in flags and not flags & {"-b", "-B", "--orphan"}))
    return None if ok else f"git {sub}"


def gh(args: list[str]) -> str | None:
    words = [a for i, a in enumerate(args)
             if not a.startswith("-") and (i == 0 or args[i - 1] not in ("-R", "--repo"))] + ["", ""]
    if words[0] == "api":
        line = " ".join(args)
        method = re.search(r"(?:-X|--method)[ =]?(\w+)", line)
        fields = re.search(r"(^| )(-f|-F|--field|--raw-field|--input)\b", line)
        if (method.group(1).upper() if method else "POST" if fields else "GET") != "GET":
            return "gh api with a write method"
    elif words[0] and words[1] not in GH_READS:
        return f"gh {words[0]} {words[1]}"
    return None


def main() -> int:
    try:
        data = json.loads(sys.stdin.read())
    except (OSError, ValueError):
        return 0  # no hook input: nothing marks it a teammate's
    try:
        why = decision(data)
    except Exception as e:  # a bug here must not let a teammate's git write through
        why = f"a guard error ({e})" if isinstance(data, dict) and data.get("agent_id") else None
    if why:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": REASON.format(what=why)}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
