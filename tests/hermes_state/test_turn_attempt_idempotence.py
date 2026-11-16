"""One stored row per turn attempt, not per delivery.

A retried stream re-delivers the turn attempt's live dicts. They still carry the durable
``message_uid`` and ``timestamp`` the first insert stamped on them, but a wire hop (desktop,
gateway queue, a fresh agent process) strips every ``_``-prefixed field: ``_row_id``,
``DB_ROW_SNAPSHOT`` and the process-local ``RESTORED_FROM_STORE`` provenance marker.
The write boundary had no idempotence key, so the second delivery appended a second LIVE row -
byte-identical, same timestamp, same uid - which then replayed as history on every later turn.

The key is ``(session_id, role, message_uid)``: the uid is minted once per logical occurrence
at its first insert and preserved through every re-delivery, so a genuinely repeated message
(the same text sent twice on purpose) is a *new dict without a uid* and mints a fresh one.
"""

import json

import pytest

from agent.message_metadata import DB_ROW_SNAPSHOT
from hermes_state import SessionDB


@pytest.fixture()
def db(tmp_path):
    d = SessionDB(db_path=tmp_path / "state.db")
    d.create_session("attempt", source="cli")
    yield d
    d.close()


def _turn_attempt():
    """One turn attempt: a user row, an assistant tool call and its result."""
    return [
        {"role": "user", "content": "do the thing", "timestamp": 1000.0},
        {
            "role": "assistant",
            "content": "",
            "timestamp": 1000.5,
            "tool_calls": [{"id": "call_1", "name": "terminal", "arguments": "{}"}],
        },
        {"role": "tool", "content": "out", "tool_name": "terminal", "tool_call_id": "call_1", "timestamp": 1000.6},
    ]


def _redeliver(messages):
    """The dicts as a retry delivers them: identity and timestamp survive the wire, the
    underscore bookkeeping (row id, stored-row digest, provenance flag) does not."""
    return [{k: v for k, v in msg.items() if not k.startswith("_") and k != DB_ROW_SNAPSHOT} for msg in messages]


def test_redelivered_turn_attempt_is_stored_once(db):
    """A retried stream must not append the attempt a second time."""
    attempt = _turn_attempt()
    db.append_messages_batch("attempt", attempt)
    assert db.message_count("attempt") == 3

    db.append_messages_batch("attempt", _redeliver(attempt))

    rows = db.get_messages("attempt")
    assert len(rows) == 3, f"turn attempt stored twice: {[(r['role'], r['content']) for r in rows]}"
    assert [r["message_uid"] for r in rows] == [m["message_uid"] for m in attempt]


def test_single_append_redelivery_is_idempotent(db):
    """The gateway's row-at-a-time writer keeps the attempt id it was handed, so a redelivery is a no-op."""
    attempt = _turn_attempt()
    db.append_messages_batch("attempt", attempt)
    user = attempt[0]

    db.append_message(
        "attempt", role=user["role"], content=user["content"], timestamp=user["timestamp"],
        message_uid=user["message_uid"],
    )

    assert db.message_count("attempt") == 3


def test_same_uid_with_different_content_still_inserts(db):
    """The uid proves a re-delivery only together with role + content: an edited payload is a new message."""
    attempt = _turn_attempt()
    db.append_messages_batch("attempt", attempt)
    edited = _redeliver(attempt)[0]
    edited["content"] = "do the other thing"

    db.append_messages_batch("attempt", [edited])

    assert db.message_count("attempt") == 4


def test_repeated_user_message_sent_twice_is_kept_twice(db):
    """Genuine repetition is not deduplicated: the same text sent twice is two fresh dicts, so two uids."""
    first = {"role": "user", "content": "same question", "timestamp": 2000.0}
    second = {"role": "user", "content": "same question", "timestamp": 2001.0}
    db.append_messages_batch("attempt", [first, second])

    rows = db.get_messages("attempt")
    assert [r["content"] for r in rows] == ["same question", "same question"]
    assert first["message_uid"] != second["message_uid"]


def _duplicate_last_row(db, session_id="attempt", **overrides):
    """Write a byte-identical physical twin of the newest row, as the pre-fix delivery path did."""
    row = db.get_messages(session_id)[-1]
    twin = {
        "session_id": session_id, "role": row["role"], "content": row["content"],
        "timestamp": row["timestamp"], "tool_name": row.get("tool_name"),
        "tool_call_id": row.get("tool_call_id"), "active": 1, "compacted": 0,
        "tool_calls": json.dumps(row["tool_calls"]) if isinstance(row.get("tool_calls"), list) else row.get("tool_calls"),
        "message_uid": row["message_uid"], **overrides,
    }

    def _twin(conn):
        conn.execute(
            f"INSERT INTO messages ({', '.join(twin)}) VALUES ({', '.join('?' for _ in twin)})",
            tuple(twin.values()))

    db._execute_write(_twin)
    return twin


def test_duplicate_rows_dry_run_reports_without_writing(db):
    db.append_messages_batch("attempt", _turn_attempt())
    _duplicate_last_row(db)
    before = db.message_count("attempt")

    report = db.collapse_duplicate_turn_rows(session_id="attempt")

    assert report["dry_run"] is True
    assert report["rows_affected"] == 1
    assert db.message_count("attempt") == before


def test_duplicate_rows_apply_removes_only_the_twin(db):
    report = None
    attempt = _turn_attempt()
    db.append_messages_batch("attempt", attempt)
    survivor = _duplicate_last_row(db, active=0, compacted=0, message_uid="twin-uid")

    report = db.collapse_duplicate_turn_rows(session_id="attempt", dry_run=False)

    assert report["rows_affected"] == 1
    rows = db.get_messages("attempt")
    assert len(rows) == 3
    assert [r["message_uid"] for r in rows] == [m["message_uid"] for m in attempt]
    assert survivor["message_uid"] not in {r["message_uid"] for r in rows}


def test_repair_never_merges_rows_that_differ_in_content_role_or_timestamp(db):
    """The collapse key is the whole turn identity: any difference keeps both rows."""
    db.append_messages_batch("attempt", [
        {"role": "user", "content": "same text", "timestamp": 3000.0},
        {"role": "user", "content": "same text", "timestamp": 3000.5},
        {"role": "assistant", "content": "same text", "timestamp": 3000.0},
        {"role": "user", "content": "other text", "timestamp": 3000.0},
    ])
    db.append_messages_batch("attempt", [{"role": "tool", "content": "same output", "tool_name": "t",
                                          "tool_call_id": "call_a", "timestamp": 3001.0}])
    db.append_messages_batch("attempt", [{"role": "tool", "content": "same output", "tool_name": "t",
                                          "tool_call_id": "call_b", "timestamp": 3001.0}])

    report = db.collapse_duplicate_turn_rows(session_id="attempt", dry_run=False)

    assert report["rows_affected"] == 0
    assert db.message_count("attempt") == 6


def test_repair_never_touches_compaction_archived_generations(db):
    attempt = _turn_attempt()
    db.append_messages_batch("attempt", attempt)
    _duplicate_last_row(db, active=0, compacted=1)

    report = db.collapse_duplicate_turn_rows(session_id="attempt", dry_run=False)

    assert report["rows_affected"] == 0
    assert db.message_count("attempt") == 4

