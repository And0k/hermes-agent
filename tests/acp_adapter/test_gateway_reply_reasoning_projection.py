"""An editor (ACP) session gets its answer exactly once even when the turn carries reasoning.

The gateway used to project the reasoning block into a LOCAL session's settled reply for editor
sessions only, on the premise that ACP showed no reasoning event. It does: the ACP surface streams
``agent_thought_chunk`` and has already painted the reply as ``message.delta``, so the projected
``💭 **Reasoning:** … {response}`` tail was appended to a bubble that held that same response —
the answer shown once before the reasoning block and once after it.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import acp
import pytest

from acp_adapter.gateway_server import GatewayACPAgent
from gateway.config import Platform
from gateway.run_turn_persistence import GatewayTurnPersistenceMixin

ANSWER, REASONING = "FINAL-ANSWER-OMEGA", "weigh the two halves before answering"


class Gateway:
    def __init__(self):
        self.events = asyncio.Queue()
        self.rpc = AsyncMock()
        self.seq = 0

    def publish(self, admission_id, kind, payload):
        self.seq += 1
        self.events.put_nowait({"params": {"session_id": "s", "type": kind, "admission_id": admission_id,
                                           "replay_epoch": "e", "seq": self.seq, "payload": payload}})


def editor_text(conn):
    return "".join(call.kwargs["update"].content.text for call in conn.session_update.await_args_list
                   if getattr(getattr(call.kwargs["update"], "content", None), "text", None) is not None)


@pytest.mark.asyncio
async def test_an_editor_session_gets_the_answer_once_although_the_turn_has_reasoning(monkeypatch):
    import gateway.run as gateway_run
    from gateway import session_setting_commands
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {"display": {"show_reasoning": True}})
    monkeypatch.setattr(session_setting_commands, "local_policy",
                        lambda runner, source: SimpleNamespace(source="acp"))
    settled = GatewayTurnPersistenceMixin()._hmwa_prepend_reasoning(
        {"last_reasoning": REASONING}, ANSWER, SimpleNamespace(platform=Platform.LOCAL), False)

    agent = GatewayACPAgent()
    agent._gateway = gateway = Gateway()
    agent._conn = AsyncMock()
    agent._snapshots["s"] = {"replay_epoch": "e", "last_sequence": 0}
    agent._event_task = asyncio.create_task(agent._events())
    try:
        gateway.rpc.return_value = {"admission_id": "a1"}
        for kind, payload in (("reasoning.delta", {"text": REASONING}),
                              ("message.delta", {"text": ANSWER}),
                              ("message.complete", {"outcome": "completed", "text": settled})):
            gateway.publish("a1", kind, payload)
        response = await asyncio.wait_for(agent.prompt([acp.text_block("first")], "s"), 5)
    finally:
        agent._event_task.cancel()

    assert response.stop_reason == "end_turn"
    assert agent._failure is None
    text = editor_text(agent._conn)
    assert text.count(ANSWER) == 1, text
