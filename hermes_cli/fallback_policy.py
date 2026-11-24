"""Derive the fallback chain from the owner's model policy.

``hermes fallback sync`` exists because the priority order already has an owner: a JSON policy
written outside Hermes (``default`` first, then ``fallback``). Until now the only way into
``fallback_providers`` was the interactive ``hermes model`` picker, so a machine could not be told
"fail over in this order" — and on 2026-11-21 a 502 on the primary had nothing to fail over to.

This module is the policy's only reader. It never invents a catalogue; a policy model resolves to a
provider in one of three ways:

* a ``provider:model`` string — both halves are named directly (the first ``":"`` splits them);
* an object carrying ``provider`` and ``model`` — authoritative as written;
* a bare model name — looked up in ``catalog.models``, the policy's own mapping: the model may be
  written in any harness's dialect (``cmd``, ``hermes``, ``opencode``, ``pi``), and the provider
  plus the model name this CLI sends come from that entry's ``hermes`` spelling.

Anything else raises :class:`PolicyError` naming the model, so a silently shorter chain is never
the result of an unmapped entry.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Optional

from agent.backend_identity import BackendIdentity, same_deployment
from hermes_cli.fallback_config import _normalize_provider_id

#: The audit writes the owner's priority order here; ``--policy`` overrides it.
DEFAULT_POLICY_PATH = Path("~/.config/hermes-audit/model-policy.json")

#: Policy keys that carry chain entries, in priority order.
_ORDER_KEYS = ("default", "fallback")


class PolicyError(Exception):
    """A policy that cannot be read, or a model that cannot be resolved to one provider."""


def resolve_policy_path(path: str | Path | None) -> Path:
    """Expand ``--policy`` (or the default path) into a concrete file path."""
    return Path(path).expanduser() if path else DEFAULT_POLICY_PATH.expanduser()


def load_policy(path: Path) -> dict[str, Any]:
    """Read the policy JSON; every failure names the file."""
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise PolicyError(f"cannot read the model policy at {path}: {exc.strerror or exc}") from exc
    try:
        policy = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PolicyError(f"the model policy at {path} is not valid JSON: {exc}") from exc
    if not isinstance(policy, dict):
        raise PolicyError(f"the model policy at {path} must be a JSON object")
    return policy


def entry_identity(entry: dict[str, Any]) -> BackendIdentity:
    """Deployment identity of a ``{provider, model, base_url?}`` chain entry."""
    return BackendIdentity.build(
        provider=entry.get("provider"), model=entry.get("model"), base_url=entry.get("base_url")
    )


def chains_match(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> bool:
    """Do two chains hold the same deployments in the same order?"""
    return [entry_identity(entry) for entry in left] == [entry_identity(entry) for entry in right]


def drop_primary(
    chain: list[dict[str, Any]], primary: Optional[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split *chain* into ``(kept, skipped)``; the live primary's own deployment is skipped.

    A provider cannot fall back to itself, and the policy's first entry is usually exactly the
    model ``config.yaml`` already runs.
    """
    if not primary:
        return list(chain), []
    primary_identity = entry_identity(primary)
    kept: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for entry in chain:
        target = skipped if same_deployment(primary_identity, entry_identity(entry)) else kept
        target.append(entry)
    return kept, skipped


def derive_chain(policy: dict[str, Any]) -> list[dict[str, Any]]:
    """The policy's chain in policy order, deduplicated by deployment identity.

    Raises :class:`PolicyError` when a model cannot be resolved to exactly one provider.
    """
    catalog = _catalog_map(policy)
    chain: list[dict[str, Any]] = []
    seen: set[BackendIdentity] = set()
    for raw in _iter_policy_entries(policy):
        entry = _resolve_entry(raw, catalog)
        identity = entry_identity(entry)
        if identity in seen:
            continue
        seen.add(identity)
        chain.append(entry)
    return chain


def _iter_policy_entries(policy: dict[str, Any]) -> Iterable[Any]:
    for key in _ORDER_KEYS:
        value = policy.get(key)
        if value is None:
            continue
        if isinstance(value, (str, dict)):
            value = [value]
        if not isinstance(value, list):
            raise PolicyError(
                f"model policy key '{key}' must be a list, a string or an object, "
                f"not {type(value).__name__}"
            )
        yield from value


