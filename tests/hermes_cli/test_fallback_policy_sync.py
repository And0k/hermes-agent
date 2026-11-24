"""Tests for `hermes fallback sync`: the model policy owns the chain's order.

Regression for 2026-11-21: the primary answered 502 for hours, the turn retried five times and
asked for `/retry`, because `fallback_providers` was empty and `hermes fallback add` only ran an
interactive picker — a machine could not be told "fail over in this order".
"""
from __future__ import annotations

import json
import types
from pathlib import Path

import pytest
import hermes_yaml as yaml


@pytest.fixture()
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return tmp_path


def _write_config(home: Path, data: dict) -> None:
    (home / ".hermes" / "config.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def _read_config(home: Path) -> dict:
    return yaml.safe_load((home / ".hermes" / "config.yaml").read_text(encoding="utf-8")) or {}


def _write_policy(tmp_path: Path, policy: dict) -> Path:
    path = tmp_path / "model-policy.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    return path


def _sync(policy_path: Path, *, dry_run: bool = False) -> None:
    from hermes_cli.fallback_cmd import cmd_fallback_sync
    cmd_fallback_sync(types.SimpleNamespace(policy=str(policy_path), dry_run=dry_run))


# Three models in one priority order; two bare names the policy catalog maps to a provider, one
# ``provider:model`` string as the audit writes its own ``fallback`` list.
POLICY = {
    "default": ["claude-opus-4-6", "gpt-5.4"],
    "catalog": {
        "models": {
            "opus": {"hermes": "anthropic:claude-opus-4-6"},
            "gpt": {"hermes": "openrouter:gpt-5.4"},
        }
    },
    "fallback": [{"instance": "hermes_acp", "model": "nous:Hermes-4"}],
}

EXPECTED_CHAIN = [
    {"provider": "anthropic", "model": "claude-opus-4-6"},
    {"provider": "openrouter", "model": "gpt-5.4"},
    {"provider": "nous", "model": "Hermes-4"},
]


def test_policy_order_becomes_the_chain_and_a_second_run_is_idempotent(isolated_home, capsys):
    _write_config(isolated_home, {"model": {"provider": "qwen", "default": "qwen3-max"}})
    policy_path = _write_policy(isolated_home, POLICY)

    _sync(policy_path)
    assert _read_config(isolated_home)["fallback_providers"] == EXPECTED_CHAIN

    first = (isolated_home / ".hermes" / "config.yaml").read_text(encoding="utf-8")
    capsys.readouterr()
    _sync(policy_path)

    assert "Already in sync" in capsys.readouterr().out
    assert (isolated_home / ".hermes" / "config.yaml").read_text(encoding="utf-8") == first


def test_policy_without_default_and_fallback_leaves_the_chain_empty(isolated_home):
    _write_config(isolated_home, {
        "model": {"provider": "qwen", "default": "qwen3-max"},
        "fallback_providers": [{"provider": "nous", "model": "stale-entry"}],
    })
    policy_path = _write_policy(isolated_home, {"provider": "cmd_acp", "staged": {"explore": "beam-free"}})

    _sync(policy_path)

    from hermes_cli.fallback_config import get_fallback_chain
    assert get_fallback_chain(_read_config(isolated_home)) == []


def test_dry_run_prints_the_chain_and_writes_nothing(isolated_home, capsys):
    _write_config(isolated_home, {"model": {"provider": "qwen", "default": "qwen3-max"}})
    policy_path = _write_policy(isolated_home, POLICY)
    before = (isolated_home / ".hermes" / "config.yaml").read_text(encoding="utf-8")

    _sync(policy_path, dry_run=True)

    out = capsys.readouterr().out
    for entry in EXPECTED_CHAIN:
        assert entry["model"] in out
    assert "Dry run" in out
    assert "Wrote" not in out
    assert (isolated_home / ".hermes" / "config.yaml").read_text(encoding="utf-8") == before
    assert _read_config(isolated_home).get("fallback_providers") in (None, [])


def test_list_names_each_entrys_source(isolated_home, capsys):
    _write_config(isolated_home, {"model": {"provider": "qwen", "default": "qwen3-max"}})
    policy_path = _write_policy(isolated_home, POLICY)
    _sync(policy_path)

    from hermes_cli.fallback_cmd import cmd_fallback_add, cmd_fallback_list
    cmd_fallback_add(types.SimpleNamespace(provider="deepinfra", model="hand-picked"))
    capsys.readouterr()
    cmd_fallback_list(types.SimpleNamespace(policy=str(policy_path)))

    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip().startswith(("1.", "2.", "3.", "4."))]
    assert len(lines) == 4
    assert [("policy" in line) for line in lines] == [True, True, True, False]
    assert "manual" in lines[3]


