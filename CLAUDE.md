# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Meta Agents Research Environments (ARE): a simulation platform for evaluating AI agents in dynamic, multi-step scenarios, and the home of the Gaia2 benchmark. Python package `are` (managed with uv/hatchling), plus a React GUI client and a separate container-based `gaia2-cli/` stack.

## Commands

Python (run from repo root; uv resolves extras from requirements*.txt):

```bash
# Full test suite (same as CI)
uv run --extra dev --extra gui pytest -v --pyargs are.simulation

# Single test file / test
uv run --extra dev --extra gui pytest are/simulation/tests/environment_test.py -v
uv run --extra dev --extra gui pytest are/simulation/tests/environment_test.py::test_name -v

# Lint / format / types
uvx ruff check --fix .
uvx ruff format .
uv run --extra dev pyright
```

GUI client (in `are/simulation/gui/client/`):

```bash
npm run dev      # Vite dev server (:8088), talks to Python server (:8080)
npm run tsc      # typecheck (CI gate)
npm run test     # vitest
npm run format   # prettier --write ./src
npm run relay    # regenerate __generated__/*.graphql.ts after query changes
```

Entry points: `are-run` (single scenario), `are-benchmark` (one click command; first arg is `run|judge|gaia2-run`), `are-gui` (FastAPI + Strawberry GraphQL server on :8080). Shared CLI options live in `are/simulation/cli/shared_params.py`.

gaia2-cli (separate uv projects in `gaia2-cli/{cli,core,runner}`, containers via **podman**, Python 3.12):

```bash
cd gaia2-cli
make all         # build all agent container images
make test        # cli + runner pytest suites
make verify      # smoke-test app CLIs inside images
uv run --project runner --python 3.12 gaia2-runner run-config --config runner/examples/quickstart_hermes.toml
```

Docs: `make -C docs html` (Sphinx; `html-strict` is the warnings-as-errors CI variant).

Test data uses **Git LFS** — run `git lfs fetch && git lfs checkout` on a fresh clone or some tests fail.

## Architecture

Core abstractions (best overview: `docs/foundations/index.rst`):

- **Environment** (`are/simulation/environment.py`) owns the `TimeManager` (simulated, not wall-clock time), event queue, event log, notification system, and registered apps. `start()` runs the event loop on a background thread so the world evolves while the agent acts: each tick fires due event triggers, drains the queue, advances time (with time-jumping to the next scheduled event).
- **Apps** (`are/simulation/apps/`) are stateful dataclasses subclassing `App` with `get_state()`/`load_state()`/`reset()`. Built-ins: email, calendar, messaging, contacts, shopping, cab, city, filesystem, MCP, plus `AgentUserInterface` (the agent↔user bridge, required in every env) and `SystemApp`/`ReminderApp` (wired into notifications).
- **Tools** are app methods exposed via stacked decorators from `are/simulation/tool_utils.py` and `types.py` — canonical pattern (see `apps/contacts.py`):
  ```python
  @type_check
  @app_tool()
  @data_tool()
  @event_registered(operation_type=OperationType.READ)
  def get_contacts(self, offset: int = 0) -> dict[str, Any]: ...
  ```
  Tool schemas are auto-derived from the signature and docstring — **docstrings are API surface**.
- **Events** (`are/simulation/types.py`): `Event`, `ConditionCheckEvent`, `OracleEvent`, `ValidationEvent`; typed AGENT/ENV/USER. Events form a DAG with dependencies and delays; the queue holds the future, the log is immutable history.
- **Scenarios** (`are/simulation/scenarios/scenario.py`) define apps + event DAG + validation. Lifecycle hooks: `initialize()`, `init_and_populate_apps()`, `build_events_flow()`, `validate(env)`. Registered with `@register_scenario("id")` (`scenarios/utils/registry.py`); discovery is lazy — built-ins are walked from `are/simulation/scenarios/`, third-party packages register via the `are.simulation.scenarios` entry-point group. Scenarios also load from JSON (`data_handler/{importer,exporter}.py`, format in `docs/api_reference/json_format.rst`) and directly from Hugging Face via `hf://datasets/<dataset>/<config>/<split>/<scenario_id>` URLs (`utils/huggingface.py`).
- **Agents** (`are/simulation/agents/`): `default_agent/` is a ReAct JSON agent built by `agent_factory.py`; LLM providers dispatch through `llm/llm_engine_builder.py` (LiteLLM for most, `hf/hf_engine.py` for HF inference providers). Notifications are pull-based: the agent drains timestamped messages each ReAct step.
- **Validation/judging** (`are/simulation/validation/`): LLM-as-judge scoring for Gaia2.

