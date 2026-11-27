"""The triage column has a first-class exit that leaves the card's text alone.

Regression for the block-loop breaker parking a card in ``triage`` — a status no
verb could leave: ``unblock``, ``promote``, ``block`` and ``reopen-review`` all
refused, and the only exit, ``specify``, rewrote the title and body with an aux
model's prose (dropping the trailing ``start-dir:``/``provider:``/``model:``/
``autonomy:`` declaration the admission gate reads). ``release`` moves the
status, records why, and keeps the title and body byte-identical; every refusal
above names the verb that works from the card's status.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from hermes_cli import kanban as kanban_cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

# The card body measured on the host: prose, an authoritative table, and the
# declaration the admission gate parses.
DIRECTIVE_BODY = (
    "Acceptance: pull the network and check every reaction\n"
    "\n"
    "| expected | measured |\n"
    "|---|---|\n"
    "| up | up |\n"
    "\n"
    "start-dir: /home/andrey/Work/hermes/hermes-agent\n"
    "provider: hermes_acp\n"
    "model: opencode-go:deepseek-v4.1-flash\n"
    "autonomy: review\n"
)


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _triage_card(conn, *, title="acceptance: pull the network", body: str | None = DIRECTIVE_BODY, parents=()):
    return kb.create_task(conn, title=title, body=body, triage=True, parents=parents)


# ---------------------------------------------------------------------------
# release_triage_task — status moves, nothing else does
# ---------------------------------------------------------------------------


def test_release_keeps_the_title_and_body_byte_for_byte(kanban_home: Path) -> None:
    with kbc.connect_closing() as conn:
        tid = _triage_card(conn)
        assert kb.release_triage_task(
            conn, tid, actor="owner", reason="the breaker verdict was spurious",
        ) is True
        task = kb.get_task(conn, tid)
        assert (task.status, task.title, task.body) == ("ready", "acceptance: pull the network", DIRECTIVE_BODY)
        released = [e for e in kb.list_events(conn, tid) if e.kind == "triage_released"][-1].payload
        assert released["reason"] == "the breaker verdict was spurious"
        assert released["actor"] == "owner"
        assert released["status"] == "ready"


def test_release_behind_an_open_parent_lands_in_todo(kanban_home: Path) -> None:
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="upstream", assignee="worker")
        tid = _triage_card(conn, parents=[parent])
        assert kb.release_triage_task(conn, tid, actor="owner") is True
        assert kb.get_task(conn, tid).status == "todo"


def test_release_refuses_a_card_that_is_not_in_triage(kanban_home: Path) -> None:
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="plain")
        assert kb.get_task(conn, tid).status == "ready"
        assert kb.release_triage_task(conn, tid, actor="owner") is False
        assert kb.get_task(conn, tid).status == "ready"
        assert not [e for e in kb.list_events(conn, tid) if e.kind == "triage_released"]


def test_release_keeps_the_loop_memory_that_put_the_card_in_triage(kanban_home: Path) -> None:
    # The counter is what parked it; a release buys one run, and a same-cause
    # re-block parks it again (the reset is `complete`'s alone, as for unblock).
    with kbc.connect_closing() as conn:
        tid = _triage_card(conn, title="loop", body=None)
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET block_kind = 'needs_input', block_recurrences = ? WHERE id = ?",
                (kb.BLOCK_RECURRENCE_LIMIT, tid),
            )
        assert kb.release_triage_task(conn, tid, actor="owner") is True
        task = kb.get_task(conn, tid)
        assert (task.block_kind, task.block_recurrences) == ("needs_input", kb.BLOCK_RECURRENCE_LIMIT)


# ---------------------------------------------------------------------------
# `hermes kanban release`
# ---------------------------------------------------------------------------


def test_cli_release_moves_the_card_and_records_the_reason(
    kanban_home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    with kbc.connect_closing() as conn:
        tid = _triage_card(conn)
    assert kanban_cli._cmd_release(argparse.Namespace(task_ids=[tid], reason="spurious verdict")) == 0
    out = capsys.readouterr().out
    assert "Released" in out and "ready" in out
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "ready"
        assert [c.body for c in kb.list_comments(conn, tid)] == ["RELEASED: spurious verdict"]
    # `hermes kanban show` prints the same title and the same body.
    assert kanban_cli._cmd_show(argparse.Namespace(task_id=tid)) == 0
    shown = capsys.readouterr().out
    assert "acceptance: pull the network" in shown
    assert DIRECTIVE_BODY.rstrip("\n").splitlines()[-1] in shown


def test_cli_release_refusal_names_the_status_and_the_working_verb(
    kanban_home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="plain")
    assert kanban_cli._cmd_release(argparse.Namespace(task_ids=[tid], reason=None)) == 1
    err = capsys.readouterr().err
    assert tid in err and repr("ready") in err


# ---------------------------------------------------------------------------
# Refusals from `triage` name the verb that works
# ---------------------------------------------------------------------------


def test_every_refusal_from_triage_names_release(
    kanban_home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    with kbc.connect_closing() as conn:
        tid = _triage_card(conn, body=None)

    assert kanban_cli._cmd_unblock(argparse.Namespace(task_ids=[tid], reason=None)) == 1
    assert kanban_cli._cmd_reopen_review(argparse.Namespace(task_ids=[tid], reason=None)) == 1
    assert kanban_cli._cmd_promote(
        argparse.Namespace(task_id=tid, ids=None, reason=None, dry_run=False, json=False),
    ) == 1
    assert kanban_cli._cmd_block(
        argparse.Namespace(task_id=tid, ids=None, reason=["why"], kind=None),
    ) == 1

    errs = capsys.readouterr().err.splitlines()
    assert len(errs) == 4
    for line in errs:
        assert "triage" in line, line
        assert f"hermes kanban release {tid}" in line, line
