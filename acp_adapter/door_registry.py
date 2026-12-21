"""The adapter's half of the one pair neither store keeps: session -> thread.

T3 records its own provider-session uuid and the gateway answers a session's id, title and
prompts, but nothing joins the two. This process is the only one holding both ids
(``T3CODE_THREAD_ID`` in its environment and the session id it opened), so it reports the pair
to the door (``hermes-audit-warden mcp``, loopback HTTP) with one ``session_register`` call; the
door stores it and every reader asks the door (``default/t_12022101`` in the audit tree owns
that half).

The call is total: an absent, refused or slow door is a :class:`~acp_adapter.answer_door.DoorOutcome`
with ``delivered`` false, never an exception into the open. Nothing is written under the Hermes
home: a file beside the adapter would be a second book of the same fact, and the door is the one
place every other write already passes through.
"""
from __future__ import annotations

from acp_adapter.answer_door import DoorOutcome, door_call, door_settings

# The door's verb for the pair: a local verb, so it spends no prompt (warden.LOCAL_VERBS).
TOOL = "session_register"


def register(session_id, thread_id, settings=None) -> DoorOutcome:
    """Report one ``session -> thread`` pair to the door once. Never raises.

    ``settings`` is the profile's ``acp.answer_door`` (read here when omitted), so the
    registry's switch and its deadline are the answer door's own. No handshake: the warden's
    face answers a stateless ``tools/call`` (``door_call``). A pair the door already holds is
    accepted again and changes nothing: the door dedupes, the adapter does not.
    """
    session_id = str(session_id or "").strip()
    thread_id = str(thread_id or "").strip()
    if not session_id or not thread_id:
        return DoorOutcome(False, "none", "no session or thread id")
    settings = settings or door_settings()
    if not settings.register_sessions:
        return DoorOutcome(False, "none", "disabled")
    if not settings.url:
        return DoorOutcome(False, "none", "no door endpoint")
    return door_call(settings.url, TOOL, {"session_id": session_id, "thread_id": thread_id},
                     settings.timeout_s, handshake=False)
