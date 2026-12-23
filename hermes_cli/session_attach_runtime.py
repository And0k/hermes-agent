"""Owner side of the session-attach handshake: advertise the runtime, answer the attach.

A chat is owned by ONE runtime. A second Hermes client does not become a second writer -- it
attaches to the owner's own socket instead; the client half lives in
``hermes_cli/shared_session_attach.py``. For that to work, the owner needs two things:

* ``metadata.shared_runtime_url`` on its active-session lease -- the loopback ``http://host:port``
  origin this process serves (``owner_runtime_url``; published by
  ``tui_gateway.session_lifecycle._claim_active_session_slot``);
* ``GET /api/session-attach`` answered by this process (``hermes_cli/web_routers/attach.py``).

The reply proves the answering runtime with an HMAC over the caller's fresh nonce, keyed by the
lease id the caller asked about, so a listener that merely echoes the query it was sent cannot
complete a handshake (#120604).
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
from typing import Any, Optional

ATTACH_PATH = "/api/session-attach"
#: Prefix of the signed message; part of the wire contract with the client half.
PROOF_LABEL = "hermes-session-attach"

# A wildcard bind is not dialable; the in-host client always reaches the listener on loopback.
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::"})


def attach_proof(lease_id: str, session_id: str, nonce: str) -> str:
    """HMAC-SHA256 the owner signs over the caller's nonce, keyed by the lease id."""
    message = f"{PROOF_LABEL}:{session_id}:{nonce}".encode()
    return hmac.new(str(lease_id).encode(), message, hashlib.sha256).hexdigest()


def proof_matches(lease_id: str, session_id: str, nonce: str, proof: str) -> bool:
    """Constant-time check of a reply's ``attach_proof``."""
    if not isinstance(proof, str) or not proof:
        return False
    return hmac.compare_digest(attach_proof(lease_id, session_id, nonce), proof)


def peer_is_loopback(host: Optional[str]) -> bool:
    """True when *host* is a loopback address: the only peer the attach handshake serves.

    The lease registry is same-user state, and a non-loopback caller proves nothing about
    owning this machine's chat, so an off-host request is refused however it is dressed up.
    """
    text = str(host or "").strip().strip("[]")
    if not text:
        return False
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return text.lower() == "localhost"


def _netloc(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host and not host.startswith("[") else f"{host}:{port}"


def owner_runtime_url() -> Optional[str]:
    """``http://host:port`` this process serves, or None when it is not a bound server.

    Only loopback-dialable origins: the advertised URL is written into the shared registry, so it
    must never name a wildcard bind (the in-host client dials 127.0.0.1 for one) or another host.
    """
    from hermes_cli.web_server import app

    explicit = os.environ.get("HERMES_DASHBOARD_WS_HOST", "").strip()
    bound = str(getattr(app.state, "bound_host", "") or "").strip()
    port = getattr(app.state, "bound_port", None)
    host = explicit or bound
    if not host or not isinstance(port, int) or port <= 0:
        return None
    if host in _WILDCARD_HOSTS:
        host = "127.0.0.1"
    return f"http://{_netloc(host, port)}"


def attach_websocket_url(session_id: str) -> Optional[str]:
    """``ws://.../api/ws?<credential>`` a client dials to drive THIS process's chat.

    Loopback mode hands out the process session token (the same one a spawned TUI child gets);
    gated mode mints a single-use 30-second ticket for this session instead, so the reply never
    carries the process-lifetime internal credential.
    """
    origin = owner_runtime_url()
    if origin is None or not str(session_id or "").strip():
        return None
    from hermes_cli.web_server import _SESSION_TOKEN, app
    from hermes_cli import web_session_sockets

    netloc = origin.split("://", 1)[1]
    if getattr(app.state, "auth_required", False):
        from hermes_cli.dashboard_auth.ws_tickets import INTERNAL_PROVIDER, INTERNAL_USER_ID, mint_ticket

        ticket = mint_ticket(user_id=INTERNAL_USER_ID, provider=INTERNAL_PROVIDER,
                            issuer="session-attach",
                            extra={"socket": web_session_sockets.GATEWAY_SOCKET,
                                   "session_id": session_id})
        return f"ws://{netloc}/api/ws?ticket={ticket}"
    if not _SESSION_TOKEN:
        return None
    return f"ws://{netloc}/api/ws?token={_SESSION_TOKEN}"


def lease_metadata(live_session_id: str, *, shared_runtime_url: Optional[str] = None) -> dict[str, Any]:
    """Lease metadata for a claim: writer identity, plus the attach origin when one exists.

    ``live_session_id`` is half of ``active_sessions._is_same_writer`` (re-entrancy), so it is
    always present. ``shared_runtime_url`` is an optimisation-free advertisement: a lease without
    it keeps today's behaviour -- the second client is refused, never attached.
    """
    metadata: dict[str, Any] = {"live_session_id": str(live_session_id)}
    # The authority marker says this host re-checks the canonical ledger every turn
    # (``_canonical_ledger_refusal``), so the session authority may adopt a legacy Bot Chat it holds
    # (gateway/session_local_migration) instead of refusing every delivery while the pane stays open.
    from hermes_cli.active_sessions import AUTHORITY_LEASE_KEY
    metadata[AUTHORITY_LEASE_KEY] = 1
    url = str(shared_runtime_url or "").strip()
    if url:
        metadata["shared_runtime_url"] = url
    return metadata
