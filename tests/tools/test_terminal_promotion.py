"""A foreground command that outlives the wait it was given hands itself to the background.

Left on the configured default (``terminal.timeout``, 180 s) a foreground call used to be killed
at the deadline — exit 124, partial output, a hint. The caller expressed no bound there (it passed
no ``timeout``), so the live process now joins the same registry a message-interrupted call uses:
not killed, tracked, its result names kill / wait / interval, and one notice per interval reaches
the owner until it exits. An explicit ``timeout`` IS a bound and is still killed at it.

The notices ride the completion notice's own delivery path (the completion queue -> gateway
notification), at the interval the command's wait set — the door carries them to the person; this
side only raises one per interval and stops raising them when the process ends.
"""

import json
import os
import subprocess
import time
from unittest.mock import patch

import pytest

from terminal_backends.process_registry import process_registry
from tools.process_registry_notifications import format_process_notification
from tools.terminal_tool import _plan_execution, terminal_tool
from tools.terminal_tool_background import foreground_deadline_handler
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("linux")


def _env_config(tmp_path, timeout):
    """A minimal ``_get_env_config()``-shaped dict for the local backend."""
    return {
        "env_type": "local",
        "timeout": timeout,
        "cwd": str(tmp_path),
        "host_cwd": None,
        "modal_mode": "auto",
        "docker_image": "",
        "modal_image": "",
        "daytona_image": "",
    }


def _run(command, tmp_path, *, timeout=None, task_id="handoff-test"):
    with patch("tools.terminal_tool._get_env_config",
               return_value=_env_config(tmp_path, timeout=1 if timeout is None else timeout)), \
         patch("tools.terminal_tool._start_cleanup_thread"):
        return json.loads(terminal_tool(command, task_id=task_id, timeout=timeout))


@pytest.mark.live_system_guard_bypass
def test_default_wait_hands_the_live_command_to_the_registry(tmp_path, monkeypatch):
    """A command with no ``timeout`` is tracked at the default deadline, not killed.

    Real signal delivery: the registry SIGTERMs the shell first, so its ``sleep`` child is
    reparented before the registry reaps it from the descendant snapshot, and the conftest
    guard's parent-chain walk can no longer see it under the test PID.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    result = _run("echo started; sleep 60", tmp_path)
    session_id = result.get("session_id")
    try:
        assert result["status"] == "handed_off_to_background", result
        assert result["exit_code"] is None and "started" in result["output"]
        # The process was handed over alive, in the registry the interrupt path adopts into.
        assert os.path.exists(f"/proc/{result['pid']}")
        assert process_registry.poll(session_id)["status"] == "running"
        session = process_registry.get(session_id)
        assert session is not None
        assert session.notify_on_complete is True
        # The wait it was given (1 s here, floored to the notice minimum) is the notice interval.
        assert result["interval"] == session.heartbeat_seconds
        assert result["interval"] >= 1
    finally:
        if session_id:
            process_registry.kill_process(session_id)


def test_the_handoff_names_kill_wait_and_the_interval(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    result = _run("sleep 60", tmp_path)
    session_id = result.get("session_id")
    try:
        note = result["note"]
        assert f"process_manage(action='kill', session_id='{session_id}')" in note
        assert f"process_manage(action='wait', session_id='{session_id}')" in note
        assert f"every {result['interval']}s" in note
        assert "sleep 60" in note and "do NOT re-run" in note
    finally:
        if session_id:
            process_registry.kill_process(session_id)


def test_an_explicit_timeout_is_still_killed_and_reported(tmp_path, monkeypatch):
    """A bounded wait keeps today's semantics: killed at the bound, reported as timed out."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    result = _run("sleep 60", tmp_path, timeout=1)
    assert result["exit_code"] == 124, result
    assert "status" not in result or result["status"] != "handed_off_to_background"
    assert "session_id" not in result
    assert "timed out" in (result.get("output", "") + (result.get("error") or "")).lower()


