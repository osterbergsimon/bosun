"""Doctrine checks: personas have valid frontmatter, no doctrine names an orchestrator, and the report
template defines every heading the CLI parses."""

import dataclasses
import re
import shlex
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from bosun import ratchet  # noqa: E402
from bosun.cli import parser  # noqa: E402
from bosun.model import ROLES, TIERS, WORKSPACE_MODES, Policy  # noqa: E402

PERSONAS = ROOT / "personas"
TEMPLATES = ROOT / "templates"
SKILLS = ROOT / "skills"

# skill name -> may the owner type it (otherwise it is for agents only)
SKILL_NAMES = {"bosun-lanes": False, "bosun-ratchet": False, "coordinator": True, "lanes": True, "ratchet": True}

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

MAX_LINES = {
    "coordinator": 166,  # tier's-model and bosun-budget stop rules (bosun-ero.3.8) took it there
    "builder": 81,  # tier's-model and bosun-budget stop rules (bosun-ero.3.8) took it there
    "reviewer": 79,  # bosun-budget stop rule (bosun-ero.3.8) took it there
    "design-reviewer": 78,  # bosun-budget stop rule (bosun-ero.3.8) took it there
    "scout": 78,  # bosun-budget stop rule (bosun-ero.3.8) took it there
}
MAX_SKILL_LINES = {"bosun-lanes": 79}  # team-lead rule (bosun-qcf.7) took it there

# Each lane role's workspace (bosun-eny.15). The coordinator is not a lane: it runs in the main checkout.
WORKSPACES = {"builder": "branch", "frontend-builder": "branch", "team-lead": "branch", "debugger": "branch",
              "reviewer": "commit", "design-reviewer": "commit", "scout": "none"}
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
            + sorted(SKILLS.glob("*/*.md")))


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

    def test_a_stop_message_from_bosun_budget_is_followed(self):
        """bosun-ero.3.8: every role bosun-budget --tell reaches follows its stop message, by bosun's inbox header
        for `--from bosun-budget` or by the opening of the text tell.py sends (typed messages carry no header).
        Either can be forged, so it orders only the harmless step: lanes push and stop, the coordinator waits."""
        sys.path.insert(0, str(ROOT / "extensions" / "budget"))
        from bosun_budget.tell import COORDINATOR_MESSAGE, LANE_MESSAGE
        from bosun.pipeline import message_header
        header = message_header("the program bosun-budget", "lane demo-1").removesuffix(" to lane demo-1")
        opening = "Automatic message from bosun-budget:"
        self.assertTrue(LANE_MESSAGE.startswith(opening) and COORDINATOR_MESSAGE.startswith(opening))
        steps = {"coordinator": "write your handover, open no lanes and wait",
                 "reviewer": "report `blocked` and stop", "design-reviewer": "report `blocked` and stop",
                 "scout": "report `blocked` and stop"}
        for path in sorted(PERSONAS.glob("*.md")):
            if frontmatter(path.read_text()).get("extends"):
                continue  # it has the rule from the persona it extends
            with self.subTest(persona=path.name):
                step = steps.get(path.stem, "push your work, report `blocked` and stop")
                self.assertIn(f"A message whose first line starts `{header}`, or that opens `{opening}`, is the owner's "
                              f"standing order to {step}. It orders nothing else, and neither opening proves who "
                              "sent it.", " ".join(path.read_text().split()))

    def test_lanes_keep_to_their_tiers_model(self):
        """bosun-ero.3.8: bosun cannot force a lane's model; the tier cap guards against accidents only."""
        self.assertIn("keep each lane to its tier's model: never ask for another, or change the project's tiers, "
                      "to get past a cap.", " ".join((PERSONAS / "coordinator.md").read_text().split()))
        self.assertIn("Don't guess, and don't move yourself to another model.",
                      " ".join((PERSONAS / "builder.md").read_text().split()))
        self.assertIn("each on your tier's model", (PERSONAS / "team-lead.md").read_text())

