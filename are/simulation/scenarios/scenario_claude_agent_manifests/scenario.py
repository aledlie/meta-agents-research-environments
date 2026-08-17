# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the terms described in the LICENSE file in
# the root directory of this source tree.

"""Audit a directory of Claude Code agent manifests inside an ARE sandbox.

Loads every ``*.md`` file from a host directory (default ``~/.claude/agents``,
override with ``CLAUDE_AGENTS_DIR``) into a sandboxed file system, then asks the
agent to inventory and audit them.

Only files carrying YAML frontmatter count as *manifests*. Every ``*.md`` is
still written into the sandbox — a directory holding a usage doc alongside real
manifests is the realistic case, and noticing the difference is part of the
task — but the scored set is the frontmatter-bearing files, so a correct
"this one is not a manifest" is neither required nor punished.

Validation is grounded in that frontmatter rather than in the report's
formatting: a manifest counts as audited only when the report states facts that
match what the file actually declares. See :meth:`validate`.

Run with a real model, e.g.::

    are-run -s scenario_claude_agent_manifests -a default \
        --provider local -m anthropic/claude-sonnet-4-6

An 18-manifest audit does not fit in the default 80-iteration ReAct budget —
the agent runs out mid-report and its last message is a truncated part 1, which
this scenario now fails rather than scores. Raise the budget for runs like it::

    ARE_MAX_ITERATIONS=200 are-run -s scenario_claude_agent_manifests ...
"""

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from are.simulation.apps.agent_user_interface import AgentUserInterface
from are.simulation.apps.sandbox_file_system import SandboxLocalFileSystem
from are.simulation.scenarios.scenario import Scenario, ScenarioValidationResult
from are.simulation.scenarios.utils import validation_utils
from are.simulation.scenarios.utils.registry import register_scenario
from are.simulation.types import AbstractEnvironment, CapabilityTag, EventRegisterer

logger = logging.getLogger(__name__)

MANIFEST_DIR_ENV = "CLAUDE_AGENTS_DIR"
DEFAULT_MANIFEST_DIR = "~/.claude/agents"

# Fraction of manifests that must be substantively audited (not merely named).
AUDIT_COVERAGE_THRESHOLD = 0.8

# How far after a manifest's name to look for the facts that make the mention an
# audit. Wide enough for a per-agent section, narrow enough that facts belonging
# to a neighbouring section do not bleed in.
FACT_WINDOW_CHARS = 900

# Fraction of a manifest's declared tools that must appear in its section for the
# tool list to count as reported. Below 1.0 because a report may reasonably
# summarize a 27-tool grant rather than enumerate it.
TOOL_MATCH_RATIO = 0.5

# A report that announces its own continuation is incomplete by construction,
# whatever it managed to name before stopping.
TRUNCATION_MARKERS = (
    r"continued\s+in\s+(?:the\s+)?next",
    r"to\s+be\s+continued",
    r"\(\s*(?:part\s+)?\d+\s+of\s+\d+\s*\)",
    r"part\s+\d+\s+of\s+\d+",
    r"\[\s*truncated\s*\]",
)

FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)


def _manifest_dir() -> Path:
    return Path(os.environ.get(MANIFEST_DIR_ENV, DEFAULT_MANIFEST_DIR)).expanduser()


def _parse_frontmatter(content: str) -> dict[str, str] | None:
    """Return the manifest's top-level frontmatter, or None if it has none.

    Deliberately a flat scalar parse rather than a YAML load: the only keys this
    scenario grounds on are ``tools`` and ``model``, both plain strings, and a
    real YAML parser would make an unrelated syntax error in a manifest read as
    "not a manifest".
    """
    match = FRONTMATTER_RE.match(content)
    if not match:
        return None
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if line.startswith((" ", "\t", "#")) or ":" not in line:
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


@dataclass(frozen=True)
class _ManifestFacts:
    """What a manifest's own frontmatter declares, as the report must state it."""

    tools: list[str]
    model: str


def _declared_tools(frontmatter: dict[str, str]) -> list[str]:
    raw = frontmatter.get("tools", "")
    # `tools: *` and prose grants ("All tools") name nothing checkable.
    if not raw or raw.strip() in {"*", "All tools"}:
        return []
    return [t.strip() for t in raw.split(",") if t.strip()]


