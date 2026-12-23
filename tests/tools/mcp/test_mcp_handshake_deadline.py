"""The connect budget is a deadline, not a cancellation.

``_discover_and_register_server`` reports a connect that ran out its own ``connect_timeout`` as a
bare ``CancelledError``: the SDK's anyio stdio task group re-raises the expiry that way and the
``TimeoutError`` survives only as its ``__context__``. Measured from a lost ACP turn, where a 5 s
budget handshake was logged as "CancelledError" and read as a foreign scope's teardown.
"""

from __future__ import annotations

import asyncio

import pytest

from tools.mcp import manager


class TestHandshakeBudgetIsNotACancellation:
    def test_a_budget_expiry_masked_as_cancellation_is_reported_as_a_deadline(self, monkeypatch):
        async def expire(name, config):
            try:
                raise TimeoutError("the handshake budget ran out")
            except TimeoutError as budget:  # exactly what the anyio stdio group does
                raise asyncio.CancelledError() from budget

        monkeypatch.setattr(manager, "_connect_server", expire)
        with pytest.raises(TimeoutError, match="'slow-peer': handshake did not complete within 0.5s"):
            asyncio.run(manager._discover_and_register_server(
                "slow-peer", {"command": "peer", "connect_timeout": 0.5}))

    def test_a_real_cancellation_stays_a_cancellation(self, monkeypatch):
        async def stopped(name, config):
            raise asyncio.CancelledError()

        monkeypatch.setattr(manager, "_connect_server", stopped)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(manager._discover_and_register_server(
                "stopped-peer", {"command": "peer", "connect_timeout": 0.5}))
