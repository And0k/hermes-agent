"""Collecting the worker scopes a killed run left behind.

``systemd-run --user --scope`` gives every background worker its own transient cgroup, and the
registry is the only index of which scope is whose: the unit name, its pid, and the home whose
``processes.json`` records it. Nothing else knows a scope exists — so a run that ends abnormally
leaves one nothing points at: either the record died with the run, or the record's process is gone
while a grandchild that left the session keeps the cgroup alive. One fixture ``gateway run`` lived
3 d 03 h inside ``hermes-worker-proc_0d4c1422c51a.scope`` after the pytest that had spawned it was
killed; its temp HOME and that tree stayed with it.

:func:`sweep_orphan_scopes` runs at the start of the process that can still find these — the
gateway, which owns the host between runs. It reads the user manager's worker units once (one
``systemctl --user list-units`` call, no per-unit fork) and stops only a unit no live record claims.
The record supplies the unit name and its pid; a scope whose record is gone is collected only when
no process inside it is claimed by a record of its own home. Two scopes carry the same name shape
and two temp homes look identical — the record is what separates them, never the resemblance.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from collections import namedtuple
from pathlib import Path
from typing import Optional

logger = logging.getLogger("tools.process_registry")

# ``tools.process_registry._build_systemd_scope_argv`` names every scoped worker this way; the
# glob is passed to systemctl so the manager filters, and the exact prefix is re-checked here — a
# kanban or cron worker scope (``hermes-worker-kanban-…``, ``hermes-worker-cron-…``) belongs to
# another subsystem and has no record in this home, so resemblance must never let it through.
UNIT_GLOB = "hermes-worker-proc_*.scope"
_UNIT_PREFIX = "hermes-worker-proc_"
_LIST_TIMEOUT_SECONDS = 15
# A member this young may belong to a scope whose record is still being written: the sweep leaves
# it for the next start rather than stopping a worker that is one write away from being claimed.
_SPAWN_GRACE_SECONDS = 60.0

# ``pid``/``start`` are what the record says about its process; ``label`` is what the log line
# calls it (a session id, never the command, whose text may carry credentials).
_Record = namedtuple("_Record", "pid start label")


def _listed_units() -> list[str]:
    """The worker scopes the user manager still lists — one call, no per-unit fork.

    ``--output=json`` answers the unit names in that one call (systemd >= 248). A manager that
    cannot answer — no user bus, an older systemd — leaves nothing to sweep this boot; the next
    start asks again, and guessing from a failure is how a foreign unit gets stopped.
    """
    import shutil

    binary = shutil.which("systemctl")
    if binary is None:
        return []
    try:
        result = subprocess.run(
            [binary, "--user", "list-units", UNIT_GLOB, "--all", "--no-legend", "--no-pager",
             "--quiet", "--output=json"],
            capture_output=True,
            timeout=_LIST_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("scope sweep: could not list worker units: %s", exc)
        return []
    if result.returncode != 0:
        logger.debug(
            "scope sweep: systemctl --user list-units exited %d: %s",
            result.returncode, (result.stderr or b"").decode("utf-8", "replace").strip())
        return []
    try:
        payload = json.loads((result.stdout or b"[]").decode("utf-8", "replace") or "[]")
    except ValueError:
        logger.debug("scope sweep: could not parse the unit list")
        return []
    units = []
    for item in payload if isinstance(payload, list) else []:
        name = str(item.get("unit") or "") if isinstance(item, dict) else ""
        if name.startswith(_UNIT_PREFIX) and name.endswith(".scope"):
            units.append(name)
    return units


def _records(registry) -> dict[str, _Record]:
    """unit -> the record that owns it, from the live session table and this home's checkpoint.

    The session table answers for what this process spawned; ``processes.json`` answers for what a
    predecessor did (and for the other interpreters on this home). The record carries the pid its
    scope was spawned for — an entry without one is not evidence that anything is dead.
    """
    from terminal_backends.process_registry import _checkpoint_path

    records: dict[str, _Record] = {}
    with registry._lock:
        sessions = [s for s in registry._running.values() if s.systemd_unit]
    for session in sessions:
        records[session.systemd_unit] = _Record(
            pid=session.pid, start=session.host_start_time, label=f"session {session.id}")
    try:
        entries = json.loads(_checkpoint_path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        entries = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        unit = entry.get("systemd_unit")
        if not unit or unit in records or entry.get("pid_scope", "host") != "host":
            continue
        records[unit] = _Record(
            pid=entry.get("pid"), start=entry.get("host_start_time"),
            label=f"record {entry.get('session_id') or '?'}")
    return records


def _scope_member_pids(unit: str, proc_root: str = "/proc") -> list[int]:
    """Pids inside *unit*'s cgroup, read from ``/proc/<pid>/cgroup`` — no fork, no systemctl.

    Exact suffix match on the cgroup path: a process a scope's worker itself started in a nested
    unit (a service, another scope) is not a member of this one and is never counted for it.
    """
    suffix = "/" + unit
    me = os.getpid()
    members: list[int] = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return members
    for entry in entries:
        if not entry.isdigit() or int(entry) == me:
            continue
        try:
            lines = Path(proc_root, entry, "cgroup").read_text(
                encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        if any(line.endswith(suffix) for line in lines):
            members.append(int(entry))
    return members


def _home_of_pid(pid: int, proc_root: str = "/proc") -> str:
    """``HERMES_HOME`` from *pid*'s environment, or "" when it cannot be read (another user's)."""
    try:
        raw = Path(proc_root, str(pid), "environ").read_bytes()
    except OSError:
        return ""
    for item in raw.split(b"\0"):
        key, _, value = item.partition(b"=")
        if key == b"HERMES_HOME":
            return value.decode("utf-8", "replace")
    return ""


def _claimant(pid: int, proc_root: str = "/proc") -> str:
    """The home whose ``processes.json`` records *pid* as a live job, or "" when none does.

    The process names the home it runs against, so the record is found where it was written —
    a killed run's own ``/var/tmp`` home dies with its file, and that absence is the evidence.
    """
    home = _home_of_pid(pid, proc_root)
    if not home:
        return ""
    try:
        entries = json.loads((Path(home) / "processes.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("pid") == pid:
            return home
    return ""


def _young_member(members: list[int], proc_root: str) -> Optional[int]:
    """A member that started within the spawn grace, whose record may still be landing.

    ``/proc/<pid>`` is stamped when the process is made, so its mtime is the process's own age.
    A scope's record is written just after ``systemd-run`` returns: a sweep landing between the two
    would find a live worker nothing records yet, and must wait for the next start instead of
    killing a job that is one write away from being claimed.
    """
    now = time.time()
    for pid in members:
        try:
            started = Path(proc_root, str(pid)).stat().st_mtime
        except OSError:
            continue
        if now - started < _SPAWN_GRACE_SECONDS:
            return pid
    return None


def _judge(registry, records: dict[str, _Record], unit: str,
           proc_root: str) -> tuple[bool, str, Optional[int]]:
    """``(leave, reason, pid)`` for one unit the manager still lists.

    *pid* is the process the decision is about: the record's own pid, else the cgroup's first
    member. Only a live record — its process still running, or a member claimed by a record of its
    own home — leaves the unit alone.
    """
    record = records.get(unit)
    members = _scope_member_pids(unit, proc_root)
    if record is None:
        young = _young_member(members, proc_root)
        if young is not None:
            return True, (f"pid {young} started {int(_SPAWN_GRACE_SECONDS)}s ago at most; "
                          "its record may still be landing"), young
        reason: str = "no registry record"
        pid: Optional[int] = members[0] if members else None
    elif not record.pid:
        return True, f"its {record.label} names no pid", None
    else:
        fate = registry._detached_host_fate(record.pid, record.start)
        reason = f"{record.label} pid {record.pid} is {fate}"
        pid = record.pid
        if fate == "running":
            return True, reason, pid
    for member in members:
        home = _claimant(member, proc_root)
        if home:
            return True, f"a record in {home} claims pid {member}; {reason}", pid
    return False, reason, pid


def sweep_orphan_scopes(registry, proc_root: str = "/proc") -> list[str]:
    """Stop every worker scope that no live record claims; return the units it stopped.

    Called once per gateway start. Each stop goes by unit name and writes one line carrying the pid
    and the reason, so a collected scope is visible in the log and a left one says why it stayed.
    """
    from terminal_backends.process_registry import _stop_systemd_unit

    units = _listed_units()
    if not units:
        return []
    records = _records(registry)
    stopped: list[str] = []
    for unit in units:
        leave, reason, pid = _judge(registry, records, unit, proc_root)
        if leave:
            # A unit this registry does not record yet another home claims is the interesting
            # leave: the same name shape as a stale one, a different record. Our own live
            # worker is the ordinary case and stays at DEBUG.
            log = logger.debug if unit in records else logger.info
            log("scope sweep: left %s — %s", unit, reason)
            continue
        if not _stop_systemd_unit(unit):
            logger.warning("scope sweep: could not stop %s — %s", unit, reason)
            continue
        stopped.append(unit)
        logger.info("scope sweep: collected %s — %s; pid %s",
                    unit, reason, pid if pid is not None else "unknown")
    return stopped
