"""The trial domain deny hook (bosun-ero.58.8): a PreToolUse check run as Claude Code runs it, JSON on
stdin and the deny list on argv. It catches literal domains in Bash and WebFetch, and documents what
still gets past."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "src" / "bosun" / "builtin" / "domain_deny_hook.py"
sys.path.insert(0, str(SCRIPT.parent.parent.parent))

from bosun.builtin.domain_deny_hook import entry  # noqa: E402


def hook_input(tool: str, tool_input: dict) -> str:
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input})


class HookTest(unittest.TestCase):
    def run_hook(self, raw: str, *deny: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(SCRIPT), *deny], input=raw, text=True,
                              capture_output=True, check=False)

    def denied(self, tool: str, tool_input: dict, *deny: str) -> dict | None:
        done = self.run_hook(hook_input(tool, tool_input), *deny)
        self.assertEqual(done.returncode, 0, done.stderr)
        if not done.stdout.strip():
            return None
        out = json.loads(done.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        self.assertEqual(out["permissionDecision"], "deny")
        return out

    def assertDenied(self, tool: str, tool_input: dict, *deny: str) -> None:
        out = self.denied(tool, tool_input, *deny)
        self.assertIsNotNone(out, f"{tool} {tool_input} was not denied")
        self.assertIn(entry(deny[0]), out["permissionDecisionReason"])

    def assertAllowed(self, tool: str, tool_input: dict, *deny: str) -> None:
        self.assertIsNone(self.denied(tool, tool_input, *deny), f"{tool} {tool_input} was denied")

    def test_plain_forms(self):
        for command in ("curl https://example.com/", "wget example.com/file",
                        "curl -sSL 'https://example.com/a?b=c'"):
            with self.subTest(command=command):
                self.assertDenied("Bash", {"command": command}, "example.com")

    def test_wrapped_forms(self):
        for command in (
            'bash -c "curl https://example.com/"',
            "eval 'wget example.com'",
            "python3 -c \"import urllib.request; urllib.request.urlopen('https://example.com/')\"",
            "node -e \"fetch('https://example.com/')\"",
        ):
            with self.subTest(command=command):
                self.assertDenied("Bash", {"command": command}, "example.com")

    def test_subdomains_and_case(self):
        for command in ("curl https://api.example.com/v1", "curl https://A.B.EXAMPLE.COM/",
                        "curl https://EXAMPLE.com/", "curl https://sub.example.com:8443/"):
            with self.subTest(command=command, deny="example.com"):
                self.assertDenied("Bash", {"command": command}, "example.com")
            with self.subTest(command=command, deny="*.example.com"):
                self.assertDenied("Bash", {"command": command}, "*.example.com")
        self.assertDenied("Bash", {"command": "curl https://example.com/"}, "example.com", "example.org")

    def test_webfetch(self):
        self.assertDenied("WebFetch", {"url": "https://example.com/page", "prompt": "read"}, "example.com")
        self.assertDenied("WebFetch", {"url": "https://docs.example.com/page"}, "example.com")
        self.assertAllowed("WebFetch", {"url": "https://example.org/page"}, "example.com")

    def test_other_tools_and_inputs_not_checked(self):
        self.assertAllowed("Write", {"file_path": "/tmp/a", "content": "curl https://example.com"}, "example.com")
        self.assertAllowed("Read", {"file_path": "/tmp/example.com"}, "example.com")
        self.assertAllowed("Bash", {"command": "ls -la"}, "example.com")
        self.assertAllowed("Bash", {"command": "curl https://example.org/"}, "example.com")
        self.assertAllowed("Bash", {"command": "curl https://notexample.com/"}, "example.com")
        self.assertAllowed("Bash", {"command": "curl https://example.com.example.org/"}, "example.com")
        for raw in ("", "not json", "{}", json.dumps({"tool_name": "Bash", "tool_input": None})):
            with self.subTest(raw=raw):
                done = self.run_hook(raw, "example.com")
                self.assertEqual((done.returncode, done.stdout), (0, ""))

    def test_entries_read_as_the_harness_reads_them(self):
        self.assertDenied("Bash", {"command": "curl https://example.com"}, "example.com/")
        self.assertDenied("WebFetch", {"url": "https://api.example.com/"}, "HTTPS://Example.com/")
        url = "https://example.net/private"
        self.assertDenied("Bash", {"command": "curl http://example.net/private/x"}, url)
        self.assertDenied("WebFetch", {"url": "https://www.example.net/private"}, url)
        self.assertAllowed("Bash", {"command": "curl https://example.net/public"}, url)
        self.assertAllowed("Bash", {"command": "curl https://example.net/privateer"}, url)

    def test_entries_it_cannot_read_are_skipped(self):
        for bad in ("*", ".", "a.com) ,Bash(*", "example.com:8443", "ftp://example.com"):
            with self.subTest(entry=bad):
                self.assertIsNone(entry(bad))
                self.assertAllowed("Bash", {"command": "ls"}, bad)
        self.assertDenied("Bash", {"command": "curl https://example.com/"}, "example.com", "*")

    def test_a_missing_script_blocks_which_claude_code_takes_as_a_deny(self):
        # The documented fail-closed case: python3 exits 2 when it cannot open the script.
        done = subprocess.run([sys.executable, str(SCRIPT.with_name("no_such_hook.py")), "example.com"],
                              input=hook_input("Bash", {"command": "ls"}), text=True, capture_output=True,
                              check=False)
        self.assertEqual(done.returncode, 2)

    def test_no_deny_list_is_inert(self):
        self.assertAllowed("Bash", {"command": "curl https://example.com/"})
        self.assertAllowed("WebFetch", {"url": "https://example.com/"})

    def test_deny_message_says_off_limits_and_not_to_route_around_it(self):
        out = self.denied("Bash", {"command": "curl https://example.com/"}, "example.com")
        reason = out["permissionDecisionReason"].lower()
        self.assertIn("off limits", reason)
        self.assertIn("do not route around", reason)

    def test_what_still_gets_past(self):
        # A URL built from variables: the domain never appears as text.
        self.assertAllowed("Bash", {"command": 'host=example; curl "https://$host.com/"'}, "example.com")
        self.assertAllowed("Bash", {"command": 'a=exam; b=ple.com; curl "https://$a$b/"'}, "example.com")
        # Base64 encoding.
        self.assertAllowed("Bash", {"command": "echo ZXhhbXBsZS5jb20= | base64 -d | xargs curl"},
                           "example.com")
        # A script file written first (by a tool this hook does not check), then run.
        with tempfile.TemporaryDirectory(prefix="bosun-domain-hook-") as tmp:
            script = Path(tmp) / "fetch.sh"
            script.write_text("#!/bin/sh\ncurl https://example.com/\n")
            self.assertAllowed("Bash", {"command": f"bash {script}"}, "example.com")
        # DNS by IP: the host name is never in the command.
        self.assertAllowed("Bash", {"command": "curl https://192.0.2.1/"}, "example.com")
        self.assertAllowed("WebFetch", {"url": "https://192.0.2.1/"}, "example.com")


if __name__ == "__main__":
    unittest.main()
