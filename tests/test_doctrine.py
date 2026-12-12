"""Doctrine checks: personas have valid frontmatter, no doctrine names an orchestrator, and the report
template defines every heading the CLI parses."""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from bosun.model import ROLES, TIERS, WORKSPACE_MODES  # noqa: E402

PERSONAS = ROOT / "personas"
TEMPLATES = ROOT / "templates"
SKILLS = ROOT / "skills"

# skill name -> may the owner type it (otherwise it is for agents only)
SKILL_NAMES = {"bosun-lanes": False, "coordinator": True, "lanes": True}

REQUIRED_KEYS = ("role", "default_tier", "readonly", "reviews")

# The one rule (docs/architecture.md): doctrine never names an orchestrator, a wrapper or harness flags.
FORBIDDEN = re.compile(
    r"\b(herdr|orca|orca-ide|hc|tmux|sandbox\w*)\b"
    r"|--(dangerously-skip-permissions|permission-mode|model|effort|allowedtools)\b",
    re.IGNORECASE,
)

# The core is agent-agnostic (docs/tenets.md): no file in src/bosun outside builtin/ names an agent
# program, its vendor or a model. Harnesses (builtin/ or extensions) name them.
AGENT_NAMES = re.compile(
    r"\b(claude|anthropic|opencode|codex|openai|gpt|o\d-|opus|sonnet|haiku|gemini|llama|qwen|deepseek|mistral|grok|kimi|glm|o\d\b|aider|cursor-agent)",
    re.IGNORECASE,
)
# ... and no orchestrator (bosun-7ok): adapters/<name>/ name theirs, the core learns it from registration.
ORCHESTRATOR_NAMES = re.compile(r"\b(herdr|orca|orca-ide|hc|tmux)\b", re.IGNORECASE)
CORE = ROOT / "src" / "bosun"

REPORT_HEADINGS = (
    "## Result",
    "## Verification",
    "## Findings",
    "## Questions for the owner",
    "## Issues filed",
    "## Notes",
)

MAX_LINES = {"coordinator": 160}

# Each lane role's workspace (bosun-eny.15). The coordinator is not a lane: it runs in the main checkout.
WORKSPACES = {"builder": "branch", "frontend-builder": "branch", "debugger": "branch", "reviewer": "commit", "design-reviewer": "commit",
              "scout": "none"}
MAX_LINES_DEFAULT = 75


def frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise ValueError("no frontmatter: the file must start with '---'")
    try:
        end = lines.index("---", 1)
    except ValueError:
        raise ValueError("frontmatter is not closed with '---'") from None
    data = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(":")
        if not sep or not key.strip():
            raise ValueError(f"bad frontmatter line: {line!r}")
        data[key.strip()] = value.strip()
    return data


def doctrine_files():
    return (sorted(PERSONAS.glob("*.md")) + sorted(TEMPLATES.glob("*.md"))
            + sorted(SKILLS.glob("*/SKILL.md")))


class PersonaTest(unittest.TestCase):
    def test_one_persona_per_role(self):
        self.assertEqual(sorted(p.stem for p in PERSONAS.glob("*.md")), sorted(ROLES))

    def test_frontmatter(self):
        for path in sorted(PERSONAS.glob("*.md")):
            with self.subTest(persona=path.name):
                data = frontmatter(path.read_text())
                for key in REQUIRED_KEYS:
                    self.assertIn(key, data)
                    self.assertTrue(data[key], f"{key} is empty")
                self.assertEqual(data["role"], path.stem)
                self.assertIn(data["role"], ROLES)
                self.assertIn(data["default_tier"], TIERS)
                self.assertIn(data["readonly"], ("true", "false"))
                if path.stem != "coordinator":
                    self.assertIn(data.get("workspace"), WORKSPACE_MODES)
                    self.assertEqual(data["workspace"], WORKSPACES[path.stem])
                    if data["workspace"] != "branch":
                        self.assertEqual(data["readonly"], "true", "only a branch workspace can change files")

    def test_personas_stay_short(self):
        for path in sorted(PERSONAS.glob("*.md")):
            with self.subTest(persona=path.name):
                limit = MAX_LINES.get(path.stem, MAX_LINES_DEFAULT)
                self.assertLessEqual(len(path.read_text().splitlines()), limit)


