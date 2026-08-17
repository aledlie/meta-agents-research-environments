# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the terms described in the LICENSE file in
# the root directory of this source tree.


import logging
import os
from abc import ABC, abstractmethod
from typing import Any

from are.simulation.agents.are_simulation_agent_config import (
    ARESimulationReactAgentConfig,
    ARESimulationReactAppAgentConfig,
    ARESimulationReactBaseAgentConfig,
    RunnableARESimulationAgentConfig,
)
from are.simulation.agents.default_agent.prompts import (
    DEFAULT_ARE_SIMULATION_APP_AGENT_REACT_JSON_SYSTEM_PROMPT,
    DEFAULT_ARE_SIMULATION_REACT_JSON_SYSTEM_PROMPT,
)

MAX_ITERATIONS_ENV = "ARE_MAX_ITERATIONS"
DEFAULT_MAX_ITERATIONS = 80


def max_iterations() -> int:
    """ReAct iteration budget, overridable per run via ``ARE_MAX_ITERATIONS``.

    The default is deliberately unchanged: it is a benchmark parameter, and
    raising it globally would silently alter gaia2 results by letting agents
    that previously ran out of budget finish. Scenarios that legitimately need a
    longer loop — a report over dozens of files, say — opt in per run instead.

    An unparseable or non-positive value falls back to the default with a
    warning rather than raising: an env-var typo should not abort a benchmark
    that would otherwise run correctly.
    """
    raw = os.environ.get(MAX_ITERATIONS_ENV)
    if raw is None:
        return DEFAULT_MAX_ITERATIONS
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        logging.getLogger(__name__).warning(
            "ignoring %s=%r — expected a positive integer, using %d",
            MAX_ITERATIONS_ENV,
            raw,
            DEFAULT_MAX_ITERATIONS,
        )
        return DEFAULT_MAX_ITERATIONS
    return value


class AbstractAgentConfigBuilder(ABC):
    """
    Abstract class for building agent configs.
    """

    @abstractmethod
    def build(
        self,
        agent_name: str,
    ) -> Any:
        """
        Method to build a config.
        :param agent_name: Name of the agent that affects the config type.
        :returns: An instance of the config.
        """


class AgentConfigBuilder(AbstractAgentConfigBuilder):
    def build(
        self,
        agent_name: str,
    ) -> RunnableARESimulationAgentConfig:
        match agent_name:
            case "default":
                return ARESimulationReactAgentConfig(
                    agent_name=agent_name,
                    base_agent_config=ARESimulationReactBaseAgentConfig(
                        system_prompt=str(
                            DEFAULT_ARE_SIMULATION_REACT_JSON_SYSTEM_PROMPT
                        ),
                        max_iterations=max_iterations(),
                    ),
                )

            case _:
                raise ValueError(f"Agent {agent_name} not found")


class AppAgentConfigBuilder(AbstractAgentConfigBuilder):
    def build(
        self,
        agent_name: str,
    ) -> ARESimulationReactAppAgentConfig:
        match agent_name:
            case "default_app_agent":
                return ARESimulationReactAppAgentConfig(
                    agent_name=agent_name,
                    system_prompt=str(
                        DEFAULT_ARE_SIMULATION_APP_AGENT_REACT_JSON_SYSTEM_PROMPT
                    ),
                    max_iterations=max_iterations(),
                )
            case _:
                raise ValueError(f"Sub agent {agent_name} not found")
