"""``hermes update`` delegating to the host pipeline (hermes_cli/update_host_pipeline.py)."""

import os
from argparse import Namespace

import pytest

import hermes_cli.config
from hermes_cli import update_host_pipeline as pipeline


def _args(**overrides):
    base = dict(gateway=False)
    base.update(overrides)
    return Namespace(**base)


@pytest.fixture
def no_config(monkeypatch):
    monkeypatch.setattr(hermes_cli.config, "load_config", lambda: {})


def test_the_environment_names_the_pipeline_and_splits_like_a_shell(no_config):
    assert pipeline.configured_pipeline({"HERMES_UPDATE_PIPELINE": "bash scripts/host-update.sh"}) == [
        "bash", "scripts/host-update.sh"]


def test_the_config_names_the_pipeline(monkeypatch):
    monkeypatch.setattr(
        hermes_cli.config, "load_config",
        lambda: {"updates": {"pipeline_command": ["scripts/host-update.sh", "--restart"]}})
    assert pipeline.configured_pipeline({}) == ["scripts/host-update.sh", "--restart"]


def test_the_environment_wins_over_the_config(monkeypatch):
    monkeypatch.setattr(
        hermes_cli.config, "load_config", lambda: {"updates": {"pipeline_command": "from-config"}})
    assert pipeline.configured_pipeline({"HERMES_UPDATE_PIPELINE": "from-env"}) == ["from-env"]


def test_no_pipeline_configured_is_none(no_config):
    assert pipeline.configured_pipeline({}) is None


def test_a_plain_update_delegates_with_its_flags(no_config):
    env = {"HERMES_UPDATE_PIPELINE": "scripts/host-update.sh"}
    argv = ["/home/u/.local/bin/hermes", "update", "-y", "--branch", "local/host"]
    command = pipeline.delegation_command(_args(), argv, env)
    assert command is not None
    assert command[0].endswith("scripts/host-update.sh") and os.path.isabs(command[0])
    assert command[1:] == ["-y", "--branch", "local/host"]


def test_a_bare_command_name_is_left_to_path(no_config):
    env = {"HERMES_UPDATE_PIPELINE": "host-update --restart"}
    assert pipeline.delegation_command(_args(), ["hermes", "update"], env) == [
        "host-update", "--restart"]


def test_a_relative_path_that_names_nothing_stays_relative(no_config):
    env = {"HERMES_UPDATE_PIPELINE": "scripts/does-not-exist.sh"}
    assert pipeline.delegation_command(_args(), ["hermes", "update"], env) == [
        "scripts/does-not-exist.sh"]


def test_the_pipelines_own_call_does_not_delegate_again(no_config):
    env = {"HERMES_UPDATE_PIPELINE": "scripts/host-update.sh"}
    argv = ["hermes", "update", "--no-pipeline", "--no-gateway-restart"]
    assert pipeline.delegation_command(_args(), argv, env) is None


@pytest.mark.parametrize("flag", sorted(pipeline.SKIP_FLAGS - {"--no-pipeline"}))
def test_report_only_runs_keep_the_stock_path(no_config, flag):
    env = {"HERMES_UPDATE_PIPELINE": "scripts/host-update.sh"}
    assert pipeline.delegation_command(_args(), ["hermes", "update", flag], env) is None


def test_the_gateways_own_update_keeps_the_stock_path(no_config):
    env = {"HERMES_UPDATE_PIPELINE": "scripts/host-update.sh"}
    argv = ["hermes", "update", "--gateway"]
    assert pipeline.delegation_command(_args(gateway=True), argv, env) is None


def test_the_launcher_shim_still_delegates(no_config):
    """`hermes` runs as `python -c ...`, so argv[0] is the shim, not a hermes path."""
    env = {"HERMES_UPDATE_PIPELINE": "host-update"}
    assert pipeline.delegation_command(_args(), ["-c", "update", "-y"], env) == ["host-update", "-y"]


def test_an_internal_caller_without_the_cli_argv_keeps_the_stock_path(no_config):
    env = {"HERMES_UPDATE_PIPELINE": "scripts/host-update.sh"}
    assert pipeline.delegation_command(_args(), ["hermes", "--tui"], env) is None


def test_delegate_execs_the_pipeline_in_place(no_config, monkeypatch):
    env = {"HERMES_UPDATE_PIPELINE": "scripts/host-update.sh"}
    calls = []

    def fake_execvp(file, argv):
        calls.append((file, argv))

    monkeypatch.setattr(pipeline.os, "execvp", fake_execvp)
    assert pipeline.delegate(_args(), ["hermes", "update", "-y"], env) is True
    assert calls[0][0].endswith("scripts/host-update.sh")
    assert calls[0][1][1:] == ["-y"]


def test_delegate_reports_a_pipeline_it_cannot_start(no_config, monkeypatch):
    env = {"HERMES_UPDATE_PIPELINE": "scripts/host-update.sh"}

    def fake_execvp(file, argv):
        raise FileNotFoundError(file)

    monkeypatch.setattr(pipeline.os, "execvp", fake_execvp)
    with pytest.raises(SystemExit) as exit_info:
        pipeline.delegate(_args(), ["hermes", "update"], env)
    assert "cannot start the host pipeline" in str(exit_info.value.code)


def test_delegate_returns_false_when_nothing_is_configured(no_config):
    assert pipeline.delegate(_args(), ["hermes", "update"], {}) is False
