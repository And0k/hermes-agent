"""Approver registrations: a door that stays registered counts as an approver.

An edit approval is published only when a surface can answer it
(``tools.approval_context.attached_approver``): normally an attached subscriber
holding ``session:approve``. A control client such as the warden's door attaches
only while one of its calls runs, so between calls no subscriber is attached and
the edit is refused with ``no viewer can answer an edit prompt`` although the
door exists and can answer.

So an approver is a live registration, not a connection. A principal registers
for one session with a lease, and the registration counts as an approver until
the lease passes. A registration is ``(profile, session, principal, expires)``:
the table lives in the serving profile's own home, so one profile's door never
approves another profile's session, and each record names the profile it was
written under.

The lease withdraws the right to ASK; it never settles a prompt. A card still
waits for the person, and nothing here resolves by time: an expired record is
simply no approver, and the refusal comes back as it was.

Reads never write. An expired record is dropped from what a read answers, and
from the table by the next write; the drop is not an audit event. Only a
registration, a refresh and a withdrawal are, one JSON line each in
``logs/approvers.log`` naming the principal and the lease.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# Beside the table, not on it: a lock on the file that ``os.replace`` swaps out
# would be held on an inode that has stopped being the table (warden_grants).
LOCK_SUFFIX = ".lock"
TABLE_NAME = "approvers.json"
AUDIT_NAME = "approvers.log"

_audit_lock = threading.Lock()


@dataclass(frozen=True)
class Registration:
    """One approver registration as it was recorded: who, for which session, until when."""

    profile: str
    session_id: str
    principal: str
    lease_s: float
    expires_at: float


def _home() -> Path:
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home())


def registry_path() -> Path:
    """The table of the serving profile, resolved at call time (never a module constant)."""
    return _home() / TABLE_NAME


def current_profile() -> str:
    """The serving profile's name, as its own records are written under."""
    return _profile_name(registry_path().parent)


def _profile_name(home: Path) -> str:
    """The profile a record was written under: its name, or ``default`` for a home that has none."""
    from hermes_constants import profile_name_for_home
    return profile_name_for_home(home) or "default"


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lease(lease_s) -> float:
    """A positive lease, or a ValueError: a lease is what the caller chose, never a default here."""
    if isinstance(lease_s, bool) or not isinstance(lease_s, (int, float)) or lease_s <= 0:
        raise ValueError(f"a lease is a positive number of seconds, got {lease_s!r}")
    return float(lease_s)


def _read(path: Path) -> dict:
    """The table as stored; a missing or unreadable file is the empty table (no approver)."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.debug("approver table %s unreadable: %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _table_for_write(path: Path) -> dict:
    """The table as it is on disk, refusing a file that exists and does not parse.

    :func:`_read` answers the empty table for a corrupt file, which is right for
    a reader with no approver and wrong for a writer about to replace the whole
    file: an entry written over it would drop every registration nobody
    re-created. A missing or empty file is the empty table.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def _registration(session_id: str, principal: str, record, profile: str) -> Registration | None:
    """One stored record as a Registration, or None for a record that cannot be read."""
    if not isinstance(record, dict):
        return None
    expires_at = record.get("expires_at")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return None
    lease_s = record.get("lease_s")
    return Registration(profile=str(record.get("profile") or profile), session_id=session_id,
                        principal=principal, lease_s=lease_s if isinstance(lease_s, (int, float)) else 0.0,
                        expires_at=float(expires_at))


def state(session_id: str, *, now: float | None = None) -> dict:
    """``{'live': (...), 'expired': (...)}`` for one session in the serving profile.

    A read: nothing is rewritten and no audit line is written for an expired
    record, which is simply not an approver any more.
    """
    now = time.time() if now is None else now
    path = registry_path()
    profile = _profile_name(path.parent)
    by_principal = _read(path).get(session_id)
    live, expired = [], []
    for principal, record in (by_principal.items() if isinstance(by_principal, dict) else ()):
        found = _registration(session_id, principal, record, profile)
        if found is not None:
            (live if found.expires_at > now else expired).append(found)
    return {"live": tuple(live), "expired": tuple(expired)}


def alive(session_id: str, *, now: float | None = None) -> bool:
    """True while some principal's registration for *session_id* is inside its lease."""
    return bool(session_id and state(session_id, now=now)["live"])


def describe(session_id: str, *, now: float | None = None) -> str:
    """One clause naming the registry's state, for the refusal that says nobody can answer."""
    found = state(session_id, now=now)
    if found["live"]:
        return f"approver registry: {len(found['live'])} live registration(s)"
    if found["expired"]:
        return (f"approver registry: no live registration ({len(found['expired'])} expired, "
                f"last at {_iso(max(r.expires_at for r in found['expired']))})")
    return "approver registry: no registration"


