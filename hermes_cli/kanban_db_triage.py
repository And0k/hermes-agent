"""The triage column's exits: the ``release`` verb, and the refusals that name it.

``triage`` is where automation gives up — the block-loop breaker parks a card
there after repeated same-cause blocks. Every status verb used to refuse a triage
card, so the only exit was ``specify``, which rewrites the title and body with an
auxiliary model's prose and silently drops the trailing ``start-dir:`` /
``provider:`` / ``model:`` / ``autonomy:`` declaration the admission gate parses.
``release_triage_task`` moves the status and records why; nothing else changes.

The same table answers "which verb works from here", so a refusal names the exit
instead of stopping at what does not apply (``hermes kanban unblock`` used to
answer ``not blocked/scheduled?`` on a triage card and leave it there).
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any, Optional

from hermes_cli.kanban_db_connect import write_txn

# One verb per status a card can be stuck in, spelled as the operator runs it.
# ``ready`` is already in the pool and ``done``/``archived`` are terminal: a card
# in those needs no exit, so neither is listed.
_EXITS: dict[str, str] = {
    "triage": 'hermes kanban release {task_id} "<why the triage verdict was wrong>"',
    "blocked": "hermes kanban unblock {task_id}",
    "scheduled": "hermes kanban unblock {task_id}",
    "todo": "hermes kanban promote {task_id}",
    "review": "hermes kanban reopen-review {task_id}",
    "running": "hermes kanban request-review {task_id}",
}


def exit_hint(status: str, task_id: str) -> Optional[str]:
    """The verb that moves a card out of ``status``, phrased for a refusal to append."""
    verb = _EXITS.get(status)
    return f"move it with `{verb.format(task_id=task_id)}`" if verb else None


def dependency_block_refusal(task_id: str, status: str) -> str:
    """Why a ``dependency`` block cannot be recorded from ``status``, and what can.

    ``dependency`` means the parent link; with no incomplete parent there is
    nothing to wait on, so the block could never be resumed by
    ``recompute_ready``. A ``running`` card cannot even take the link
    (``link_tasks`` refuses a running child), so there the cause has to be
    recorded as it is rather than relabelled.
    """
    park = f'hermes kanban block {task_id} --kind needs_input "<what you need>"'
    if status == "running":
        return (
            f"cannot block {task_id} as 'dependency': no incomplete parent is linked, and a "
            f"running card cannot take a parent link. Record the cause instead — {park} — and, "
            f"if the card should still wait on an upstream, link it once the card is not running "
            f"(`hermes kanban link <parent_id> {task_id}`) before unblocking."
        )
    return (
        f"cannot block {task_id} as 'dependency': no incomplete parent is linked, so the wait "
        f"could never be satisfied. Link the upstream first — "
        f"`hermes kanban link <parent_id> {task_id}` — then block again, or record the cause "
        f"with {park}."
    )


def release_triage_task(
    conn: sqlite3.Connection, task_id: str, *, actor: Optional[str] = None,
    reason: Optional[str] = None,
) -> bool:
    """``triage`` -> ``ready`` (or ``todo`` while a parent is open); False otherwise.

    The title and body are left exactly as they are — the breaker's own event is
    the evidence of what happened, and this event is the record of who overrode
    it and why. ``block_kind``/``block_recurrences`` deliberately survive, as
    they do across ``unblock``: a release buys the card one run, and a block for
    the same cause parks it again (only ``complete`` clears the counter).
    """
    from hermes_cli.kanban_db import (
        _append_event,
        _landing_status_after_parents,
        _reclaim_dangling_run,
    )

    now = int(time.time())
    with write_txn(conn):
        new_status = _landing_status_after_parents(conn, task_id)
        _reclaim_dangling_run(
            conn, task_id, statuses=("triage",), now=now,
            note="invariant recovery on triage release",
        )
        cur = conn.execute(
            "UPDATE tasks SET status = ?, current_run_id = NULL "
            "WHERE id = ? AND status = 'triage'",
            (new_status, task_id),
        )
        if cur.rowcount != 1:
            return False
        _append_event(
            conn, task_id, "triage_released",
            {"actor": actor, "reason": reason, "status": new_status},
        )
    return True


def specify_triage_task(
    conn: sqlite3.Connection, task_id: str, *, title: Optional[str] = None,
    body: Optional[str] = None, assignee: Optional[str] = None, author: Optional[str] = None,
) -> bool:
    """Update title/body/assignee (when given) and move ``triage -> todo`` in one
    txn; False when not in triage. Lands in ``todo`` (not ``ready``) so parent
    gating still applies; the audit comment is written only when a field changed.
    """
    from hermes_cli.kanban_db import (
        _append_event,
        _canonical_assignee,
        _insert_comment,
        recompute_ready,
    )

    if title is not None and not title.strip():
        raise ValueError("title cannot be blank")
    assignee = _canonical_assignee(assignee)
    with write_txn(conn):
        existing = conn.execute(
            "SELECT title, body, assignee FROM tasks WHERE id = ? AND status = 'triage'",
            (task_id,),
        ).fetchone()
        if existing is None:
            return False
        sets: list[str] = ["status = 'todo'"]
        params: list[Any] = []
        changed_fields: list[str] = []
        if title is not None and title.strip() != (existing["title"] or ""):
            sets.append("title = ?")
            params.append(title.strip())
            changed_fields.append("title")
        if body is not None and (body or "") != (existing["body"] or ""):
            sets.append("body = ?")
            params.append(body)
            changed_fields.append("body")
        if assignee is not None and assignee != (existing["assignee"] or None):
            sets.append("assignee = ?")
            params.append(assignee)
            changed_fields.append("assignee")
        params.append(task_id)
        cur = conn.execute(
            f"UPDATE tasks SET {', '.join(sets)} "
            f"WHERE id = ? AND status = 'triage'", tuple(params),
        )
        if cur.rowcount != 1:
            return False
        if changed_fields and author and author.strip():
            # Not add_comment (own txn + 'commented' event); 'specified' below records it.
            _insert_comment(
                conn, task_id, author.strip(),
                "Specified — updated " + ", ".join(changed_fields) + " and promoted to todo.",
                int(time.time()),
            )
        _append_event(
            conn, task_id, "specified",
            {"changed_fields": changed_fields} if changed_fields else None,
        )
    # Own IMMEDIATE txn (outside the one above): a parent-free specified task
    # flips to 'ready' now instead of idling until the next tick.
    recompute_ready(conn)
    return True
