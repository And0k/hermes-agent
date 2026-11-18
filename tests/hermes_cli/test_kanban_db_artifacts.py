"""Kanban artifacts: a declared file outlives the scratch workspace that produced it.

Split out of ``test_kanban_db`` when that file outgrew the code-health cap: these three cases
all follow one contract — completion and review-bound handoff copy a declared artifact into the
task's attachment directory before cleanup, and a rolled-back handoff leaves no copy behind.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_workspace as kbw


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB (same shape as test_kanban_db's)."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()


def test_complete_task_persists_scratch_artifacts_before_cleanup(kanban_home):
    """Completion artifacts from scratch workspaces survive workspace cleanup."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="render chart")
        task = kb.get_task(conn, t)
        ws = kbw.resolve_workspace(task)
        kbw.set_workspace_path(conn, t, ws)
        artifact = ws / "chart.png"
        artifact.write_bytes(b"png-bytes")

        assert kb.complete_task(
            conn,
            t,
            result="ok",
            metadata={"artifacts": [str(artifact)]},
        )

        completed = [e for e in kb.list_events(conn, t) if e.kind == "completed"][-1]
        persisted = Path(completed.payload["artifacts"][0])
        run = kb.latest_run(conn, t)

    assert not ws.exists(), "scratch workspace should still be cleaned up"
    assert persisted.exists(), "artifact copy should survive scratch cleanup"
    assert persisted.parent == kb.task_attachments_dir(t)
    assert persisted.name == "chart.png"
    assert persisted.read_bytes() == b"png-bytes"
    assert str(persisted) != str(artifact)
    assert run is not None
    assert run.metadata["artifacts"] == [str(persisted)]
    with kbc.connect() as conn:
        attachments = kb.list_attachments(conn, t)
    assert [(a.filename, a.stored_path) for a in attachments] == [
        ("chart.png", str(persisted.resolve()))
    ]


def test_review_bound_handoff_preserves_declared_artifacts(kanban_home):
    """A review-bound card's declared files must outlive the reviewer's
    completion — that completion is what cleans the scratch workspace up."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="review bound")
        task = kb.get_task(conn, t)
        ws = kbw.resolve_workspace(task)
        kbw.set_workspace_path(conn, t, ws)
        artifact = ws / "evidence.json"
        artifact.write_bytes(b'{"ok": true}')
        kb.claim_task(conn, t)
        run_id = kb.get_task(conn, t).current_run_id
        assert run_id is not None
        assert kb.request_review(
            conn, t, summary="ready for review",
            metadata={"artifacts": [str(artifact)]}, expected_run_id=run_id)
        handoff = [e for e in kb.list_events(conn, t) if e.kind == "review_requested"][-1]
        assert kb.complete_task(conn, t, summary="approved")
        attachments = kb.list_attachments(conn, t)
    persisted = Path(handoff.payload["artifacts"][0])
    assert not ws.exists(), "scratch workspace should still be cleaned up"
    assert persisted.exists(), "staged copy must survive scratch cleanup"
    assert persisted.parent == kb.task_attachments_dir(t)
    assert persisted.read_bytes() == b'{"ok": true}'
    assert [(a.filename, a.stored_path) for a in attachments] == [
        ("evidence.json", str(persisted.resolve()))
    ]


def test_request_review_rollback_discards_staged_copies(kanban_home):
    """A failure after staging rolls the txn back; the copied file must go
    too, or the retry stages ``evidence_1.json`` next to an orphan."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="review rollback")
        ws = kbw.resolve_workspace(kb.get_task(conn, t))
        kbw.set_workspace_path(conn, t, ws)
        artifact = ws / "evidence.json"
        artifact.write_bytes(b"{}")
        kb.claim_task(conn, t)
        run_id = kb.get_task(conn, t).current_run_id
        kwargs = dict(summary="ready", metadata={"artifacts": [str(artifact)]}, expected_run_id=run_id)

        def _boom(*_a, **_k):
            raise RuntimeError("run bookkeeping failed")

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(kb, "_end_or_synthesize_run", _boom)
            with pytest.raises(RuntimeError):
                kb.request_review(conn, t, **kwargs)
        attachment_dir = kb.task_attachments_dir(t)
        assert kb.get_task(conn, t).status == "running"
        assert not attachment_dir.exists() or not any(attachment_dir.iterdir())
        assert kb.request_review(conn, t, **kwargs)
        assert [a.filename for a in kb.list_attachments(conn, t)] == ["evidence.json"]
        assert sorted(p.name for p in attachment_dir.iterdir()) == ["evidence.json"]
