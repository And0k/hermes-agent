"""Owner-side helpers of the session-attach handshake: proof, origin, metadata, socket URL."""

import hashlib
import hmac

import pytest

from hermes_cli import session_attach_runtime as rt


def test_proof_signs_the_callers_nonce_with_the_lease():
    proof = rt.attach_proof("lease-1", "sess-1", "nonce-1")

    expected = hmac.new(b"lease-1", b"hermes-session-attach:sess-1:nonce-1",
                        hashlib.sha256).hexdigest()
    assert proof == expected
    assert rt.proof_matches("lease-1", "sess-1", "nonce-1", proof)


@pytest.mark.parametrize("lease_id,session_id,nonce", [
    ("lease-2", "sess-1", "nonce-1"),   # another owner's lease
    ("lease-1", "sess-2", "nonce-1"),   # another chat's id
    ("lease-1", "sess-1", "nonce-2"),   # a replayed nonce from an earlier attempt
])
def test_proof_rejects_any_other_identity(lease_id, session_id, nonce):
    proof = rt.attach_proof("lease-1", "sess-1", "nonce-1")
    assert not rt.proof_matches(lease_id, session_id, nonce, proof)


@pytest.mark.parametrize("proof", ["", None, "0" * 64, "not-hex"])
def test_proof_rejects_a_missing_or_foreign_value(proof):
    assert not rt.proof_matches("lease-1", "sess-1", "nonce-1", proof)


@pytest.mark.parametrize("host,loopback", [
    ("127.0.0.1", True),
    ("127.1.2.3", True),
    ("::1", True),
    ("[::1]", True),
    ("localhost", True),
    ("192.168.100.141", False),
    ("10.0.0.1", False),
    ("", False),
    (None, False),
])
def test_peer_is_loopback(host, loopback):
    assert rt.peer_is_loopback(host) is loopback


def _bind(monkeypatch, host, port):
    from hermes_cli import web_server

    monkeypatch.delenv("HERMES_DASHBOARD_WS_HOST", raising=False)
    monkeypatch.setattr(web_server.app.state, "bound_host", host, raising=False)
    monkeypatch.setattr(web_server.app.state, "bound_port", port, raising=False)


def test_owner_runtime_url_is_the_loopback_origin(monkeypatch):
    _bind(monkeypatch, "127.0.0.1", 4321)
    assert rt.owner_runtime_url() == "http://127.0.0.1:4321"


def test_owner_runtime_url_rewrites_a_wildcard_bind_to_loopback(monkeypatch):
    _bind(monkeypatch, "0.0.0.0", 4321)
    assert rt.owner_runtime_url() == "http://127.0.0.1:4321"


def test_owner_runtime_url_brackets_ipv6(monkeypatch):
    _bind(monkeypatch, "::1", 4321)
    assert rt.owner_runtime_url() == "http://[::1]:4321"


def test_owner_runtime_url_prefers_the_ws_host_override(monkeypatch):
    _bind(monkeypatch, "0.0.0.0", 4321)
    monkeypatch.setenv("HERMES_DASHBOARD_WS_HOST", "127.0.0.2")
    assert rt.owner_runtime_url() == "http://127.0.0.2:4321"


@pytest.mark.parametrize("host,port", [("", 4321), ("127.0.0.1", None), ("127.0.0.1", 0)])
def test_owner_runtime_url_is_none_without_a_bound_listener(monkeypatch, host, port):
    _bind(monkeypatch, host, port)
    assert rt.owner_runtime_url() is None


def test_attach_websocket_url_carries_the_session_token_on_loopback(monkeypatch):
    from hermes_cli import web_server

    _bind(monkeypatch, "127.0.0.1", 4321)
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "t" * 64)

    assert rt.attach_websocket_url("sess-1") == f"ws://127.0.0.1:4321/api/ws?token={'t' * 64}"


def test_attach_websocket_url_mints_a_single_use_ticket_behind_the_gate(monkeypatch):
    from hermes_cli import web_server
    from hermes_cli.dashboard_auth.ws_tickets import consume_ticket

    _bind(monkeypatch, "127.0.0.1", 4321)
    monkeypatch.setattr(web_server.app.state, "auth_required", True, raising=False)
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "process-token-must-not-leak")

    url = rt.attach_websocket_url("sess-1")

    assert url.startswith("ws://127.0.0.1:4321/api/ws?ticket=")
    assert "process-token-must-not-leak" not in url
    ticket = url.split("ticket=", 1)[1]
    # The socket credential is scoped to the gateway socket and to this chat, and it is spent.
    info = consume_ticket(ticket)
    assert info["socket"] == "gateway"
    assert info["session_id"] == "sess-1"
    with pytest.raises(Exception):
        consume_ticket(ticket)


def test_attach_websocket_url_needs_a_session(monkeypatch):
    from hermes_cli import web_server

    _bind(monkeypatch, "127.0.0.1", 4321)
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "t" * 64)

    assert rt.attach_websocket_url("") is None


def test_lease_metadata_carries_identity_and_the_optional_attach_origin():
    assert rt.lease_metadata("live-1") == {"live_session_id": "live-1"}
    assert rt.lease_metadata("live-1", shared_runtime_url="  http://127.0.0.1:9  ") == {
        "live_session_id": "live-1", "shared_runtime_url": "http://127.0.0.1:9"}


def _claim_metadata(monkeypatch, tmp_path, *, origin, profile_home):
    """Metadata the TUI gateway's real claim writes for a chat in *profile_home*."""
    from hermes_cli import active_sessions
    from tui_gateway import session_lifecycle as lifecycle

    captured = {}

    def claim(**kwargs):
        captured.update(kwargs)
        return (None, None)

    monkeypatch.setattr(active_sessions, "try_acquire_active_session", claim)
    monkeypatch.setattr(lifecycle, "_load_cfg", dict, raising=False)
    monkeypatch.setattr(rt, "owner_runtime_url", lambda: origin)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path / "home")
    (tmp_path / "home").mkdir(exist_ok=True)
    lease, _ = lifecycle._claim_active_session_slot(
        "chat-1", live_session_id="live-1", surface="desktop", profile_home=profile_home)
    assert lease is None
    return captured["metadata"]


def test_a_lease_publishes_this_processes_attach_origin(monkeypatch, tmp_path):
    """The owner advertises itself, elsewhere the second client could never find the handshake."""
    metadata = _claim_metadata(monkeypatch, tmp_path, origin="http://127.0.0.1:4321",
                               profile_home=tmp_path / "home")

    assert metadata == {"live_session_id": "live-1", "shared_runtime_url": "http://127.0.0.1:4321"}


def test_a_lease_of_another_profile_home_publishes_no_origin(monkeypatch, tmp_path):
    """The endpoint answers for ITS home only, so advertising across homes would hand out a refusal."""
    metadata = _claim_metadata(monkeypatch, tmp_path, origin="http://127.0.0.1:4321",
                               profile_home=tmp_path / "elsewhere")

    assert metadata == {"live_session_id": "live-1"}


def test_an_unbound_process_publishes_no_origin(monkeypatch, tmp_path):
    """A runtime with no listener serves no handshake: keep today's refusal, not a dead URL."""
    metadata = _claim_metadata(monkeypatch, tmp_path, origin=None, profile_home=tmp_path / "home")

    assert metadata == {"live_session_id": "live-1"}
