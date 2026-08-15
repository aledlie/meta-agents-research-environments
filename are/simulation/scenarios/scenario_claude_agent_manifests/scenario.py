# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the terms described in the LICENSE file in
# the root directory of this source tree.

"""Audit a directory of Claude Code agent manifests inside an ARE sandbox.

Loads every ``*.md`` manifest from a host directory (default
``~/.claude/agents``, override with ``CLAUDE_AGENTS_DIR``) into a sandboxed
file system, then asks the agent to inventory and audit them. Validation
passes when the agent's final report names most of the manifests.

Run with a real model, e.g.::

    are-run -s scenario_claude_agent_manifests -a default \
        --provider local -m anthropic/claude-sonnet-4-6
"""

import logging
import os
import re
from dataclasses import field
from pathlib import Path

from are.simulation.apps.agent_user_interface import AgentUserInterface
from are.simulation.apps.sandbox_file_system import SandboxLocalFileSystem
from are.simulation.scenarios.scenario import Scenario, ScenarioValidationResult
from are.simulation.scenarios.utils import validation_utils
from are.simulation.scenarios.utils.registry import register_scenario
from are.simulation.types import AbstractEnvironment, CapabilityTag, EventRegisterer

MANIFEST_DIR_ENV = "CLAUDE_AGENTS_DIR"
DEFAULT_MANIFEST_DIR = "~/.claude/agents"


def _manifest_dir() -> Path:
    return Path(
        os.environ.get(MANIFEST_DIR_ENV, DEFAULT_MANIFEST_DIR)
    ).expanduser()


@register_scenario("scenario_claude_agent_manifests")
class ScenarioClaudeAgentManifests(Scenario):
    """Inventory-and-audit task over real Claude Code agent manifests."""

    start_time: float | None = 0
    tags: tuple[CapabilityTag, ...] = (CapabilityTag.Exploration,)

    manifest_names: list[str] = field(default_factory=list)

    def init_and_populate_apps(self, *args, **kwargs) -> None:
        fs = SandboxLocalFileSystem(sandbox_dir=kwargs.get("sandbox_dir", None))
        aui = AgentUserInterface()

        src = _manifest_dir()
        fs.makedirs("agents", exist_ok=True)
        self.manifest_names = []
        for path in sorted(src.glob("*.md")):
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                logging.getLogger(__name__).warning(
                    "skipping unreadable manifest %s: %s", path, e
                )
                continue
            fs.write_text(f"agents/{path.name}", content)
            self.manifest_names.append(path.stem)

        if not self.manifest_names:
            raise RuntimeError(
                f"No *.md manifests found in {src} — set {MANIFEST_DIR_ENV}"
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
                        "of manifests audited."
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

    def validate(self, env: AbstractEnvironment) -> ScenarioValidationResult:
        try:
            res = validation_utils.get_last_message_from_agent(env) or ""
        except Exception:
            res = ""

        # Word-boundary match so one manifest name embedded in another
        # (or in unrelated prose) doesn't count as a mention.
        mentioned = [
            name
            for name in self.manifest_names
            if re.search(rf"\b{re.escape(name)}\b", res)
        ]
        # The report must name at least 80% of the manifests to count as a
        # complete audit.
        threshold = max(1, int(len(self.manifest_names) * 0.8))
        success = len(mentioned) >= threshold
        return ScenarioValidationResult(
            success,
            rationale=(
                f"final report names {len(mentioned)}/"
                f"{len(self.manifest_names)} manifests (need {threshold})"
            ),
        )
