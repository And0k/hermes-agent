"""``GET /api/session-attach``: the owner answers, and only for a lease it holds.

The endpoint is on the no-auth allowlist (the attaching launcher has no credential yet), so every
fence it relies on is asserted here: loopback peer, this process as the lease owner, the exact
lease id, this profile home, and the nonce proof the client verifies.
"""

import os

import pytest
from fastapi.testclient import TestClient

from hermes_cli import web_server
from hermes_cli.active_sessions import try_acquire_active_session
from hermes_cli.session_attach_runtime import ATTACH_PATH, proof_matches

SESSION_ID = "attach-session-1"


@pytest.fixture
def owner(tmp_path, monkeypatch):
    """A lease held by THIS process, with the app bound to a fake loopback listener."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: home)
    monkeypatch.setattr("hermes_cli.active_sessions.get_hermes_home", lambda: home)
    lease, error = try_acquire_active_session(
        session_id=SESSION_ID, surface="desktop", config={}, registry_home=home,
        metadata={"live_session_id": SESSION_ID, "shared_runtime_url": "http://127.0.0.1:4321"},
    )
    assert error is None, error
    # ``monkeypatch.setitem`` on the state mapping: starlette's ``State.__delattr__`` raises on a
    # key that was never there, so ``setattr(..., raising=False)`` cannot be undone at teardown.
    monkeypatch.setitem(web_server.app.state._state, "bound_host", "127.0.0.1")
    monkeypatch.setitem(web_server.app.state._state, "bound_port", 4321)
    monkeypatch.setitem(web_server.app.state._state, "auth_required", False)
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "t" * 64)
    try:
        yield {"lease": lease, "home": str(home.resolve())}
    finally:
        lease.release()


def _client(*, loopback=True):
    """A client dialing the bound origin: the app refuses any other Host header, as a real one would."""
    return TestClient(web_server.app, base_url="http://127.0.0.1:4321",
                      client=("127.0.0.1", 51234) if loopback else ("192.168.100.9", 40000))


def _query(owner, **overrides):
    values = {"session_id": SESSION_ID, "lease_id": owner["lease"].lease_id,
              "profile_home": owner["home"], "nonce": "nonce-123"}
    values.update(overrides)
    return values


def test_owner_answers_with_its_socket_and_a_proof(owner):
    response = _client().get(ATTACH_PATH, params=_query(owner))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["session_id"] == SESSION_ID
    assert body["lease_id"] == owner["lease"].lease_id
    assert body["profile_home"] == owner["home"]
    assert body["websocket_url"] == f"ws://127.0.0.1:4321/api/ws?token={'t' * 64}"
    assert proof_matches(owner["lease"].lease_id, SESSION_ID, "nonce-123", body["attach_proof"])


def test_a_different_nonce_gets_a_different_proof(owner):
    first = _client().get(ATTACH_PATH, params=_query(owner, nonce="a")).json()
    second = _client().get(ATTACH_PATH, params=_query(owner, nonce="b")).json()

    assert first["attach_proof"] != second["attach_proof"]
    assert not proof_matches(owner["lease"].lease_id, SESSION_ID, "b", first["attach_proof"])


def test_off_host_peer_is_refused(owner):
    response = _client(loopback=False).get(ATTACH_PATH, params=_query(owner))

    assert response.status_code == 403
    assert "loopback" in response.json()["detail"]


def test_another_lease_id_for_the_same_chat_is_refused(owner):
    response = _client().get(ATTACH_PATH, params=_query(owner, lease_id="f" * 32))

    assert response.status_code == 403


def test_unknown_session_is_refused(owner):
    response = _client().get(ATTACH_PATH, params=_query(owner, session_id="no-such-chat"))

    assert response.status_code == 404


def test_another_profile_home_is_refused(owner):
    response = _client().get(ATTACH_PATH, params=_query(owner, profile_home="/tmp/elsewhere"))

    assert response.status_code == 403


@pytest.mark.parametrize("missing", ["session_id", "lease_id", "profile_home"])
def test_incomplete_request_is_refused(owner, missing):
    response = _client().get(ATTACH_PATH, params=_query(owner, **{missing: ""}))

    assert response.status_code == 400


def test_a_lease_owned_by_another_process_is_not_answered(owner, monkeypatch):
    """The endpoint never mints a credential for a chat the other process owns."""
    from hermes_cli import active_sessions

    real = active_sessions.active_session_registry_snapshot

    def another_process(*args, **kwargs):
        return [{**entry, "pid": os.getpid() + 1} for entry in real(*args, **kwargs)]

    monkeypatch.setattr(active_sessions, "active_session_registry_snapshot", another_process)
    response = _client().get(ATTACH_PATH, params=_query(owner))

    assert response.status_code == 409


def test_reply_stays_reachable_for_an_unbound_runtime(owner, monkeypatch):
    monkeypatch.setattr(web_server.app.state, "bound_port", 0, raising=False)

    response = _client().get(ATTACH_PATH, params=_query(owner))

    assert response.status_code == 503
