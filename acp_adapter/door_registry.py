"""The adapter's half of the one pair neither store keeps: session -> thread.

T3 records its own provider-session uuid and the gateway answers a session's id, title and
prompts, but nothing joins the two. This process is the only one holding both ids
(``T3CODE_THREAD_ID`` in its environment and the session id it opened), so it reports the pair
to the door (``hermes-audit-warden mcp``, loopback HTTP) with one ``session_register`` call; the
door stores it and every reader asks the door (``default/t_12022101`` in the audit tree owns
that half).

The call is total: an absent, refused or slow door is a :class:`Registered` value with ``ok``
false, never an exception into the open. Nothing is written under the Hermes home: a file
beside the adapter would be a second book of the same fact, and the door is the one place
every other write already passes through.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass

from acp_adapter.answer_door import door_answer, door_settings

# The door's verb for the pair: a local verb, so it spends no prompt (warden.LOCAL_VERBS).
TOOL = "session_register"


@dataclass(frozen=True)
class Registered:
    """What the door did with one pair: stored, or refused for a reason the caller may log."""

    ok: bool
    transport: str
    reason: str = ""


def register(session_id, thread_id, settings=None) -> Registered:
    """Report one ``session -> thread`` pair to the door once. Never raises.

    ``settings`` is the profile's ``acp.answer_door`` (read here when omitted), so the
    registry's switch and its deadline are the answer door's own. A pair the door already
    holds is accepted again and changes nothing: the door dedupes, the adapter does not.
    """
    session_id = str(session_id or "").strip()
    thread_id = str(thread_id or "").strip()
    if not session_id or not thread_id:
        return Registered(False, "none", "no session or thread id")
    settings = settings or door_settings()
    if not settings.register_sessions:
        return Registered(False, "none", "disabled")
    if not settings.url:
        return Registered(False, "none", "no door endpoint")
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": TOOL,
                          "arguments": {"session_id": session_id, "thread_id": thread_id}}}
    request = urllib.request.Request(
        settings.url, data=json.dumps(message).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"})
    try:
        with urllib.request.urlopen(request, timeout=settings.timeout_s) as response:
            body = response.read()
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return Registered(False, "http", _reason(exc))
    if not body.strip():
        return Registered(False, "http", "empty answer")
    try:
        answer = json.loads(body)
    except ValueError as exc:
        return Registered(False, "http", _reason(exc))
    outcome = door_answer("http", answer)
    return Registered(outcome.delivered, outcome.transport, outcome.reason)


def _reason(value, limit=200) -> str:
    """One bounded line of a failure: the raw text, never a translation of it."""
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit].rstrip(" ,;:.") + " ..."
