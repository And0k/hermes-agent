"""Frozen editor policy and execution-owned edits, without an editor process."""
import asyncio
from dataclasses import asdict, replace
import json
import os

import pytest

from gateway.session_policy import build_policy, policy_scope, restore_policy


def test_acp_policy_uses_its_own_tools_and_restores_frozen_cwd(tmp_path):
    from hermes_cli.tools_config import _get_platform_tools
    cfg = {'platform_toolsets': {'cli': ['terminal'], 'acp': ['file']}}
    params = {'source': 'acp', 'cwd': str(tmp_path), 'model': 'fixture',
              'editor': {'mcp_servers': [], 'edit_approval_policy': 'ask'}}
    before = dict(os.environ)
    policy = build_policy(params, cfg)
    assert policy.platform == 'acp'
    assert set(policy.toolsets) == _get_platform_tools(cfg, 'acp')
    assert 'terminal' not in policy.toolsets and 'project' not in policy.toolsets
    restored = restore_policy(asdict(policy))
    assert restored == policy
    cfg['platform_toolsets']['acp'] = ['terminal']
    assert 'terminal' not in restored.toolsets
    assert dict(os.environ) == before


def _editor_authority(controls):
    """A stand-in session authority whose ``register_approval`` mirrors the real one: the prompt lands
    in the session's pending controls, where any attached viewer draws it and an answer resolves it."""
    import threading
    import types

    class _Live:
        def __init__(self):
            self.event_stream = types.SimpleNamespace(lock=threading.Lock())
            self.subscribers = {'t3': types.SimpleNamespace(capabilities={'session:approve'})}

    class _Authority:
        def __init__(self):
            self.sessions = {'editor': _Live()}

        def register_approval(self, session_id, generation, route, data, *, timeout_s=None):
            controls.register(session_id, route, generation, data, timeout_s=timeout_s)

    return _Authority()


@pytest.mark.asyncio
async def test_editor_guard_uses_shared_waiter_without_leaking_to_cli(tmp_path, monkeypatch):
    from acp_adapter.edit_approval import maybe_require_edit_approval
    from gateway.session_events import SessionEvents
    from gateway.session_pending_controls import PendingControls
    from tools.approval import register_gateway_notify, unregister_gateway_notify
    from tools.approval_context import (
        reset_current_session_key, set_current_session_key, set_turn_authority,
    )

    route = 'owned-editor-route'
    controls = PendingControls(SessionEvents())
    notified = asyncio.Event()
    loop = asyncio.get_running_loop()

    def notify(data):
        controls.register('editor', route, 1, data)
        loop.call_soon_threadsafe(notified.set)

    register_gateway_notify(route, notify)
    policy = build_policy({'source': 'acp', 'cwd': str(tmp_path), 'model': 'fixture'}, {})
    path = tmp_path / 'edit.txt'
    path.write_text('original')
    set_turn_authority((_editor_authority(controls), 'editor', 1))

    def guard():
        token = set_current_session_key(route)
        try:
            with policy_scope(policy):
                return maybe_require_edit_approval('write_file', {'path': str(path), 'content': 'approved'})
        finally:
            reset_current_session_key(token)

    task = asyncio.create_task(asyncio.to_thread(guard))
    try:
        await asyncio.wait_for(notified.wait(), 5)
        pending = controls.snapshot('editor', 1)[0]
        assert pending['choices'] == ['once', 'deny']
        assert pending['edit']['old_text'] == 'original'
        assert pending['edit']['new_text'] == 'approved'
        assert path.read_text() == 'original' and not task.done()
        # An opposing session/context never inherits the editor's callback.
        with policy_scope(replace(policy, source='cli', platform='cli')):
            assert maybe_require_edit_approval('write_file', {'path': str(path), 'content': 'cli'}) is None
        controls.respond('editor', 1, pending['prompt_id'], {'choice': 'deny'})
        assert 'denied' in await asyncio.wait_for(task, 5)
        assert maybe_require_edit_approval('write_file', {'path': str(path), 'content': 'after'}) is None
    finally:
        set_turn_authority(None)
        unregister_gateway_notify(route)
        await task


@pytest.mark.asyncio
async def test_editor_edit_is_held_until_the_viewer_answers_once(tmp_path):
    """The whole point of the gate: nothing is written until a person answers, and a ``once`` answer
    releases exactly this edit."""
    from model_tools import handle_function_call
    from gateway.session_events import SessionEvents
    from gateway.session_pending_controls import PendingControls
    from tools.approval import register_gateway_notify, unregister_gateway_notify
    from tools.approval_context import (
        reset_current_session_key, set_current_session_key, set_turn_authority,
    )

    route = 'once-editor-route'
    controls = PendingControls(SessionEvents())
    notified = asyncio.Event()
    prompt = {}
    loop = asyncio.get_running_loop()

    def notify(data):
        prompt.update(data)
        controls.register('editor', route, 1, data)
        loop.call_soon_threadsafe(notified.set)

    register_gateway_notify(route, notify)
    policy = build_policy({'source': 'acp', 'cwd': str(tmp_path), 'model': 'fixture'}, {})
    # A path that does not exist yet: the write creates it, so no overwrite guard fires first.
    path = tmp_path / 'created.txt'
    set_turn_authority((_editor_authority(controls), 'editor', 1))

    def guard():
        token = set_current_session_key(route)
        try:
            with policy_scope(policy):
                return handle_function_call(
                    "write_file", {"path": str(path), "content": "approved"}, task_id="acp-once")
        finally:
            reset_current_session_key(token)

    task = asyncio.create_task(asyncio.to_thread(guard))
    try:
        await asyncio.wait_for(notified.wait(), 5)
        # The gate holds the write: nothing on disk until a person answers.
        assert not path.exists()
        controls.respond('editor', 1, prompt['request_id'], {'choice': 'once'})
        result = json.loads(await asyncio.wait_for(task, 5))
        assert 'error' not in result, result
        assert path.read_text() == 'approved'
    finally:
        set_turn_authority(None)
        unregister_gateway_notify(route)
        await task
