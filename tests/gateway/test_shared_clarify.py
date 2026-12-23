"""Clarification response survives viewer detach through the real gateway worker."""
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from tests.fixtures.child_env import hermes_child_env


def test_real_shared_clarify_survives_detach(tmp_path):
    home, state = tmp_path / 'home', tmp_path / 'state'
    home.mkdir()
    state.mkdir()
    repo = Path(__file__).resolve().parents[2]
    env = hermes_child_env(('PATH', 'LANG', 'TZ'))
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(state), PYTHONPATH=str(repo))
    result = subprocess.run(
        [sys.executable, str(Path(__file__).parent / 'fixtures' / 'authority_clarify_peer.py')],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (state / 'clarify-passed').read_text() == 'reply reached real model; stale reply rejected'


def test_expired_clarify_disappears_before_turn_settlement():
    from gateway.session_events import SessionEvents
    from gateway.session_pending_controls import PendingControls
    from approval import clarify_gateway

    events = SessionEvents()
    controls = PendingControls(events)
    entry = clarify_gateway.register('owned-expiring-question', 'owned-expiring-route', 'Choose', ['a', 'b'])
    try:
        controls.register_clarify('owned-session', 1, entry)
        assert controls.snapshot('owned-session', 1)
        assert clarify_gateway.wait_for_response(entry.clarify_id, timeout=.01) is None
        assert controls.snapshot('owned-session', 1) == ()
        assert controls.respond('owned-session', 1, entry.clarify_id, {'answer': 'a'}, kind='clarify')['status'] == 'already_resolved'
    finally:
        clarify_gateway.clear_session(entry.session_key)


def test_a_pruned_clarify_wakes_its_waiter():
    """A prompt dropped for a newer generation releases the agent thread instead of leaving
    it blocked forever behind an entry nobody can answer any more."""
    from gateway.session_events import SessionEvents
    from gateway.session_pending_controls import PendingControls
    from approval import clarify_gateway

    controls = PendingControls(SessionEvents())
    entry = clarify_gateway.register('owned-pruned-question', 'owned-pruned-route', 'Choose', ['a', 'b'])
    try:
        controls.register_clarify('owned-session', 1, entry)
        assert controls.snapshot('owned-session', 2) == ()
        assert clarify_gateway.wait_for_response(entry.clarify_id, timeout=5) == clarify_gateway.CANCELLED
    finally:
        clarify_gateway.clear_session(entry.session_key)


def test_an_answer_under_a_newer_generation_is_not_lost():
    """A viewer that reattached under a newer generation still answers the prompt it saw:
    the answer is matched to the prompt id, not discarded by generation pruning."""
    from gateway.session_events import SessionEvents
    from gateway.session_pending_controls import PendingControls
    from approval import clarify_gateway

    controls = PendingControls(SessionEvents())
    entry = clarify_gateway.register('owned-reattached-question', 'owned-reattached-route', 'Choose', ['a', 'b'])
    try:
        controls.register_clarify('owned-session', 1, entry)
        assert controls.respond('owned-session', 5, entry.clarify_id, {'answer': 'a'}, kind='clarify')['status'] == 'resolved'
        assert clarify_gateway.wait_for_response(entry.clarify_id, timeout=5) == 'a'
    finally:
        clarify_gateway.clear_session(entry.session_key)


class _ObservedEvent(threading.Event):
    """An entry's event that reports when a waiter actually blocks on it."""

    def __init__(self):
        super().__init__()
        self.waited = threading.Event()

    def wait(self, timeout=None):
        self.waited.set()
        return super().wait(timeout)


def _wait_in_thread(entry) -> tuple[threading.Thread, dict]:
    """Block the test's own waiter on *entry* and return once it is truly waiting."""
    from tests.waiting import wait_until
    from approval import clarify_gateway

    entry.event = _ObservedEvent()
    box = {}
    waiter = threading.Thread(
        target=lambda: box.update(r=clarify_gateway.wait_for_response(entry.clarify_id, timeout=30)), daemon=True)
    waiter.start()
    wait_until(lambda: entry.event.waited.is_set(), timeout=5, what="the clarify waiter to block")
    return waiter, box


@pytest.mark.asyncio
async def test_a_stop_settles_the_clarify_its_turn_waits_on(tmp_path, monkeypatch):
    """A Stop withdraws the question itself, not only the per-thread interrupt bit: the waiter
    has no deadline of its own, and a reused or not-yet-adopted agent may never carry the bit
    on the thread that waits."""
    from types import SimpleNamespace
    from tests.gateway.test_session_authority_cancel_settlement import _authority, ACTOR, REF
    from approval import clarify_gateway

    db, authority = _authority(tmp_path, monkeypatch)
    agent = SimpleNamespace(interrupt=lambda *a, **k: None)
    with db:
        authority.persistence.admissions.admit(epoch=authority.epoch, principal_id=ACTOR.subject,
                                               session_id='s', request_id='running', payload={'text': 'work'})
        row = authority.persistence.admissions.claim(epoch=authority.epoch, session_id='s')
        authority.adopted['s'] = (row.generation, agent)
        entry = clarify_gateway.register('stop-settles-question', authority.sessions['s'].route, 'Choose', ['a', 'b'])
        try:
            waiter, box = _wait_in_thread(entry)
            await authority.interrupt(ACTOR, REF, row.generation)
            waiter.join(5)
        finally:
            clarify_gateway.clear_session(entry.session_key)
    assert not waiter.is_alive()
    assert box.get('r') == clarify_gateway.CANCELLED


def test_a_slash_stop_settles_the_clarify_its_turn_waits_on():
    """The classic /stop, /new and eviction core settles the session's pending prompts too."""
    from tests.gateway.test_reaped_eviction_interrupts_run import _build_gateway, _RecordingAgent, KEY
    from approval import clarify_gateway

    events = []
    agent = _RecordingAgent(events, lambda: agent)
    gateway, _state = _build_gateway(agent, events)
    gateway._invalidate_session_run_generation = lambda key, reason=None: 1
    entry = clarify_gateway.register('slash-stop-question', KEY, 'Choose', ['a', 'b'])
    try:
        waiter, box = _wait_in_thread(entry)
        gateway._interrupt_running_turn(KEY, interrupt_reason='explicit stop requested', invalidation_reason='stop')
        waiter.join(5)
    finally:
        clarify_gateway.clear_session(entry.session_key)
    assert agent.interrupted
    assert not waiter.is_alive()
    assert box.get('r') == clarify_gateway.CANCELLED
