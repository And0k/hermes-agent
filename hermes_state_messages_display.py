"""Display-order projection for ``SessionMessagesMixin``: which rows a chat shows, and in what order.

Split out of ``hermes_state_messages.py`` when that file outgrew the code-health file cap: the
methods here answer one question — how a session's stored rows fold into the messages on screen —
and every one of them is reached through ``self``, so the mixin composition in the parent file is
the only wiring. The display constants live here too, because the SQL in this module is their
reader; the parent imports the two it still needs.
"""

from __future__ import annotations

import hashlib
from typing import Any, Optional

from agent.context_compressor import MODEL_ONLY_DISPLAY_METADATA_KEY, split_user_originated_turn
from hermes_state_common import _placeholders, _sql_json_extract
from hermes_state_compaction_display import later_tool_copy_ids, not_a_later_tool_copy_sql
from hermes_state_identity import _stable_tool_key, _uid_list

_DISPLAY_ACTIVE_CLAUSE = " AND (active = 1 OR compacted = 1)"
# Model-only rows (see MODEL_ONLY_DISPLAY_METADATA_KEY) never enter a display projection. Unqualified on
# purpose: inside a correlated subquery it binds to the innermost ``messages`` alias.
DISPLAY_VISIBLE_SQL = (
    f" AND COALESCE({_sql_json_extract('display_metadata', '$.' + MODEL_ONLY_DISPLAY_METADATA_KEY)}, 0) = 0")
# A display row is indexed only when both halves are set; the read path backfills before projecting, so
# the in-transaction delete fence must refuse (not project) any session this probe still matches.
_DISPLAY_INDEX_MISSING_SQL = ("SELECT 1 FROM messages WHERE session_id = ?" + _DISPLAY_ACTIVE_CLAUSE
                              + " AND (display_order IS NULL OR display_identity IS NULL) LIMIT 1")