def _audit(event: str, registration: Registration, home: Path) -> None:
    """One JSON line per registration, refresh and withdrawal. Never raises: a broken
    audit log must not cost the approver its registration."""
    entry = {"ts": datetime.now(UTC).isoformat(), "event": event,
             "profile": registration.profile, "session": registration.session_id,
             "principal": registration.principal, "lease_s": registration.lease_s,
             "expires_at": _iso(registration.expires_at)}
    try:
        path = home / "logs" / AUDIT_NAME
        from hermes_constants import mkdir_under_hermes_home
        mkdir_under_hermes_home(path.parent)
        line = (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")
        with _audit_lock, open(path, "ab") as fh:
            fh.write(line)
    except (OSError, ValueError) as exc:  # health: allow BLE001 -- the registration is the service, the audit line is only its record
        logger.warning("approver audit line for %s could not be written: %s", event, exc)


def _update(mutate):
    """Read-modify-write of the whole table under an flock beside it.

    ``mutate(table)`` edits the table in place and returns ``[(event, Registration)]``
    to audit once the new table is committed. The same discipline as
    ``warden_grants.save``: the file holds records this process did not write, so
    it is replaced through a temporary beside it in one ``os.replace`` and a
    writer that lost the race never drops an entry.
    """
    import fcntl  # POSIX-only: imported where the lock is taken, never at module level

    target = registry_path()
    home = target.parent
    from hermes_constants import mkdir_under_hermes_home
    mkdir_under_hermes_home(home)
    with open(str(target) + LOCK_SUFFIX, "a", encoding="utf-8") as lock:  # windows-footgun: ok -- an empty lock file, never read
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            table = _table_for_write(target)
            events = mutate(table)
            temp = f"{target}.tmp.{os.getpid()}"
            with open(temp, "w", encoding="utf-8") as fh:
                json.dump(table, fh, indent=1, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(temp, 0o600)  # a registration is authority to answer: the owner reads it
            except OSError:
                pass
            os.replace(temp, target)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    for event, registration in events:
        _audit(event, registration, home)
    return events


def register(session_id: str, principal: str, lease_s, *, now: float | None = None) -> Registration:
    """Record *principal* as an approver of *session_id* for *lease_s* seconds.

    One record per (profile, session, principal): registering again replaces the
    older record rather than adding a second one.
    """
    lease = _lease(lease_s)
    if not session_id or not principal:
        raise ValueError("a registration needs a session and a principal")
    profile = _profile_name(registry_path().parent)
    now = time.time() if now is None else now
    registration = Registration(profile, session_id, principal, lease, now + lease)

    def mutate(table):
        by_principal = table.get(session_id)
        if not isinstance(by_principal, dict):
            by_principal = table[session_id] = {}
        by_principal[principal] = {"profile": profile, "lease_s": lease,
                                   "expires_at": registration.expires_at}
        return [("registered", registration)]
    _update(mutate)
    return registration


def touch(session_id: str, principal: str, lease_s=None, *, now: float | None = None) -> Registration | None:
    """Extend a live registration; None when there is none to extend.

    A refresh never revives: a record past its lease is dropped from the table
    (with no audit line, as any read would drop it) and the caller attaches
    again. ``lease_s`` defaults to the lease the registration was made with.
    """
    now = time.time() if now is None else now
    profile = _profile_name(registry_path().parent)
    outcome = {}

    def mutate(table):
        by_principal = table.get(session_id)
        found = _registration(session_id, principal, by_principal.get(principal)
                              if isinstance(by_principal, dict) else None, profile)
        outcome["registration"] = None
        if found is None or found.expires_at <= now:
            if isinstance(by_principal, dict) and principal in by_principal:
                by_principal.pop(principal)
                if not by_principal:
                    table.pop(session_id)
            return []
        lease = _lease(lease_s if lease_s is not None else found.lease_s)
        refreshed = Registration(found.profile, session_id, principal, lease, now + lease)
        by_principal[principal] = {"profile": refreshed.profile, "lease_s": lease,
                                   "expires_at": refreshed.expires_at}
        outcome["registration"] = refreshed
        return [("refreshed", refreshed)]
    _update(mutate)
    return outcome["registration"]


def withdraw(session_id: str, principal: str, *, now: float | None = None) -> bool:
    """Drop *principal*'s registration for *session_id*; True when one was removed."""
    now = time.time() if now is None else now
    profile = _profile_name(registry_path().parent)
    outcome = {"removed": False}

    def mutate(table):
        by_principal = table.get(session_id)
        found = _registration(session_id, principal, by_principal.get(principal)
                              if isinstance(by_principal, dict) else None, profile)
        if found is None:
            return []
        by_principal.pop(principal)
        if not by_principal:
            table.pop(session_id)
        outcome["removed"] = True
        # A withdrawal of an already expired record is the drop, not an event: the
        # line says only what was still standing.
        return [("withdrawn", found)] if found.expires_at > now else []
    _update(mutate)
    return outcome["removed"]


def refresh_for_call(session_id: str, principal: str, *, now: float | None = None) -> Registration | None:
    """Keep a registration alive because its principal called again.

    Every call the principal makes refreshes it, but extending a lease that has
    more than half of itself left is pure churn on a file shared by every
    process of the profile: the table is rewritten at most once per half lease,
    and a live registration still has at least half a lease after the last call.
    """
    if not session_id or not principal:
        return None
    now = time.time() if now is None else now
    found = next((r for r in state(session_id, now=now)["live"] if r.principal == principal), None)
    if found is None or found.expires_at - now > found.lease_s / 2:
        return found
    return touch(session_id, principal, now=now)