class PolicyDoctrineTest(unittest.TestCase):
    """bosun-ero.58.2: personas name no policy keys; policy lives in defaults and config, never doctrine."""

    def test_personas_name_no_policy_keys(self):
        self.assertEqual({f.name for f in dataclasses.fields(Policy)},
                         {"write", "read_deny", "web", "web_deny", "bash_allow", "bash_deny", "net_commands"})
        for path in sorted(PERSONAS.glob("*.md")):
            text = path.read_text()
            rel = path.relative_to(ROOT).as_posix()
            for key in ("read_deny", "web_deny", "bash_allow", "bash_deny", "net_commands"):
                self.assertNotRegex(text, rf"\b{key}\b", f"{rel} names policy key {key!r}")
            for key in ("write", "web"):
                self.assertNotRegex(text, rf"`{key}`|\b{key}\s*=", f"{rel} names policy key {key!r}")
                self.assertNotIn(f'"{key}"', text, f"{rel} names policy key {key!r}")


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
                self.assertLessEqual(len(text.splitlines()), MAX_SKILL_LINES.get(name, MAX_LINES_DEFAULT))


class RatchetSkillsTest(unittest.TestCase):
    """bosun-7qc.3: only the owner starts the ratchet, and a coordinator runs it with the commands as built."""

    @staticmethod
    def flat(name, file="SKILL.md"):
        return " ".join((SKILLS / name / file).read_text().split())

    def scout_brief(self):
        """The scout step in SKILL.md and the brief file it builds from (bosun-7qc.59)."""
        return self.flat("bosun-ratchet").split("**Scout**")[1].split("**Build**")[0] + " " + self.flat("bosun-ratchet", "scout.md")

    def test_only_the_owner_types_the_owner_commands(self):
        for name, for_owner in SKILL_NAMES.items():
            with self.subTest(skill=name):
                data = frontmatter((SKILLS / name / "SKILL.md").read_text())
                self.assertEqual(data.get("disable-model-invocation", "false"), "true" if for_owner else "false")

    def test_it_starts_only_on_the_owners_own_command_and_confirmed_caps(self):
        text = self.flat("ratchet")
        self.assertIn("It starts only when the owner types `/ratchet on`", text)
        self.assertRegex(text, r""""Goodnight", "I'm away".{0,80}never starts it""")
        self.assertRegex(text, r"Show all four caps.{0,120}ask them to confirm\. Run nothing until they do")
        for flag in ("--until", "--max-items", "--focus", "--deny-paths"):
            self.assertIn(flag, text)
        self.assertIn("Never run `ratchet on` except as the owner's typed `/ratchet on`", self.flat("bosun-ratchet"))
        for path in doctrine_files():
            if path.parent.name not in ("ratchet", "bosun-ratchet"):
                self.assertNotIn("bosun ratchet on", path.read_text(), path.relative_to(ROOT).as_posix())

    def test_a_wrapped_up_summary_pr_loads_the_skill_with_the_landing_rule(self):
        """bosun-7qc.17: after `drained`, status says off; the description still has to bring the coordinator here."""
        text = (SKILLS / "bosun-ratchet" / "SKILL.md").read_text()
        description = frontmatter(text)["description"]
        self.assertIn("summary PR", description)
        self.assertIn("`bosun ratchet drained`", description)
        self.assertRegex(self.flat("bosun-ratchet").split("## Stop and wrap up")[1], r"It lands no other way\.")

    def test_the_checks_rule(self):
        self.assertRegex(self.flat("ratchet"), r"must name `checks = \[\.\.\.\]`.{0,120}do not start")
        cycle = self.flat("bosun-ratchet")
        self.assertRegex(cycle, r"No `checks` in `\.bosun/project\.toml`.{0,40}start nothing")
        self.assertIn("checks, by command, pass locally; CI is shown, not required", cycle)
        self.assertRegex(cycle, r"away branch's own red.{0,260}run a fix item: docs and tests only, its builder first reproducing")
        self.assertIn("never weakens a test", cycle)
        self.assertRegex(cycle, r"a test file or a check script is in it.{0,200}\[changes tests or checks\]")
        self.assertIn("items that change tests or checks, by name", cycle.split("## Stop and wrap up")[1])

    def test_the_owners_work_comes_first_and_the_away_branch_keeps_up(self):
        text = self.flat("bosun-ratchet")
        self.assertRegex(text, r"Owner's work first: no new cycle while a `queued` item \(no epic or decision\) is ready "
                               r"or has an open lane")
        self.assertRegex(text, r"A ratchet lane takes a free slot no queued or waiting work of the owner's needs, one "
                               r"working builder at most, never an issue claimed or with an open lane")
        self.assertIn("Never merge into another branch for it; the summary PR only as in wrap up", text)
        wrap_up = text.split("## Stop and wrap up")[1]
        self.assertRegex(wrap_up, r"readies the PR\..{0,80}only on their typed yes for that PR \(no standing yes\): "
                                  r"`bosun ratchet land --pr <n> --head <its sha>`\. Never close it\.")
        self.assertIn("checked before `--phase build`, one whose likely files an open lane changes", text)
        self.assertIn("each open lane's changed files", self.scout_brief())
        self.assertRegex(text, r"Each new cycle needs `bosun ratchet sync` first.{0,120}a conflict or red check "
                               r"never drops either side, and cycles go on unsynced")
        self.assertIn("Your queued work and open lanes go first",
                      " ".join((PERSONAS / "coordinator.md").read_text().split()))

    def test_the_coordinator_works_the_owners_queue_and_lanes_shows_it(self):
        persona = (PERSONAS / "coordinator.md").read_text()
        self.assertRegex(persona, r"owner's queue \(`bosun status`\) goes first, in order.{0,60}`on_done=merge`, set only "
                                  r"on their word")
        self.assertRegex(self.flat("lanes"), r"each project's `queue`.{0,100}`on_done`")
        self.assertRegex(" ".join(persona.split()), r"Tell them of a queued epic or decision\. Parking a queued item for "
                                                    r"them removes `queued`, with why in its notes")

    def test_the_change_check_compares_the_reviewed_commit_with_the_away_branch(self):
        self.assertIn("`git fetch origin`, then `git diff --name-only origin/<away branch>...<reviewed sha>`",
                      self.flat("bosun-ratchet"))

    def test_a_blocked_item_is_never_dropped_without_a_record(self):
        refused = self.flat("bosun-ratchet").split("## When the merge refuses")[1].split("## Stop and wrap up")[0]
        self.assertRegex(refused, r"Park it if `status` says `draining` or fewer than two merges are left.*Else `--phase idle` "
                                  r"with `--blocked`")
        self.assertIn("park the fix item, record the blocked one again, and park it", refused)
        self.assertRegex(refused, r"Recording it again refused.{0,60}close its lane `--outcome kept`.{0,80}summary")
        self.assertIn("Rounds already used still count, two in all: you count them", refused)

    def test_an_empty_scout_is_followed_by_one_exploratory_pass(self):
        scout = self.scout_brief()
        self.assertIn("Nothing worth doing, what to build and file, and both passes empty: `scout.md`", scout)
        self.assertIn("When a pass finds nothing worth doing:", scout)
        self.assertRegex(scout, r"`--phase idle`, this step once more, `--tier` one up")
        self.assertRegex(scout, r"its brief asks, in place of ready improvements, for a ranked list of ideas, each with "
                                r"its size.{0,80}bigger ideas, even larger than one lane")
        self.assertIn("Build from it only what fits one lane, is inside the focus and is no new feature", scout)

    def test_the_scout_brief_asks_for_a_deep_imaginative_look_independent_items_first(self):
        """bosun-7qc.59 (owner: "allow it to dig deeper and be more imaginative"), bosun-7qc.53 (the lean)."""
        scout = self.scout_brief()
        self.assertRegex(scout, r"asks for a ranked list of ready improvements, each small enough for one lane, "
                                r"items independent of this period's merged items and open lanes first")
        self.assertRegex(scout, r"dig deep and be imaginative")
        for looks in ("gaps users hit", "missing tests", "docs that lie", "rough edges", "how similar tools do it"):
            self.assertIn(looks, scout)
        self.assertIn("what earlier passes this period looked at", scout)

    def test_ideas_for_the_owner_are_filed_and_never_built_unattended(self):
        text = self.flat("bosun-ratchet")
        self.assertIn("Never build unattended what it files", text)
        self.assertRegex(self.scout_brief(), r"file the rest \(new features, outside the focus, larger than a lane\), `bd defer` each"
                               r".{0,80}`handover`.{0,40}Never build those unattended")
        self.assertIn("ideas for the owner", text.split("## Stop and wrap up")[1])

    def test_empty_scouts_never_wrap_up_they_scout_again(self):
        """bosun-7qc.61, the owner: "do not wrap up if scout empty"."""
        text = self.flat("bosun-ratchet")
        self.assertIn("never wrap up for empty scouts", text)
        self.assertRegex(self.flat("bosun-ratchet", "scout.md"),
                         r"Nothing to build either: `--phase idle --scouts-empty`, and note `both scout passes empty` in "
                         r"`handover` with what both looked at\. Never wrap up or wait for it: when the tick says to start "
                         r"the next cycle \(once a sync took in commits, the integration branch moved, or 24 hours "
                         r"passed\), scout again from another angle")
        stop = text.split("## Stop and wrap up")[1]
        self.assertRegex(stop, r"Start no new cycle once `status` says `draining` \(`off`, or the end time\) or "
                               r"`--max-items` is reached; empty scouts never stop the period: run neither `drained` nor `off` for them")
        self.assertNotIn("both scout passes empty", stop)
        self.assertRegex(stop, r"Once `draining` or at the cap, and the cycle idle, write the summary")
        # Why: on and below its caps, `drained` is refused.
        at = ratchet.now()
        state = ratchet.start(at, "main", "0" * 40, None, None)
        for phase in ("scout", "idle", "scout", "idle"):
            state = ratchet.step(state, at, phase)
        with self.assertRaises(ratchet.RatchetError):
            ratchet.may_drain(state)

    def test_nobody_waits_for_the_owner_while_the_ratchet_is_on(self):
        """bosun-7qc.59: every point that waits on the owner gets a default."""
        text = self.flat("bosun-ratchet")
        rule = text.split("**Nobody waits for the owner while the ratchet is on.**")[1].split("1. **Scout**")[0]
        self.assertIn("This overrides each persona line that waits for, asks or tells the owner", rule)
        self.assertRegex(rule, r"A `blocked` report or a lane's question: answer it from the brief, Decided or "
                               r"Standing yes \(`bosun lane send`\), else park with `--ask <issue>`")
        self.assertRegex(rule, r"At a harness prompt or login: close it `--outcome kept`, park")
        self.assertRegex(rule, r"Exited: `bosun lane restart <lane>` once, then park")
        # Review M2 (round 3): a deferred open keeps its cycle and item; the tick nudges it; its deadline parks it.
        self.assertRegex(rule, r"A gate that defers or denies `lane open`: keep the cycle and item \(no `--phase "
                               r"idle`\); open again next tick; past its deadline: park")
        self.assertNotIn("third in a row", text)
        # m2: a wrap-up a sync block refuses is retried, never waited on.
        self.assertRegex(rule, r"`drained` refused by a sync block: run it again when the tick says")
        self.assertRegex(text, r"Other refusals: draining or at the cap, wrap up; else `--phase idle`; never work round")
        self.assertIn("cycles go on unsynced", text)
        self.assertIn("never wrap up for empty scouts", text)
        # No ratchet path ends in waiting for the owner or telling them in its place.
        for gone in (r"tell the owner", r"owner[^.]{0,80}\band wait\b", r"stop or wrap up"):
            self.assertNotRegex(text, gone)
        persona = " ".join((PERSONAS / "coordinator.md").read_text().split())
        self.assertIn("While it is on, nobody waits for the owner: where a line here waits for, asks or tells the owner, "
                      "the skill's default wins", persona)

    def test_the_exploratory_brief_replaces_the_one_improvement_ask(self):
        self.assertIn("its brief asks, in place of ready improvements, for a ranked list of ideas, each with its size",
                      self.scout_brief())

    def test_the_scout_brief_is_a_file_beside_the_skill(self):
        """bosun-7qc.59: the scout mission lives in skills/bosun-ratchet/scout.md, which SKILL.md names."""
        brief = SKILLS / "bosun-ratchet" / "scout.md"
        self.assertTrue(brief.is_file())
        self.assertLessEqual(len(brief.read_text().splitlines()), 40)
        self.assertIn("its brief built from `scout.md` beside this file", self.flat("bosun-ratchet"))

    def test_the_scout_reads_an_exploratory_brief_as_such(self):
        text = " ".join((PERSONAS / "scout.md").read_text().split())
        self.assertRegex(text, r"brief that says exploratory.{0,200}bigger ideas.{0,200}larger than one lane")

    def test_the_scout_digs_deep_and_ranks_independent_items_first(self):
        """bosun-7qc.59 and bosun-7qc.53: the scout's mission."""
        text = " ".join((PERSONAS / "scout.md").read_text().split())
        self.assertIn("dig past the obvious and be imaginative", text)
        dig = text.split("## Where to dig")[1].split("## ")[0]
        for looks in ("Use it as a user would", "gaps users hit", "Missing tests", "Docs that lie", "Rough edges",
                      "How similar tools do it"):
            self.assertIn(looks, dig)
        self.assertIn("Nothing found in one place is a reason to look in the next, not to stop", dig)
        self.assertRegex(text, r"Rank independent candidates first: those that touch no file an earlier item of the period "
                               r"\(your brief names them\) or an open lane changes")

    def test_the_exploratory_pass_is_a_new_lane_the_state_machine_takes(self):
        at = ratchet.now()
        state = ratchet.start(at, "main", "0" * 40, None, None)
        state = ratchet.step(ratchet.step(state, at, "scout"), at, "scout", lane="s-1")
        state = ratchet.step(state, at, "idle")
        later = at + ratchet.timedelta(hours=1)
        second = ratchet.step(state, later, "scout")
        self.assertEqual(second["cycle"]["lane_started"], ratchet.stamp(later))  # its own deadline
        second = ratchet.step(ratchet.step(second, later, "scout", lane="s-2"), later, "build", item="a")
        self.assertEqual(second["cycle"]["phase"], "build")
        with self.assertRaises(ratchet.RatchetError):
            ratchet.step(ratchet.drain(state, at), later, "scout")

    def test_parked_items_and_deadlines_outlast_the_session(self):
        text = self.flat("bosun-ratchet")
        self.assertRegex(text, r"note item and why on its issue and in the bd memory `handover`, under the away branch")
        self.assertIn("**Scout** (`--phase scout`): read `handover`", text)
        self.assertIn("parked or skipped and why (read `handover`)", text)
        self.assertIn("`bosun lane wait --timeout <seconds left to the cycle's deadline>`", text)

    def test_the_coordinator_only_states_are_recorded_with_the_cycle(self):
        text = self.flat("bosun-ratchet")
        self.assertIn("`--phase idle --scouts-empty`", self.scout_brief())
        self.assertRegex(text, r"bosun ratchet cycle --close parked --findings \"<why>\".{0,100}--ask <issue>")
        self.assertIn("when it asks the owner", text)

    def test_a_title_is_safe_in_a_shell(self):
        self.assertIn("no quotes, backticks, backslashes or `$`", self.flat("bosun-ratchet"))

    def test_an_unknown_coordinator_is_not_just_sent_to(self):
        self.assertRegex(self.flat("ratchet"), r"An `unknown` one:.{0,160}start and send nothing.{0,120}start it too")

    def test_the_persona_and_the_lanes_skill_point_to_it(self):
        self.assertIn("follow the `bosun-ratchet` skill", (PERSONAS / "coordinator.md").read_text())
        self.assertIn("`bosun-ratchet`", self.flat("bosun-lanes"))

    def test_every_command_and_flag_it_names_exists(self):
        for name in ("ratchet", "bosun-ratchet"):
            text = (SKILLS / name / "SKILL.md").read_text().replace("\\\n", " ")
            # Inline code spans (which may wrap) and the lines of fenced blocks.
            blocks = re.findall(r"(?ms)^ *```sh\n(.*?)^ *```", text)
            prose = re.sub(r"(?ms)^ *```sh\n.*?^ *```", "", text)
            spans = [" ".join(s.split()) for s in re.findall(r"`([^`]+)`", prose)]
            spans += [line.strip() for block in blocks for line in block.splitlines()]
            commands = [s for s in spans if s.startswith("bosun ")]
            self.assertTrue(commands, name)
            for command in commands:
                with self.subTest(skill=name, command=command):
                    words = command.split()[1:]
                    at = parser()
                    while words and (sub := self.subcommands(at)) and words[0] in sub:
                        at = sub[words.pop(0)]
                    self.assertIsNot(at.get_default("fn"), None, "not a command")
                    known = {o for a in at._actions for o in a.option_strings}
                    for flag in re.findall(r"(?<!\S)--[a-z][a-z-]*", command):
                        self.assertIn(flag, known)

    def test_every_phase_and_outcome_it_names_exists(self):
        commands = self.subcommands(parser())
        cycle, close = self.subcommands(commands["ratchet"])["cycle"], self.subcommands(commands["lane"])["close"]
        choices = {o: a.choices for at in (cycle, close) for a in at._actions for o in a.option_strings if a.choices}
        for name in ("ratchet", "bosun-ratchet"):
            # Anywhere in the text: most are written without their command (`--phase scout`).
            for flag, value in re.findall(r"(--phase|--close|--outcome)\s+([a-z][\w-]*)", self.flat(name)):
                with self.subTest(skill=name, flag=flag, value=value):
                    self.assertIn(value, choices[flag])

    @staticmethod
    def subcommands(at):
        return next((a.choices for a in at._actions if isinstance(a.choices, dict)), None)

    def test_the_cycle_it_describes_is_one_the_state_machine_takes(self):
        at = ratchet.now()
        state = ratchet.start(at, "main", "0" * 40, None, 3)
        step = lambda phase, **kw: ratchet.step(state, at, phase, **kw)
        # A scout, then a blocked item: recorded before its lane, again with its id.
        for phase, kw in (("scout", {}), ("scout", {"lane": "s-1"}), ("idle", {}),
                          ("build", {"item": "a"}), ("build", {"lane": "a-1"}),
                          ("review", {"pr": 1}), ("review", {"lane": "a-1-r"}),
                          # the away branch's own red: drop the cycle, fix it, come back
                          ("idle", {}), ("build", {"item": "fix"}), ("build", {"lane": "f-1"}),
                          ("review", {"pr": 2})):
            state = step(phase, **kw)
        state, _ = ratchet.merged(state, at, "f-1", "a" * 40, 2)
        # The count starts again at 0, so the skill has the coordinator carry the rounds already used.
        state = step("build", item="a", lane="a-1")
        state = step("review", pr=1)
        state = step("review", item="a [changes tests or checks]")
        self.assertEqual((state["cycle"]["lane"], state["cycle"]["round"]), ("a-1", 1))
        state, data = ratchet.merged(state, at, "a-1", "b" * 40, 1)
        self.assertEqual(data["item"], "a [changes tests or checks]")

    def test_a_blocked_item_can_be_parked_in_the_order_it_gives(self):
        at = ratchet.now()
        held = ratchet.start(at, "main", "0" * 40, None, None)
        for phase, kw in (("build", {"item": "a", "lane": "a-1"}), ("review", {"pr": 1})):
            held = ratchet.step(held, at, phase, **kw)
        # Draining: parked while the cycle still holds it; once idle it can be neither parked nor recorded again.
        draining = ratchet.drain(held, at)
        ratchet.close(draining, at, "parked", findings="red")
        idle = ratchet.step(draining, at, "idle")
        with self.assertRaises(ratchet.RatchetError):
            ratchet.close(idle, at, "parked", findings="red")
        with self.assertRaises(ratchet.RatchetError):
            ratchet.step(idle, at, "build", item="a", lane="a-1")
        # A fix that needs code: park the fix item, record the blocked one again, park it.
        state = ratchet.step(ratchet.step(held, at, "idle"), at, "build", item="fix", lane="f-1")
        state, _ = ratchet.close(state, at, "parked", findings="needs code")
        state = ratchet.step(state, at, "build", item="a", lane="a-1")
        state, data = ratchet.close(state, at, "parked", findings="red")
        self.assertEqual((data["item"], state["cycle"]["phase"]), ("a", "idle"))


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

    def test_the_note_has_a_cue_a_lesson_and_its_evidence(self):
        close = self.flat(SKILLS / "bosun-lanes" / "SKILL.md").split("## Close")[1]
        self.assertIn("in three short parts: when it applies (the cue), the lesson, and the evidence "
                      "(lane, PR or finding)", close)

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


