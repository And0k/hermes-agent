"""A turn refused while the session runtime was preparing it names its own cause.

``gateway/session_policy.policy_scope`` can refuse a turn before the agent exists: the editor MCP
server of the session never answered its handshake (``acp_mcp_discovery_failed``), storage could
not be read (``storage_unavailable``), another execution still borrows the session
(``session_busy``). ``refused_turn_result`` used to answer only for the workspace and
launch-credential refusals and re-raise the rest, so the result reached ``agent/error_surface``
without a ``failure_reason`` and came out as ``layer: provider, code: unknown``: the failure read
as the model's refusal, and the audit watching the thread blocked the card for a dead provider
(``default/t_11281020``, both turns of it, 2026-11-29).
"""
import pytest

from persistence.core.errors import AuthorityRefusal as RuntimeStoreError


def _refusal(reason, field=None, detail=None):
    kwargs = {}
    if field is not None:
        kwargs['field'] = field
    if detail is not None:
        kwargs['detail'] = detail
    return RuntimeStoreError(reason, **kwargs)


@pytest.fixture
def refused(monkeypatch):
    """``refused_turn_result`` for an exception, with the i18n catalog read from the repository."""
    from gateway.session_policy import refused_turn_result
    return refused_turn_result


def test_an_editor_mcp_refusal_keeps_its_code_and_its_server(refused):
    exc = _refusal('acp_mcp_discovery_failed', 'editor.mcp_servers',
                   "editor server(s) 't3-code' did not connect")
    result = refused(None, exc)
    assert result is not None, 'the refusal was re-raised instead of answered'
    assert result['failed'] is True and result['completed'] is False
    assert result['failure_reason'] == 'acp_mcp_discovery_failed'
    assert result['failure_retryable'] is True, 'a connect miss is worth another turn'
    assert 't3-code' in result['error'] and 'acp_mcp_discovery_failed' in result['error']
    assert 't3-code' in result['final_response'], 'the cause must reach the reader, not the log alone'


def test_the_refusal_completes_on_the_gateway_layer_not_the_providers(refused):
    result = refused(None, _refusal('acp_mcp_discovery_failed', 'editor.mcp_servers',
                                    "editor server(s) 't3-code' did not connect"))
    surface = result['error_surface']
    assert (surface['layer'], surface['code']) == ('gateway', 'acp_mcp_discovery_failed')
    assert surface['retryable'] is True


@pytest.mark.parametrize('reason', ['storage_unavailable', 'session_busy'])
def test_every_store_refusal_lands_on_the_gateway_layer(refused, reason):
    from agent.error_surface import build_error_surface_from_result
    result = refused(None, _refusal(reason))
    assert result['failure_reason'] == reason
    assert result['error_surface'] == build_error_surface_from_result(result)
    assert result['error_surface']['layer'] == 'gateway'


def test_a_refusal_with_no_reason_still_raises(refused):
    """The contract for a nameless refusal stays: the caller re-raises what it cannot answer."""

    class Reasonless(Exception):
        reason = None

    assert refused(None, Reasonless()) is None


def test_the_two_repeatable_refusals_keep_their_own_copy(refused):
    from types import SimpleNamespace

    policy = SimpleNamespace(cwd='/nonexistent/work')
    gone = refused(policy, _refusal('workspace_unavailable', 'cwd', '/nonexistent/work'))
    assert gone['failure_reason'] == 'workspace_unavailable' and gone['failure_retryable'] is False
    assert '/nonexistent/work' in gone['final_response']
