"""bosun's domain deny hook for Claude Code: PreToolUse, standard library only.

Run as `domain_deny_hook.py <entry>...`; with no valid entry on argv it does nothing. An entry is a host
name, `*.host` (the same: a host covers its subdomains) or a URL (`http(s)://` optional); `entry()` reads
it, and the claude harness uses the same function for its rules and refuses an entry it returns None
for. The hook reads the hook's JSON input and denies a Bash command or WebFetch URL whose text names a
denied host (any case, the host itself or a subdomain) or URL. It scans the whole command text, so
`bash -c`, `eval`, `python3 -c` and `node -e` wrapping a literal domain are seen too. It holds honest
agents only: a URL built from variables or encoded, a script written first, or a host's IP address gets
past, and so does an agent that changes this file through Bash (the harness denies only its file tools).

Failure modes, by cause:
- bad or unreadable input: exits 0 with no output, so the call is allowed (fails open). Claude Code
  always sends JSON, so this is a guard against a crash, not a path in use.
- python3 missing where the lane runs: the shell exits 127, a non-blocking hook error, so every call is
  allowed (fails open). bosun checks python3 only on this machine, not on another.
- this script missing or unreadable: python3 exits 2, which Claude Code takes as a block, so every Bash
  and WebFetch call is refused with python3's "can't open file" (fails closed). Kept closed on purpose,
  since it leaves a way out: the hook matches only Bash and WebFetch, so the file tools still work and
  the lane can write its report and stop (the coordinator, run from bosun's own copy, has the owner at
  its terminal). Losing the whole lane folder is worse, but not this hook's doing: the inbox hook's
  PreToolUse on every tool then fails the same way.
"""

from __future__ import annotations

import json
import re
import sys

HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*")


def entry(raw: str) -> str | None:
    """A deny entry as both the hook and the harness read it: lowercased, without `http(s)://`, a leading
    `*.` or trailing slashes; a host name, or a host and a path. None for anything else (`*`, `.`, a
    port, a stray `)`), which the harness refuses and the hook skips."""
    e = re.sub(r"^https?://", "", raw.strip().lower()).rstrip("/").removeprefix("*.")
    return e if HOST.fullmatch(e.partition("/")[0]) else None


def domains(argv: list[str]) -> list[str]:
    """The deny list: every valid entry on argv, read by `entry()`."""
    return [e for e in map(entry, argv) if e]


def pattern(domain: str) -> re.Pattern[str]:
    """`domain` itself or any subdomain, as a whole host name in surrounding text."""
    return re.compile(
        r"(?<![a-z0-9.-])(?:[a-z0-9-]+\.)*" + re.escape(domain) + r"(?![a-z0-9-]|\.[a-z0-9])",
        re.IGNORECASE)


def text_of(data: object) -> str:
    """The text a checked tool call carries: a Bash command or a WebFetch URL; others are not ours."""
    if not isinstance(data, dict) or not isinstance(data.get("tool_input"), dict):
        return ""
    tool, inp = data.get("tool_name"), data["tool_input"]
    value = inp.get("command") if tool == "Bash" else inp.get("url") if tool == "WebFetch" else None
    return value if isinstance(value, str) else ""


def check(raw: str, deny: list[str]) -> str | None:
    """The denied domain named by the hook input `raw`, or None."""
    try:
        text = text_of(json.loads(raw))
    except ValueError:
        return None
    return next((domain for domain in deny if pattern(domain).search(text)), None)


def main(argv: list[str]) -> int:
    deny = domains(argv)
    if not deny:
        return 0
    try:
        raw = sys.stdin.read()  # the hook's JSON input; read it all so Claude Code never blocks on it
    except (OSError, ValueError):
        return 0
    domain = check(raw, deny)
    if domain is None:
        return 0
    reason = (f"{domain} is off limits: it is on this lane's deny list. Do not route around this denial "
              "(not with variables, encoding, another host or an IP); if you need it, stop and ask, or "
              "note it under Notes as `denied: <what> (<why>)`.")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