def test_unmapped_model_is_an_error_naming_the_model(isolated_home, capsys):
    _write_config(isolated_home, {"model": {"provider": "qwen", "default": "qwen3-max"}})
    policy_path = _write_policy(isolated_home, {"default": ["ghost-model-9000"]})

    with pytest.raises(SystemExit) as exc_info:
        _sync(policy_path)

    assert exc_info.value.code == 2
    assert "ghost-model-9000" in capsys.readouterr().err
    assert _read_config(isolated_home).get("fallback_providers") in (None, [])


def test_the_live_primary_is_skipped_rather_than_fallen_back_to(isolated_home, capsys):
    _write_config(isolated_home, {"model": {"provider": "anthropic", "default": "claude-opus-4-6"}})
    policy_path = _write_policy(isolated_home, POLICY)

    _sync(policy_path)

    out = capsys.readouterr().out
    assert "Skipped" in out and "claude-opus-4-6" in out
    assert _read_config(isolated_home)["fallback_providers"] == EXPECTED_CHAIN[1:]


def test_add_provider_model_entry_is_non_interactive(isolated_home):
    _write_config(isolated_home, {"model": {"provider": "qwen", "default": "qwen3-max"}})

    from hermes_cli.fallback_cmd import cmd_fallback_add
    cmd_fallback_add(types.SimpleNamespace(
        provider="openrouter", model="anthropic/claude-sonnet-4.6",
        base_url="https://openrouter.ai/api/v1", api_mode="chat_completions",
    ))

    assert _read_config(isolated_home)["fallback_providers"] == [{
        "provider": "openrouter",
        "model": "anthropic/claude-sonnet-4.6",
        "base_url": "https://openrouter.ai/api/v1",
        "api_mode": "chat_completions",
    }]


def test_add_rejects_a_lone_provider_flag(isolated_home, capsys):
    _write_config(isolated_home, {"model": {"provider": "qwen", "default": "qwen3-max"}})

    from hermes_cli.fallback_cmd import cmd_fallback_add
    with pytest.raises(SystemExit) as exc_info:
        cmd_fallback_add(types.SimpleNamespace(provider="openrouter", model=None))

    assert exc_info.value.code == 2
    assert "--model" in capsys.readouterr().err


def test_catalog_resolves_another_harness_dialect(isolated_home):
    """The audit's `fallback` list spells models in the opencode dialect; the hermes spelling decides.

    Both the bare `default` model and the slash-qualified `fallback` entry must land on one
    canonical deployment, so the chain holds it once.
    """
    _write_config(isolated_home, {"model": {"provider": "qwen", "default": "qwen3-max"}})
    policy_path = _write_policy(isolated_home, {
        "default": ["deepseek-v4.1-flash"],
        "fallback": [{"instance": "opencode_local", "model": "opencode-go/deepseek-v4.1-flash"}],
        "catalog": {"models": {"deepseek-flash": {
            "cmd": "deepseek/deepseek-v4.1-flash",
            "hermes": "opencode-go:deepseek-v4.1-flash",
            "opencode": "opencode-go/deepseek-v4.1-flash",
        }}},
    })

    _sync(policy_path)

    assert _read_config(isolated_home)["fallback_providers"] == [
        {"provider": "opencode-go", "model": "deepseek-v4.1-flash"},
    ]


def test_entry_object_keeps_its_endpoint(isolated_home):
    _write_config(isolated_home, {"model": {"provider": "qwen", "default": "qwen3-max"}})
    policy_path = _write_policy(isolated_home, {"default": [{
        "provider": "openrouter",
        "model": "anthropic/claude-sonnet-4.6",
        "base_url": "https://openrouter.ai/api/v1",
        "api_mode": "chat_completions",
    }]})

    _sync(policy_path)

    assert _read_config(isolated_home)["fallback_providers"] == [{
        "provider": "openrouter",
        "model": "anthropic/claude-sonnet-4.6",
        "base_url": "https://openrouter.ai/api/v1",
        "api_mode": "chat_completions",
    }]
