"""Terminal ACP responses describe the exact admission, not the session's latest turn."""
import asyncio
from unittest.mock import AsyncMock

import acp
import pytest
from acp.schema import TextContentBlock

from acp_adapter.gateway_reply import FAILED_TURN_CAUSE_LEAD, FAILED_TURN_FALLBACK_COPY
from acp_adapter.gateway_server import GatewayACPAgent

# What a refused turn (``agent.turn_failure_copy.launch_credentials_copy``) carries as the cause.
COPY = ("This chat's API key changed since the session started, so this message wasn't processed. "
        "Start a new session to use your current key.")


def agent_with_admission():
    agent = GatewayACPAgent()
    agent._snapshots['s'] = {}
    agent._gateway = AsyncMock()
    agent._gateway.rpc.return_value = {'admission_id': 'current'}
    agent._conn = AsyncMock()
    return agent


async def complete(agent, admission_id, outcome, text):
    await agent._project({'session_id': 's', 'type': 'message.complete',
                          'admission_id': admission_id,
                          'payload': {'outcome': outcome, 'text': text}})


def editor_messages(agent):
    """Every assistant message frame the editor received, in order."""
    return [call.kwargs['update'] for call in agent._conn.session_update.await_args_list]


@pytest.mark.asyncio
@pytest.mark.parametrize('text,visible', [
    ('Operation interrupted: waiting for model response (0.3s elapsed).', ''),
    ('Partial answer', 'Partial answer'),
])
async def test_cancelled_admission_suppresses_only_interrupt_metadata(text, visible):
    agent = agent_with_admission()
    await complete(agent, 'other', 'completed', '')
    task = asyncio.create_task(agent.prompt([TextContentBlock(type='text', text='hello')], 's'))
    await asyncio.sleep(0)
    assert not task.done()
    await complete(agent, 'current', 'cancelled', text)
    response = await asyncio.wait_for(task, 2)
    assert response.stop_reason == 'cancelled'
    emitted = ''.join(call.kwargs['update'].content.text
                      for call in agent._conn.session_update.await_args_list)
    assert emitted == visible
    assert 'other' in agent._terminals and 'current' not in agent._terminals


@pytest.mark.asyncio
async def test_completed_admission_still_answers_with_its_reply_and_no_error():
    """A settled turn answers with its text alone and raises nothing: only failure changed."""
    agent = agent_with_admission()
    await complete(agent, 'current', 'completed', 'The answer')
    response = await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    assert response.stop_reason == 'end_turn'
    assert [message.content.text for message in editor_messages(agent)] == ['The answer']


@pytest.mark.asyncio
async def test_failed_admission_shows_its_cause_as_one_message_and_in_the_request_error():
    """The copy reaches the editor twice, in this order: one assistant message, then the refusal.

    Order matters: the reply frame is projected while the turn settles, so it is on the wire before
    ``prompt`` raises the request error that ends the turn.
    """
    agent = agent_with_admission()
    await complete(agent, 'current', 'failed', COPY)
    with pytest.raises(acp.RequestError) as caught:
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    messages = editor_messages(agent)
    assert len(messages) == 1 and messages[0].content.text.startswith(COPY)
    assert len({message.message_id for message in messages}) == 1
    assert (caught.value.code, str(caught.value)) == (-32603, COPY)


@pytest.mark.asyncio
async def test_failed_turn_message_carries_its_structured_cause_in_a_details_block():
    """The machine verdict the editor's failure card drops (it keeps class/message/code only) is
    rendered into the turn's own message as a collapsible block, so the reader opens the data
    itself — no file is written and the error message stays a plain sentence."""
    agent = agent_with_admission()
    await agent._project({'session_id': 's', 'type': 'message.complete', 'admission_id': 'current',
                          'payload': {'outcome': 'failed', 'text': COPY, 'admission_id': 'current',
                                      'failure_reason': 'launch_credentials_unavailable',
                                      'error_surface': {'layer': 'gateway',
                                                        'code': 'launch_credentials_unavailable',
                                                        'retryable': False}}})
    with pytest.raises(acp.RequestError) as caught:
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    message = editor_messages(agent)[0].content.text
    assert message.startswith(COPY) and '<details><summary>Failure details</summary>' in message
    assert 'launch_credentials_unavailable' in message and '"retryable": false' in message
    assert message.count('<details>') == 1
    assert str(caught.value) == COPY


