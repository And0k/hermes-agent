"""hermes fallback — manage the fallback provider chain (tried in order when the primary fails).

Subcommands: ``list`` (default), ``add`` (the `hermes model` picker, or ``--provider/--model``),
``sync`` (materialise a model policy), ``remove``, ``clear``, ``check``
(readiness, in :mod:`hermes_cli.fallback_check`).
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from hermes_cli.fallback_check import cmd_fallback_check, print_dropped_entries
from hermes_cli.fallback_config import describe_dropped_fallback_entries, get_fallback_chain

# Normalized fallback chain (merges legacy ``fallback_model``); always a fresh copy.
_read_chain = get_fallback_chain


_MISSING_ACTIVE_PROVIDER = object()


def _identity(entry: dict[str, Any]):
    """BackendIdentity for a ``{provider, model, base_url?}`` entry."""
    from hermes_cli.fallback_policy import entry_identity
    return entry_identity(entry)


def _write_chain(config: dict[str, Any], chain: list[dict[str, Any]]) -> None:
    """Persist the chain to ``fallback_providers``; drop the legacy key so there is one source of truth."""
    config["fallback_providers"] = chain
    config.pop("fallback_model", None)


def _format_entry(entry: dict[str, Any]) -> str:
    """One-line human-readable rendering of a fallback entry."""
    base = entry.get("base_url")
    return f"{entry.get('model', '?')}  (via {entry.get('provider', '?')}){f'  [{base}]' if base else ''}"


def _extract_fallback_from_model_cfg(model_cfg: Any) -> Optional[dict[str, Any]]:
    """Pull the ``{provider, model, base_url?, api_mode?}`` dict from a ``config["model"]`` snapshot."""
    if not isinstance(model_cfg, dict):
        return None
    provider = (model_cfg.get("provider") or "").strip()
    model = (model_cfg.get("default") or model_cfg.get("model") or "").strip()  # the picker writes ``model.default``
    if not provider or not model:
        return None
    entry: dict[str, Any] = {"provider": provider, "model": model}
    entry.update({key: value for key in ("base_url", "api_mode") if (value := (model_cfg.get(key) or "").strip())})
    return entry


def _snapshot_auth_active_provider() -> Any:
    """Return the current ``active_provider`` in auth.json."""
    from hermes_cli.auth import _auth_store_lock, _load_auth_store

    with _auth_store_lock():
        store = _load_auth_store()
        return store.get("active_provider", _MISSING_ACTIVE_PROVIDER)


def _restore_auth_active_provider(value: Any) -> None:
    """Write back a previously snapshotted ``active_provider`` value."""
    from hermes_cli.auth import _auth_store_lock, _load_auth_store, _save_auth_store

    with _auth_store_lock():
        store = _load_auth_store()
        if value is _MISSING_ACTIVE_PROVIDER:
            store.pop("active_provider", None)
        else:
            store["active_provider"] = value
        _save_auth_store(store)


def _restore_model_cfg(model_before: Any) -> None:
    """Restore ``config["model"]`` to a previously-captured snapshot."""
    from hermes_cli.config import load_config, save_config
    cfg = load_config()
    cfg.pop("model", None)
    if model_before is not None:
        cfg["model"] = copy.deepcopy(model_before)
    save_config(cfg)


def _restore_primary_route(model_before: Any, active_provider_before: Any) -> None:
    """Attempt both halves of temporary picker-route restoration."""
    errors: list[BaseException] = []
    try:
        _restore_model_cfg(model_before)
    except BaseException as exc:
        errors.append(exc)
    try:
        _restore_auth_active_provider(active_provider_before)
    except BaseException as exc:
        errors.append(exc)
    if errors:
        details = "; ".join(str(exc) for exc in errors)
        raise RuntimeError(f"Could not fully restore the primary route: {details}") from errors[0]


def _entries(n: int) -> str:
    return f"{n} {'entry' if n == 1 else 'entries'}"


def _print_chain(heading: str, chain: list[dict[str, Any]], sources: Optional[dict] = None) -> None:
    """Print one numbered line per entry; *sources* maps a deployment identity to its tag."""
    print(f"  {heading} ({_entries(len(chain))}):")
    lines = []
    for i, entry in enumerate(chain, 1):
        source = (sources or {}).get(_identity(entry))
        lines.append(f"    {i}. {_format_entry(entry)}{f'  — {source}' if source else ''}\n")
    print("".join(lines))


def _load_chain(empty_message: str):
    """Load config + chain; print ``empty_message`` block and return ``(config, None)`` when empty.

    Declared-but-unusable entries get the dropped-entry diagnostic instead of
    ``empty_message``: 'nothing declared' and 'declared but 0 usable' are different states."""
    from hermes_cli.config import load_config
    config = load_config()
    chain = _read_chain(config)
    if not chain:
        if dropped := describe_dropped_fallback_entries(config):
            print_dropped_entries(dropped, 0)
        else:
            print(f"\n{empty_message}\n")
    return config, chain or None


def _describe_primary(config: dict[str, Any]) -> Optional[str]:
    """One-line description of the primary model for display purposes."""
    model_cfg = config.get("model")
    if isinstance(model_cfg, dict):
        provider = (model_cfg.get("provider") or "?").strip() or "?"
        model = (model_cfg.get("default") or model_cfg.get("model") or "?").strip() or "?"
        return f"{model}  (via {provider})"
    return model_cfg.strip() or None if isinstance(model_cfg, str) else None


def _policy_sources(policy_arg) -> tuple[set, Optional[Path], Optional[str]]:
    """``(identities, path, error)`` for the chain the model policy currently yields.

    A missing or broken policy never breaks ``list``: the entries it would have produced simply
    read as ``manual``, and *error* explains why the comparison was not possible.
    """
    from hermes_cli.fallback_policy import PolicyError, derive_chain, entry_identity, load_policy, resolve_policy_path
    path = resolve_policy_path(policy_arg)
    try:
        chain = derive_chain(load_policy(path))
    except PolicyError as exc:
        return set(), path, str(exc)
    return {entry_identity(entry) for entry in chain}, path, None


def cmd_fallback_list(args) -> None:
    """Print the current fallback chain and where each entry came from."""
    config, chain = _load_chain("  No fallback providers configured.")
    if chain is None:
        print("  Add one with:  hermes fallback add  (or `hermes fallback sync`)" + "\n")
        return
    print()
    if primary := _describe_primary(config):
        print(f"  Primary:   {primary}\n")
    policy_entries, policy_path, policy_error = _policy_sources(getattr(args, "policy", None))
    sources = {
        _identity(entry): ("policy" if _identity(entry) in policy_entries else "manual")
        for entry in chain
    }
    _print_chain("Fallback chain", chain, sources)
    if policy_error:
        print(f"  Source tags: 'policy' means derived from {policy_path}.  {policy_error}"
              "  Every entry above therefore reads as manual.\n")
    else:
        print(f"  Source tags: 'policy' = derived from {policy_path}; "
              "'manual' = added by hand or no longer in the policy.\n")
    if dropped := describe_dropped_fallback_entries(config):
        print_dropped_entries(dropped, len(chain))
    print("  Tried in order when the primary fails (rate-limit, 5xx, connection errors).")
    print("  Docs: https://hermes-agent.nousresearch.com/docs/user-guide/features/fallback-providers\n")


def _manual_entry_from_args(args) -> Optional[dict[str, Any]]:
    """``{provider, model, base_url?, api_mode?}`` from ``--provider/--model``; None for the picker."""
    provider = str(getattr(args, "provider", None) or "").strip()
    model = str(getattr(args, "model", None) or "").strip()
    if not provider and not model:
        return None
    if not provider or not model:
        print("\n  `hermes fallback add` needs both --provider and --model "
              "(pass neither to use the `hermes model` picker).\n", file=sys.stderr)
        raise SystemExit(2)
    entry: dict[str, Any] = {"provider": provider, "model": model}
    entry.update({
        key: value for key in ("base_url", "api_mode")
        if (value := str(getattr(args, key, None) or "").strip())
    })
    return entry


def _append_entry(config: dict[str, Any], new_entry: dict[str, Any]) -> bool:
    """Append *new_entry* to the chain unless it duplicates the primary or an existing entry."""
    from agent.backend_identity import same_deployment
    new_ident = _identity(new_entry)
    primary_entry = _extract_fallback_from_model_cfg(config.get("model"))
    if primary_entry and same_deployment(_identity(primary_entry), new_ident):
        print(f"\n  Selected model matches the current primary ({_format_entry(new_entry)}).")
        print("  A provider cannot be a fallback for itself — no change.")
        return False
    chain = _read_chain(config)
    if any(same_deployment(_identity(existing), new_ident) for existing in chain):
        print(f"\n  {_format_entry(new_entry)} is already in the fallback chain — skipped.")
        return False
    chain.append(new_entry)
    _write_chain(config, chain)
    print(f"\n  Added fallback: {_format_entry(new_entry)}")
    print(f"  Chain is now {_entries(len(chain))} long.\n")
    print("  Run `hermes fallback list` to view, or `hermes fallback remove` to delete.")
    return True


def cmd_fallback_add(args) -> None:
    """Append a fallback entry — from ``--provider/--model``, or from the `hermes model` picker."""
    from hermes_cli.config import load_config, save_config

    if (manual_entry := _manual_entry_from_args(args)) is not None:
        config = load_config()
        if _append_entry(config, manual_entry):
            save_config(config)
        return

    from hermes_cli.main import _require_tty, select_provider_and_model
    _require_tty("fallback add")

    # Snapshot BEFORE the picker runs; both route stores must be restored on every exit path.
    model_before = copy.deepcopy(load_config().get("model"))
    active_provider_before = _snapshot_auth_active_provider()
    print("\n  Adding a fallback provider.  The picker below is the same one used by\n"
          "  `hermes model` — select the provider + model you want as a fallback.\n")

    try:
        select_provider_and_model(args=args)
        after_cfg = load_config()
        model_after = after_cfg.get("model")
        new_entry = _extract_fallback_from_model_cfg(model_after)
    except BaseException as picker_error:
        try:
            _restore_primary_route(model_before, active_provider_before)
        except Exception as restore_error:
            picker_error.add_note(
                "Could not fully restore the primary route after fallback "
                f"selection failed: {restore_error}"
            )
        raise

    # From here onward no identity/import/append failure can strand the temporary picker route.
    _restore_primary_route(model_before, active_provider_before)

    if not new_entry:
        print("\n  No fallback added.")
        return

    # Reload after primary restoration; picker-created providers/credentials remain.
    final_cfg = load_config()
    if _append_entry(final_cfg, new_entry):
        save_config(final_cfg)


def cmd_fallback_sync(args) -> None:
    """Write the model policy's order into ``fallback_providers`` (no picker, no TTY)."""
    from hermes_cli.config import load_config, save_config
    from hermes_cli.fallback_policy import (
        PolicyError, chains_match, derive_chain, drop_primary, load_policy, resolve_policy_path,
    )

    path = resolve_policy_path(getattr(args, "policy", None))
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        chain = derive_chain(load_policy(path))
    except PolicyError as exc:
        print(f"\n  {exc}\n", file=sys.stderr)
        raise SystemExit(2) from None

    config = load_config()
    primary = _extract_fallback_from_model_cfg(config.get("model"))
    chain, skipped = drop_primary(chain, primary)

    print(f"\n  Chain from {path}:")
    if chain:
        _print_chain("Fallback chain", chain, {_identity(entry): "policy" for entry in chain})
    else:
        print("    (no entries — the policy names no fallback model)")
    for entry in skipped:
        print(f"  Skipped {_format_entry(entry)} — it is the live primary model.")

    if dry_run:
        print("\n  Dry run — config.yaml was not touched.\n")
        return

    if chains_match(_read_chain(config), chain):
        print(f"  Already in sync ({_entries(len(chain))}) — config.yaml was not touched.\n")
        return
    _write_chain(config, chain)
    save_config(config)
    print(f"\n  Wrote {_entries(len(chain))} to fallback_providers.")
    print("  Run `hermes fallback list` to view.\n")


