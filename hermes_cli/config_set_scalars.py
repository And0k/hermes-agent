"""Scalar coercion and value refusals for ``hermes config set`` string arguments.

Two jobs, both about the value a set stores: coerce a ``bool``/``None``/``int``/``float`` word, and
refuse a word the key's only owner does not accept (``approvals.mode`` reads
:data:`hermes_cli.approval_mode.VALID_APPROVAL_MODES`).
"""

from decimal import Decimal, InvalidOperation
from typing import Optional

from hermes_cli.approval_mode import VALID_APPROVAL_MODES


def _coerce_int(value: str):
    """int(value) for a clean integer literal (signs/whitespace/underscores OK), else None."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_float(value: str):
    """``float(value)`` only when the conversion preserves its decimal value; NaN/inf rejected.
    Decimal-looking identifiers more precise than a binary float must stay strings."""
    try:
        f = float(value)
        if f != f or f in (float("inf"), float("-inf")) or Decimal(value) != Decimal(str(f)):
            return None
    except (TypeError, ValueError, InvalidOperation):
        return None
    return f


_SCALAR_WORDS = {
    'true': True, 'yes': True, 'on': True,
    'false': False, 'no': False, 'off': False,
    # YAML null. Many DEFAULT_CONFIG leaves are "null/absent = off"; without this,
    # ``config set X null`` stored the truthy string "null" and the feature could never be cleared.
    'null': None, 'none': None, '~': None}


# String-valued settings whose documented values still include the legacy YAML booleans
# (``updates.pre_update_backup``: true -> full, false -> off). ``config set`` writes ``true``/``false``
# there as booleans, not as the quoted strings the YAML writer would otherwise emit (#137183).
_LEGACY_BOOLEAN_CONFIG_KEYS = frozenset({"updates.pre_update_backup", "compression.codex_responses_native"})


def _legacy_boolean_word(key: str, value: str) -> Optional[bool]:
    """``True``/``False`` for a literal ``true``/``false`` on a :data:`_LEGACY_BOOLEAN_CONFIG_KEYS`
    key, else None. Only those two words: mode names (``off``, ``quick``), the other YAML 1.1
    boolean spellings (``on``, ``yes``, ``no``) and ``null`` stay the strings they were."""
    word = value.strip().lower() if key in _LEGACY_BOOLEAN_CONFIG_KEYS else None
    return {"true": True, "false": False}.get(word) if word else None


def _quoted_bool(stripped: str) -> Optional[bool]:
    """The bool a quoted boolean word spells (``'"true"'`` -> True), else None. Shell-quoted
    YAML scalars (``hermes config set gateway.strict '"true"'``) arrive with the quotes as literal
    characters; stored verbatim on a bool-schema key, readers saw an unknown string and fell back
    to the knob's default (#143009: strict media delivery silently stayed off)."""
    if len(stripped) < 2 or stripped[0] != stripped[-1] or stripped[0] not in ("'", '"'):
        return None
    word = _SCALAR_WORDS.get(stripped[1:-1].strip().lower())
    return word if isinstance(word, bool) else None


# Keys whose only valid words are fixed. A reader that falls back on an unknown value would otherwise
# take a typo silently and behave as some other mode — ``approvals.mode: deny`` loads as 'manual' with
# a warning on every turn — so the mistake fails at the write and names the valid set.
_VALUE_CHOICES: dict[str, tuple[str, ...]] = {"approvals.mode": VALID_APPROVAL_MODES}


def checked_value(key: str, value: str) -> str:
    """The value ``config set`` may store for a key whose words are fixed, or a refusal naming them.

    The set is the owner's, never a copy: ``approvals.mode`` reads ``VALID_APPROVAL_MODES`` from
    `hermes_cli.approval_mode`, the module that also answers ``/approvals``.
    """
    choices = _VALUE_CHOICES.get(key.strip())
    if choices is not None and str(value).strip().lower() not in choices:
        from hermes_cli.config import _exit_invalid  # late: the facade imports this module
        _exit_invalid(f"✗ Invalid value for {key}: {value!r} — valid values: {', '.join(choices)}.")
    return value
