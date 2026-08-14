#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates. All rights reserved.
# This source code is licensed under the terms described in the LICENSE file in
# the root directory of this source tree.
"""Claude Code worker — runs as the sandboxed agent user.

Connects to the GAIA2 adapter (gaia2 user) via a Unix socket and processes
conversation requests by spawning Anthropic's Claude Code CLI in print mode.

Claude Code contract:
    - ``claude -p <task>`` runs the full agentic loop headless: the model
      drives its built-in Bash tool against the Gaia2 CLI binaries on the
      restricted PATH and terminates with a final assistant message.
    - ``--output-format stream-json --verbose`` emits one JSON event per
      line; the terminal ``result`` event carries the final reply text and
      the ``session_id`` used for continuation.

Conversation model:
    - First notify per scenario → fresh ``claude -p`` run (new session).
    - Subsequent notifies (ENV-bundled notifications mid-scenario for
      adaptability/time) → ``claude -p --resume <session_id>``, so the agent
      keeps full conversation history across notifies for the lifetime of
      the scenario.

Auth:
    - API_KEY / ANTHROPIC_API_KEY → exported as ANTHROPIC_API_KEY.
    - A key with the ``sk-ant-oat`` prefix (Claude subscription token from
      ``claude setup-token``) is exported as CLAUDE_CODE_OAUTH_TOKEN instead.

Protocol (JSON lines over Unix socket):
    Adapter → Worker:
        {"type": "message",   "text": "...", "run_id": "..."}
        {"type": "interrupt", "text": "..."}    # ignored (queued by adapter)
    Worker → Adapter:
        {"type": "ready"}
        {"type": "response", "run_id": "...", "state": "final"|"error",
         "message": "..."}
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timezone

WORKER_SOCK = os.environ.get("CLAUDE_WORKER_SOCK", "/tmp/claude-worker.sock")
AGENTS_MD = os.path.expanduser("~/AGENTS.md")
PERSONA_FILE = os.environ.get("CLAUDE_PERSONA_FILE", "/opt/claude-persona.md")
TRACE_FILE = os.environ.get("GAIA2_TRACE_FILE", "/tmp/trace.jsonl")
_FAKETIME_FILE = "/tmp/faketime.rc"
_FAKETIME_BASH = "/home/agent/bin/bash"

logging.basicConfig(level=os.environ.get("CLAUDE_LOG_LEVEL", "INFO"))
log = logging.getLogger("claude-worker")

_trace_seq = 0
_trace_lock = threading.Lock()


def _send(sock: socket.socket, obj: dict) -> None:
    sock.sendall(json.dumps(obj).encode() + b"\n")


def _recv_lines(sock: socket.socket):
    buf = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as e:
                log.warning("dropping unparseable line: %s (%s)", line[:200], e)


# ═══════════════════════════════════════════════════════════════════════
#  Trace logging (GAIA2 trace-viewer schema, same keys as hermes/mini)
# ═══════════════════════════════════════════════════════════════════════


def _trace_timestamp() -> str:
    """ISO 8601 timestamp; prefers scenario faketime when active."""
    try:
        with open(_FAKETIME_FILE) as f:
            ts = f.read().strip()
        if ts:
            return (
                datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
                .replace(tzinfo=timezone.utc)
                .isoformat()
            )
    except (OSError, ValueError):
        pass
    return datetime.now(timezone.utc).isoformat()


def _append_trace_entry(
    *,
    url: str,
    request: dict,
    latency_ms: float,
    http_status: int,
    raw_response: str,
) -> None:
    if not TRACE_FILE:
        return
    global _trace_seq
    with _trace_lock:
        _trace_seq += 1
        seq = _trace_seq
    entry = {
        "seq": seq,
        "timestamp": _trace_timestamp(),
        "type": "llm_call",
        "url": url,
        "latency_ms": round(latency_ms),
        "http_status": http_status,
        "request": request,
        "raw_response": raw_response[:50_000],
    }
    try:
        with open(TRACE_FILE, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as e:
        log.warning("could not write trace: %s", e)


# ═══════════════════════════════════════════════════════════════════════
#  Claude Code invocation
# ═══════════════════════════════════════════════════════════════════════


def _find_claude() -> str:
    for candidate in ("/usr/bin/claude", "/usr/local/bin/claude"):
        if os.path.exists(candidate):
            return candidate
    found = shutil.which("claude")
    if found:
        return found
    raise FileNotFoundError("claude CLI not found")


def _read_system_prompt() -> str:
    # AGENTS.md is rendered by gaia2-init-entrypoint.sh before the worker
    # starts; it is only absent when the container runs without a scenario
    # (e.g. `make verify`), so a missing file degrades rather than aborts.
    try:
        with open(AGENTS_MD) as f:
            return f.read()
    except OSError as e:
        log.warning("could not read %s: %s", AGENTS_MD, e)
        return ""


def _read_persona() -> str:
    """Optional agent persona prepended to the system prompt.

    Mount a Claude Code subagent manifest (or any markdown system prompt)
    at PERSONA_FILE — e.g. via ``[agent].volumes`` in the run config — to
    benchmark that persona on Gaia2. YAML frontmatter, if present, is
    stripped; the body becomes the leading system-prompt block. The Gaia2
    operational rules (AGENTS.md) are appended after it, so environment
    rules win conflicts.
    """
    try:
        with open(PERSONA_FILE) as f:
            text = f.read()
    except OSError as e:
        log.debug("no persona file at %s: %s", PERSONA_FILE, e)
        return ""
    # Strip YAML frontmatter: an opening --- line and everything through the
    # closing --- line. Line-based so CRLF endings and a missing trailing
    # newline don't leak metadata into the prompt.
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                text = "\n".join(lines[i + 1 :])
                break
        else:
            log.warning("persona frontmatter has no closing '---'; keeping as-is")
    text = text.strip()
    if text:
        log.info("persona loaded from %s (%d chars)", PERSONA_FILE, len(text))
    return text


def _sim_now() -> str:
    """Current simulated time from faketime.rc, or '' when not simulating."""
    try:
        with open(_FAKETIME_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def _date_grounding(ts: str) -> str:
    """System-prompt block pinning the environment date.

    Claude Code injects the host's real date into its own system prompt;
    scenarios run at a simulated time, so the environment date must
    explicitly override it or relative dates ("this month") resolve wrong.
    """
    return (
        "\n\n## Environment date\n\n"
        f"The current date and time in this environment is {ts} (UTC). "
        "This overrides any other date you believe it to be, including dates "
        "stated elsewhere in your system context. Always resolve relative "
        "dates ('today', 'this month', 'next month') against this "
        "environment date, and use `date` or the app CLIs to re-check the "
        "current time when a task depends on it."
    )


def _claude_env() -> dict[str, str]:
    """Build the subprocess environment for the claude CLI."""
    env = dict(os.environ)
    key = env.pop("API_KEY", "") or env.get("ANTHROPIC_API_KEY", "")
    if key.startswith("sk-ant-oat"):
        # Subscription token from `claude setup-token` — sanctioned for
        # Claude Code. Must not be sent as an x-api-key.
        env["CLAUDE_CODE_OAUTH_TOKEN"] = key
        env.pop("ANTHROPIC_API_KEY", None)
    elif key:
        env["ANTHROPIC_API_KEY"] = key
    env.update(
        {
            "HOME": "/home/agent",
            "SHELL": _FAKETIME_BASH,
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
    )
    return env


class ClaudeRunner:
    """Runs claude -p per notify, resuming the session on later notifies."""

    def __init__(self) -> None:
        self.claude_bin = _find_claude()
        self.system_prompt = _read_system_prompt()
        persona = _read_persona()
        if persona:
            # Persona (identity) first, Gaia2 operational rules after, so
            # environment rules take precedence on conflicts.
            self.system_prompt = f"{persona}\n\n{self.system_prompt}"
        self.model = os.environ.get("MODEL", "")
        self.max_turns = os.environ.get("CLAUDE_MAX_TURNS", "")
        self.timeout = int(os.environ.get("CLAUDE_RUN_TIMEOUT", "780"))
        self.session_id: str | None = None
        thinking = os.environ.get("THINKING", "")
        if thinking:
            # Claude Code manages thinking adaptively; the knob is accepted
            # for config compatibility but not forwarded.
            log.info("THINKING=%s noted (Claude Code uses adaptive thinking)", thinking)

    def _build_cmd(self, task: str, *, fresh: bool) -> list[str]:
        cmd = [
            self.claude_bin,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
            "--disallowed-tools",
            "WebSearch,WebFetch",
        ]
        if self.model:
            cmd += ["--model", self.model]
        if self.max_turns:
            cmd += ["--max-turns", self.max_turns]
        sim_ts = _sim_now()
        if fresh:
            system_prompt = self.system_prompt
            if sim_ts:
                system_prompt += _date_grounding(sim_ts)
            if system_prompt:
                cmd += ["--append-system-prompt", system_prompt]
        else:
            if self.session_id:
                cmd += ["--resume", self.session_id]
            else:
                log.warning(
                    "no session_id captured from previous run; falling back to "
                    "--continue (most recent session in this workspace)"
                )
                cmd += ["--continue"]
            # Simulated time advances between notifies; restate it per turn.
            if sim_ts:
                task = f"[Environment time: {sim_ts} UTC]\n{task}"
        cmd.append(task)
        return cmd

    def run(self, task: str, *, fresh: bool) -> tuple[str, str]:
        """Run one claude turn. Returns (state, message) for the adapter."""
        cmd = self._build_cmd(task, fresh=fresh)
        trace_url = f"claude-code:{self.model or 'default'}"
        log.info(
            "spawning claude (fresh=%s, session=%s, timeout=%ds)",
            fresh,
            self.session_id,
            self.timeout,
        )

        # stderr goes to a file, not a pipe: the read loop below drains
        # stdout to EOF first, so a filled stderr pipe buffer would deadlock
        # the child (and reading it all afterwards would be unbounded).
        stderr_path = "/tmp/claude-stderr.log"
        try:
            stderr_file = open(stderr_path, "w")
        except OSError:
            stderr_file = subprocess.DEVNULL
        try:
            proc = subprocess.Popen(
                cmd,
                cwd="/home/agent",
                env=_claude_env(),
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as e:
            return "error", f"failed to spawn claude: {e}"
        finally:
            if stderr_file is not subprocess.DEVNULL:
                stderr_file.close()

        result_text = ""
        result_subtype = ""
        errored = False
        last_event_t = time.monotonic()
        deadline = last_event_t + self.timeout

        def _kill_on_deadline() -> None:
            while proc.poll() is None:
                if time.monotonic() > deadline:
                    log.warning("run exceeded %ds; killing claude", self.timeout)
                    proc.kill()
                    return
                time.sleep(1)

        killer = threading.Thread(
            target=_kill_on_deadline, daemon=True, name="claude-timeout-killer"
        )
        killer.start()

        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                log.debug("non-JSON stdout: %s", line[:200])
                continue

            etype = event.get("type")
            now = time.monotonic()
            if (sid := event.get("session_id")) and sid != self.session_id:
                log.info("session_id: %s", sid)
                self.session_id = sid

            if etype == "assistant":
                _append_trace_entry(
                    url=trace_url,
                    request={
                        "model": self.model or "default",
                        "prompt": task if fresh else "(continuation notify)",
                    },
                    latency_ms=(now - last_event_t) * 1000,
                    http_status=200,
                    raw_response=json.dumps(event),
                )
            elif etype == "result":
                result_subtype = event.get("subtype", "")
                result_text = event.get("result") or ""
                errored = event.get("is_error", False) or result_subtype != "success"
                _append_trace_entry(
                    url=trace_url,
                    request={"model": self.model or "default", "event": "result"},
                    latency_ms=(now - last_event_t) * 1000,
                    http_status=200 if not errored else 500,
                    raw_response=json.dumps(
                        {
                            k: event.get(k)
                            for k in (
                                "subtype",
                                "is_error",
                                "num_turns",
                                "duration_ms",
                                "total_cost_usd",
                                "usage",
                            )
                        }
                    ),
                )
            last_event_t = now

        proc.wait()
        stderr_tail = ""
        try:
            with open(stderr_path) as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 2000))
                stderr_tail = f.read()
        except OSError:
            pass

        if proc.returncode != 0 and not result_text:
            return (
                "error",
                f"claude exited with code {proc.returncode}: {stderr_tail.strip()}",
            )
        if errored and not result_text:
            return "error", f"claude run ended with subtype={result_subtype}"
        if not result_text.strip():
            return "error", "claude returned an empty result"
        if errored:
            log.warning("result subtype=%s (returning text anyway)", result_subtype)
        return "final", result_text.strip()


# ═══════════════════════════════════════════════════════════════════════
#  Main loop
# ═══════════════════════════════════════════════════════════════════════


def _connect_socket() -> socket.socket | None:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    log.info("connecting to %s", WORKER_SOCK)
    for attempt in range(60):
        try:
            sock.connect(WORKER_SOCK)
            log.info("connected")
            return sock
        except (FileNotFoundError, ConnectionRefusedError):
            if attempt == 59:
                log.error("failed to connect to adapter after 60 tries")
                return None
            time.sleep(1)
    return None


def _spawn_listener(sock: socket.socket, msg_queue: queue.Queue) -> None:
    def _listener():
        try:
            for msg in _recv_lines(sock):
                if msg.get("type") == "interrupt":
                    log.info("interrupt received (no-op): %s", msg.get("text", "")[:80])
                else:
                    msg_queue.put(msg)
        finally:
            msg_queue.put({"type": "__eof__"})

    threading.Thread(target=_listener, daemon=True).start()


def _process_message(
    sock: socket.socket, runner: ClaudeRunner, msg: dict, *, is_fresh: bool
) -> None:
    text = msg.get("text", "")
    run_id = msg.get("run_id", "unknown")
    log.info("starting task (run_id=%s, fresh=%s): %s", run_id, is_fresh, text[:100])
    try:
        state, message = runner.run(text, fresh=is_fresh)
        log.info(
            "task complete (run_id=%s, state=%s): %s", run_id, state, message[:100]
        )
        payload = {
            "type": "response",
            "run_id": run_id,
            "state": state,
            "message": message,
        }
        if state == "error":
            payload["errorMessage"] = message
        _send(sock, payload)
    except Exception as e:
        log.exception("dispatch loop crashed")
        _send(
            sock,
            {
                "type": "response",
                "run_id": run_id,
                "state": "error",
                "message": f"worker crash: {e}\n{traceback.format_exc()}",
                "errorMessage": str(e),
            },
        )


def main() -> int:
    runner = ClaudeRunner()

    sock = _connect_socket()
    if sock is None:
        return 1

    _send(sock, {"type": "ready"})
    msg_queue: queue.Queue = queue.Queue()
    _spawn_listener(sock, msg_queue)

    # First notify per scenario starts a fresh claude session; subsequent
    # notifies resume it so conversation history is preserved.
    is_fresh = True

    while True:
        msg = msg_queue.get()
        mtype = msg.get("type")
        if mtype == "__eof__":
            log.info("adapter disconnected; exiting")
            return 0
        if mtype != "message":
            log.info("unknown message type: %s", mtype)
            continue
        _process_message(sock, runner, msg, is_fresh=is_fresh)
        is_fresh = False


if __name__ == "__main__":
    sys.exit(main())