def _catalog_map(policy: dict[str, Any]) -> dict[str, set[tuple[str, str]]]:
    """Lowercased model reference -> ``(provider, hermes model)`` pairs the policy maps it to.

    A catalog entry carries one spelling per harness (``cmd``, ``hermes``, ``opencode``, ``pi``);
    they all name the same model, and only the ``hermes`` spelling's prefix is a provider for this
    CLI. Every spelling and every spelling's model segment is registered, so an entry written in
    another harness's dialect (``opencode-go/model``) resolves to that provider *and* to the model
    name this CLI sends.
    """
    catalog = policy.get("catalog")
    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, dict):
        return {}
    mapping: dict[str, set[tuple[str, str]]] = {}
    for spec in models.values():
        if isinstance(spec, dict):
            hermes_spelling = spec.get("hermes")
            if not isinstance(hermes_spelling, str):
                continue
            provider, hermes_model = _split_qualified(hermes_spelling)
            spellings = [value for value in spec.values() if isinstance(value, str)]
        elif isinstance(spec, str):
            provider, hermes_model = _split_qualified(spec)
            spellings = [spec]
        else:
            continue
        if not provider or not hermes_model:
            continue
        target = (_normalize_provider_id(provider), hermes_model)
        for spelling in spellings:
            mapping.setdefault(spelling.strip().lower(), set()).add(target)
            segment = _model_segment(spelling)
            if segment:
                mapping.setdefault(segment.lower(), set()).add(target)
    return mapping


def _split_qualified(value: str) -> tuple[str, str]:
    """``"opencode-go:model"`` -> ``("opencode-go", "model")``; ``("", value)`` when unqualified."""
    provider, sep, model = value.partition(":")
    provider, model = provider.strip(), model.strip()
    if not sep or not provider or not model:
        return "", value
    return provider, model


def _model_segment(value: str) -> str:
    """The model half of a harness spelling, whose separator is ``:`` or ``/``."""
    for separator in (":", "/"):
        head, found, tail = value.partition(separator)
        if found and head.strip() and tail.strip():
            return tail.strip()
    return ""


def _resolve_bare(model: str, catalog: dict[str, set[tuple[str, str]]]) -> tuple[str, str]:
    targets = catalog.get(model.lower()) or set()
    if len(targets) == 1:
        return next(iter(targets))
    if not targets:
        raise PolicyError(
            f"cannot resolve the policy model '{model}' to a provider: nothing in the policy maps "
            "it (write 'provider:model' in the policy, or add a catalog.models entry whose "
            "'hermes' value is 'provider:model')"
        )
    raise PolicyError(
        f"cannot resolve the policy model '{model}' to one provider: the policy catalog maps it to "
        + ", ".join(sorted({provider for provider, _model in targets}))
    )


def _resolve_entry(raw: Any, catalog: dict[str, set[tuple[str, str]]]) -> dict[str, Any]:
    if isinstance(raw, str):
        return _entry_from_parts("", raw, {}, catalog)
    if isinstance(raw, dict):
        model = str(raw.get("model") or "").strip()
        if not model:
            raise PolicyError(f"policy entry {raw!r} names no model")
        extra = {
            key: str(raw[key]).strip()
            for key in ("base_url", "api_mode")
            if str(raw.get(key) or "").strip()
        }
        return _entry_from_parts(str(raw.get("provider") or "").strip(), model, extra, catalog)
    raise PolicyError(f"policy entry {raw!r} is neither a model name nor an object")


def _entry_from_parts(
    provider: str, model: str, extra: dict[str, str], catalog: dict[str, set[tuple[str, str]]]
) -> dict[str, Any]:
    qualified_provider, bare_model = _split_qualified(model)
    if qualified_provider:
        if provider and _normalize_provider_id(provider) != _normalize_provider_id(qualified_provider):
            raise PolicyError(
                f"the policy model '{model}' names provider '{qualified_provider}' but the entry "
                f"says '{provider}'"
            )
        provider, model = provider or qualified_provider, bare_model
    if not provider:
        provider, model = _resolve_bare(model, catalog)
    entry: dict[str, Any] = {"provider": provider, "model": model}
    entry.update(extra)
    return entry
