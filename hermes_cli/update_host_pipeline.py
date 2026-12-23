"""``hermes update`` through the host's own pipeline, when the host configures one.

A source checkout that carries local commits on top of upstream cannot take the
stock update path unattended: the merge can land unported code, and the fleet
restart that follows it may wait on live or hung work forever, leaving gateways
on a mixture of old and new modules. The host pipeline owns that promotion
instead - it updates and proves the tree, and restarts the fleet as a separate
step - and this module makes the stock command delegate to it, so the habit of
typing ``hermes update`` never runs the untested path.

Configured by ``updates.pipeline_command`` in config.yaml (a string is split
like a shell word list) or ``HERMES_UPDATE_PIPELINE`` in the environment, which
wins. Only a direct ``hermes update ...`` invocation delegates: the gateway's
own ``/update`` (``--gateway``), the desktop updater and the report-only flags
keep their stock behaviour.
"""

from __future__ import annotations

import os
import shlex
import sys
from collections.abc import Mapping

#: Flags that never delegate: report-only runs change nothing, and
#: ``--no-pipeline`` is how the pipeline itself calls back into the updater.
SKIP_FLAGS = frozenset({
    "--no-pipeline", "--check", "--plan", "--list-venv-holders", "--check-state-compat",
})


def configured_pipeline(env: Mapping[str, str] | None = None) -> list[str] | None:
    """The host pipeline command, or None when the host configured none."""
    env = os.environ if env is None else env
    raw = env.get("HERMES_UPDATE_PIPELINE")
    if raw is None:
        try:
            from hermes_cli.config import load_config
            raw = ((load_config() or {}).get("updates") or {}).get("pipeline_command")
        except Exception:
            # A broken config read must not turn every update into a crash;
            # the stock path still works and its own config handling reports.
            raw = None
    if not raw:
        return None
    if isinstance(raw, str):
        return shlex.split(raw) or None
    return [str(part) for part in raw]


def _resolve(command: list[str]) -> list[str]:
    """A relative first word that names a file in this checkout becomes absolute.

    The updater runs from wherever the caller stood (`hermes` is on PATH), so
    ``scripts/host-update.sh`` in config.yaml must not depend on the cwd.
    """
    if not command or os.path.isabs(command[0]) or os.sep not in command[0]:
        return command
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidate = os.path.join(root, command[0])
    if os.path.exists(candidate):
        return [candidate, *command[1:]]
    return command


def delegation_command(args, argv: list[str], env: Mapping[str, str] | None = None) -> list[str] | None:
    """The pipeline invocation that replaces this ``hermes update``, or None.

    *argv* is the process's own command line: only the plain CLI form
    ``hermes update ...`` delegates, so internal callers that synthesize
    ``args`` without that argv keep the stock path.
    """
    if getattr(args, "gateway", False):
        return None
    # The `hermes` launcher is a `python -c` shim, so argv[0] is neither "hermes"
    # nor a stable path; the subcommand word is the only reliable marker.
    if len(argv) < 2 or argv[1] != "update":
        return None
    if any(flag in argv for flag in SKIP_FLAGS):
        return None
    pipeline = configured_pipeline(env)
    if not pipeline:
        return None
    passthrough = [arg for arg in argv[2:] if arg not in SKIP_FLAGS]
    return _resolve([*pipeline, *passthrough])


def delegate(args, argv: list[str], env: Mapping[str, str] | None = None) -> bool:
    """Replace this process with the host pipeline; True only if it could not run.

    The update's own receipt is written by the pipeline's inner ``hermes update
    --no-pipeline`` call, never by a parent that merely handed over: exec keeps
    one process, so the exit code and the receipt are the pipeline's own.
    """
    command = delegation_command(args, argv, env)
    if command is None:
        return False
    print(f"↻ hermes update runs the host pipeline: {shlex.join(command)}", flush=True)
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execvp(command[0], command)
    except OSError as exc:
        raise SystemExit(f"✗ hermes update: cannot start the host pipeline {command[0]}: {exc}") from exc
    return True