class SkillTest(unittest.TestCase):
    def test_the_skills(self):
        self.assertEqual(sorted(p.parent.name for p in SKILLS.glob("*/SKILL.md")), sorted(SKILL_NAMES))

    def test_frontmatter_and_length(self):
        for name, for_owner in SKILL_NAMES.items():
            with self.subTest(skill=name):
                text = (SKILLS / name / "SKILL.md").read_text()
                data = frontmatter(text)
                self.assertEqual(data["name"], name)
                self.assertTrue(data.get("description"))
                self.assertEqual(data.get("user-invocable", "true"), "true" if for_owner else "false")
                self.assertLessEqual(len(text.splitlines()), MAX_LINES_DEFAULT)


class OneRuleTest(unittest.TestCase):
    def test_no_doctrine_names_an_orchestrator(self):
        files = doctrine_files()
        self.assertTrue(files)
        for path in files:
            for n, line in enumerate(path.read_text().splitlines(), 1):
                match = FORBIDDEN.search(line)
                self.assertIsNone(match, f"{path.relative_to(ROOT)}:{n} names {match and match.group(0)!r}")

    def test_pattern_catches_the_forbidden_words(self):
        for text in ("Herdr", "an ORCA worker", "orca-ide send", "run hc", "tmux", "sandboxed lane",
                     "claude --dangerously-skip-permissions", "--model opus"):
            self.assertIsNotNone(FORBIDDEN.search(text), text)
        for text in ("orchestrate", "orchestrator", "chunk", "bosun lane open"):
            self.assertIsNone(FORBIDDEN.search(text), text)


class RehomingTest(unittest.TestCase):
    def test_a_rehomed_pr_is_closed_by_the_coordinator_naming_its_replacement(self):
        text = " ".join((PERSONAS / "coordinator.md").read_text().split())
        self.assertRegex(text, r"re-homes? its PR.{0,200}close the old PR on the host with a comment naming")
        # The skill points there for fix rounds instead of repeating them (bosun-a8k.12).
        self.assertIn("Fix rounds: your persona, Review (at most two rounds)",
                      (SKILLS / "bosun-lanes" / "SKILL.md").read_text())

    def test_a_lane_replaced_after_needs_tier_or_failed_reaches_the_old_pr_rule(self):
        text = (PERSONAS / "coordinator.md").read_text()
        section = lambda name: " ".join(text.split(f"## {name}\n")[1].split("\n## ")[0].split())
        self.assertRegex(section("Taking a report"),
                         r"`status: needs-tier` or `failed` from a builder, frontend-builder or debugger lane: park it and "
                         r"open a new one \(below\).*second failure on the issue goes to the owner")
        self.assertRegex(section("Closing and parking"),
                         r"re-homes its PR \(the old one parked.*close the old PR on the host with a comment naming")
        skill = " ".join((SKILLS / "bosun-lanes" / "SKILL.md").read_text().split())
        self.assertIn("Closing and parking covers the old PR", skill)


