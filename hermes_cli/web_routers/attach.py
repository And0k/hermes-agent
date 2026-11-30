"""``GET /api/session-attach``: let another Hermes client drive an already-open chat.

The attaching launcher has no credential yet -- it proves nothing by possessing the URL -- so the
lease in the shared registry is the identity: the caller names the session, the lease id and the
profile home it discovered, and this process answers only for a lease IT holds, in its own home,
from a loopback peer. The reply carries a single-use socket credential for that session, which is
exactly why an off-host caller is refused even though the path is on the no-auth allowlist.

The client half is ``hermes_cli/shared_session_attach.py``; the helpers are
``hermes_cli/session_attach_runtime.py``.
"""
from __future__ import annotations

import hmac
import logging
import os
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, Request

from hermes_cli.session_attach_runtime import (
    ATTACH_PATH,
    attach_proof,
    attach_websocket_url,
    peer_is_loopback,
)

_log = logging.getLogger("hermes_cli.web_server")
router = APIRouter()

PROTOCOL_VERSION = 1


def _owner_entry(session_id: str, profile_home: str) -> tuple[dict[str, Any], str]:
    """This process's live lease for *session_id*, or an HTTP refusal.

    Returns ``(entry, home)`` where *home* is this process's resolved profile home.
    """
    from hermes_cli.active_sessions import active_session_registry_snapshot
    from hermes_constants import get_hermes_home

    home = str(Path(get_hermes_home()).resolve())
    if str(profile_home).strip() and str(profile_home).strip() != home:
        raise HTTPException(status_code=403, detail="attach for another profile home")
    try:
        entries = active_session_registry_snapshot(strict=True)
    except Exception as exc:  # unreadable registry proves nothing about ownership
        _log.warning("session-attach: registry unavailable: %s", exc)
        raise HTTPException(status_code=503, detail="active-session registry unavailable") from exc
    for entry in entries:
        if str(entry.get("session_id") or "") != session_id:
            continue
        # Answer only for a chat THIS process owns: another live owner keeps its lease, and
        # handing out a socket credential for it would build the second writer the lease forbids.
        if entry.get("pid") != os.getpid():
            raise HTTPException(status_code=409, detail="session is owned by another process")
        return entry, home
    raise HTTPException(status_code=404, detail="no live lease for this session")


@router.get(ATTACH_PATH)
async def get_session_attach(
    request: Request,
    session_id: str = Query(""),
    lease_id: str = Query(""),
    profile_home: str = Query(""),
    nonce: str = Query(""),
):
    """Hand an attaching client this runtime's socket for *session_id*."""
    peer = request.client.host if request.client else ""
    if not peer_is_loopback(peer):
        raise HTTPException(status_code=403, detail="attach is served to loopback peers only")
    if not session_id.strip() and not lease_id.strip() and not profile_home.strip():
        # A bare GET asks what this endpoint is, and the dashboard's public-route contract answers
        # it here: a 200 that names the required parameters and carries nothing else. The handshake
        # itself still needs a session this process owns — the check below and the lease compare.
        return {"attach": "session attach handshake", "requires": ["session_id", "lease_id", "profile_home"]}
    if not session_id.strip() or not lease_id.strip() or not profile_home.strip():
        raise HTTPException(status_code=400, detail="session_id, lease_id and profile_home are required")

    entry, home = _owner_entry(session_id.strip(), profile_home)
    if not hmac.compare_digest(str(entry.get("lease_id") or ""), lease_id.strip()):
        raise HTTPException(status_code=403, detail="lease id does not match this session's owner")

    websocket_url = attach_websocket_url(session_id.strip())
    if websocket_url is None:
        raise HTTPException(status_code=503, detail="this runtime serves no attachable socket")

    reply: dict[str, Any] = {
        "ok": True,
        "protocolVersion": PROTOCOL_VERSION,
        "session_id": session_id.strip(),
        "lease_id": lease_id.strip(),
        "profile_home": home,
        "websocket_url": websocket_url,
    }
    # Signed proof over the caller's own fresh nonce: an echoing listener can only replay what it
    # was sent, and its HMAC does not verify (#120604).
    challenge = nonce.strip()
    if challenge:
        reply["nonce"] = challenge
        reply["attach_proof"] = attach_proof(lease_id.strip(), session_id.strip(), challenge)
    _log.info("session-attach: handing %s to peer %s", session_id.strip(), peer)
    return reply
