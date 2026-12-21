"""The adapter reports the one pair neither T3 nor the gateway keeps: session -> thread.

The door stores the pair (``default/t_12022101``); this side only reports it, once per open,
fire-and-forget, and a refused or slow door never fails the open. No file is written under the
Hermes home: the door is the store, and a file beside the adapter would be a second book.
"""
import asyncio
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock

import pytest

from acp_adapter.gateway_server import GatewayACPAgent

THREAD = "mcp:fixture-thread"


class RegistryDoor:
    """One loopback MCP endpoint: records every JSON-RPC message it is posted."""

    def __init__(self, *, refuse=False, delay=0.0):
        self.calls = []
        self.refuse = refuse
        self.delay = delay
        self.taken = threading.Event()  # the request arrived, before any delay
        handler = self._handler()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True  # an abandoned slow answer must not hold the test up
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/mcp"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def arguments(self):
        return [message["params"]["arguments"] for message in self.calls
                if message.get("method") == "tools/call"]

    def _handler(server):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                server.calls.append(body)
                server.taken.set()
                if server.delay:
                    # health: allow HX013 -- the slow answer is the behaviour under test
                    time.sleep(server.delay)
                if server.refuse:
                    result = {"content": [{"type": "text",
                                           "text": json.dumps({"ok": False, "error": "grant refused"})}],
                              "isError": True}
                else:
                    result = {"content": [{"type": "text",
                                           "text": json.dumps({"ok": True, "state": "registered"})}],
                              "isError": False}
                payload = json.dumps({"jsonrpc": "2.0", "id": body.get("id"),
                                      "result": result}).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the client gave up on a slow answer, which is the point of that test

        return Handler


def _agent(tmp_path, created):
    """A gateway ACP agent whose owner is a stub, so an open needs no daemon."""
    async def rpc(method, **params):
        if method == "runtime.describe":
            return {"session_create": {"sources": ["acp"]}, "capabilities": ["acp-editor-policy-v1"]}
        if method == "config.set":  # the new session's live-reasoning flag
            return {"key": params["key"], "value": params["value"], "scope": "session"}
        assert method == "session.create", method
        created.append(params)
        return {"session_id": "s", "info": {"cwd": params["cwd"]}}

    agent = GatewayACPAgent()
    agent._home = tmp_path
    agent._gateway = AsyncMock()
    agent._gateway.rpc.side_effect = rpc
    agent._session_fields = AsyncMock(return_value={})
    return agent


def _door_config(tmp_path, url, **extra):
    values = {"url": url, **extra}
    (tmp_path / "config.yaml").write_text(
        "acp:\n  answer_door:\n"
        + "".join(f"    {key}: {value}\n" for key, value in values.items()), encoding="utf-8")


async def settle(agent):
    """Let the open's fire-and-forget registrations finish."""
    for _ in range(10):
        pending = list(agent._background)
        if not pending:
            return
        await asyncio.gather(*pending)
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_every_open_reports_the_pair_exactly_once(tmp_path, monkeypatch):
    monkeypatch.setenv("T3CODE_THREAD_ID", THREAD)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    door = RegistryDoor()
    try:
        _door_config(tmp_path, door.url)
        agent = _agent(tmp_path, [])
        for _ in range(2):  # the same session opened twice: the door dedupes, the adapter reports again
            await agent.new_session(cwd=str(tmp_path))
            await settle(agent)
        assert door.arguments() == [{"session_id": "s", "thread_id": THREAD},
                                    {"session_id": "s", "thread_id": THREAD}]
        assert [message["params"]["name"] for message in door.calls] == ["session_register"] * 2
    finally:
        door.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("verb", ["load_session", "resume_session"])