@pytest.mark.asyncio
async def test_successful_turn_message_carries_no_failure_details():
    """Only a failed turn gets the block: a settled reply is the reply alone."""
    agent = agent_with_admission()
    await complete(agent, 'current', 'completed', 'The answer')
    await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    assert '<details>' not in editor_messages(agent)[0].content.text


@pytest.mark.asyncio
async def test_failed_admission_settled_without_copy_still_says_why():
    """A turn the owner settled with no text (a bare exception in its runner) is never silent and
    never reports a bare failure code: the fallback copy rides the message and the refusal alike."""
    agent = agent_with_admission()
    await complete(agent, 'current', 'failed', '')
    with pytest.raises(acp.RequestError) as caught:
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    assert next(message.content.text for message in editor_messages(agent)).startswith(
        FAILED_TURN_FALLBACK_COPY)
    assert str(caught.value) == FAILED_TURN_FALLBACK_COPY


@pytest.mark.asyncio
async def test_a_copy_the_editor_already_streamed_is_not_shown_twice():
    """A failed turn whose own text already reached the editor says it once: what follows the
    streamed copy is the verdict alone, so the reader meets one refusal sentence, not two."""
    agent = agent_with_admission()
    # The turn streamed its own text (a delta), then settled failed with that same text as its final.
    await agent._project({'session_id': 's', 'type': 'message.delta', 'admission_id': 'current',
                          'payload': {'text': COPY}})
    await complete(agent, 'current', 'failed', COPY)
    with pytest.raises(acp.RequestError) as caught:
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    messages = [message.content.text for message in editor_messages(agent)]
    assert sum(text.count(COPY) for text in messages) == 1
    assert '<details>' not in messages[0] and '<details>' in messages[-1]
    assert str(caught.value) == COPY


@pytest.mark.asyncio
async def test_failed_admission_recovered_from_a_receipt_keeps_its_cause():
    """A retried submit whose turn already settled reads the copy off the receipt's result, so the
    refusal names the same cause as the live completion would."""
    agent = agent_with_admission()

    async def rpc(method, **_kwargs):
        if method == 'prompt.submit':
            # A retry of an un-acked submit whose turn already settled: the receipt names the
            # terminal outcome, ``prompt.receipt`` adds the recorded result.
            return {'admission_id': 'a1', 'status': 'terminal', 'outcome': 'failed'}
        return {'admission_id': 'a1', 'status': 'terminal', 'outcome': 'failed',
                'result': {'final_response': COPY, 'failure_reason': 'launch_credentials_unavailable',
                           'error_surface': {'layer': 'gateway', 'code': 'launch_credentials_unavailable',
                                             'retryable': False}}}

    agent._gateway.rpc.side_effect = rpc
    with pytest.raises(acp.RequestError) as caught:
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    message = editor_messages(agent)[0].content.text
    assert message.startswith(COPY) and 'launch_credentials_unavailable' in message
    assert str(caught.value) == COPY


@pytest.mark.asyncio
async def test_a_failed_turn_without_copy_names_the_cause_it_recorded():
    """A turn that died before the agent ran has no ``final_response``, only the result's ``error``
    (``record_unexecuted_failure``): the refusal must name that cause, not fall back to the generic
    apology. Measured from a lost ACP turn whose cause was ``acp_mcp_discovery_failed``."""
    cause = ("AuthorityRefusal: acp_mcp_discovery_failed "
             "(editor.mcp_servers: editor server(s) 't3-code' did not connect)")
    agent = agent_with_admission()
    await agent._project({'session_id': 's', 'type': 'message.complete', 'admission_id': 'current',
                          'payload': {'outcome': 'failed', 'text': '', 'admission_id': 'current',
                                      'error': cause}})
    with pytest.raises(acp.RequestError) as caught:
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    message = editor_messages(agent)[0].content.text
    assert message.startswith(FAILED_TURN_CAUSE_LEAD) and cause in message
    assert str(caught.value) == FAILED_TURN_CAUSE_LEAD + cause
    assert FAILED_TURN_FALLBACK_COPY not in message


