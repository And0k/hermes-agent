"""The answer's way out of the adapter: one call through the door, one answer, no retries.

The door (suite.35, ``hermes-audit-warden mcp``) serves the warden's verb table as MCP — one tool
per verb, ``t3_thread_send`` among them — over a loopback HTTP endpoint or over stdio, behind a
durable outbox. This module is only the caller: it posts one message and reports whether the door
took it. The outbox owns storing, confirming and retrying, so a refusal here is final for the turn
and the caller falls back to the ACP reply.

A refusal is a value, not an exception: "not running", "grant refused", "outbox full", a transport
error and a deadline all reach the caller as :class:`DoorOutcome` with ``delivered`` false, because
a turn must never end without its answer in one of the two places.
"""
from __future__ import annotations

import asyncio
import http.client
import json
import logging
import os
import shlex
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# T3 Code launches one ACP agent process per thread and names that thread in the process
# environment; this is the only thread identity the adapter has (the ACP handshake carries none).
THREAD_ENV = "T3CODE_THREAD_ID"
# The door's loopback face: `hermes-audit-warden mcp --http` serves on 127.0.0.1:8788 by default
# (`warden_mcp.MCP_PORT`, overridable with HERMES_AUDIT_WARDEN_MCP_PORT), so the address here is
# that same default rather than a private guess.
DEFAULT_URL = "http://127.0.0.1:8788/mcp"
# The door's second transport, tried when the endpoint does not answer: `hermes-audit-warden mcp`
# speaks MCP over stdio. The outbox lives behind both faces, so a transport switch never writes the
# message twice (its `clientRequestId`).
DEFAULT_COMMAND = ("hermes-audit-warden", "mcp")
# One call, bounded: the reply is the fallback and the reader is waiting for it.
DEFAULT_TIMEOUT_S = 3.0

_PROTOCOL_VERSION = "2025-06-18"
_TOOL = "t3_thread_send"


@dataclass(frozen=True)
class DoorOutcome:
    """What the door did with one message: delivered, or refused for a reason the caller may log."""

    delivered: bool
    transport: str
    reason: str = ""


@dataclass(frozen=True)
class DoorSettings:
    """``acp.answer_door`` — configuration, not a constant."""

    url: str = DEFAULT_URL
    command: tuple[str, ...] = DEFAULT_COMMAND
    timeout_s: float = DEFAULT_TIMEOUT_S
    # The session -> thread registry (``acp_adapter/door_registry.py``): an install with no
    # door turns it off, and then an open sends nothing at all.
    register_sessions: bool = True


def thread_id_from_env() -> str:
    """The thread this adapter process writes for, or ``""`` for an editor that names none."""
    return (os.environ.get(THREAD_ENV) or "").strip()


def _settings_from(section) -> DoorSettings:
    section = section if isinstance(section, dict) else {}
    command = section.get("command", DoorSettings.command)
    if isinstance(command, str):
        command = shlex.split(command)
    try:
        timeout_s = float(section.get("timeout_s", DoorSettings.timeout_s))
    except (TypeError, ValueError):
        timeout_s = DoorSettings.timeout_s
    return DoorSettings(url=str(section.get("url") or DEFAULT_URL).strip(),
                        command=tuple(str(part) for part in (command or ())),
                        timeout_s=timeout_s if timeout_s > 0 else DEFAULT_TIMEOUT_S,
                        register_sessions=_flag(section.get("register_sessions"),
                                                DoorSettings.register_sessions))


def _flag(value, default) -> bool:
    """A YAML boolean; anything else (unset, a string) is the default."""
    return value if isinstance(value, bool) else default


def door_settings() -> DoorSettings:
    """The profile's ``acp.answer_door``, else the documented defaults.

    A config that cannot be read must not cost the answer its fallback, so the defaults stand in
    and the read is named once in the log.
    """
    try:
        from hermes_cli.config import load_config
        config = load_config() or {}
        return _settings_from((config.get("acp") or {}).get("answer_door"))
    except Exception:
        logger.debug("answer door settings unreadable; using the defaults", exc_info=True)
        return DoorSettings()


def one_line(value, limit=200) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit].rstrip(" ,;:.") + " ..."


def _rpc(request_id, method, params=None) -> dict:
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    return message


def door_answer(outcome_transport, response) -> DoorOutcome:
    """The door's JSON-RPC answer as a delivery or a refusal; ``door_registry`` reads it too."""
    if not isinstance(response, dict):
        return DoorOutcome(False, outcome_transport, "malformed answer")
    if response.get("error") is not None:
        return DoorOutcome(False, outcome_transport, one_line(response["error"]))
    result = response.get("result") or {}
    blocks = result.get("content") if isinstance(result, dict) else None
    text = "".join(block.get("text") or "" for block in blocks or [] if isinstance(block, dict))
    if result.get("isError") is True:
        return DoorOutcome(False, outcome_transport, one_line(text) or "refused")
    try:
        answer = json.loads(text) if text.strip() else {}
    except ValueError:
        # A tool that answered plain text and no error: the door took the message.
        return DoorOutcome(True, outcome_transport)
    if isinstance(answer, dict) and answer.get("ok") is False:
        return DoorOutcome(False, outcome_transport,
                           one_line(answer.get("error") or answer.get("refused") or "refused"))
    return DoorOutcome(True, outcome_transport)