class SessionMessageDisplayMixin:
    """The display projection half of ``SessionMessagesMixin`` (mixin order: before the session bases)."""


    def set_latest_matching_message_display_kind(self, session_id: str, *, role: str, content: str,
                                                 display_kind: str,
                                                 display_metadata: Optional[dict[str, Any]] = None) -> bool:
        """Stamp presentation metadata on this turn's freshly persisted row (newest active row by content,
        right after the serial turn flushed); the model still sees ``role``/``content`` unchanged, so
        producer provenance survives without classifying by content at render time."""
        from hermes_state_messages import _scrub_surrogates  # late: the parent imports this module
        if not session_id or not content or not display_kind:
            return False
        def _do(conn):
            row = conn.execute("SELECT id FROM messages WHERE session_id = ? AND role = ? "
                "AND content = ? AND active = 1 ORDER BY id DESC LIMIT 1",
                (session_id, role, self._encode_content(content))).fetchone()
            if row is None:
                return False
            conn.execute("UPDATE messages SET display_kind = ?, display_metadata = ? WHERE id = ?",
                (_scrub_surrogates(display_kind), self._encode_display_metadata(display_metadata), row[0]))
            return True
        return self._execute_write(_do)

    def deactivate_messages_by_display_kind(self, session_id: str, display_kind: str) -> int:
        """Deactivate every live row of one ``display_kind`` (idempotent; returns the affected row count).
        The durable counterpart to the in-memory strip a self-replacing pivot performs: the in-memory path
        drops the prior entry so N pivots leave one, but a durable append has no such step, so every switch
        left another active row and all of them replayed on resume. Rows are preserved (inactive), never
        deleted — the same contract as :meth:`deactivate_message`, keyed by class instead of by id.
        """
        from hermes_state_messages import _scrub_surrogates  # late: the parent imports this module
        if not session_id or not display_kind:
            return 0
        return self._write_rowcount(
            "UPDATE messages SET active = 0 WHERE session_id = ? AND display_kind = ? AND active = 1",
            (session_id, _scrub_surrogates(display_kind)))

    def _display_dedupe_key(self, row) -> tuple[Any, ...]:
        """Historical display identity, including normalized live content from user handoff carriers."""
        dedupe_content = row["content"]
        if row["role"] == "user":
            handoff, live_view = split_user_originated_turn({
                "role": "user", "content": self._decode_content(row["content"]),
                "display_kind": row["display_kind"],
                "display_metadata": self._decode_display_metadata(row["display_metadata"])})
            if handoff is not None and live_view is not None:
                dedupe_content = self._encode_content(live_view.get("content"))
        return _stable_tool_key(row) or (
            row["role"], dedupe_content, row["timestamp"], row["tool_call_id"], row["tool_calls"], row["tool_name"])

    def _is_model_only_row(self, row) -> bool:
        """Python twin of :data:`DISPLAY_VISIBLE_SQL`."""
        return bool((self._decode_display_metadata(row["display_metadata"]) or {}).get(MODEL_ONLY_DISPLAY_METADATA_KEY))

    @staticmethod
    def _display_identity(key: tuple[Any, ...]) -> bytes:
        """Fixed-width durable identity for indexed display-generation lookup."""
        return hashlib.sha256(repr(key).encode("utf-8", "surrogatepass")).digest()

    @staticmethod
    def _fold_summary_carrier(row, key: Any, first_by_uid: dict) -> Any:
        """The display identity both display reads give *row*, scanning rows in ``id`` order.

        A compaction carrier keeps its message's ``message_uid`` but not its content (the prior tail
        wrapped around the summary), so it is a copy of the first row with that uid: shown once."""
        uid = row["message_uid"]
        if not uid:
            return key
        if row["_compressed_summary"]:
            return first_by_uid.get(uid, key)
        first_by_uid.setdefault(uid, key)
        return key

    def _dedupe_display_generations(self, rows, *, drop_removed: bool = False):
        """Collapse compaction generations so each logical message appears once (the protected tail is copied
        into each generation: same role/content/timestamp, different ``active``/id); prefer the live row, then
        the newest. The ONE definition every display projection shares. *rows* must be ordered by ``id``.

        *drop_removed*: *rows* also hold the removed rows (``active=0, compacted=0``: rewound, or replaced by a
        newer copy) and ``compacted``. A message whose newest copy is removed is not shown, so a rewind in a
        compression child never brings back the parent's copy. Copies share the display key or ``message_uid``
        (a micro-compaction merge also stands for the rows it absorbed)."""
        seen: dict[tuple[Any, ...], Any] = {}
        first_id: dict[tuple[Any, ...], int] = {}
        uid_key: dict[Any, tuple[Any, ...]] = {}  # message_uid -> the display key of its first copy
        removed: dict[Any, bool] = {}  # copy identity -> its newest copy is removed (rows come in id order)
        identities: dict[tuple[Any, ...], list[Any]] = {}
        removed_ts: set[Any] = set()
        rows = rows if isinstance(rows, list) else list(rows)
        later_copies = later_tool_copy_ids(self, rows)  # a compacted tool result paints once, as its original
        if drop_removed:
            # Every display key carries the row's timestamp third, so a live row can share a removed row's identity
            # only at one of the removed rows' timestamps; hash just those (a sha256 per live row cost a warm
            # 30k-row resume ~0.17 s, RT-39). No removed row at all: nothing can hide a copy.
            removed_ts = {row["timestamp"] for row in rows if not row["active"] and not row["compacted"]}
            drop_removed = bool(removed_ts)
        for row in rows:
            copies, key = None, None
            if drop_removed:
                # A removed row is read without its body (``_removed_identity_rows``): its stored display identity.
                gone = not row["active"] and not row["compacted"]
                stored = row["display_identity"] if gone else None
                key = None if stored else self._display_dedupe_key(row)
                hashed = stored or (self._display_identity(key) if key is not None and (
                    gone or row["timestamp"] in removed_ts) else None)
                copies = [*((hashed,) if hashed else ()), *(
                    ("uid", uid) for uid in (row["message_uid"], *_uid_list(row["absorbed_message_uids"])) if uid)]
                removed.update(dict.fromkeys(copies, gone))
                if gone:
                    continue
            if self._is_model_only_row(row) or row["id"] in later_copies:
                continue
            key = key or self._display_dedupe_key(row)
            # Only the summary carrier folds by uid: other rewritten copies (a pruned tool stub) must keep
            # their archived original visible.
            key = self._fold_summary_carrier(row, key, uid_key)
            cur = seen.get(key)
            if cur is None or (row["active"], row["id"]) > (cur["active"], cur["id"]):
                seen[key] = row
                identities[key] = copies
            first_id[key] = min(first_id.get(key, row["id"]), row["id"])
        # Order by the logical message's FIRST row, not the chosen representative's: a protected-tail
        # copy in a newer generation has a higher id than messages emitted after the original.
        keys = sorted(seen, key=first_id.__getitem__)
        if drop_removed:
            keys = [key for key in keys if not any(removed[copy] for copy in identities[key])]
        return [seen[key] for key in keys]

    def _reconcile_display_orders(self, conn, session_id: str) -> None:
        """Re-fold split display generations by the recomputed display key.

        A compaction generation that computed the display identity differently (or cloned
        without inheriting it) leaves one logical message in two ``display_order`` groups,
        and ``GROUP BY display_order`` then projects it twice (#122167). Folding by the same
        recomputed key :meth:`_dedupe_display_generations` uses keeps every display projection
        on one definition of a logical message; the live copy wins its group via the read
        path's ``ORDER BY candidate.active DESC, candidate.id DESC``. Writes only on drift."""
        first_id: dict[bytes, int] = {}
        uid_identity: dict[str, bytes] = {}  # message_uid -> its first copy's identity (the carrier rule)
        last_id = 0
        while True:
            rows = conn.execute(
                "SELECT id, role, content, timestamp, tool_call_id, tool_calls, tool_name, "
                "display_kind, display_metadata, display_order, display_identity, message_uid, _compressed_summary "
                "FROM messages INDEXED BY idx_messages_session_id "
                "WHERE session_id = ? AND id > ? AND (active = 1 OR compacted = 1) "
                "ORDER BY id LIMIT 1000",
                (session_id, last_id))
            batch_start = last_id
            updates = []
            for row in rows:
                last_id = row["id"]
                identity = self._fold_summary_carrier(
                    row, self._display_identity(self._display_dedupe_key(row)), uid_identity)
                # A row already holding this identity keeps its stored slot (an in-place prune changes a
                # row's content, not its place); otherwise the slot is the identity's first row.
                kept = row["display_order"] if row["display_identity"] == identity else None
                order = first_id.setdefault(identity, last_id if kept is None else kept)
                if order != row["display_order"] or identity != row["display_identity"]:
                    updates.append((order, identity, last_id))
            rows.close()
            if last_id == batch_start:
                break
            conn.executemany(
                "UPDATE messages SET display_order = ?, display_identity = ? WHERE id = ?", updates)

    def _ensure_display_order(self, session_id: str) -> bool:
        """Backfill one legacy session once, preserving the pre-index display identity exactly."""
        with self._read_ctx() as conn:
            columns = set(self._message_column_names(conn))
        if not {"display_order", "display_identity"} <= columns:
            return False
        if self._read_one(_DISPLAY_INDEX_MISSING_SQL, (session_id,)) is None:
            return True
        if getattr(self, "read_only", False):
            return False

        def _do(conn):
            missing = conn.execute(_DISPLAY_INDEX_MISSING_SQL, (session_id,)).fetchone()
            if missing is None:
                return True
            self._reconcile_display_orders(conn, session_id)
            return True

        return bool(self._execute_write(_do))

    def _legacy_display_page(self, session_id: str, *, active_clause: str, limit: Optional[int], offset: int,
                             latest: bool) -> list[Any]:
        """Project a legacy read-only display page without retaining transcript payloads."""
        representatives: dict[bytes, tuple[int, int]] = {}
        with self._read_ctx() as conn:
            conn.execute("BEGIN")
            try:
                has_session_index = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
                    ("idx_messages_session_id",),
                ).fetchone() is not None
                index_hint = "INDEXED BY idx_messages_session_id" if has_session_index else "NOT INDEXED"
                rows = conn.execute(
                    "SELECT id, role, content, timestamp, tool_call_id, tool_calls, tool_name, active, "
                    f"display_kind, display_metadata FROM messages {index_hint} "
                    f"WHERE session_id = ?{active_clause} ORDER BY id ASC",
                    (session_id,))
                for row in rows:
                    if self._is_model_only_row(row):
                        continue
                    identity = self._display_identity(self._display_dedupe_key(row))
                    current = representatives.get(identity)
                    candidate = (row["active"], row["id"])
                    if current is None or candidate > current:
                        representatives[identity] = candidate
                rows.close()

                identities = list(representatives)
                identities = identities[::-1][offset:][:limit][::-1] if latest else identities[offset:][:limit]
                selected_ids = [representatives[identity][1] for identity in identities]
                selected = {}
                for start in range(0, len(selected_ids), 900):
                    chunk = selected_ids[start:start + 900]
                    selected.update({row["id"]: row for row in conn.execute(
                        f"SELECT * FROM messages WHERE session_id = ?{active_clause} "
                        f"AND id IN ({_placeholders(chunk)})",
                        (session_id, *chunk))})
                return [selected[row_id] for row_id in selected_ids if row_id in selected]
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")

    @staticmethod
    def _display_rows_from_conn(conn, session_id: str, *, limit: Optional[int] = None,
                                offset: int = 0, latest: bool = False):
        """One display-history projection for normal reads and transactional verification."""
        direction = "DESC" if latest else "ASC"
        return conn.execute(
            f"""WITH page AS (
                   SELECT display_order FROM messages
                   WHERE session_id = ? AND (active = 1 OR compacted = 1){DISPLAY_VISIBLE_SQL}{not_a_later_tool_copy_sql("messages")}
                   GROUP BY display_order ORDER BY display_order {direction}
                   LIMIT ? OFFSET ?
               )
               SELECT chosen.* FROM page
               JOIN messages AS chosen ON chosen.id = (
                   SELECT candidate.id FROM messages AS candidate
                   WHERE candidate.session_id = ?
                     AND candidate.display_order = page.display_order
                     AND (candidate.active = 1 OR candidate.compacted = 1){DISPLAY_VISIBLE_SQL}{not_a_later_tool_copy_sql("candidate")}
                   ORDER BY candidate.active DESC, candidate.id DESC LIMIT 1
               )
               ORDER BY page.display_order ASC""",
            (session_id, -1 if limit is None else limit, offset, session_id),
        ).fetchall()

    def _display_messages_from_conn(self, conn, session_id: str) -> Optional[list[dict[str, Any]]]:
        """Exact display snapshot on an already-held transaction; None means fail closed."""
        if conn.execute("SELECT 1 FROM sessions WHERE id = ? LIMIT 1", (session_id,)).fetchone() is None:
            return None
        if conn.execute(_DISPLAY_INDEX_MISSING_SQL, (session_id,)).fetchone():
            return None
        return [
            self._row_to_message_dict(row, warn_context="verified delete", summary_flag=True)
            for row in self._display_rows_from_conn(conn, session_id)
        ]

    def get_ancestor_display_prefix(self, session_id: str) -> list[dict[str, Any]]:
        """Ancestor-only display messages of a lineage (row ``session_id != tip``) that ``session.resume``
        prepends. Identified by row origin, not ``display[:len(display) - len(model)]``, so alternation
        repair cannot overcount."""
        session_ids = self._resume_lineage_ids(session_id)
        if len(session_ids) <= 1:
            return []
        rows = self._dedupe_display_generations(self._fetch_conversation_rows(
            session_ids, "", with_session_id=True, with_compacted=True), drop_removed=True)
        ancestor_ids = {int(row["id"]) for row in rows if row["session_id"] != session_id and row["id"] is not None}
        if not ancestor_ids:
            return []
        lineage = self._rows_to_conversation(
            rows, session_id=session_id, include_ancestors=True, repair_alternation=False, include_row_ids=True)
        return [{k: v for k, v in message.items() if k != "_row_id"}
            for message in lineage if message.get("_row_id") in ancestor_ids]