@pytest.mark.asyncio
async def test_a_receipt_recovered_failure_keeps_the_cause_it_recorded():
    """The same cause rides a receipt: a retried submit reads it off the recorded result."""
    cause = "AuthorityRefusal: acp_mcp_discovery_failed (editor.mcp_servers: 't3-code' did not connect)"
    agent = agent_with_admission()

    async def rpc(method, **_kwargs):
        if method == 'prompt.submit':
            return {'admission_id': 'a1', 'status': 'terminal', 'outcome': 'failed'}
        return {'admission_id': 'a1', 'status': 'terminal', 'outcome': 'failed',
                'result': {'final_response': '', 'error': cause}}

    agent._gateway.rpc.side_effect = rpc
    with pytest.raises(acp.RequestError) as caught:
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    assert str(caught.value) == FAILED_TURN_CAUSE_LEAD + cause


def test_a_local_failure_names_its_exception_and_its_detail():
    """``exception_cause`` is what the gateway records for a local operator's failed turn: the class,
    the message, and the refusal's ``field``/``detail`` — the server a discovery refusal names."""
    from agent.turn_failure_copy import exception_cause
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError

    refusal = RuntimeStoreError('acp_mcp_discovery_failed', field='editor.mcp_servers',
                                detail="editor server(s) 't3-code' did not connect")
    assert exception_cause(refusal) == ("AuthorityRefusal: acp_mcp_discovery_failed "
                                        "(editor.mcp_servers: editor server(s) 't3-code' did not connect)")
    assert exception_cause(TimeoutError('slow')) == 'TimeoutError: slow'


@pytest.mark.asyncio
async def test_refused_reattach_after_a_replay_gap_still_fails_the_pump():
    """A gap re-attaches that session (test_gateway_replay_gap); a refused re-attach ends the wait as
    before: the pump fails, the next call redials."""
    from hermes_cli.gateway_client import GatewayRPCError
    agent = agent_with_admission()
    agent._snapshots['s'] = {'replay_epoch': 'e', 'last_sequence': 9}
    agent._gateway.events = asyncio.Queue()
    agent._gateway.events.put_nowait({'method': 'event', 'params': {
        'session_id': 's', 'type': 'session.replay_gap', 'payload': {'reason': 'subscriber_overflow'}}})
    agent._gateway.rpc.side_effect = GatewayRPCError('not_found')
    await asyncio.wait_for(agent._events(), 2)
    assert isinstance(agent._failure, GatewayRPCError) and str(agent._failure) == 'not_found'


@pytest.mark.asyncio
async def test_failed_admission_raises_without_poisoning_the_next_success():
    """A failed turn refuses the prompt with the turn's own copy, and the session takes the next one.

    The refusal used to be a bare ``GatewayClientError("admitted_turn_failed")``. Every ACP editor
    renders a refused prompt by the JSON-RPC error message alone — T3 Code shows
    ``AcpRequestError.errorMessage`` and never ``data`` — so the owner saw ``internal error`` while
    the cause sat unread in ``data.details``. The refusal is still an error (the turn did not
    succeed); only its message now says what happened.
    """
    agent = agent_with_admission()
    await complete(agent, 'current', 'failed', 'The admitted turn failed.')
    with pytest.raises(acp.RequestError) as caught:
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    assert (caught.value.code, str(caught.value)) == (-32603, 'The admitted turn failed.')
    assert 'current' not in agent._terminals
    await complete(agent, 'current', 'completed', 'Operation interrupted: quoted model text')
    response = await agent.prompt([TextContentBlock(type='text', text='retry')], 's')
    assert response.stop_reason == 'end_turn'
    assert agent._conn.session_update.await_args.kwargs['update'].content.text == (
        'Operation interrupted: quoted model text')