def _json_rpc_body(data: bytes) -> dict:
    """One JSON-RPC object from a plain or an SSE response body."""
    text = data.decode("utf-8", "replace").strip()
    if text.startswith("event:") or "\ndata:" in text:
        text = next((line[len("data:"):].strip() for line in text.splitlines()
                     if line.startswith("data:")), "")
    return json.loads(text) if text else {}


def _http_rpc(url, message, timeout, session_id=None) -> tuple[dict, str]:
    headers = {"Content-Type": "application/json",
               # Streamable HTTP: the server may answer a JSON body or an SSE stream.
               "Accept": "application/json, text/event-stream"}
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    request = urllib.request.Request(url, data=json.dumps(message).encode("utf-8"),
                                     headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return _json_rpc_body(response.read()), response.headers.get("Mcp-Session-Id") or ""


def door_call(url, tool, arguments, timeout, *, handshake=True) -> DoorOutcome:
    """One MCP ``tools/call`` over the door's HTTP face, bounded by ``timeout``; never raises.

    The handshake is this function's policy, decided once for both callers: ``hermes-audit-warden
    mcp`` answers ``tools/call`` without a session (``warden_mcp.answer_message`` is stateless),
    so a caller that needs one call passes ``handshake=False``; the answer door asks first, as it
    always has. Every transport failure, including a body that dies mid-read, is a refusal.
    """
    deadline = time.monotonic() + timeout
    try:
        session_id = ""
        if handshake:
            initialized, session_id = _http_rpc(url, _rpc(1, "initialize", {
                "protocolVersion": _PROTOCOL_VERSION, "capabilities": {},
                "clientInfo": {"name": "hermes-agent", "version": "acp-answer-door"},
            }), _remaining(deadline))
            if initialized.get("error") is not None:
                return DoorOutcome(False, "http", one_line(initialized["error"]))
            _http_rpc(url, _rpc(None, "notifications/initialized"), _remaining(deadline), session_id)
        response, _ = _http_rpc(url, _rpc(2, "tools/call", {"name": tool, "arguments": arguments}),
                               _remaining(deadline), session_id)
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        return DoorOutcome(False, "http", one_line(exc))
    if not response:
        return DoorOutcome(False, "http", "empty answer")
    return door_answer("http", response)


class AnswerDoor:
    """One message, one answer: the endpoint first, then stdio, inside one bounded deadline."""

    def __init__(self, *, url=DEFAULT_URL, command=DEFAULT_COMMAND, timeout_s=DEFAULT_TIMEOUT_S):
        self._url = url or ""
        self._command = tuple(command or ())
        self._timeout_s = timeout_s if timeout_s and timeout_s > 0 else DEFAULT_TIMEOUT_S

    @classmethod
    def from_config(cls):
        settings = door_settings()
        return cls(url=settings.url, command=settings.command, timeout_s=settings.timeout_s)

    async def send(self, thread_id, text, client_request_id="") -> DoorOutcome:
        """Post ``text`` to ``thread_id`` once. Never raises: every failure is a refusal."""
        arguments = {"threadId": thread_id, "message": text}
        if client_request_id:
            arguments["clientRequestId"] = client_request_id
        # A small grace over the budget: the thread enforces the deadline itself, so a burst of
        # scheduling latency does not turn a delivered answer into a refused one.
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._deliver, arguments), timeout=self._timeout_s + 0.5)
        except TimeoutError:
            logger.debug("answer door call for %s hit the deadline", thread_id)
            return DoorOutcome(False, "none", "deadline")
        except Exception as exc:  # the door never fails the turn: every failure is a fallback
            logger.debug("answer door call for %s ended without an answer: %s", thread_id, exc,
                         exc_info=True)
            return DoorOutcome(False, "none", one_line(exc))

    def _deliver(self, arguments) -> DoorOutcome:
        deadline = time.monotonic() + self._timeout_s
        failure = DoorOutcome(False, "none", "no transport configured")
        if self._url:
            failure = door_call(self._url, _TOOL, arguments, _remaining(deadline))
            if failure.delivered:
                return failure
        if self._command:
            outcome = self._over_stdio(arguments, _remaining(deadline))
            if outcome.delivered:
                return outcome
            if outcome.reason:
                failure = outcome
        return failure

    def _over_stdio(self, arguments, timeout) -> DoorOutcome:
        payload = "\n".join(json.dumps(message) for message in (
            _rpc(1, "initialize", {"protocolVersion": _PROTOCOL_VERSION, "capabilities": {},
                                   "clientInfo": {"name": "hermes-agent", "version": "acp-answer-door"}}),
            _rpc(None, "notifications/initialized"),
            _rpc(2, "tools/call", {"name": _TOOL, "arguments": arguments}),
        )) + "\n"
        try:
            done = subprocess.run(list(self._command), input=payload, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace",
                                  timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return DoorOutcome(False, "stdio", one_line(exc))
        for line in (done.stdout or "").splitlines():
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == 2:
                return door_answer("stdio", message)
        return DoorOutcome(False, "stdio", one_line(done.stderr) or "no answer from the door")


def _remaining(deadline) -> float:
    return max(0.05, deadline - time.monotonic())
