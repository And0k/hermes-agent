"""A registered door counts as an approver, so an edit is asked instead of refused.

The incident this pins: an edit approval published on a session whose only approver was
the warden's door, which attaches per call. Between calls no subscriber held
``session:approve``, so ``attached_approver`` said nobody could answer and
``request_editor_edit`` returned the visible refusal without publishing anything. A live
registration must make the same call ask, and an expired one must fall back to exactly
the old refusal.
"""
from types import SimpleNamespace

import pytest

from gateway import approval_registry
from gateway.session_authority import LiveSession, SessionAuthority
from gateway.session_controls import AuthorityConnection
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle
from tools.approval_context import attached_approver, set_turn_authority


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """The registry lives in the serving profile's home: one per test, never the real one."""
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))


def _authority(db):
    """An authority serving session 's' with no subscriber attached to it."""
    epoch = db.runtime.begin_epoch(instance_id='current')
    authority = SessionAuthority(SimpleNamespace(_draining=False), profile_id='owned',
                                 instance_id='current', persistence=db, epoch=epoch)
    authority.sessions['s'] = LiveSession(None, 'route')
    return authority


def test_a_registration_is_an_approver_and_an_expired_one_is_not(tmp_path):
    with storage_handle(tmp_path) as db:
        seed_session(db, 's', 'test')
        set_turn_authority((_authority(db), 's', 7))
        try:
            assert attached_approver() is False, 'no subscriber and no registration: nobody can answer'
            approval_registry.register('s', 'user:door', 60)
            assert attached_approver() is True, 'the door is registered: the edit may be asked'
            expiry = approval_registry.state('s')['live'][0].expires_at
            # Past the lease the registration is no approver, and nothing was settled by time.
            assert approval_registry.alive('s', now=expiry + 1) is False
            assert not approval_registry.state('s', now=expiry + 1)['live']
        finally:
            set_turn_authority(None)


def test_registration_is_per_session(tmp_path):
    with storage_handle(tmp_path) as db:
        seed_session(db, 's', 'test')
        set_turn_authority((_authority(db), 's', 7))
        try:
            approval_registry.register('another-session', 'user:door', 60)
            assert attached_approver() is False, "another session's door says nothing about this one"
        finally:
            set_turn_authority(None)


@pytest.mark.asyncio
async def test_the_owner_attaches_only_itself_and_only_for_a_session_it_can_see(tmp_path):
    with storage_handle(tmp_path) as db:
        seed_session(db, 's', 'test')
        viewer = AuthorityConnection(_authority(db), object(), {'user_id': 'owner'})
        try:
            attached = await viewer.dispatch({'id': 1, 'method': 'approval.approver.attach',
                                              'params': {'session_id': 's', 'lease_s': 30}})
            assert attached['result']['registered'] is True, attached
            # The principal is the authenticated identity the connection acts as, written by
            # the server; the frame cannot name anyone else.
            principal = attached['result']['principal']
            assert principal == viewer.actor.subject, attached
            forged = await viewer.dispatch({'id': 2, 'method': 'approval.approver.attach',
                                            'params': {'session_id': 's', 'lease_s': 30,
                                                       'principal': 'user:other'}})
            assert forged['error']['data']['reason'] == 'invalid_params', forged
            no_lease = await viewer.dispatch({'id': 3, 'method': 'approval.approver.attach',
                                              'params': {'session_id': 's', 'lease_s': 0}})
            assert no_lease['error']['data']['reason'] == 'invalid_params', no_lease
            missing = await viewer.dispatch({'id': 4, 'method': 'approval.approver.attach',
                                             'params': {'session_id': 'absent', 'lease_s': 30}})
            assert missing['error']['data']['reason'] == 'not_found', missing
            touched = await viewer.dispatch({'id': 5, 'method': 'approval.approver.touch',
                                             'params': {'session_id': 's'}})
            assert touched['result']['registered'] is True, touched
            detached = await viewer.dispatch({'id': 6, 'method': 'approval.approver.detach',
                                              'params': {'session_id': 's'}})
            assert detached['result']['registered'] is True, detached
            assert approval_registry.alive('s') is False
        finally:
            await viewer.close()


@pytest.mark.asyncio
async def test_a_refresh_never_revives_an_expired_registration(tmp_path):
    with storage_handle(tmp_path) as db:
        seed_session(db, 's', 'test')
        viewer = AuthorityConnection(_authority(db), object(), {'user_id': 'owner'})
        try:
            attached = await viewer.dispatch({'id': 1, 'method': 'approval.approver.attach',
                                              'params': {'session_id': 's', 'lease_s': 30}})
            principal = attached['result']['principal']
            # Take the lease away, as the clock would, then ask for a refresh.
            assert approval_registry.withdraw('s', principal, now=0) is True
            expired = await viewer.dispatch({'id': 2, 'method': 'approval.approver.touch',
                                             'params': {'session_id': 's'}})
            assert expired['result']['registered'] is False, expired
            assert approval_registry.alive('s') is False
        finally:
            await viewer.close()