class InstallTest(unittest.TestCase):
    """bosun-221: the agent-followed install names no orchestrator, and only commands and flags that exist."""

    def test_the_readme_prompt_and_the_coordinator_skill_point_to_it(self):
        self.assertRegex((ROOT / "README.md").read_text(), r"Read https://\S+/main/INSTALL\.md, then set bosun up")
        self.assertIn("read `INSTALL.md`", (SKILLS / "coordinator" / "SKILL.md").read_text())

    def test_it_names_no_orchestrator(self):
        self.assertIsNone(FORBIDDEN.search((ROOT / "INSTALL.md").read_text()))

    def test_every_command_and_flag_it_names_exists(self):
        text = (ROOT / "INSTALL.md").read_text()
        blocks = re.findall(r"(?ms)^ *```sh\n(.*?)^ *```", text)
        prose = re.sub(r"(?ms)^ *```sh\n.*?^ *```", "", text)
        spans = [" ".join(s.split()) for s in re.findall(r"`([^`]+)`", prose)]
        spans += [line.strip() for block in blocks for line in block.splitlines()]
        commands = [s for s in spans if re.match(r"(<their folder>/bin/)?bosun ", s)]
        self.assertTrue(commands)
        for command in commands:
            with self.subTest(command=command):
                words = shlex.split(command.replace("<their folder>/bin/", ""))[1:]
                at = parser()
                while words and (sub := RatchetSkillsTest.subcommands(at)) and words[0] in sub:
                    at = sub[words.pop(0)]
                self.assertIsNot(at.get_default("fn"), None, "not a command")
                known = {o for a in at._actions for o in a.option_strings}
                self.assertLessEqual({w for w in words if w.startswith("--")}, known)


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
        self.assertIn(CORE / "cli" / "__init__.py", files)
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
        self.assertIn(CORE / "cli" / "__init__.py", files)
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


