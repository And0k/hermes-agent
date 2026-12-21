---
sidebar_position: 2
title: "ACP Internals"
description: "How the ACP adapter works: lifecycle, sessions, event bridge, approvals, and tool rendering"
---

# ACP Internals

The ACP adapter wraps Hermes' synchronous `AIAgent` in an async JSON-RPC stdio server.

Key implementation files:

- `acp_adapter/entry.py`
- `acp_adapter/server.py`
- `acp_adapter/session.py`
- `acp_adapter/events.py`
- `acp_adapter/permissions.py`
- `acp_adapter/tools.py`
- `acp_adapter/auth.py`
- `acp_adapter/turn_record.py`
- `acp_adapter/answer_door.py`
- `acp_adapter/door_registry.py`

## Boot flow

```text
hermes acp / hermes-acp / python -m acp_adapter
  -> acp_adapter.entry.main()
  -> parse --version / --check / --setup before server startup
  -> load ~/.hermes/.env
  -> configure stderr logging
  -> construct HermesACPAgent
  -> acp.run_agent(agent, use_unstable_protocol=True)
```

Stdout is reserved for ACP JSON-RPC transport. Human-readable logs go to stderr.

### Gateway terminal projection

`acp_adapter/gateway_server.py` waits for the completion of the exact submitted
admission. A cancelled admission returns `stopReason: cancelled`; a failed
admission raises an ACP request error rather than reporting `end_turn`. That
error's message is the turn's own failure copy (its `final_response`), never a
bare tool code: an ACP editor renders a refused prompt by the JSON-RPC error
message alone (T3 Code shows `AcpRequestError.errorMessage` and ignores `data`),
so the copy is what makes a failed turn say why. The same copy is projected
first as the turn's assistant message, so an editor that keeps the text still
shows it; a failed turn the gateway settled with no copy names the cause it
recorded instead (`completion_payload` carries the result's `error`, built by
`agent.turn_failure_copy.exception_cause` as the exception's class, message and
its `field`/`detail` — so a refused editor server reads as
`RuntimeStoreError: acp_mcp_discovery_failed (editor.mcp_servers: …)` rather
than a log hunt), and only a turn with neither gets
`gateway_reply.FAILED_TURN_FALLBACK_COPY` in both places rather than a silent
failure. A turn the session runtime refused before the agent existed — the
editor MCP server that never answered its handshake
(`acp_mcp_discovery_failed`), unreadable storage, a session another execution
borrows — is settled under its own name: `refused_turn_result` in
`gateway/session_policy.py` stamps the refusal's reason, so the details block
reads `"layer": "gateway"` with that code and the copy carries the cause,
instead of the `provider`/`unknown` fallback a re-raised refusal used to reach.
That message also carries the turn's structured verdict
(`failure_reason`, `error_surface`, `admission_id`) as a `<details>` block built
by `gateway_reply.failure_details_block`: an editor's failure card keeps only its
own class/message/code, so the machine-readable cause is rendered into the reply
the reader opens instead of being referred to. A copy the editor already streamed
is not repeated — that frame carries the block alone. Ordinary completion still returns
`end_turn`. Cancellation while
waiting for the model suppresses the local `Operation interrupted: waiting for
model response` status message; actual partial assistant text remains visible.
Terminal outcomes come from the gateway's structured execution result, not from
assistant prose or a session-wide cancellation flag.

### Turn record and the failure line

