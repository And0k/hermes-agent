"""Editor policy lives with execution; an ACP connection is only a viewer."""
from contextlib import contextmanager
from dataclasses import asdict
import logging
import uuid

from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)

# Why an edit prompt is refused instead of raised: a prompt that no surface can show holds the turn
# for the whole ``approvals.timeout`` (hours) while the thread shows nothing, and nobody can answer it.
_NO_VIEWER = ("no viewer can answer an edit prompt: this session has no attached client holding "
              "session:approve, or the turn is a delegated child whose approvals belong to its parent")


def validate_editor(source, editor):
    """The launch's editor policy, or a refusal that names the key it read (create path totality).

    An ACP connection is a viewer; the policy itself lives with execution. Every branch below refuses
    with its own field, so a rejected editor launch says which key was wrong instead of a bare code.
    """
    if editor is None:
        return
    if source != 'acp':
        raise AuthorityRefusal('invalid_params', field='editor',
                               detail=f'an editor policy is only accepted from an ACP launch, not {source}')
    if not isinstance(editor, dict):
        raise AuthorityRefusal('invalid_params', field='editor',
                               detail=f'must be a mapping, got {type(editor).__name__}')
    unknown = sorted(set(editor) - {'mcp_servers', 'edit_approval_policy'})
    if unknown:
        raise AuthorityRefusal('invalid_params', field=f'editor.{unknown[0]}',
                               detail='unknown editor key')
    if editor.get('edit_approval_policy', 'ask') != 'ask':
        raise AuthorityRefusal('invalid_params', field='editor.edit_approval_policy',
                               detail="must be 'ask': every edit is approved one at a time")
    if not isinstance(editor.get('mcp_servers', []), list):
        raise AuthorityRefusal('invalid_params', field='editor.mcp_servers',
                               detail=f'must be a list, got {type(editor.get("mcp_servers")).__name__}')
    from gateway.session_local_mcp import validate_servers
    validate_servers(editor.get('mcp_servers', []))


def request_editor_edit(proposal):
    from agent.delegation_context import is_delegated_child_process_context
    from tools import approval
    from tools.approval_context import (
        _get_approval_timeout, attached_approver, get_current_session_key, get_turn_authority,
        is_local_interactive_session,
    )
    from tools.approval_gateway_wait import _await_gateway_decision

    route = get_current_session_key()
    notify = approval._gateway_notify_cb(route)
    # A delegated child's approvals belong to the turn that dispatched it; its own session has no
    # viewer to ask, and a messaging session with no attached client cannot show a prompt either.
    if (notify is None or not is_local_interactive_session()
            or is_delegated_child_process_context()):
        logger.warning("edit approval for %s not requested: %s", proposal.path, _NO_VIEWER)
        return _NO_VIEWER
    owner = get_turn_authority()
    # Ask whenever a client that can answer is attached, whoever submitted the turn: a background
    # completion of a command run in this thread is the person's own work continuing, and they are
    # sitting in the session. Only an unattached session has nobody to ask.
    if owner is None or not attached_approver(owner):
        from gateway.approval_registry import describe
        logger.warning("edit approval for %s not requested: %s (%s)", proposal.path, _NO_VIEWER,
                       describe(owner[1]) if owner else "no turn authority")
        return _NO_VIEWER

    authority, session_id, generation = owner
    # Each diff is a one-use consent, never a command-pattern or session grant.
    data = {'command': f'Edit {proposal.path}', 'description': 'Approve proposed file change',
            'pattern_key': 'editor-' + uuid.uuid4().hex,
            'allow_session': False, 'allow_permanent': False, 'edit': asdict(proposal)}
    data['pattern_keys'] = [data['pattern_key']]

    def publish(entry_data):
        """Register the prompt on the session before notifying, so every attached viewer draws it
        (T3 as a ``session/request_permission`` card) and an answer routes back by request id."""
        try:
            authority.register_approval(session_id, generation, route, entry_data,
                                        timeout_s=float(_get_approval_timeout()))
            logger.info("edit approval published: path=%s session=%s request=%s",
                        proposal.path, route, entry_data.get('request_id'))
        except Exception:
            logger.warning("edit approval for %s could not be published to the session's viewers",
                           proposal.path, exc_info=True)
        notify(entry_data)

    decision = _await_gateway_decision(route, publish, data, surface='acp')
    approved = bool(decision.get('resolved') and decision.get('choice') == 'once')
    logger.info("edit approval settled: path=%s resolved=%s choice=%s approved=%s",
                proposal.path, decision.get('resolved'), decision.get('choice'), approved)
    return approved


def _policy_requester(policy):
    """The session's edit approval policy in front of the editor's consent (main's ACP modes): Accept
    Edits / Don't Ask let an edit run unasked; sensitive paths and everything else still ask."""
    from acp_adapter.edit_approval import should_auto_approve_edit
    if policy.edit_approval_policy == 'ask':
        return request_editor_edit

    def request(proposal):
        if should_auto_approve_edit(proposal, policy.edit_approval_policy, policy.cwd):
            return True
        return request_editor_edit(proposal)
    return request


@contextmanager
def editor_scope(policy):
    from acp_adapter.edit_approval import set_edit_approval_requester, reset_edit_approval_requester
    token = set_edit_approval_requester(_policy_requester(policy) if policy.source == 'acp' else None)
    try:
        yield
    finally:
        reset_edit_approval_requester(token)