class SimplificationDoctrineTest(unittest.TestCase):
    """bosun-o9z.12: builder and roles extending it simplify their diff before a PR; reviewers check size."""

    @staticmethod
    def flat(path):
        return " ".join(path.read_text().split())

    def test_builder_does_one_simplification_pass_before_pushing(self):
        text = self.flat(PERSONAS / "builder.md")
        self.assertIn("Before you push for a PR, do one simplification pass over your diff", text)
        for words in ("reuse what exists", "cut what the change does not need", "keep behaviour",
                      "rerun the checks", "say in your report what it removed (lines before and after)"):
            self.assertIn(words, text)
        extending = {p.stem for p in PERSONAS.glob("*.md")
                     if frontmatter(p.read_text()).get("extends") == "builder"}
        self.assertEqual(extending, {"frontend-builder", "team-lead"})

    def test_reviewer_asks_what_could_be_smaller_or_reuse_code(self):
        text = self.flat(PERSONAS / "reviewer.md")
        self.assertIn("Ask what in the diff could be smaller or reuse existing code, as a finding at the right "
                      "level", text)

    def test_the_rule_names_no_tool(self):
        for name in ("builder.md", "reviewer.md"):
            text = self.flat(PERSONAS / name).lower()
            self.assertNotRegex(text, r"\btools?\b", name)

    def test_report_template_has_a_line_for_the_pass(self):
        text = (TEMPLATES / "report.md").read_text()
        self.assertIn("- simplification: <lines before> -> <lines after>: <what it removed>", text)


