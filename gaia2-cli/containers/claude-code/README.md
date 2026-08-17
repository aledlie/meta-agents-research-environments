# gaia2-claude-code

Runs [Claude Code](https://code.claude.com/docs) as the agent runtime for
Gaia2 benchmark evaluation. Claude Code's built-in Bash tool drives the
Gaia2 app CLIs (`emails`, `contacts`, `calendar`, ...) on a restricted PATH,
so no custom tool schemas are needed — the harness *is* the agent.

## Architecture

Same privilege-separated split as `gaia2-mini-swe`:

- **gaia2 user**: `gaia2-eventd` (judge + ENV events) and `gaia2_adapter.py`
  (HTTP bridge for the runner), with exclusive access to `/var/gaia2/state`.
- **agent user**: `claude_worker.py`, which connects to the adapter over a
  Unix socket (`/tmp/claude-worker.sock`) and spawns one `claude -p` run per
  daemon notify:
  - First notify → fresh session, with the rendered `AGENTS.md` passed via
    `--append-system-prompt`.
  - Later notifies (adaptability/time splits) → `claude -p --resume
    <session_id>`, preserving full conversation history.
- `claude` runs with `--dangerously-skip-permissions` (non-root, sandboxed
  container) and `--disallowed-tools WebSearch,WebFetch` (Gaia2 scenarios are
  network-isolated by convention).
- Simulated time: Gaia2 CLIs re-inject libfaketime themselves (via
  `gaia2-exec`), and `SHELL` points at the faketime bash wrapper so agent
  shell commands see scenario time. The `claude`/node process itself keeps
  real time (TLS to the Anthropic API requires it); the scenario's date is
  stated in the system prompt.

## Build

```bash
make gaia2-claude-code           # from gaia2-cli/
make verify-gaia2-claude-code    # smoke-test the image
```

Pin the Claude Code version with `--build-arg CLAUDE_CODE_VERSION=<ver>`
(default: `latest`).

## Auth

The runner passes `API_KEY` (from `[agent].api_key_env` in the run config).
The worker inspects the key:

- `sk-ant-api...` → exported as `ANTHROPIC_API_KEY` (metered API billing).
- `sk-ant-oat...` (from `claude setup-token`, Claude Pro/Max subscription) →
  exported as `CLAUDE_CODE_OAUTH_TOKEN`, so runs bill against the
  subscription. Note subscription rate-limit windows make this suitable for
  small runs, not full-split evaluations — and the in-container **judge**
  still needs a metered API key regardless (`[judge]` config).

## Run

```bash
uv run --project runner --python 3.12 gaia2-runner run-config \
  --config runner/examples/quickstart_claude_code.toml
```

## Benchmarking a custom persona

Mount any Claude Code subagent manifest (or bare markdown system prompt) at
`/opt/claude-persona.md` to benchmark that persona on Gaia2. YAML
frontmatter is stripped; the body is placed *before* the Gaia2 operational
rules in the appended system prompt, so environment rules win conflicts.

```toml
[agent]
volumes = ["/path/to/my-agent.md:/opt/claude-persona.md:ro"]
```

Override the in-container path with `CLAUDE_PERSONA_FILE`. Without a mount,
the container runs plain Claude Code.

## Benchmarking a skill library

Mount a directory of Claude Code skills (each a `<name>/SKILL.md`) at
`/home/agent/.claude/skills` to make them discoverable via the Skill tool:

```toml
[agent]
volumes = ["/path/to/skills:/home/agent/.claude/skills:ro"]
```

The image pre-creates `/home/agent/.claude` owned by the agent user so this
mount doesn't leave behind a root-owned parent directory that would block
Claude Code's session writes (`~/.claude/projects`, needed for `--resume`).
Note that mounted skills add their metadata to every run's context whether
or not they fire — benchmark against a no-mount baseline to measure the
carrying cost.

## Env vars (worker tuning)

| Var | Default | Meaning |
|---|---|---|
| `MODEL` | Claude Code default | Passed as `claude --model` |
| `CLAUDE_RUN_TIMEOUT` | `780` | Per-notify wall-clock cap (seconds) |
| `CLAUDE_MAX_TURNS` | unset | Passed as `claude --max-turns` when set |
| `CLAUDE_LOG_LEVEL` | `INFO` | Worker log level |
| `THINKING` | — | Accepted for config compatibility; Claude Code thinks adaptively |
| `CLAUDE_PERSONA_FILE` | `/opt/claude-persona.md` | Optional persona/system-prompt mount (see above) |

## Artifacts

- `/tmp/trace.jsonl` — one `llm_call` entry per assistant turn (from
  `--output-format stream-json`), plus a final entry with turn count, cost,
  and usage. Rendered by the runner's trace viewer.
- `/tmp/entrypoint.log` — worker log, including the `claude` version.
