"""A turn's fate outlives the turn: one record line per admission, and one thread message for an
end that carries no answer (owner's numbers, thread 2bd24d90: a turn that died with the provider
left the thread silent and nothing else spoke)."""
import asyncio
import json
from unittest.mock import AsyncMock

import acp
import pytest
from acp.schema import TextContentBlock

from acp_adapter.gateway_server import GatewayACPAgent
from acp_adapter.turn_record import TurnRecorder, record_path
from hermes_cli.gateway_client import GatewayClientError


def agent_with_admission(tmp_path):
    agent = GatewayACPAgent()
    agent._snapshots['s'] = {'info': {'model': 'kimi-k2', 'provider': 'moonshot'}}
    agent._gateway = AsyncMock()
    agent._gateway.rpc.return_value = {'admission_id': 'current'}
    agent._conn = AsyncMock()
    agent._home = tmp_path
    agent._turns = TurnRecorder(tmp_path)
    return agent


async def complete(agent, admission_id, outcome, text, **extra):
    await agent._project({'session_id': 's', 'type': 'message.complete', 'admission_id': admission_id,
                          'payload': {'outcome': outcome, 'text': text, **extra}})


def records(tmp_path):
    path = record_path(tmp_path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def failure_lines(agent):
    """Every ``turn failed at …`` message the editor received, in order."""
    return [call.kwargs['update'].content.text for call in agent._conn.session_update.await_args_list
            if call.kwargs['update'].content.text.startswith('turn failed at ')]


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome, refusal', [('failed', acp.RequestError), ('rolled_back', None),
                                              ('unknown', GatewayClientError)])
async def test_every_non_normal_end_records_one_line_and_speaks_once(tmp_path, outcome, refusal):
    """Rule 2's list: ``failed``, ``rolled_back`` and ``unknown`` each speak one line in the thread,
    and each leaves one record naming its outcome and reason."""
    agent = agent_with_admission(tmp_path)
    await complete(agent, 'current', outcome, '', failure_reason='provider_stream_stale')
    if refusal is None:
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    else:
        with pytest.raises(refusal):
            await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    [record] = records(tmp_path)
    assert (record['session_id'], record['admission_id'], record['outcome']) == ('s', 'current', outcome)
    assert record['reason'] == 'provider_stream_stale'
    assert record['provider'] == 'moonshot:kimi-k2'
    assert record['started_at'] and record['finished_at']
    assert record['announced_via'] == 'session_update'
    [line] = failure_lines(agent)
    assert line.startswith('turn failed at ') and line.rstrip().endswith('provider_stream_stale')


@pytest.mark.asyncio
async def test_a_normal_turn_records_one_line_and_says_nothing(tmp_path):
    agent = agent_with_admission(tmp_path)
    await complete(agent, 'current', 'completed', 'The answer')
    response = await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    assert response.stop_reason == 'end_turn'
    [record] = records(tmp_path)
    assert (record['outcome'], record['reason'], record['announced_via']) == ('completed', 'completed', None)
    assert failure_lines(agent) == []


@pytest.mark.asyncio
async def test_an_owner_cancelled_turn_records_cancelled_and_says_nothing(tmp_path):
    agent = agent_with_admission(tmp_path)
    await complete(agent, 'current', 'cancelled', '')
    response = await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    assert response.stop_reason == 'cancelled'
    [record] = records(tmp_path)
    assert (record['outcome'], record['announced_via']) == ('cancelled', None)
    assert failure_lines(agent) == []


@pytest.mark.asyncio
async def test_a_failed_turn_with_a_readable_answer_does_not_get_the_line(tmp_path):
    """Rule 3: a turn that produced its own text already answered; the line exists for ends that
    carry none, so it is not posted beside a readable reply."""
    agent = agent_with_admission(tmp_path)
    await complete(agent, 'current', 'failed', 'Partial answer', failure_reason='truncated')
    with pytest.raises(acp.RequestError):
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    [record] = records(tmp_path)
    assert (record['outcome'], record['reason'], record['announced_via']) == ('failed', 'truncated', None)
    assert failure_lines(agent) == []


@pytest.mark.asyncio
async def test_a_turn_whose_transport_died_records_unknown_and_says_so(tmp_path):
    """The runner died with the transport (the 00:18:27 stale stream): there is no terminal frame
    at all, so the record and the line come from the failure that ended the wait."""
    agent = agent_with_admission(tmp_path)
    agent._lost_failure = GatewayClientError('Gateway disconnected; turn outcome is unknown.')

    async def die_with_transport(*_args):
        agent._link += 1  # the waiter sees a connection it never used

    agent._after_ack = die_with_transport
    with pytest.raises(GatewayClientError):
        await agent.prompt([TextContentBlock(type='text', text='hello')], 's')
    [record] = records(tmp_path)
    assert record['outcome'] == 'unknown'
    assert record['reason'] == 'Gateway disconnected; turn outcome is unknown.'
    [line] = failure_lines(agent)
    assert line.startswith('turn failed at ') and 'Gateway disconnected' in line


@pytest.mark.asyncio
async def test_a_resumed_session_does_not_announce_the_same_dead_turn_twice(tmp_path):
    """Rule 5: the record file is the marker that survives the process, so an editor that reopens
    the session and re-runs the same admission gets no second line."""
    first = agent_with_admission(tmp_path)
    await complete(first, 'current', 'failed', '', failure_reason='provider_stream_stale')
    with pytest.raises(acp.RequestError):
        await first.prompt([TextContentBlock(type='text', text='hello')], 's')
    assert len(failure_lines(first)) == 1
    second = agent_with_admission(tmp_path)  # a fresh process resumed on the same home
    await complete(second, 'current', 'failed', '', failure_reason='provider_stream_stale')
    with pytest.raises(acp.RequestError):
        await second.prompt([TextContentBlock(type='text', text='hello')], 's')
    assert failure_lines(second) == []
    assert len(records(tmp_path)) == 1


def test_the_record_names_the_route_the_turn_actually_ran_on():
    """The failed turn's own error surface outranks the session's committed route (it captured the
    identity at classification time), and a model that already carries its provider is not prefixed
    twice."""
    from acp_adapter.turn_record import turn_route

    assert turn_route({'provider': 'moonshot', 'model': 'kimi-k2'}, {'model': 'other'},
                      {'error_surface': {'provider': 'opencode-go', 'model': 'deepseek-v4.1-flash'}}) == \
        'opencode-go:deepseek-v4.1-flash'
    assert turn_route({'provider': 'moonshot'}, {'model': 'moonshot:kimi-k2'}, {}) == 'moonshot:kimi-k2'
