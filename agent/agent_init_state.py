"""The ``AIAgent`` state tables ``init_agent`` lays down, and the assignment they go through.

Every table is ``attribute name -> initial value``; a callable value is a factory, so each agent
gets its own ``Event``/``Lock``/``deque`` instance instead of sharing one. ``_set_defaults`` is the
single assignment point for all of them, which is why the tables and it live together — the phase
helpers in ``agent_init.py`` import both rather than re-declaring a table next to its user.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

from agent.memory_context import StreamingContextScrubber
from agent.session_activity import ActivityProvenance
from agent.think_scrubber import StreamingThinkScrubber
from agent.tool_guardrails import ToolCallGuardrailController


def _set_defaults(agent, table: dict[str, Any]) -> None:
    """Assign each ``name -> value`` on ``agent``; callables are factories (fresh per agent)."""
    for name, value in table.items():
        setattr(agent, name, value() if callable(value) else value)


# Control-flow state (interrupts / steer / redirect / delegation / background review).
_CONTROL_STATE: dict[str, Any] = {
    "_executing_tools": False,  # lets _vprint print while tools run with stream consumers on
    "_trim_after_tool_batch": False,  # a >=1 MB tool result was committed; trim once the batch unwinds
    "_tool_guardrails": ToolCallGuardrailController,
    "_tool_guardrail_halt_decision": None,
    # Interrupts. Hard cancellation is separate from redirect/message state; the Event makes
    # the cause atomic for auxiliary stream pollers.
    "_interrupt_requested": False,
    "_interrupt_message": None,  # optional message that triggered the interrupt
    "_hard_interrupt_requested": threading.Event,
    "_execution_thread_id": None,  # set at run_conversation() start
    "_interrupt_thread_signal_pending": False,
    "_client_lock": threading.RLock,
    "_model_request_active": threading.Event,
    "_supports_active_turn_redirect": True,
    # /steer: the drain hook appends the note to the last tool result after the current
    # batch — no interrupt, no new user turn (role alternation preserved).
    "_pending_steer": None,
    "_pending_steer_lock": threading.Lock,
    # Active-turn redirect: keep the valid turn prefix, cancel only the in-flight request,
    # rebuild the tail with the correction. Drained at a role-safe boundary.
    "_pending_redirect": None,
    "_pending_redirect_lock": threading.Lock,
    # Concurrent-tool worker tids: `_set_interrupt` on `_execution_thread_id` alone doesn't
    # reach ThreadPoolExecutor workers, so interrupt()/clear_interrupt() fan out to these.
    "_tool_worker_threads": set,
    "_tool_worker_threads_lock": threading.Lock,
    # Subagent delegation: depth (0 = top-level) and running children (interrupt propagation).
    "_delegate_depth": 0,
    "_active_children": list,
    "_active_children_lock": threading.Lock,
    # Background review (agent/background_review.py): the run is installed before the worker
    # starts and fences its first provider phase; the agent pointer enables interrupt fan-out.
    "_background_review_agent": None,
    "_background_review_run": None,
    "_background_review_lock": threading.Lock,
}


# Per-turn bookkeeping: budgets, activity tracking, rate-limit/credits telemetry.
_TURN_STATE: dict[str, Any] = {
    # Intermediate pressure warnings made models give up early; ordinary conversations
    # remain opt-in. Dispatcher workers receive a bounded completion checkpoint.
    "_iteration_budget_warning_injected": False,
    "_budget_exhausted_injected": False,
    "_budget_grace_call": False,
    "_run_budget_started_at": None,  # set by turn_context.prepare_turn when a budget is active
    "_run_budget_wrapup_injected": False,  # one-shot latch for the 80% wrap-up notice
    # Activity tracking (API call / tool / stream chunk) for the gateway timeout handler and
    # "still working" notifications. Named provenances are stamped only by compression writers.
    "_last_activity_ts": lambda: time.time(),
    "_last_activity_desc": "initializing",
    "_last_activity_provenance": ActivityProvenance.UNKNOWN,
    "_session_activity_last_persist_mono": 0.0,  # rate-limits durable SessionDB stamps
    "_current_tool": None,
    "_api_call_count": 0,
    # Opt-out for the between-turns MCP refresh; set on forks that need byte-identical tools[].
    "_skip_mcp_refresh": False,
    # Registry generation of the tool snapshot (set in _load_tools): a late refresh rejects
    # a stale rebuild instead of clobbering a newer one.
    "_tool_snapshot_generation": 0,
    "_rate_limit_state": None,  # from x-ratelimit-* headers; read by /usage
    # Credits tracking (dev-only, HERMES_DEV_CREDITS) from x-nous-credits-* headers; session
    # start is latched on the first header so cumulative spend can be reported.
    "_credits_state": None,
    "_credits_session_start_micros": None,
    "_or_cache_hits": 0,  # X-OpenRouter-Cache-Status: HIT count
}


# Session persistence state.
_SESSION_STATE: dict[str, Any] = {
    "_session_messages": list,
    # Responses encrypted-reasoning replay. The first ``invalid_encrypted_content`` rejection only
    # strips the stale blobs (a rotated sealing key); a second one means the route cannot round-trip
    # its own fresh blobs, so replay is disabled for the session (stateless continuity).
    "_codex_reasoning_replay_enabled": True,
    "_codex_reasoning_replay_rejected": False,
    "_memory_write_origin": "assistant_tool",
    "_memory_write_context": "foreground",
    # Cached system prompt (built once, rebuilt on compression) + its cross-session-stable
    # prefix, kept separately only to place an early cache marker.
    "_cached_system_prompt": None,
    "_cached_system_prompt_static": None,
    # skills.auto_load rendered ONCE per agent: every rebuild (model switch, compression,
    # static-prefix restoration) reuses these exact bytes instead of re-reading config/skills.
    "_auto_load_skills_resolved": False,
    "_auto_load_skills_result": ("", [], []),
    # ``(cwd, workspace_block)`` pinned on the first build: the git/workspace snapshot is
    # probed once per session and replayed on every rebuild, so a moving repo can't push the
    # prefix-cache divergence point ahead of the volatile band at a compaction boundary.
    "_frozen_workspace_snapshot": None,
    # Whether close() also closes _session_db. False: a caller-supplied handle is usually the
    # SHARED launch handle; callers handing over a DEDICATED handle set True.
    "_owns_session_db": False,
    # Close flush and turn-start flush can overlap; the durable marker lives on each message
    # dict, so its test-and-append is serialized per agent.
    "_session_persist_lock": threading.RLock,
    # CLI's just-accepted user dict, reused by turn setup so its durable marker survives a
    # close-persistence race.
    "_pending_cli_user_message": None,
    "_last_flushed_db_idx": 0,  # DB-write cursor (prevents duplicate writes)
    "_session_db_created": False,  # DB row deferred to run_conversation()
    # False on helper agents (compression / hygiene / review forks) that hand the session to
    # a continuation row that must stay open.
    "_end_session_on_close": True,
    # True on the background review fork: never persist or publish session lifecycle hooks,
    # so its harness turn can't hijack or appear under the live session.
    "_persist_disabled": False,
}


# Streaming delivery state.
_STREAM_STATE: dict[str, Any] = {
    "_stream_callback": None,  # streaming TTS; set early so _vprint can reference it
    "_stream_needs_break": False,  # one "\n\n" before the next real text delta after tools
    # Stateful scrubbers: <memory-context> / thinking spans split across deltas defeat
    # per-delta regexes (both tags must be in one string).
    "_stream_context_scrubber": StreamingContextScrubber,
    "_stream_think_scrubber": StreamingThinkScrubber,
    "_current_streamed_assistant_text": "",  # so a later completed interim isn't re-sent
    "_delivered_interim_texts": set,  # interims this user turn (spans Codex continuations)
    # Single-writer guard for the delta sink: each attempt claims a monotonic writer token and
    # the sink drops chunks from threads holding a stale one, so a superseded stream can't
    # interleave with the retry's. Threads that never claimed are never fenced.
    "_stream_writer_lock": threading.Lock,
    "_stream_writer_token": 0,
    "_stream_writer_tls": threading.local,
    "_stream_writer_dropped": 0,
    # Set once a strict endpoint 400/422s on ``stream_options``; later streams omit it (#9705).
    "_stream_options_unsupported": False,
    # API-facing user message override when it differs from the persisted transcript (voice).
    "_persist_user_message_idx": None,
    "_persist_user_message_override": None,
    "_persist_user_message_timestamp": None,
    # Image-to-text fallbacks cached per payload/URL so one tool loop doesn't re-run vision.
    "_anthropic_image_fallback_cache": dict,
}


# Per-session usage accounting.
_USAGE_STATE: dict[str, Any] = {
    "_user_turn_count": 0,
    "_is_user_initiated_turn": False,  # first API call of a user turn (provider request_headers attribution)
    # Usage anchors (agent/usage_anchor.py): last response's exact usage + transcript
    # snapshot; invalidated on compaction/session switch so stale anchors never suppress compression.
    "_usage_anchor": None,
    "_turn_base_usage_anchor": None,
    "_request_pressure_anchored": False,  # whether the last pressure figure came from the anchor
    # Cumulative token usage for the session
    "session_prompt_tokens": 0,
    "session_completion_tokens": 0,
    "session_total_tokens": 0,
    "session_api_calls": 0,
    "session_input_tokens": 0,
    "session_output_tokens": 0,
    "session_cache_read_tokens": 0,
    "session_cache_write_tokens": 0,
    "session_reasoning_tokens": 0,
    "session_estimated_cost_usd": 0.0,
    "session_cost_status": "unknown",
    "session_cost_source": "none",
    # Status-bar latency/velocity history (last 10 calls), shared by loop + codex_runtime.
    "_api_latency_history": lambda: deque(maxlen=10),
    "_api_output_history": lambda: deque(maxlen=10),
}