Every admitted turn leaves exactly one JSON line in
`<HERMES_HOME>/logs/acp-turns.jsonl`, appended before the prompt response leaves
the adapter. `acp_adapter/turn_record.py` is the single writer for both halves
below. Fields: `session_id`, `admission_id`, `provider` (the `provider:model`
the turn actually ran on — the failed turn's own error surface, else its last
usage frame, else the session's committed route), `started_at`, `finished_at`,
`outcome` (`completed`, `failed`, `cancelled`, `unknown`, or whatever the owner
settled), `reason` (the turn's recorded `failure_reason` or error text; for a
turn whose transport died before any terminal frame, the failure that ended the
wait; otherwise the outcome), `announced_via` (`session_update`, or `null`
when the end posted nothing; `announce_error` says why a post could not be
made) and — when the turn had an answer — `delivered_via` (`door` or `acp`, see
[The answer door](#the-answer-door)). It is one record per admission: a resumed
session that re-runs the same admission appends nothing.

An end that is not normal — `failed`, `rolled_back`, `unknown`, or a turn whose
runner died with the transport — posts exactly one `turn failed at <local
time>: <reason>` message into the thread. A normal `end_turn` and the owner's
own Stop post nothing, and neither does a turn that produced its own readable
reply: the line exists for ends that carry no answer. The record file is the
marker that survives the process, so the same dead turn is announced once per
admission. The carrier today is the adapter's own session-update path; the
warden's door takes it over once it lands, and `announced_via` names whichever
posted.

### The answer door

A turn's final answer leaves the adapter through the door before the prompt
returns: one `t3_thread_send` call to the warden's MCP server
(`hermes-audit-warden mcp`), which writes the message through its durable
outbox. The ACP reply is the fallback, not the primary path — an editor renders
the reply, so a reply it lost or never rendered leaves the thread with silence,
while a message written once survives the process.

- The thread is the process's `T3CODE_THREAD_ID`, which T3 Code sets when it
  launches the ACP agent for a thread. An editor that names no thread has no
  door target and keeps the reply as the only carrier.
- Transports, in this order: the loopback HTTP endpoint `acp.answer_door.url`
  (default `http://127.0.0.1:8788/mcp`, the warden's own `mcp --http` port),
  then the stdio command `acp.answer_door.command`
  (`hermes-audit-warden mcp`), both inside `acp.answer_door.timeout_s` (default
  3 seconds). Nothing in the adapter retries in a loop: the outbox owns
  retries, and the adapter's two outcomes are delivered or fall back.
- A delivered answer is the message and not the reply: the ACP reply carries no
  second copy of the text. A refused door — not running, grant refused, outbox
  full, a transport error, a deadline — falls back to the reply exactly as
  before, so a turn never ends without its answer in one of the two places.
- The turn record's `delivered_via` names the carrier: `door` or `acp`. No
  adapter code writes the T3 store; the door is the only writer.
- The client itself is `acp_adapter/answer_door.py`: one call, one answer, no
  verb logic and no outbox.

### The session registry

T3 keeps its own provider-session uuid and the gateway answers a session's
`session_id`, title and prompts; neither store holds the thread that owns the
session. The adapter is the one process holding both ids, so every open reports
the pair to the door with one `session_register` call
(`acp_adapter/door_registry.py`) on the same loopback face as the answer:

- After `session/new` returns, and after `session/load` / `session/resume`
  adopts its snapshot. The call is fire-and-forget with a done-callback that
  logs the refusal: no open ever waits on the door.
- It is bounded by `acp.answer_door.timeout_s` (the answer door's own 3 s
  default) and total: a refused, absent or slow door is a `DoorOutcome` with
  `delivered` false, never an exception, so the open still succeeds. The call
  is one POST without the `initialize` handshake the answer door performs: the
  warden's face answers a stateless `tools/call`, and `door_call` is where that
  policy is decided for both. A failed registration
  is retried by the next open of the same session, never by a timer.
- The door is the store: nothing is written under the Hermes home. A session
  opened by two threads is recorded twice, never overwritten, because a fork
  is a fact the door reports.
- `acp.answer_door.register_sessions` (default `true`) is the switch an install
  with no door turns off; an editor that names no thread (`T3CODE_THREAD_ID`
  unset) sends nothing either way.

The door's half of the property is the audit tree's (`warden_sessions.py`,
`session_register` and `context` in `documentation/reference/warden.md`).

## Major components

### `HermesACPAgent`

`acp_adapter/server.py` implements the ACP agent protocol.

Responsibilities:

- initialize / authenticate
- new/load/resume/fork/list/cancel session methods
- prompt execution
- session model switching
- wiring sync AIAgent callbacks into ACP async notifications

### `SessionManager`

`acp_adapter/session.py` tracks live ACP sessions.

Each session stores:

- `session_id`
- `agent`
- `cwd`
- `model`
- `history`
- `cancel_event`

The manager is thread-safe and supports:

- create
- get
- remove
- fork
- list
- cleanup
- cwd updates

### Event bridge

`acp_adapter/events.py` converts AIAgent callbacks into ACP `session_update` events.

Bridged callbacks:

- `tool_progress_callback`
- `thinking_callback` (currently set to `None` in the ACP bridge — reasoning is forwarded through `step_callback` instead)
- `step_callback`

Every ACP tool call reaches a terminal status: `tool.completed` closes the call with its own
result (`completed` / `failed`), the `step_callback` `prev_tools` pass is only a fallback for
runtimes that never project a completion, and anything still open when the turn ends —
a denied or blocked call, an interrupted one — is marked `failed` before the response is
returned.

Because `AIAgent` runs in a worker thread while ACP I/O lives on the main event loop, the bridge uses:

```python
asyncio.run_coroutine_threadsafe(...)
```

### Permission bridge

`acp_adapter/permissions.py` adapts dangerous terminal approval prompts into ACP permission requests.

Mapping:

- `allow_once` -> Hermes `once`
- `allow_always` -> Hermes `always`
- reject options -> Hermes `deny`

Timeouts and bridge failures deny by default.

### Model picks that need a confirmation

A guarded model pick on the gateway path (`acp_adapter/gateway_server.py::_model_confirmer`) is the
same `session/request_permission` ask. Clients differ in whether they can show one outside a running
turn: a client whose permission handler answers with a protocol error cannot ask at all. Outside a
session's open the pick is the editor's own, so a refusal carrying nothing but the `context_cache`
(large-context) warning is applied unasked, and the guard's message plus one line reaches the
transcript. `cost` and `data_policy` warnings stay fail-closed: a pick made expensive, or consent to
train on the data, is not something an unattended path decides — the model stays and the pickers
show it. Inside an open nothing is asked at all ([Opening a session](#opening-a-session-create-load-resume-fork)).
What the user sees: [Configuring models](../user-guide/configuring-models.md).

### Tool rendering helpers

`acp_adapter/tools.py` maps Hermes tools to ACP tool kinds and builds editor-facing content.

Examples:

- `patch` / `write_file` -> file diffs
- `terminal` -> shell command text
- `read_file` / `search_files` -> text previews
- large results -> truncated text blocks for UI safety

## Session lifecycle

```text
new_session(cwd)
  -> create SessionState
  -> create AIAgent(platform="acp", enabled_toolsets=<_get_platform_tools(config, "acp"), as on the
                   gateway: platform_toolsets.acp (default hermes-acp) plus the resolver's extras
                   such as plugin toolsets, with its admitted MCP servers keyed mcp-<server>>,
                   disabled_toolsets=<agent.disabled_toolsets>)
  -> bind task_id/session_id to cwd override

prompt(..., session_id)
  -> extract text from ACP content blocks
  -> reset cancel event
  -> install callbacks + approval bridge
  -> run AIAgent in ThreadPoolExecutor
  -> update session history
  -> emit final agent message chunk
```

A turn that ends in a terminal failure (provider refusal, non-retryable error, exhausted
retries, interrupt before any reply) is closed by the core loop with a Hermes-authored
assistant row ("Your request was not processed…" / "This turn did not complete…") so the
durable transcript never ends on an open `user` row. Without it the next prompt would be
merged into the failed request and replayed. Context-overflow failures are exempt: their
repair is session rotation, not another row.

### Cancelation

`cancel(session_id)`:

- sets the session cancel event
- calls `agent.interrupt()` when available
- causes the prompt response to return `stop_reason="cancelled"`

### Forking

`fork_session()` deep-copies message history into a new live session, preserving conversation state while giving the fork its own session ID and cwd.

### Opening a session (create, load, resume, fork)

An open answers with the session, and that is all it owes the editor. Until that reply lands the
editor holds no session, so it has nowhere to hang an ACP card: a `session/request_permission`
emitted in that window throws in the client's handler, and the refusal fails the open. Measured
2026-12-06 in T3 Code: `session/load` succeeded, the `session/set_config_option` that followed died
with `AcpRequestError` (`A request handler failed for method 'session/request_permission'`), and the
thread could not be opened again while every retry repeated the same three calls.

The gateway path (`acp_adapter/gateway_server.py`) holds that rule:

- `_opening` marks a session for the whole of its open; `_model_confirmer` answers "not now" for a
  guarded model pick raised inside it, so the write is a refusal rather than a question.
- `session/set_config_option` — the verb an editor also uses to apply its own stored picks while it
  opens a thread — answers with the pickers read back from the owner, showing the value in force,
  for every refusal it can meet: a guarded model whose confirmation could not be asked
  (`refused_pick_text`), an idle-only control refused by a running turn, a speed tier this route
  does not offer. One line names the refusal in the transcript after the reply.
- A failed `request_permission` (the editor cannot route the card, the transport dropped, the client
  answers with an error) is a denial: the committed model stays, and the same refusal text is what
  the editor reads. Nothing raises out of the picker write.
- A changed editor MCP server list on a session whose turn runs is refused by the owner
  (`acp_mcp_policy_conflict`, then `session_busy` for the rebind). The open then answers with the
  binding the owner already holds, parks the new list in `_pending_editor_mcp`, and `_flush_editor_mcp`
  applies it when that session's turn ends; one line says the rebind was deferred.
- `_open_failure` records the step an open died on, once, with the step name and the owner's own
  reason: the editor keeps only `resume_failed`, and a cause that cannot be read back leaves every
  later explanation a guess.

## Provider/auth behavior

ACP does not implement its own auth store.

Instead it reuses Hermes' runtime resolver:

- `acp_adapter/auth.py`
- `hermes_cli/runtime_provider.py`

So ACP advertises and uses the currently configured Hermes provider/credentials. It also always advertises a terminal setup auth method (`hermes-setup`, args `--setup`) so first-run ACP clients can open Hermes' interactive model/provider configuration before starting a normal ACP session.

## Working directory binding

ACP sessions carry an editor cwd.

The session manager binds that cwd to the ACP session ID via task-scoped terminal/file overrides, so file and terminal tools operate relative to the editor workspace.

## Duplicate same-name tool calls

The event bridge tracks tool IDs FIFO per tool name, not just one ID per name. This is important for:

- parallel same-name calls
- repeated same-name calls in one step

Without FIFO queues, completion events would attach to the wrong tool invocation.

## Approval callback restoration

ACP temporarily installs an approval callback on the terminal tool during prompt execution, then restores the previous callback afterward. This avoids leaving ACP session-specific approval handlers installed globally forever.

## Current limitations

- ACP sessions are persisted to the shared `~/.hermes/state.db` (through `persistence_assembly.open_persistence`) and transparently restored across process restarts; they appear in `session_search`
- non-text prompt blocks are currently ignored for request text extraction
- editor-specific UX varies by ACP client implementation

## Related files

- `tests/acp_adapter/` — ACP test suite
- `toolsets.py` — `hermes-acp` toolset definition
- `hermes_cli/main.py` — `hermes acp` CLI subcommand
- `pyproject.toml` — `[acp]` optional dependency + `hermes-acp` script
