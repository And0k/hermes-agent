"""Zed renders its model and effort pickers only from ``configOptions`` (#143547 ACP-24).

The same verb is how an editor applies its own stored picks while it opens a thread, so a refusal
inside it must be answered by the pickers, never by an error that fails the open (t_12061646).
"""
import asyncio

import pytest
from acp.schema import McpServerStdio, ModelInfo, SessionModelState

from acp_adapter.gateway_server import GatewayACPAgent
from hermes_cli.gateway_client import GatewayRPCError
from tests.waiting import async_wait_until


class _Editor:
    """The ACP client side: records what it was asked and what it was told."""

    def __init__(self, answer=None):
        self.asked = []
        self.said = []
        self._answer = answer

    async def request_permission(self, session_id, tool_call, options):
        self.asked.append(tool_call)
        if self._answer is None:
            raise RuntimeError("ACP request handler failed for method 'session/request_permission'")
        return self._answer

    async def session_update(self, session_id, update):
        self.said.append(update)


def _texts(editor):
    return [update.content.text for update in editor.said
            if getattr(update, 'session_update', None) == 'agent_message_chunk']


def _guarded():
    return {'status': 'confirmation_required', 'confirm_required': True, 'confirm': 'token',
            'target_model': 'big', 'target_provider': 'openrouter',
            'confirm_message': 'Large context switch', 'warnings': [{'kind': 'context', 'title': 'Large'}]}


_SNAPSHOT = {'revision': 1, 'execution_generation': 1, 'messages': [], 'prompts': []}


@pytest.mark.asyncio
async def test_a_model_pick_the_editor_cannot_confirm_answers_with_the_pickers_and_says_it(monkeypatch):
    """The measured failure: ``request_permission`` throws while the thread opens, and the whole
    open dies with it. The write is a refusal instead — the committed model stays in the pickers."""
    monkeypatch.setattr('acp_adapter.gateway_session_meta.model_state', lambda info: SessionModelState(
        available_models=[ModelInfo(model_id='openrouter:committed', name='committed')],
        current_model_id='openrouter:committed'))
    info = {'model': 'committed', 'provider': 'openrouter'}
    mutations = []

    class RPC:
        async def rpc(self, method, **params):
            if method == 'session.mutate':
                mutations.append(params['payload'])
                return _guarded()
            if method == 'session.info':
                return dict(info)
            return {**_SNAPSHOT, 'info': dict(info)}

    agent = GatewayACPAgent()
    agent._gateway = RPC()
    agent._snapshots['s'] = {**_SNAPSHOT, 'edit_approval_policy': 'ask'}
    editor = _Editor()
    agent._conn = editor
    reply = await agent.set_config_option(config_id='model', session_id='s', value='openrouter:big')
    assert {option.category: option.current_value for option in reply.config_options}['model'] == 'openrouter:committed'
    assert len(mutations) == 1 and all('confirm' not in payload for payload in mutations), mutations
    await async_wait_until(lambda: _texts(editor), what='the refusal named in the transcript')
    assert _texts(editor)[0].strip() == ('Model switch to big was not applied (the confirmation could not be '
                                         'asked); still using committed (openrouter).')


@pytest.mark.asyncio
async def test_no_editor_question_is_asked_before_the_open_replies(monkeypatch):
    """A pick the editor sends while its own ``load`` is still in flight is answered from the pickers:
    the permission request it would carry has no session to hang on yet, and fails the open."""
    monkeypatch.setattr('acp_adapter.gateway_session_meta.model_state', lambda info: SessionModelState(
        available_models=[ModelInfo(model_id='openrouter:committed', name='committed')],
        current_model_id='openrouter:committed'))
    info = {'model': 'committed', 'provider': 'openrouter', 'edit_approval_policy': 'ask'}
    release, started = asyncio.Event(), asyncio.Event()
    blocked = {'on': True}

    class RPC:
        async def rpc(self, method, **params):
            if method == 'session.resume':
                if blocked['on']:
                    started.set()
                    await release.wait()
                return {**_SNAPSHOT, 'info': dict(info)}
            if method == 'session.mutate':
                return _guarded()
            if method == 'session.info':
                return dict(info)
            return dict(info)

    agent = GatewayACPAgent()
    agent._gateway = RPC()
    agent._snapshots['s'] = {**_SNAPSHOT, 'info': dict(info)}
    editor = _Editor()
    agent._conn = editor
    opening = asyncio.create_task(agent.load_session(cwd='/tmp', session_id='s', mcp_servers=[]))
    await started.wait()          # the open is in flight, its reply not yet built
    blocked['on'] = False
    reply = await agent.set_config_option(config_id='model', session_id='s', value='openrouter:big')
    assert editor.asked == [], 'a question was asked before the open replied'
    assert {option.category: option.current_value for option in reply.config_options}['model'] == 'openrouter:committed'
    await async_wait_until(lambda: any('while the session was opening' in text for text in _texts(editor)),
                           what='the deferred refusal named after the reply')
    release.set()
    assert await opening is not None