def cmd_fallback_remove(args) -> None:
    """Pick an entry from the chain and remove it."""
    from hermes_cli.config import save_config
    config, chain = _load_chain("  No fallback providers configured — nothing to remove.")
    if chain is None:
        return

    # The curses menu owns its own non-TTY guard and numbered fallback; -1 means cancelled.
    from hermes_cli.setup import _curses_prompt_choice
    idx = _curses_prompt_choice("Select a fallback to remove:", [_format_entry(e) for e in chain] + ["Cancel"], 0)
    if idx is None or idx < 0 or idx >= len(chain):
        print("\n  Cancelled — no change.")
        return
    removed = chain.pop(idx)
    _write_chain(config, chain)
    save_config(config)
    print(f"\n  Removed fallback: {_format_entry(removed)}")
    print(f"  Chain is now {_entries(len(chain))} long.\n" if chain else "  Fallback chain is now empty.\n")


def cmd_fallback_clear(args) -> None:
    """Remove all fallback entries (with confirmation)."""
    from hermes_cli.config import save_config
    config, chain = _load_chain("  No fallback providers configured — nothing to clear.")
    if chain is None:
        return
    print()
    _print_chain("Current fallback chain", chain)
    try:
        resp = input("  Clear all entries? [y/N]: ").strip().lower()
    except (KeyboardInterrupt, EOFError):
        print("\n  Cancelled.")
        return
    if resp not in {"y", "yes"}:
        print("  Cancelled — no change.")
        return
    _write_chain(config, [])
    save_config(config)
    print("\n  Fallback chain cleared.\n")


def cmd_fallback(args) -> None:
    """Top-level dispatcher for ``hermes fallback [subcommand]``."""
    sub = getattr(args, "fallback_command", None)
    handler = _SUBCOMMANDS.get(sub)
    if handler is None:
        print(f"Unknown fallback subcommand: {sub}")
        print("Use one of: list, add, sync, remove, clear, check")
        raise SystemExit(2)
    handler(args)


_SUBCOMMANDS = {
    **dict.fromkeys((None, "", "list", "ls"), cmd_fallback_list), "add": cmd_fallback_add,
    "sync": cmd_fallback_sync,
    **dict.fromkeys(("remove", "rm"), cmd_fallback_remove), "clear": cmd_fallback_clear,
    "check": cmd_fallback_check,
}