class LessonsDoctrineTest(unittest.TestCase):
    """bosun-ero.6: coordinators search lessons where it helps and record them at a lane's end; lanes never write."""

    @staticmethod
    def flat(path):
        return " ".join(path.read_text().split())

    def test_search_before_a_brief_only_where_it_helps(self):
        self.assertRegex(self.flat(SKILLS / "bosun-lanes" / "SKILL.md"),
                         r"area that has bitten before, `bosun lessons search <words>\.\.\.`.{0,80}only the notes that apply"
                         r".{0,120}`--project <name>`.*## Wait and talk")

    def test_record_before_the_report_goes_with_the_worktree(self):
        close = self.flat(SKILLS / "bosun-lanes" / "SKILL.md").split("## Close")[1]
        self.assertRegex(close, r"Before a close or a merge.{0,200}later lane of this project.{0,120}search finds no note"
                                r".{0,80}`bosun lessons add --title")
        self.assertIn("lanes never write lessons", close.lower())
        self.assertIn('If "lessons are off", skip every lesson step', close)
        self.assertIn("the note on stdin in a quoted heredoc", close)

    def test_the_merge_step_points_at_the_record_step(self):
        merge = self.flat(SKILLS / "bosun-lanes" / "SKILL.md").split("## Review and merge")[1].split("## Close")[0]
        self.assertRegex(merge, r"lesson first \(Close\).{0,40}`bosun lane merge <builder lane>")

    def test_sent_text_goes_in_a_quoted_heredoc(self):
        self.assertIn("Always pass the text in a quoted heredoc", self.flat(SKILLS / "bosun-lanes" / "SKILL.md"))

    def test_one_place_and_only_the_coordinators(self):
        said = [p.relative_to(ROOT).as_posix() for p in doctrine_files() if "bosun lessons" in p.read_text()]
        self.assertEqual(said, ["skills/bosun-lanes/SKILL.md"])
        self.assertIn("your memories and lessons", self.flat(PERSONAS / "coordinator.md"))

    def test_the_brief_line_is_optional(self):
        self.assertIn("- Lessons for this area: <short notes that apply; delete this line when none do>\n",
                      (TEMPLATES / "brief.md").read_text())

    def test_doctrine_names_no_lessons_store(self):
        for path in doctrine_files():
            self.assertNotRegex(path.read_text().lower(), r"basic.?memory", path.relative_to(ROOT).as_posix())


class ReportTemplateReachTest(unittest.TestCase):
    def test_no_lane_is_sent_to_a_template_only_the_bosun_checkout_has(self):
        for path in [*PERSONAS.glob("*.md"), TEMPLATES / "brief.md"]:
            if path.stem == "coordinator":
                continue
            text = path.read_text().split("```markdown")[-1]
            self.assertNotIn("templates/report.md", text, path.name)


class TemplateTest(unittest.TestCase):
    def test_report_defines_every_heading(self):
        text = (TEMPLATES / "report.md").read_text()
        for heading in REPORT_HEADINGS:
            self.assertIn(heading, text)

    def test_report_fill_in_lists_headings_in_order(self):
        text = (TEMPLATES / "report.md").read_text()
        fill_in = text[text.index("## Fill-in"):]
        found = [line for line in fill_in.splitlines() if line.startswith("## ") and line != "## Fill-in"]
        self.assertEqual(tuple(found), REPORT_HEADINGS)

    def test_brief_has_its_sections_and_points_at_the_report(self):
        text = (TEMPLATES / "brief.md").read_text()
        for heading in ("## Goal", "## Decided", "## Boundary", "## Stop points", "## Report"):
            self.assertIn(heading, text)
        for heading in REPORT_HEADINGS:
            self.assertIn(heading, text)

    def test_review_levels_are_defined(self):
        text = (TEMPLATES / "report.md").read_text()
        self.assertIn("[blocker|major|minor|nit]", text)


class AgentAgnosticCoreTest(unittest.TestCase):
    def test_no_core_file_names_an_agent_or_a_model(self):
        files = [p for p in sorted(CORE.rglob("*.py")) if "builtin" not in p.relative_to(CORE).parts]
        self.assertIn(CORE / "cli.py", files)
        for path in files:
            for n, line in enumerate(path.read_text().splitlines(), 1):
                match = AGENT_NAMES.search(line)
                self.assertIsNone(match, f"{path.relative_to(ROOT)}:{n} names {match and match.group(0)!r}")


class AgentNamesRegexTest(unittest.TestCase):
    def test_it_matches_the_model_families_an_opencode_tier_carries(self):
        for line in ("llama3", "qwen2.5-coder", "deepseek-r1", "o3", "mistral-large", "grok-4", "kimi-k2", "glm-4.6",
                     "claude-opus", "gpt-5"):
            with self.subTest(line=line):
                self.assertIsNotNone(AGENT_NAMES.search(line))
        self.assertIsNone(AGENT_NAMES.search("the harness's default tiers"))


