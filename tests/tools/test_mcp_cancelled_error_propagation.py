"""Regression tests for ``MCPServerTask.run`` + ``asyncio.CancelledError``.

Background
==========
On Python 3.11+, ``asyncio.CancelledError`` inherits from ``BaseException``
rather than ``Exception``, so a bare ``except Exception`` does NOT catch it.
``MCPServerTask.run`` had a broad ``except Exception`` around the transport
loop which meant a task cancellation (gateway restart, explicit
``task.cancel()``) caused the reconnect loop to exit silently — the MCP
server stayed dead until Hermes was restarted. See #9930.

The fix adds an explicit ``except asyncio.CancelledError: raise`` BEFORE
the broad catch so cancellation propagates cleanly to asyncio's task
machinery and ``MCPServerTask.shutdown()``'s ``await self._task`` completes
without hanging the reconnect loop.
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest


async def _hanging_run(self, cfg):
    """Stand-in transport that hangs forever so we can cancel it."""
    await asyncio.sleep(3600)


class TestCancelledErrorPropagation:
    def test_cancelled_error_is_not_swallowed_by_except_exception(self):
        """CancelledError raised inside the transport call must re-raise
        so the reconnect loop terminates cleanly on cancel — not stay wedged."""
        from tools.mcp_tool import MCPServerTask

        server = MCPServerTask("cancel-test")

        async def drive():
            with patch.object(MCPServerTask, "_run_stdio", _hanging_run), \
                 patch.object(MCPServerTask, "_is_http", lambda self: False):
                task = asyncio.create_task(server.run({"command": "fake"}))
                # Let the run loop enter the try/except and start awaiting.
                await asyncio.sleep(0.05)
                task.cancel()
                # The fix guarantees the task completes (either via
                # CancelledError propagation or clean exit) rather than
                # hanging forever.
                try:
                    await asyncio.wait_for(task, timeout=15.0)
                except asyncio.CancelledError:
                    return "cancelled_cleanly"
                except TimeoutError:
                    # If we hit this, the reconnect loop swallowed the cancel
                    # and stayed wedged — the exact #9930 bug.
                    task.cancel()
                    try:
                        await task
                    except Exception:
                        pass
                    return "wedged"
                return "clean_return"

        outcome = asyncio.run(drive())
        assert outcome in {"cancelled_cleanly", "clean_return"}, (
            f"MCPServerTask.run wedged on cancel (outcome={outcome}) — "
            f"#9930 regression"
        )

    def test_shutdown_completes_promptly_when_task_is_cancelled(self):
        """``shutdown()`` falls through to ``task.cancel()`` + ``await self._task``
        after a grace period. That cancel must unwedge the reconnect loop —
        otherwise ``await self._task`` hangs indefinitely."""
        from tools.mcp_tool import MCPServerTask

        server = MCPServerTask("shutdown-cancel-test")

        async def drive():
            with patch.object(MCPServerTask, "_run_stdio", _hanging_run), \
                 patch.object(MCPServerTask, "_is_http", lambda self: False):
                server._task = asyncio.ensure_future(server.run({"command": "fake"}))
                await asyncio.sleep(0.05)
                server._shutdown_event.set()
                server._task.cancel()
                try:
                    await asyncio.wait_for(server._task, timeout=15.0)
                except (TimeoutError, asyncio.CancelledError):
                    pass
                return server._task.done()

        done = asyncio.run(drive())
        assert done, "MCPServerTask did not finish after cancel — #9930 regression"


class TestHandshakeBudgetIsNotACancellation:
    """``_discover_and_register_server`` reports a connect that ran out its own ``connect_timeout``
    as a bare ``CancelledError``: the SDK's anyio stdio task group re-raises the expiry that way and
    the ``TimeoutError`` survives only as its ``__context__``. Measured from a lost ACP turn, where a
    5 s-budget handshake was logged as "CancelledError" and read as a foreign scope's teardown."""

    def test_a_budget_expiry_masked_as_cancellation_is_reported_as_a_deadline(self, monkeypatch):
        from tools import mcp_tool_discovery as discovery

        async def expire(name, config):
            try:
                raise TimeoutError('the handshake budget ran out')
            except TimeoutError as budget:  # exactly what the anyio stdio group does
                raise asyncio.CancelledError() from budget

        monkeypatch.setattr(discovery, '_connect_server', expire)
        with pytest.raises(TimeoutError, match="'slow-peer': handshake did not complete within 0.5s"):
            asyncio.run(discovery._discover_and_register_server(
                'slow-peer', {'command': 'peer', 'connect_timeout': 0.5}))

    def test_a_real_cancellation_stays_a_cancellation(self, monkeypatch):
        from tools import mcp_tool_discovery as discovery

        async def stopped(name, config):
            raise asyncio.CancelledError()

        monkeypatch.setattr(discovery, '_connect_server', stopped)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(discovery._discover_and_register_server(
                'stopped-peer', {'command': 'peer', 'connect_timeout': 0.5}))