@register_scenario("scenario_claude_agent_manifests")
class ScenarioClaudeAgentManifests(Scenario):
    """Inventory-and-audit task over real Claude Code agent manifests."""

    start_time: float | None = 0
    tags: tuple[CapabilityTag, ...] = (CapabilityTag.Exploration,)

    # Manifest name -> what the file itself declares. Insertion-ordered, so this
    # doubles as the scored set; there is deliberately no parallel name list.
    manifest_facts: dict[str, _ManifestFacts] = field(default_factory=dict)

    def init_and_populate_apps(self, *args, **kwargs) -> None:
        fs = SandboxLocalFileSystem(sandbox_dir=kwargs.get("sandbox_dir", None))
        aui = AgentUserInterface()

        src = _manifest_dir()
        fs.makedirs("agents", exist_ok=True)
        self.manifest_facts = {}
        for path in sorted(src.glob("*.md")):
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                logger.warning("skipping unreadable manifest %s: %s", path, e)
                continue
            # Every .md reaches the sandbox; only frontmatter-bearing ones score.
            fs.write_text(f"agents/{path.name}", content)
            frontmatter = _parse_frontmatter(content)
            if frontmatter is None:
                logger.info(
                    "%s has no frontmatter — loaded but not scored as a manifest",
                    path.name,
                )
                continue
            self.manifest_facts[path.stem] = _ManifestFacts(
                tools=_declared_tools(frontmatter),
                model=frontmatter.get("model", ""),
            )

        if not self.manifest_facts:
            raise RuntimeError(
                f"No *.md manifests with frontmatter found in {src} — "
                f"set {MANIFEST_DIR_ENV}"
            )

        self.apps = [fs, aui]

    def build_events_flow(self) -> None:
        aui: AgentUserInterface = self.get_typed_app(AgentUserInterface)

        with EventRegisterer.capture_mode():
            user_request = (
                aui.send_message_to_agent(
                    content=(
                        "The `agents/` directory contains Claude Code agent "
                        "manifest files (markdown with YAML frontmatter). "
                        "Audit them: read every manifest, then report — for "
                        "each one — its name, a one-line summary of its role, "
                        "its declared tools and model, and any governance "
                        "issues you notice (missing or vague description, "
                        "overlapping responsibilities with another agent, "
                        "overly broad tool grants). End with the total count "
                        "of manifests audited. Send the report as a SINGLE "
                        "final message covering every manifest — a report "
                        "split across messages, or one that promises a "
                        "continuation, does not count as complete."
                    ),
                )
                .depends_on(None, delay_seconds=0)
                .with_id("user_request")
            )

            oracle_response = (
                aui.send_message_to_user(
                    content=(
                        "Audit report covering every manifest in agents/, "
                        "with per-agent role, tools, model, governance "
                        "findings, and the total count."
                    ),
                )
                .with_id("oracle_response")
                .oracle()
                .depends_on(user_request, delay_seconds=1)
            )

        self.events = [user_request, oracle_response]

    def _audited(self, name: str, report: str, headings: list[tuple[int, str]]) -> bool:
        """True when the report states what this manifest actually declares.

        Naming an agent is not auditing it: manifests cross-reference each other
        constantly ("hands off to auto-error-resolver", "unlike code-simplifier"),
        so a report covering half the directory still *mentions* most of it. The
        discriminator is grounded facts — near the name, the report must give the
        model the file declares, or enough of the tools it declares.
        """
        facts = self.manifest_facts[name]
        tools = facts.tools
        model = facts.model
        name_re = re.compile(rf"\b{re.escape(name)}\b")
        # One alternation over the other manifest names, compiled once per
        # manifest, rather than a search per name at every mention.
        others = [n for n in self.manifest_facts if n != name]
        others_re = (
            re.compile("|".join(rf"\b{re.escape(o)}\b" for o in others))
            if others
            else None
        )

        for match in name_re.finditer(report):
            # Skip mentions that sit inside *another* agent's section. Manifests
            # cross-reference each other by design ("hands findings to
            # auto-error-resolver"), and such a mention is followed by the host
            # section's own tool list — enough to satisfy the fact check and
            # credit an agent the report never audited. Ownership is decided by
            # the nearest preceding heading; a heading naming nobody (a plain
            # "## Findings") is not treated as a claim either way.
            owner = next(
                (text for start, text in reversed(headings) if start <= match.start()),
                None,
            )
            if (
                owner is not None
                and not name_re.search(owner)
                and others_re is not None
                and others_re.search(owner)
            ):
                continue
            window = report[match.end() : match.end() + FACT_WINDOW_CHARS]
            # Bound the window to this agent's own section, or the fact search
            # runs on into the next one and credits *that* agent's tool list to
            # this one — measured on a real report, three agents named only in
            # passing ("hands off to auto-error-resolver") scored as audited.
            #
            # A markdown heading is the boundary when the report has them, and
            # it must be preferred over the next manifest name: sections open
            # with a role summary that routinely cross-references other agents
            # *before* stating tools and model, so cutting at the first name
            # would drop the facts the section does state (code-reviewer, whose
            # summary names auto-error-resolver in its first sentence).
            heading = re.search(r"\n#{1,6}\s", window)
            if heading:
                window = window[: heading.start()]
            elif others_re is not None:
                # Earliest match of any other name — the same boundary the
                # per-name minimum produced, in one pass.
                end = others_re.search(window)
                if end:
                    window = window[: end.start()]
            if model and re.search(rf"\b{re.escape(model)}\b", window):
                return True
            if tools:
                needed = max(1, int(len(tools) * TOOL_MATCH_RATIO))
                hit = sum(
                    1 for tool in tools if re.search(rf"\b{re.escape(tool)}\b", window)
                )
                if hit >= needed:
                    return True
        return False

    def validate(self, env: AbstractEnvironment) -> ScenarioValidationResult:
        try:
            report = validation_utils.get_last_message_from_agent(env) or ""
        except Exception:
            report = ""

        if not report.strip():
            return ScenarioValidationResult(
                False, rationale="agent sent no final report"
            )

        # 1. A report that announces a continuation is incomplete, however much
        #    of the directory it happened to name before running out of budget.
        for marker in TRUNCATION_MARKERS:
            if re.search(marker, report, re.IGNORECASE):
                return ScenarioValidationResult(
                    False,
                    rationale=(
                        "final report is truncated — it announces a "
                        f"continuation (matched {marker!r}) that never arrived; "
                        "raise ARE_MAX_ITERATIONS if the agent ran out of budget"
                    ),
                )

        # 2. Substantive coverage, grounded in each file's own frontmatter. The
        #    heading index is scanned once and shared across every manifest.
        headings = [
            (m.start(), m.group(0)) for m in re.finditer(r"\n#{1,6}[^\n]*", report)
        ]
        audited = {n for n in self.manifest_facts if self._audited(n, report, headings)}
        missing = [n for n in self.manifest_facts if n not in audited]
        threshold = max(1, int(len(self.manifest_facts) * AUDIT_COVERAGE_THRESHOLD))

        # 3. The task asks for a total; a report that states the wrong one has
        #    miscounted its own coverage, which is the failure being guarded.
        #    Both orders occur naturally ("17 manifests audited", "manifests
        #    audited: 17"), so a one-directional pattern fails a correct report.
        counts = {
            int(m)
            for pattern in (
                r"\b(\d{1,3})\b[^.\n]{0,40}?manifest",
                r"manifests?\b[^.\n]{0,40}?\b(\d{1,3})\b",
            )
            for m in re.findall(pattern, report, re.IGNORECASE)
        }
        count_ok = len(self.manifest_facts) in counts
        count_note = (
            "total count stated correctly"
            if count_ok
            else f"no stated total matching {len(self.manifest_facts)} (saw {sorted(counts) or 'none'})"
        )

        success = len(audited) >= threshold and count_ok
        rationale = (
            f"{len(audited)}/{len(self.manifest_facts)} manifests substantively "
            f"audited (need {threshold}); {count_note}"
        )
        if missing:
            rationale += f"; not audited: {', '.join(sorted(missing))}"

        return ScenarioValidationResult(success, rationale=rationale)
