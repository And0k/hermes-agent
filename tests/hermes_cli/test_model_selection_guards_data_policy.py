"""Tests for the data-policy guard's non-interactive acknowledgement."""

import pytest

from agent.models_dev import ModelInfo
from hermes_cli.model_selection_guards import selection_warnings

CONTRIBUTOR = "muse-spark-1.3-contributor"
ORDINARY = "deepseek-v4.1-flash"


def _patch_config(monkeypatch, security=None):
    config = {} if security is None else {"security": security}
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: config)


def _data_policy_kinds(model_name, **kwargs):
    return [w.kind for w in selection_warnings(model_name, **kwargs)]


def test_flag_absent_warns_on_contributor_only(monkeypatch):
    _patch_config(monkeypatch)

    assert "data_policy" in _data_policy_kinds(CONTRIBUTOR, provider="custom")
    assert "data_policy" not in _data_policy_kinds(ORDINARY)


def test_flag_true_suppresses_data_policy_warning(monkeypatch):
    _patch_config(
        monkeypatch, {"allow_data_training_tiers_noninteractive": True}
    )

    assert "data_policy" not in _data_policy_kinds(CONTRIBUTOR, provider="custom")


@pytest.mark.parametrize("ack", [False, "true"])
def test_flag_must_be_literal_boolean_true(monkeypatch, ack):
    _patch_config(monkeypatch, {"allow_data_training_tiers_noninteractive": ack})

    assert "data_policy" in _data_policy_kinds(CONTRIBUTOR, provider="custom")


def test_flag_true_leaves_cost_guard_working(monkeypatch):
    _patch_config(
        monkeypatch, {"allow_data_training_tiers_noninteractive": True}
    )
    info = ModelInfo(
        id=CONTRIBUTOR,
        name=CONTRIBUTOR,
        family="",
        provider_id="anthropic",
        cost_input=50.0,
        cost_output=200.0,
    )

    kinds = _data_policy_kinds(
        CONTRIBUTOR, provider="anthropic", model_info=info
    )

    assert "cost" in kinds
    assert "data_policy" not in kinds


def test_unreadable_config_keeps_the_warning(monkeypatch):
    def _boom():
        raise RuntimeError("config unavailable")

    monkeypatch.setattr("hermes_cli.config.load_config", _boom)

    assert "data_policy" in _data_policy_kinds(CONTRIBUTOR, provider="custom")
