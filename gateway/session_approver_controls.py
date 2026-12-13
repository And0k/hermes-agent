"""``approval.approver.attach`` / ``.touch`` / ``.detach`` for one session.

The record itself lives in ``gateway.approval_registry`` (the serving profile's own
home); this module is the authority-side door to it. The principal is the caller's
authenticated subject, never a parameter, so a client can only register itself, and
``authorize`` with ``session:approve`` -- the capability ``approval.respond`` needs --
keeps anyone who could not answer a card from claiming to be able to.
"""
import asyncio
from functools import partial

from gateway.session_busy_controls import authorize
from persistence.core.errors import AuthorityRefusal


def handlers(connection):
    return {'approval.approver.attach': partial(attach, connection),
            'approval.approver.touch': partial(touch, connection),
            'approval.approver.detach': partial(detach, connection)}


def _session_params(ref, params, fields):
    """The session this frame names, refusing a malformed one before any lookup."""
    if set(params) - fields or not isinstance(ref.session_id, str) or not ref.session_id:
        raise AuthorityRefusal('invalid_params')


def _lease(lease_s):
    if isinstance(lease_s, bool) or not isinstance(lease_s, (int, float)) or lease_s <= 0:
        raise AuthorityRefusal('invalid_params')
    return lease_s


def _result(registration, session_id, profile, registered):
    return {'registered': registered, 'session_id': session_id, 'profile': profile,
            'principal': registration.principal if registration else None,
            'lease_s': registration.lease_s if registration else None,
            'expires_at': registration.expires_at if registration else None}


async def _authorized(connection, ref, params, fields):
    authority = connection.authority
    _session_params(ref, params, fields)
    if ref.session_id not in authority.sessions:
        raise AuthorityRefusal('not_found')
    authorize(connection, ref, params, 'session:approve')


async def attach(connection, ref, params):
    from gateway import approval_registry
    await _authorized(connection, ref, params, {'session_id', 'profile', 'lease_s'})
    lease_s = _lease(params.get('lease_s'))
    # Writing the profile's shared table is a file rewrite under an flock, not loop work.
    found = await asyncio.to_thread(approval_registry.register, ref.session_id,
                                   connection.actor.subject, lease_s)
    return _result(found, ref.session_id, found.profile, True)


async def touch(connection, ref, params):
    from gateway import approval_registry
    await _authorized(connection, ref, params, {'session_id', 'profile', 'lease_s'})
    lease_s = params.get('lease_s')
    if lease_s is not None:
        _lease(lease_s)
    principal = connection.actor.subject
    found = await asyncio.to_thread(approval_registry.touch, ref.session_id, principal, lease_s)
    return _result(found, ref.session_id, approval_registry.current_profile(), found is not None)


async def detach(connection, ref, params):
    from gateway import approval_registry
    await _authorized(connection, ref, params, {'session_id', 'profile'})
    principal = connection.actor.subject
    removed = await asyncio.to_thread(approval_registry.withdraw, ref.session_id, principal)
    return {'registered': removed, 'session_id': ref.session_id,
            'profile': approval_registry.current_profile(), 'principal': principal}
