"""One record per ACP turn, and the one line an abnormal end owes the thread.

``gateway_server.GatewayACPAgent.prompt`` already derives a turn's verdict from its terminal frame
(and used to throw it away). This module is the single writer for both halves of that fate: one JSON
line per admission in ``<hermes home>/logs/acp-turns.jsonl`` — readable without the editor — and,
for an end that carries no answer, exactly one ``turn failed at <local time>: <reason>`` message in
the thread. The adapter owns the editor connection and hands the post in as ``say``; this module
only decides what it says, records which carrier said it, and keeps the file the marker that a
resumed session reads so a dead turn is never announced twice.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# Under the profile's home, beside the gateway and error logs (root: never hardcode ``~/.hermes``).
RECORD_FILE = "acp-turns.jsonl"
# The carrier that posted a failure line. The warden's door (suite.35) adds a second value here
# once it lands; until then the adapter's own session-update path is the only carrier.
CARRIER_SESSION_UPDATE = "session_update"
# Ends that owe the thread nothing: a completed turn already answered, and a cancelled one is the
# owner's own Stop. Every other value (``failed``, ``rolled_back``, ``unknown``) speaks.
QUIET_OUTCOMES = frozenset({"completed", "end_turn", "cancelled"})
REASON_LIMIT = 200


def record_path(home) -> Path:
    return Path(home) / "logs" / RECORD_FILE


def _one_line(value, limit=REASON_LIMIT) -> str:
    text = " ".join(str(value).split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.") + " ..."


def turn_reason(outcome, terminal=None, exception=None) -> str:
    """The turn's own reason when it recorded one, else the failure that ended the wait, else the
    outcome. A turn whose transport died has no terminal frame at all, so its exception is the only
    account of what happened."""
    terminal = terminal or {}
    surface = terminal.get("error_surface")
    for candidate in (terminal.get("failure_reason"), terminal.get("error"),
                      surface.get("code") if isinstance(surface, dict) else None):
        if isinstance(candidate, str) and candidate.strip():
            return _one_line(candidate)
    if exception is not None and str(exception).strip():
        return _one_line(exception)
    return _one_line(outcome)


def turn_route(info, usage, terminal) -> str:
    """``provider:model`` the turn actually ran on, from what the adapter already holds: the failed
    turn's own error surface (its identity captured at classification time), else the turn's last
    usage frame, else the session's committed route."""
    surface = (terminal or {}).get("error_surface")
    surface = surface if isinstance(surface, dict) else {}
    model = str(surface.get("model") or (usage or {}).get("model") or (info or {}).get("model") or "").strip()
    provider = str(surface.get("provider") or (info or {}).get("provider") or "").strip()
    if not model or not provider or model.startswith(f"{provider}:"):
        return model or provider
    return f"{provider}:{model}"


def failure_line(outcome, answered, reason, finished_at) -> str | None:
    """The one line a non-normal end owes the thread, or None when the end speaks nothing: a normal
    end, the owner's Stop, or a turn that already produced a readable answer of its own."""
    if outcome in QUIET_OUTCOMES or answered:
        return None
    return f"turn failed at {finished_at:%Y-%m-%d %H:%M:%S}: {reason}"


def _read_known(path: Path) -> dict[str, str | None]:
    """``admission_id -> carrier`` for the turns already recorded; ``None`` for an end that spoke
    nothing. An unreadable or half-written line is skipped, never trusted."""
    known: dict[str, str | None] = {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        # Absent (the first turn), or unreadable: the in-process map then starts empty and the
        # next append recreates the file. A lost marker can repeat one line; it never hides a turn.
        logger.debug("No readable turn record at %s", path)
        return known
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            logger.debug("Skipping an unreadable line in %s", path)
            continue
        if isinstance(row, dict) and isinstance(row.get("admission_id"), str):
            known[row["admission_id"]] = row.get("announced_via")
    return known


def _append(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


class TurnRecorder:
    """The single writer of the fate record and of the thread's failure line.

    ``finish`` posts before it appends, so a process that dies in between leaves a duplicate in the
    thread on a resume rather than a record claiming a line the thread never got. Nothing here
    raises: a turn's answer must not be lost to its own bookkeeping.
    """

    def __init__(self, home):
        self._path = record_path(home)
        self._known: dict[str, str | None] | None = None

    async def _already_known(self) -> dict[str, str | None]:
        if self._known is None:
            self._known = await asyncio.to_thread(_read_known, self._path)
        return self._known

    async def finish(self, *, session_id, admission_id, started_at, outcome, reason,
                     answered=False, provider="", say=None, delivered_via=None) -> None:
        """Append the turn's record line, and post its failure line when the end owes one.

        ``delivered_via`` names the carrier the turn's answer travelled over — ``door`` (one message
        through the warden's door) or ``acp`` (the reply) — so "the answer is the message and not the
        reply" stays checkable after the thread scrolls away. A turn with no answer names neither.
        """
        known = await self._already_known()
        already_recorded = admission_id in known
        finished_at = datetime.now().astimezone()
        carrier, announce_error = None, None
        line = None if known.get(admission_id) else failure_line(outcome, answered, reason, finished_at)
        if line is not None:
            if say is None:
                announce_error = "no editor connection"
            else:
                try:
                    await say(line)
                    carrier = CARRIER_SESSION_UPDATE
                except Exception as exc:
                    # The editor is gone; the turn still owes its record, and a later resume may post.
                    announce_error = _one_line(exc)
                    logger.warning("ACP turn %s failure line not posted: %s", admission_id, exc, exc_info=True)
        if already_recorded:
            return
        known[admission_id] = carrier
        record = {
            "session_id": session_id, "admission_id": admission_id, "provider": provider,
            "started_at": started_at.isoformat(timespec="seconds"),
            "finished_at": finished_at.isoformat(timespec="seconds"),
            "outcome": outcome, "reason": reason, "announced_via": carrier,
        }
        if delivered_via:
            record["delivered_via"] = delivered_via
        if announce_error:
            record["announce_error"] = announce_error
        try:
            await asyncio.to_thread(_append, self._path, record)
        except OSError as exc:
            logger.warning("ACP turn record for %s not written to %s: %s", admission_id, self._path, exc)
