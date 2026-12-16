"""bosun's domain deny hook for Claude Code: PreToolUse, standard library only.

Run as `domain_deny_hook.py <domain>...`; with no domain on argv it does nothing. It reads the hook's
JSON input and denies a Bash command or WebFetch URL whose text names a denied domain (any case, the
domain itself or a subdomain). It scans the whole command text, so `bash -c`, `eval`, `python3 -c` and
`node -e` wrapping a literal domain are seen too. It holds honest agents only: a URL built from
variables or encoded, a script written first, or a host's IP address gets past.
"""

from __future__ import annotations

import json
import re
import sys


def domains(argv: list[str]) -> list[str]:
    """The deny list: lowercased, with a leading `*.` dropped (a domain covers its subdomains)."""
    return [d.strip().lower().removeprefix("*.") for d in argv if d.strip().strip("*.")]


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