def test_only_an_implicit_timeout_enables_the_handoff(tmp_path):
    """The threshold is the wait itself: no bound given -> handoff; a bound given -> kill."""
    with patch("tools.terminal_tool._get_env_config",
               return_value=_env_config(tmp_path, timeout=180)):
        implicit = _plan_execution("bash var/test.sh", task_id=None, timeout=None,
                                   background=False, _host_local=False)
        explicit = _plan_execution("pytest -q", task_id=None, timeout=300,
                                   background=False, _host_local=False)
        background = _plan_execution("pytest -q", task_id=None, timeout=None,
                                     background=True, _host_local=False)
    assert implicit.implicit_timeout is True and implicit.effective_timeout == 180
    assert explicit.implicit_timeout is False and explicit.effective_timeout == 300
    assert background.implicit_timeout is False


def test_a_trailing_amp_call_never_reaches_the_handoff(tmp_path):
    """A lone trailing `&` is already diverted to a background spawn, so no default wait elapses."""
    with patch("tools.terminal_tool._get_env_config",
               return_value=_env_config(tmp_path, timeout=180)):
        plan = _plan_execution("sleep 5 &", task_id=None, timeout=None,
                               background=False, _host_local=False)
    assert plan.auto_background_command is not None
    assert plan.implicit_timeout is False


def test_a_sandbox_backend_keeps_the_kill(tmp_path):
    """No host Popen to adopt in a sandbox: the deadline handoff is not offered there."""
    assert foreground_deadline_handler(
        command="make", env_type="docker", cwd=None, effective_task_id="t",
        task_id=None, session_key="sk", wait=180) is None
    assert foreground_deadline_handler(
        command="make", env_type="local", cwd=str(tmp_path), effective_task_id="t",
        task_id=None, session_key="sk", wait=180) is not None


def _events_for(session_id, timeout):
    """First completion-queue event for ``session_id``; other sessions' events are dropped."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            event = process_registry.completion_queue.get(timeout=0.2)
        except Exception:
            continue
        if event.get("session_id") == session_id:
            return event
    return None


def test_a_handoff_notice_reports_a_quiet_interval_and_stops_at_exit(tmp_path):
    """One notice per interval even with nothing new, and none once the process is gone."""
    proc = subprocess.Popen(["sleep", "30"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    session = process_registry.adopt_local(proc, command="sleep 30", cwd=str(tmp_path))
    try:
        interval = process_registry.arm_heartbeat(session, 60, always=True)
        assert interval == 60 and session.heartbeat_always is True
        session._heartbeat_last = time.time() - (interval + 1)
        now = time.time()
        assert session in process_registry.heartbeat_due(now)
        process_registry._emit_heartbeat(session, now)
        event = _events_for(session.id, timeout=5)
        assert event is not None and event["type"] == "heartbeat", event
        assert event["interval"] == interval and event["always"] is True
        assert event["output"] == ""
        text = format_process_notification(event) or ""
        assert "whether or not there is new output" in text and "nothing new" in text
    finally:
        process_registry.kill_process(session.id)
    assert wait_until(lambda: session.exited, timeout=10)
    # The notice clock belongs to the process: no process, no notice.
    assert session not in process_registry.heartbeat_due(time.time() + 86_400)


def test_a_quiet_interval_is_still_skipped_without_the_handoff(tmp_path):
    """The pre-existing heartbeat rule is unchanged: an ordinary job only wakes on new output."""
    proc = subprocess.Popen(["sleep", "30"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    session = process_registry.adopt_local(proc, command="sleep 30", cwd=str(tmp_path))
    try:
        process_registry.arm_heartbeat(session, 60)
        now = time.time()
        process_registry._emit_heartbeat(session, now)
        assert _events_for(session.id, timeout=0.5) is None
    finally:
        process_registry.kill_process(session.id)