@pytest.mark.asyncio
async def test_a_busy_session_opens_on_its_stored_editor_servers_and_rebinds_at_idle():
    """A changed editor server list is an idle-only control: refused while a turn runs, it must not
    fail the open — the stored binding answers, the rebind waits, and one line names it."""
    info = {'model': 'committed', 'provider': 'openrouter', 'edit_approval_policy': 'ask'}
    stored = {'mcp_servers': [{'name': 'stored'}]}
    busy = {'on': True}
    rebinds = []

    class RPC:
        async def rpc(self, method, **params):
            if method == 'runtime.describe':
                return {'capabilities': ['acp-session-mcp-v1']}
            if method == 'session.mutate' and params['operation'] == 'editor_mcp':
                if busy['on']:
                    raise GatewayRPCError('session_busy')
                rebinds.append(params['payload'])
                return {'status': 'applied'}
            if method == 'session.resume' and params.get('editor') and busy['on']:
                raise GatewayRPCError('acp_mcp_policy_conflict')
            if method == 'session.resume':
                return {**_SNAPSHOT, 'info': dict(info)}
            return dict(info)

    agent = GatewayACPAgent()
    agent._gateway = RPC()
    agent._snapshots['s'] = {**_SNAPSHOT, 'info': dict(info)}
    agent._editor_mcp['s'] = stored
    editor = _Editor()
    agent._conn = editor
    await agent.load_session(cwd='/tmp', session_id='s',
                             mcp_servers=[McpServerStdio(name='changed', command='x', args=[], env=[])])
    assert agent._editor_mcp['s'] == stored, 'the open claimed a binding the owner refused'
    assert [server['name'] for server in agent._pending_editor_mcp['s']['mcp_servers']] == ['changed']
    await async_wait_until(lambda: any('keeps the tool list it already holds' in text for text in _texts(editor)),
                           what='the deferred rebind named after the reply')
    busy['on'] = False          # the turn ended: the next idle applies the list
    await agent._flush_editor_mcp('s')
    assert len(rebinds) == 1 and agent._editor_mcp['s'] == rebinds[0]
    assert [server['name'] for server in agent._editor_mcp['s']['mcp_servers']] == ['changed']
    assert 's' not in agent._pending_editor_mcp


@pytest.mark.asyncio
async def test_effort_pick_applies_through_the_reasoning_mutation_and_returns_the_pickers(monkeypatch):
    monkeypatch.setattr('acp_adapter.gateway_session_meta.model_state', lambda info: SessionModelState(
        available_models=[ModelInfo(model_id='openrouter:fixture', name='fixture')], current_model_id='openrouter:fixture'))
    info = {'model': 'fixture', 'provider': 'openrouter', 'reasoning_effort': 'medium'}
    mutations = []

    class RPC:
        async def rpc(self, method, **params):
            if method == 'session.mutate':
                mutations.append((params['operation'], params['payload']))
                info['reasoning_effort'] = params['payload']['effort']
                return {'status': 'applied'}
            if method == 'session.info':
                return dict(info)
            return {'revision': 1, 'execution_generation': 1, 'info': dict(info)}

    agent = GatewayACPAgent()
    agent._gateway = RPC()
    agent._snapshots['s'] = {'revision': 1, 'execution_generation': 1}
    reply = await agent.set_config_option(config_id='reasoning_effort', session_id='s', value='high')
    assert mutations == [('reasoning', {'effort': 'high'})]
    pickers = {option.category: option.current_value for option in reply.config_options}
    assert pickers == {'mode': 'ask', 'model': 'openrouter:fixture', 'thought_level': 'high'}


def test_the_effort_picker_offers_default_only_while_no_level_is_set():
    from acp_adapter.gateway_session_meta import config_options
    from acp_adapter.modes import DEFAULT_MODE

    def effort(level):
        option = config_options(None, {'reasoning_effort': level}, DEFAULT_MODE)[-1]
        return option.current_value, [choice.value for choice in option.options]
    # ``default`` (a reset) reads back as the profile's level: offering it would make the pick jump.
    current, values = effort('medium')
    assert current == 'medium' and 'default' not in values
    current, values = effort('')
    assert current == 'default' and values[0] == 'default'
