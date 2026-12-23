"""The worker-scope sweep: a cgroup whose record is gone is collected, a recorded live one is not.

Measured on one host: a fixture ``gateway run`` lived 3 d 03 h inside
``hermes-worker-proc_0d4c1422c51a.scope`` after the pytest that had spawned it was killed. Its live
sibling ``hermes-worker-proc_a3b4eba3ce5a.scope`` (an audit test-run waiter) carried the same name
shape and a record — the one difference the sweep may read. Nothing here touches the real user
manager (``systemctl`` is a stub on PATH answering from the test's own files) or the real ``/proc``
(the sweep is pointed at a directory this file fills with the pids, cgroups and environments it
wants it to see).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tools import process_registry_scope_sweep as sweep
from terminal_backends.process_registry import ProcessRegistry

pytestmark = pytest.mark.platforms("linux")

LOGGER = "tools.process_registry"


def _install_stub_systemctl(bindir: Path, state: Path) -> None:
    """A ``systemctl`` that lists the units in *state*/units.json and records every stop.

    Written with this interpreter's shebang: the test environment's ``python3`` is not on the
    PATH the stub inherits, and a stub that cannot start reads as "no user manager" in every case.
    """
    bindir.mkdir(parents=True, exist_ok=True)
    script = bindir / "systemctl"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "state = os.environ['FAKE_SYSTEMCTL_STATE']\n"
        "argv = sys.argv[1:]\n"
        "if 'list-units' in argv:\n"
        "    with open(os.path.join(state, 'calls'), 'a') as fh:\n"
        "        fh.write('list-units\\n')\n"
        "    with open(os.path.join(state, 'units.json')) as fh:\n"
        "        names = json.load(fh)\n"
        "    print(json.dumps([{'unit': n, 'load': 'loaded', 'active': 'active',\n"
        "                       'sub': 'running', 'description': 'stub'} for n in names]))\n"
        "    sys.exit(0)\n"
        "if 'stop' in argv:\n"
        "    with open(os.path.join(state, 'stops'), 'a') as fh:\n"
        "        fh.write(argv[-1] + '\\n')\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)


@pytest.fixture(autouse=True)
def _own_the_stub_units(request):
    """The units below are this test's own: the live-system guard lets the stub see their ``stop``.

    The guard refuses a mutating ``systemctl`` verb against any ``hermes-*`` unit unless the test
    declares that it created it (``request.node.live_system_guard_owned_units``); without this the
    stub is never reached and the sweep looks like it did nothing.
    """
    request.node.live_system_guard_owned_units = (
        "hermes-worker-proc_stale.scope",
        "hermes-worker-proc_live.scope",
        "hermes-worker-proc_dead.scope",
        "hermes-worker-proc_sibling.scope",
    )


@pytest.fixture
def fake_manager(tmp_path, monkeypatch):
    """A PATH whose ``systemctl`` answers from ``state``; ``state`` holds units, calls and stops."""
    state = tmp_path / "manager"
    state.mkdir()
    _declare_units(state)
    bindir = tmp_path / "bin"
    _install_stub_systemctl(bindir, state)
    monkeypatch.setenv("FAKE_SYSTEMCTL_STATE", str(state))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return state


def _declare_units(state: Path, *units: str) -> None:
    (state / "units.json").write_text(json.dumps(list(units)), encoding="utf-8")


def _stops(state: Path) -> list[str]:
    path = state / "stops"
    return path.read_text(encoding="utf-8").split() if path.exists() else []


def _list_unit_calls(state: Path) -> int:
    path = state / "calls"
    return len(path.read_text(encoding="utf-8").split()) if path.exists() else 0


@pytest.fixture
def live_child():
    """Spawn real live processes for the sweep to judge, and reap them whatever the test does."""
    spawned: list[subprocess.Popen] = []

    def spawn(home: Path | None = None) -> subprocess.Popen:
        env = dict(os.environ)
        if home is not None:
            env["HERMES_HOME"] = str(home)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], env=env)
        spawned.append(proc)
        return proc

    yield spawn
    for proc in spawned:
        proc.kill()
        proc.wait()


@pytest.fixture
def dead_pid():
    """A pid that is provably gone: a child this fixture waited for."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _fake_proc(root: Path, members: dict[str, list[int]], homes: dict[int, Path],
               *, age_seconds: float = 3600.0) -> str:
    """A ``/proc``-shaped directory: ``<pid>/cgroup`` names the unit, ``<pid>/environ`` the home.

    Each pid directory is stamped *age_seconds* back, which is how the sweep reads a process's age
    (``/proc/<pid>`` mtime); a member younger than the spawn grace is a record that may still be
    landing.
    """
    stamp = time.time() - age_seconds
    for unit, pids in members.items():
        for pid in pids:
            cgroup = root / str(pid) / "cgroup"
            cgroup.parent.mkdir(parents=True, exist_ok=True)
            cgroup.write_text(
                f"0::/user.slice/user-1000.slice/user@1000.service/app.slice/{unit}\n",
                encoding="utf-8",
            )
    for pid, home in homes.items():
        environ = root / str(pid) / "environ"
        environ.parent.mkdir(parents=True, exist_ok=True)
        environ.write_bytes(f"HERMES_HOME={home}\0PATH=/usr/bin\0".encode())
    for pid_dir in root.iterdir():
        if pid_dir.name.isdigit():
            os.utime(pid_dir, (stamp, stamp))
    return str(root)


def _write_records(home: Path, *entries: dict) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "processes.json").write_text(json.dumps(list(entries)), encoding="utf-8")


def _own_home() -> Path:
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home())


def _collected_lines(caplog, unit: str) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if unit in r.getMessage() and "collected" in r.getMessage()]


