"""Periodic heartbeat events for tracked background processes.

An opt-in "still running, here is the output since last time" event on the completion queue, for
long bounded jobs (merge trains, full test suites, deploys) — so the agent stays current without
polling. Time-driven, so it is bounded by construction (<= 3600/HEARTBEAT_MIN_SECONDS events per
hour per process) and needs no watch-pattern strike/lifetime breaker.

The subclass (``ProcessRegistry``) supplies ``_lock``, ``_running``, ``completion_queue``,
``_heartbeat_thread``, ``_watch_event_base`` and ``_redact_process_result``.
"""

import threading
import time
from typing import TYPE_CHECKING

from agent.completion_notices.rendering import heartbeat_output_tail

if TYPE_CHECKING:
    from terminal_backends.process_registry import ProcessSession

# The floor exists so a model cannot turn it into a 5-second poll; the output slice is capped
# like a completion notice.
HEARTBEAT_MIN_SECONDS = 60
HEARTBEAT_TICK_SECONDS = 5


class ProcessHeartbeatMixin:
    """``arm_heartbeat`` / the one daemon timer thread / the quiet-tick rule. See ProcessRegistry."""

    def arm_heartbeat(self, session: "ProcessSession", seconds: int, *, always: bool = False) -> int:
        """Enable periodic heartbeat events for ``session``; returns the effective interval.

        ``always`` reports a quiet tick too (no new output): the handoff of a command that
        outlived its wait owes the person a notice per interval, not only when the command
        happens to print.
        """
        seconds = max(int(seconds), HEARTBEAT_MIN_SECONDS)
        session.heartbeat_seconds = seconds
        session.heartbeat_always = bool(always)
        session._heartbeat_last = time.time()
        # The output baseline stays at spawn (field default 0), never here: the spawn call
        # arms the heartbeat only after its bookkeeping, and a fast-starting process has
        # already written its first lines by then. Those lines belong to the first heartbeat.
        self._ensure_heartbeat_thread()
        return seconds

    def _ensure_heartbeat_thread(self) -> None:
        with self._lock:
            if self._heartbeat_thread is not None and self._heartbeat_thread.is_alive():
                return
            self._heartbeat_thread = threading.Thread(
                target=self._heartbeat_loop, name="process-heartbeat", daemon=True)
            self._heartbeat_thread.start()

    def heartbeat_due(self, now: float) -> list["ProcessSession"]:
        """Sessions owing a tick at ``now``: armed, still running, interval elapsed.

        One predicate for the loop and for what a test can check without a clock: a notice
        stops with the process (``exited``), never by a separate timer.
        """
        with self._lock:
            return [s for s in self._running.values()
                    if s.heartbeat_seconds > 0 and not s.exited
                    and now - s._heartbeat_last >= s.heartbeat_seconds]

    def _heartbeat_loop(self) -> None:
        """One daemon thread for every heartbeat session: reader threads block on the pipe and
        cannot keep time, and a per-process timer would leak one thread per job."""
        while True:
            time.sleep(HEARTBEAT_TICK_SECONDS)
            now = time.time()
            for session in self.heartbeat_due(now):
                self._emit_heartbeat(session, now)

    def _emit_heartbeat(self, session: "ProcessSession", now: float) -> None:
        """Queue a heartbeat carrying the output since the last one. A tick with nothing new is
        skipped outright — every queued event costs the owner a full model turn, and "still running,
        no output" is already visible on the process surfaces — unless the session was armed with
        ``always`` (a handed-off foreground command owes the person the notice itself)."""
        session._heartbeat_last = now
        with session._lock:
            delta = session.total_output_chars - session._heartbeat_total_at_last
            output = session.output_buffer[-delta:] if delta > 0 else ""
            session._heartbeat_total_at_last = session.total_output_chars
        if not output and not session.heartbeat_always:
            return
        output, omitted = heartbeat_output_tail(output)
        session._heartbeat_seq += 1
        notification = {
            **self._watch_event_base(session),
            "type": "heartbeat",
            "seq": session._heartbeat_seq,
            "interval": session.heartbeat_seconds,
            "always": session.heartbeat_always,
            "elapsed": int(now - session.started_at) if session.started_at else 0,
            "output": output,
            "omitted": omitted,
            "started_at": session.started_at,
        }
        # Lazy: the redactor lives beside the registry that dispatches these events.
        from terminal_backends.process_registry import _redact_process_result
        _redact_process_result(notification)
        self.completion_queue.put(notification)
