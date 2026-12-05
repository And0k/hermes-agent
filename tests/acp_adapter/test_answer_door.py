"""The answer leaves the adapter through the door, and the reply is only the fallback.

Owner's numbers (thread 2bd24d90, 2026-11-30): five runs ended ``rolled_back`` and wrote nothing
into the thread; a turn whose ACP reply is lost leaves the reader with silence. The door is one MCP
tool, ``t3_thread_send``; a refused door (not running, grant refused, outbox full, any transport
error, a deadline) falls back to the reply exactly as before.
"""
import asyncio
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock

import pytest
from acp.schema import TextContentBlock

from acp_adapter.answer_door import AnswerDoor
from acp_adapter.gateway_server import GatewayACPAgent
from acp_adapter.turn_record import TurnRecorder, record_path

THREAD = "mcp:fixture-thread"


class DoorServer:
    """One loopback MCP endpoint: ``initialize``, the initialized notification, ``tools/call``."""

    def __init__(self, *, refuse=False, delay=0.0):
        self.calls = []
        self.refuse = refuse
        self.delay = delay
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

    def _handler(server):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if body.get("method") == "initialize":
                    return self._reply(200, {
                        "jsonrpc": "2.0", "id": body["id"],
                        "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                                   "serverInfo": {"name": "fixture-door", "version": "0"}}},
                        headers={"Mcp-Session-Id": "fixture"})
                if "id" not in body:
                    return self._reply(202, None)
                server.calls.append(body["params"]["arguments"])
                if server.delay:
                    # health: allow HX013 -- the slow answer is the behaviour under test
                    time.sleep(server.delay)
                if server.refuse:
                    result = {"content": [{"type": "text",
                                           "text": json.dumps({"ok": False, "error": "outbox full"})}],
                              "isError": True}
                else:
                    result = {"content": [{"type": "text",
                                           "text": json.dumps({"ok": True, "status": "delivered"})}],
                              "isError": False}
                return self._reply(200, {"jsonrpc": "2.0", "id": body["id"], "result": result})

            def _reply(self, status, payload, headers=None):
                data = b"" if payload is None else json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    for name, value in (headers or {}).items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the client gave up on a slow answer, which is the point of that test

        return Handler


STDIO_DOOR = '''
import json, os, sys
log = os.environ["DOOR_LOG"]
for line in sys.stdin:
    body = json.loads(line)
    if body.get("method") == "initialize":
        out = {"jsonrpc": "2.0", "id": body["id"], "result": {
            "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
            "serverInfo": {"name": "fixture-stdio-door", "version": "0"}}}
    elif "id" not in body:
        continue
    else:
        with open(log, "a") as handle:
            handle.write(json.dumps(body["params"]["arguments"]) + "\\n")
        out = {"jsonrpc": "2.0", "id": body["id"], "result": {
            "content": [{"type": "text", "text": json.dumps({"ok": True})}], "isError": False}}
    sys.stdout.write(json.dumps(out) + "\\n")
    sys.stdout.flush()
'''


def agent_with_admission(tmp_path):
    agent = GatewayACPAgent()
    agent._snapshots['s'] = {'info': {'model': 'kimi-k2', 'provider': 'moonshot'}}
    agent._gateway = AsyncMock()
    agent._gateway.rpc.return_value = {'admission_id': 'current'}
    agent._conn = AsyncMock()
    agent._home = tmp_path
    agent._turns = TurnRecorder(tmp_path)
    return agent


def complete(agent, admission_id, outcome, text, **extra):
    return agent._project({'session_id': 's', 'type': 'message.complete', 'admission_id': admission_id,
                           'payload': {'outcome': outcome, 'text': text, **extra}})


def reply_texts(agent):
    return [call.kwargs['update'].content.text for call in agent._conn.session_update.await_args_list]


def records(tmp_path):
    path = record_path(tmp_path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


@pytest.mark.asyncio
async def test_a_delivered_answer_is_the_message_and_the_reply_carries_no_copy(tmp_path, monkeypatch):
    """Rule 1 and 2: one ``t3_thread_send`` with the thread and the answer; no chunk with the text."""
    monkeypatch.setenv('T3CODE_THREAD_ID', THREAD)
    door = DoorServer()
    try:
        agent = agent_with_admission(tmp_path)
        agent._answer_door = AnswerDoor(url=door.url, command=(), timeout_s=5)
        await complete(agent, 'current', 'completed', 'The answer')
        [call] = door.calls
        assert call['threadId'] == THREAD
        assert call['message'] == 'The answer'
        assert call['clientRequestId'] == 'current'
        assert reply_texts(agent) == []
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
        [record] = records(tmp_path)
        assert record['outcome'] == 'completed'
        assert record['delivered_via'] == 'door'
    finally:
        door.close()


@pytest.mark.asyncio
async def test_a_refused_door_leaves_the_answer_in_the_reply(tmp_path, monkeypatch):
    """Rule 3: the door's refusal falls back to the reply, and the record names that carrier."""
    monkeypatch.setenv('T3CODE_THREAD_ID', THREAD)
    door = DoorServer(refuse=True)
    try:
        agent = agent_with_admission(tmp_path)
        agent._answer_door = AnswerDoor(url=door.url, command=(), timeout_s=5)
        await complete(agent, 'current', 'completed', 'The answer')
        assert door.calls and door.calls[0]['threadId'] == THREAD
        assert any('The answer' in text for text in reply_texts(agent))
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
        [record] = records(tmp_path)
        assert record['delivered_via'] == 'acp'
    finally:
        door.close()


@pytest.mark.asyncio
async def test_a_slow_door_is_abandoned_within_the_deadline(tmp_path, monkeypatch):
    """Rule 3's last clause: a door that never answers does not hang the turn past the deadline."""
    monkeypatch.setenv('T3CODE_THREAD_ID', THREAD)
    door = DoorServer(delay=2.0)
    try:
        agent = agent_with_admission(tmp_path)
        agent._answer_door = AnswerDoor(url=door.url, command=(), timeout_s=0.3)
        started = time.monotonic()
        await complete(agent, 'current', 'completed', 'The answer')
        elapsed = time.monotonic() - started
        assert elapsed < 1.5
        assert any('The answer' in text for text in reply_texts(agent))
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
        [record] = records(tmp_path)
        assert record['delivered_via'] == 'acp'
    finally:
        door.close()


@pytest.mark.asyncio
async def test_the_stdio_transport_carries_the_answer_when_http_is_down(tmp_path, monkeypatch):
    """The second transport: the door's stdio face, tried when the endpoint does not answer."""
    monkeypatch.setenv('T3CODE_THREAD_ID', THREAD)
    script = tmp_path / 'stdio_door.py'
    script.write_text(STDIO_DOOR, encoding='utf-8')
    log = tmp_path / 'door-log.jsonl'
    monkeypatch.setenv('DOOR_LOG', str(log))
    agent = agent_with_admission(tmp_path)
    agent._answer_door = AnswerDoor(url='http://127.0.0.1:1/mcp',
                                    command=(sys.executable, str(script)), timeout_s=5)
    await complete(agent, 'current', 'completed', 'The answer')
    [call] = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
    assert (call['threadId'], call['message']) == (THREAD, 'The answer')
    assert reply_texts(agent) == []


@pytest.mark.asyncio
async def test_no_thread_to_write_to_falls_back_to_the_reply(tmp_path, monkeypatch):
    """An editor that names no thread (Zed, VS Code) has no door target: the reply carries the answer."""
    monkeypatch.delenv('T3CODE_THREAD_ID', raising=False)
    door = DoorServer()
    try:
        agent = agent_with_admission(tmp_path)
        agent._answer_door = AnswerDoor(url=door.url, command=(), timeout_s=5)
        await complete(agent, 'current', 'completed', 'The answer')
        assert door.calls == []
        assert any('The answer' in text for text in reply_texts(agent))
    finally:
        door.close()


def test_the_endpoint_is_configuration_not_a_constant(tmp_path, monkeypatch):
    """Rule 4: one documented key, read through the loader the ACP adapter's config comes from."""
    from acp_adapter.answer_door import DEFAULT_URL, door_settings

    empty = tmp_path / 'empty'
    empty.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    assert door_settings().url == DEFAULT_URL
    (tmp_path / 'config.yaml').write_text(
        "acp:\n  answer_door:\n    url: http://127.0.0.1:9/mcp\n    timeout_s: 7\n", encoding='utf-8')
    settings = door_settings()
    assert settings.url == 'http://127.0.0.1:9/mcp'
    assert settings.timeout_s == 7.0
    assert DEFAULT_URL.startswith('http://127.0.0.1:')