def test_stale_scope_is_stopped_once_and_logged_with_pid(
        fake_manager, tmp_path, live_child, caplog):
    unit = "hermes-worker-proc_stale.scope"
    _declare_units(fake_manager, unit)
    # The leaked shape: the scope's process is alive, no record anywhere names it.
    orphan = live_child()
    proc_root = _fake_proc(
        tmp_path / "proc", {unit: [orphan.pid]}, {orphan.pid: tmp_path / "deleted-home"})
    caplog.set_level(logging.INFO, logger=LOGGER)

    stopped = sweep.sweep_orphan_scopes(ProcessRegistry(), proc_root=proc_root)

    assert stopped == [unit]
    assert _stops(fake_manager) == [unit], "one stop, by unit name"
    assert _list_unit_calls(fake_manager) == 1, "the sweep reads the manager's units in one call"
    lines = _collected_lines(caplog, unit)
    assert len(lines) == 1, "one line per unit, not one per restart"
    assert str(orphan.pid) in lines[0], "the line names the pid it killed"
    assert "no registry record" in lines[0], "the line names the reason"


def test_scope_whose_record_is_alive_is_left_alone(
        fake_manager, tmp_path, live_child):
    unit = "hermes-worker-proc_live.scope"
    _declare_units(fake_manager, unit)
    home = _own_home()
    worker = live_child(home)
    _write_records(home, {"session_id": "proc_live", "pid": worker.pid,
                          "systemd_unit": unit, "command": "hermes-audit-test-run wait"})
    proc_root = _fake_proc(
        tmp_path / "proc", {unit: [worker.pid]}, {worker.pid: home})

    stopped = sweep.sweep_orphan_scopes(ProcessRegistry(), proc_root=proc_root)

    assert stopped == []
    assert _stops(fake_manager) == []


def test_scope_whose_recorded_pid_is_gone_is_stopped(
        fake_manager, tmp_path, dead_pid, live_child, caplog):
    unit = "hermes-worker-proc_dead.scope"
    _declare_units(fake_manager, unit)
    home = _own_home()
    # The record survived its process (the killed runner's `processes.json`), the cgroup did not
    # empty: a grandchild that left the session keeps it alive.
    _write_records(home, {"session_id": "proc_dead", "pid": dead_pid,
                          "systemd_unit": unit, "command": "run_tests_parallel"})
    survivor = live_child()
    proc_root = _fake_proc(
        tmp_path / "proc", {unit: [survivor.pid]}, {survivor.pid: tmp_path / "no-record"})
    caplog.set_level(logging.INFO, logger=LOGGER)

    stopped = sweep.sweep_orphan_scopes(ProcessRegistry(), proc_root=proc_root)

    assert stopped == [unit]
    assert _stops(fake_manager) == [unit]
    line = _collected_lines(caplog, unit)[0]
    assert str(dead_pid) in line, "the reason names the record's own pid"
    assert "gone" in line


def test_scope_claimed_by_another_homes_record_is_left_alone(
        fake_manager, tmp_path, live_child, caplog):
    """Same name shape as the stale one, different record: another home's ``processes.json``."""
    unit = "hermes-worker-proc_sibling.scope"
    _declare_units(fake_manager, unit)
    other_home = tmp_path / "other-home"
    worker = live_child(other_home)
    _write_records(other_home, {"session_id": "proc_sibling", "pid": worker.pid,
                                "systemd_unit": unit, "command": "hermes-audit-test-run wait"})
    proc_root = _fake_proc(
        tmp_path / "proc", {unit: [worker.pid]}, {worker.pid: other_home})
    caplog.set_level(logging.INFO, logger=LOGGER)

    stopped = sweep.sweep_orphan_scopes(ProcessRegistry(), proc_root=proc_root)

    assert stopped == []
    assert _stops(fake_manager) == []
    assert any(unit in r.getMessage() and str(other_home) in r.getMessage()
               for r in caplog.records), "the left line names the record that claimed it"


def test_a_scope_whose_record_is_still_landing_is_left(
        fake_manager, tmp_path, live_child):
    """A sweep between ``systemd-run`` and the record write must not kill the worker it awaits."""
    unit = "hermes-worker-proc_spawning.scope"
    _declare_units(fake_manager, unit)
    worker = live_child()
    proc_root = _fake_proc(
        tmp_path / "proc", {unit: [worker.pid]}, {worker.pid: tmp_path / "its-home"},
        age_seconds=1.0)

    assert sweep.sweep_orphan_scopes(ProcessRegistry(), proc_root=proc_root) == []
    assert _stops(fake_manager) == []


def test_a_worker_scope_another_subsystem_opened_is_never_considered(
        fake_manager, tmp_path, live_child):
    """A kanban or cron worker scope has the same family name and no record here: never judged."""
    kanban = "hermes-worker-kanban-t_abc-run-1.scope"
    cron = "hermes-worker-cron-0dbde-exec-ff.scope"
    ours = "hermes-worker-proc_stale.scope"
    _declare_units(fake_manager, kanban, cron, ours)
    worker = live_child()
    proc_root = _fake_proc(
        tmp_path / "proc",
        {kanban: [worker.pid], cron: [worker.pid], ours: [worker.pid]},
        {worker.pid: tmp_path / "deleted-home"})

    stopped = sweep.sweep_orphan_scopes(ProcessRegistry(), proc_root=proc_root)

    assert stopped == [ours], "only the registry's own scope family is ever stopped"


def test_no_user_manager_means_no_sweep(fake_manager, tmp_path, monkeypatch):
    _declare_units(fake_manager, "hermes-worker-proc_anything.scope")
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))

    assert sweep.sweep_orphan_scopes(ProcessRegistry(), proc_root=str(tmp_path / "proc")) == []
    assert _stops(fake_manager) == []