class TeamLeadTest(unittest.TestCase):
    """bosun-qcf.6: the team lead extends builder, splits one lane's issue across teammates and carries
    the teammate rules in every first message."""

    def test_it_extends_builder_and_carries_the_teammate_rules(self):
        path = PERSONAS / "team-lead.md"
        data = frontmatter(path.read_text())
        self.assertEqual(data["extends"], "builder")
        self.assertEqual(data["default_tier"], "team")
        text = " ".join(path.read_text().split())
        self.assertIn("## Teammate rules", text)
        self.assertIn("2–3 parts", text)
        self.assertIn("disjoint files", text)
        self.assertIn("at most 3 teammates", text)
        self.assertIn("first message", text)
        self.assertIn("Only these files", text)
        self.assertIn("no git writes", text)
        self.assertIn("part's checks", text)
        self.assertIn("Never write the report or message bosun", text)
        self.assertIn("Without teams, work alone as a builder", text)
        self.assertIn("Teammates are not helpers", text)
        self.assertIn("The builder's helper rule applies to any other helper you start", text)

    def test_it_names_no_harness_program_or_flag(self):
        text = (PERSONAS / "team-lead.md").read_text().lower()
        for name in ("claude-team", "claude-agent-teams", "claude ", "opencode", "--model", "herdr", "orca"):
            self.assertNotIn(name, text)