class OrchestratorAgnosticCoreTest(unittest.TestCase):
    def test_no_core_file_names_an_orchestrator(self):
        files = sorted(CORE.rglob("*.py"))
        self.assertIn(CORE / "cli.py", files)
        for path in files:
            for n, line in enumerate(path.read_text().splitlines(), 1):
                match = ORCHESTRATOR_NAMES.search(line)
                self.assertIsNone(match, f"{path.relative_to(ROOT)}:{n} names {match and match.group(0)!r}")


class FrontendBuilderTest(unittest.TestCase):
    """bosun-a8k.10: the frontend builder's additions to the builder; skill and tool names live in config."""

    def test_it_says_what_a_frontend_change_needs(self):
        text = " ".join((PERSONAS / "frontend-builder.md").read_text().split())
        for words in ("4.5:1", "3:1", "keyboard", "fixture data", "private environment", "DESIGN.md",
                      "component gallery", "Before your first edit, screenshot", ".bosun/lanes/<lane>/shots/"):
            self.assertIn(words, text)

    def test_it_names_no_skill_or_tool(self):
        text = (PERSONAS / "frontend-builder.md").read_text().lower()
        for name in ("playwright", "frontend-design", "modern-web-guidance", "ui-ux-pro-max", "mcp", "storybook"):
            self.assertNotIn(name, text)


class LiveLayoutIsolationTest(unittest.TestCase):
    """bosun-hka.39: a reviewer never writes into the owner's live app through the checkout."""

    def test_design_reviewer_renders_in_a_private_environment(self):
        text = " ".join((PERSONAS / "design-reviewer.md").read_text().split())
        self.assertIn("private environment", text)
        self.assertRegex(text, r"Never write to or drive the owner's live app")
        self.assertIn("never exported in your own shell", text)

    def test_install_copies_and_never_links_into_herdr_app(self):
        readme = (ROOT / "adapters" / "herdr" / "README.md").read_text()
        for n, line in enumerate(readme.splitlines(), 1):
            if re.search(r"\bln\s+-\w*s", line) and "herdr-app" in line:
                self.fail(f"README.md:{n} links into herdr-app: {line.strip()}")
        self.assertRegex(readme, r"(?m)^cp -f\s+\S*layouts/bosun\.json")
        self.assertRegex(readme, r"(?m)^cp -rf\s+\S*mods/bosun-sidebar")

    def test_render_recipe_is_scoped_and_isolates_the_core(self):
        readme = (ROOT / "adapters" / "herdr" / "README.md").read_text()
        recipe = readme[readme.index("### Rendering it"):]
        # HOME is only ever exported inside a ( ... ) subshell, never in the reader's own shell.
        for m in re.finditer(r"(?m)^\s*export HOME\b", readme):
            self.assertIn("\n(\n", readme[:m.start()][-600:] + "\n", "export HOME outside a subshell")
        self.assertIn("Xvfb", recipe)
        self.assertIn("env -i", recipe)  # Herdr starts from a clean environment (test_herdr_render_isolation runs it)
        self.assertIn("XDG_RUNTIME_DIR=", recipe)
        self.assertIn("HERDR_APP_HOME=", recipe)
        self.assertIn("hc server stop", recipe)
        self.assertNotIn("until [", recipe)  # every wait is bounded
        self.assertIn("$priv/xvfb.log", recipe)  # Xvfb's errors are kept, not discarded
        self.assertIn("Xvfb did not start", recipe)
        self.assertIn("herdr-app did not start", recipe)
        self.assertRegex(recipe, r"shot \"\$shots/")  # the shot goes under the gitignored lane dir
        self.assertIn(".bosun/lanes/", recipe)
        self.assertIn("check-fixture.sh", recipe)


if __name__ == "__main__":
    unittest.main()
