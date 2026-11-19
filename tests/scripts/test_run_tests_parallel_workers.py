"""The default worker budget of scripts/run_tests_parallel.py.

The runner used to open one pytest subprocess per core. On a shared machine
that is the whole box: measured on four cores, a second suite beside the first
doubled both wall times and pushed the slowest files into the per-file cap,
which is a false failure rather than a slow one. The default is now half the
cores, so one run leaves the machine usable for the editor, the compositor and
a second card; ``HERMES_TEST_WORKERS`` and ``-j`` still ask for more on purpose.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_RUNNER_PATH = REPO_ROOT / "scripts" / "run_tests_parallel.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("run_tests_parallel", _RUNNER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_default_workers_is_half_the_cores(monkeypatch) -> None:
    mod = _load_runner()
    monkeypatch.setattr(mod.os, "cpu_count", lambda: 4)
    assert mod._default_workers() == 2
    monkeypatch.setattr(mod.os, "cpu_count", lambda: 8)
    assert mod._default_workers() == 4


def test_default_workers_never_reaches_zero(monkeypatch) -> None:
    mod = _load_runner()
    monkeypatch.setattr(mod.os, "cpu_count", lambda: 1)
    assert mod._default_workers() == 1
    # An unknown core count falls back to four cores, still halved.
    monkeypatch.setattr(mod.os, "cpu_count", lambda: None)
    assert mod._default_workers() == 2