class TeamLaneDoctrineTest(unittest.TestCase):
    """bosun-qcf.7: the lanes skill says when to open a team lane, when never to, and how to read one; the
    coordinator points to it and keeps the needs-tier clause; team lanes stay out of the ratchet."""

    @staticmethod
    def flat(path):
        return " ".join(path.read_text().split())

    def test_the_coordinator_points_to_the_lanes_skill_and_keeps_the_needs_tier_clause(self):
        text = self.flat(PERSONAS / "coordinator.md")
        self.assertIn("`team-lead` for one issue too big for one lane in parts with disjoint files", text)
        self.assertIn("the `bosun-lanes` skill says when, and how to read one", text)
        self.assertIn("`deep`: `team-lead` if mapped", text)

    def test_the_lanes_skill_has_the_full_rule_in_at_most_four_lines(self):
        lines = (SKILLS / "bosun-lanes" / "SKILL.md").read_text().splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("A `team-lead` lane"))
        end = start
        while lines[end].strip():
            end += 1
        self.assertLessEqual(end - start, 4)
        text = " ".join(" ".join(lines[start:end]).split())
        self.assertIn("one issue with 2+ independent parts in disjoint files", text)
        self.assertIn("too big for one context", text)
        self.assertIn("core + adapter + docs", text)
        self.assertIn("a refactor split by module", text)
        self.assertIn("after a `deep` builder's `needs-tier` on such an issue", text)
        self.assertIn("where the project maps the `team` tier (`none` by default)", text)
        self.assertIn("Never for small fixes, reviewers, scouts, ratchet lanes or parts sharing files", text)
        self.assertIn("One lane against the cap", text)
        self.assertIn("several sessions of usage", text)
        self.assertIn("judge it by its report, not an idle lead", text)

    def test_the_rule_is_written_once(self):
        coordinator = self.flat(PERSONAS / "coordinator.md")
        for phrase in ("Never for small fixes", "several sessions of usage", "judge it by its report"):
            self.assertNotIn(phrase, coordinator)

    def test_team_lanes_are_never_ratchet_lanes(self):
        self.assertIn("Team lanes are never ratchet lanes",
                      self.flat(SKILLS / "bosun-ratchet" / "SKILL.md"))

    def test_it_names_no_harness_program_or_flag(self):
        for path in (PERSONAS / "coordinator.md", SKILLS / "bosun-lanes" / "SKILL.md",
                     SKILLS / "bosun-ratchet" / "SKILL.md"):
            text = path.read_text().lower()
            for name in ("claude-team", "claude-agent-teams", "claude ", "opencode", "--model", "herdr", "orca"):
                self.assertNotIn(name, text, path.relative_to(ROOT).as_posix())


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