async def test_a_reopened_session_reports_the_pair(tmp_path, monkeypatch, verb):
    monkeypatch.setenv("T3CODE_THREAD_ID", THREAD)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    door = RegistryDoor()
    try:
        _door_config(tmp_path, door.url)
        agent = _agent(tmp_path, [])
        agent._attached = AsyncMock(return_value={})
        await getattr(agent, verb)(cwd=str(tmp_path), session_id="local-abc")
        await settle(agent)
        assert door.arguments() == [{"session_id": "local-abc", "thread_id": THREAD}]
    finally:
        door.close()


@pytest.mark.asyncio
async def test_a_refused_door_leaves_the_open_successful_and_logs_one_line(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("T3CODE_THREAD_ID", THREAD)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    door = RegistryDoor(refuse=True)
    try:
        _door_config(tmp_path, door.url)
        agent = _agent(tmp_path, [])
        with caplog.at_level(logging.DEBUG, logger="acp_adapter.gateway_server"):
            response = await agent.new_session(cwd=str(tmp_path))
            await settle(agent)
        assert response.session_id == "s"
        assert door.arguments() == [{"session_id": "s", "thread_id": THREAD}]
        refusals = [record for record in caplog.records
                    if record.name == "acp_adapter.gateway_server" and "grant refused" in record.getMessage()]
        assert len(refusals) == 1
    finally:
        door.close()


@pytest.mark.asyncio
async def test_a_slow_door_is_abandoned_at_the_deadline(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("T3CODE_THREAD_ID", THREAD)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    door = RegistryDoor(delay=3.0)
    try:
        _door_config(tmp_path, door.url, timeout_s=0.2)
        agent = _agent(tmp_path, [])
        with caplog.at_level(logging.DEBUG, logger="acp_adapter.gateway_server"):
            started = time.monotonic()
            response = await agent.new_session(cwd=str(tmp_path))
            await settle(agent)
            elapsed = time.monotonic() - started
        # The repo's floor for a wall-clock bound is 2 s, well under the door's 3 s delay:
        # a loaded runner cannot fail this while the behaviour is right.
        assert door.taken.is_set()
        assert elapsed < 2.0
        assert response.session_id == "s"
        refusals = [record for record in caplog.records
                    if record.name == "acp_adapter.gateway_server"
                    and "registration refused" in record.getMessage()]
        assert len(refusals) == 1
    finally:
        door.close()


@pytest.mark.asyncio
async def test_the_switch_turns_the_registry_off(tmp_path, monkeypatch):
    """An install with no door sets ``register_sessions: false`` and an open sends nothing."""
    monkeypatch.setenv("T3CODE_THREAD_ID", THREAD)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    door = RegistryDoor()
    try:
        _door_config(tmp_path, door.url, register_sessions="false")
        agent = _agent(tmp_path, [])
        await agent.new_session(cwd=str(tmp_path))
        await settle(agent)
        assert door.calls == []
    finally:
        door.close()


@pytest.mark.asyncio
async def test_no_thread_means_no_call(tmp_path, monkeypatch):
    """An editor that names no T3 thread (the CLI, Zed) has no pair to report: nothing is sent."""
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    door = RegistryDoor()
    try:
        _door_config(tmp_path, door.url)
        agent = _agent(tmp_path, [])
        await agent.new_session(cwd=str(tmp_path))
        await settle(agent)
        assert door.calls == []
    finally:
        door.close()


@pytest.mark.asyncio
async def test_no_file_is_written_under_the_hermes_home(tmp_path, monkeypatch):
    """The door is the store: registration leaves the Hermes home exactly as it found it."""
    monkeypatch.setenv("T3CODE_THREAD_ID", THREAD)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    door = RegistryDoor()
    try:
        _door_config(tmp_path, door.url)
        agent = _agent(tmp_path, [])
        # The first open is the profile's own bootstrap; what a second open adds is the question.
        await agent.new_session(cwd=str(tmp_path))
        await settle(agent)
        before = {path for path in tmp_path.rglob("*")}
        await agent.new_session(cwd=str(tmp_path))
        await settle(agent)
        assert {path for path in tmp_path.rglob("*")} == before
    finally:
        door.close()