GUI: Python server (`gui/server/server.py`, Strawberry schema in `gui/server/graphql/`) serves the built client from `gui/client/build`. The client build is only produced during packaging when `BUILD_GUI=1` is set; for development run `npm run dev` against the Python server.

`gaia2-cli/` is a parallel evaluation stack: Gaia2 apps repackaged as real shell CLIs inside containers, driven by agent runtimes (hermes, openclaw, mini-swe, oracle in `containers/`), judged against scenario oracles, with a host-side runner (`runner/`, TOML configs, trace viewer).

## Conventions

- **File header**: every Python/TS source file starts with the Meta copyright block (`Copyright (c) Meta Platforms, Inc. and affiliates. ...`) — copy it from any existing file; nothing auto-inserts it.
- **Typing**: `typing.Dict/List/Optional/Set/Tuple` are banned by ruff — use `dict`, `list`, `T | None`, `set`, `tuple`. Ruff targets py312; pyright runs at basic strictness on `are/simulation`.
- **Timezone rule**: `datetime.fromtimestamp()` must always pass `tz=timezone.utc` — a repo-wide meta-test (`tests/datetime_test.py`) scans all source files and fails otherwise.
- **GraphQL sync is CI-enforced**: after changing the Strawberry schema or Relay queries, regenerate and **commit** `schema.graphql` and `__generated__/*.graphql.ts` (CI fails on any uncommitted diff). Note the `npm run graphql` script has stale hyphenated paths; the working command from repo root is:
  `strawberry export-schema are.simulation.gui.server.graphql.schema:schema --output are/simulation/gui/client/schema.graphql`
- **`uv.lock` is CI-verified** (`uv lock --locked`) — regenerate and commit it when changing requirements files.
- Pre-commit hooks are available: `pip install pre-commit && pre-commit install` (ruff fix/format/isort + basic file checks).
- Tests use pytest defaults (no config file); both `*_test.py` and `test_*.py` names are in use. CI-only/CI-skipped tests use `IN_GITHUB_ACTIONS` skipif guards (`ARE_SIMULATION_FORCE_CI=1` forces the CI branch).
- Config comes from `.env` (copy `example.env`); both the Python side and Vite read it. Key vars: server/client host+port, SSL cert paths (presence flips http→https), `LLAMA_API_KEY`, `HF_TOKEN`. (`ARE_SCENARIO_DIRECTORIES` in `example.env` is vestigial — nothing in the open-source code reads it; scenario sources are the built-in registry, the `are.simulation.scenarios` entry-point group, `--scenario-file`, and `hf://` URLs.)
- **`ARE_MAX_ITERATIONS`** overrides the ReAct iteration budget (`agent_config_builder.py`, default 80, both the main and app agent builders). Deliberately env-only rather than a CLI flag, and deliberately default-unchanged: it is a benchmark parameter, so raising it globally would silently improve gaia2 results by letting agents that previously ran out of budget finish. Set it per run for scenarios whose task genuinely needs a longer loop — `scenario_claude_agent_manifests` (a report over ~18 files) does not fit in 80. A non-positive or unparseable value warns and falls back to the default rather than aborting the run.
- This repo is a sync of Meta's internal codebase — PRs are reviewed and merged internally first (see CONTRIBUTING.md; CLA required).
