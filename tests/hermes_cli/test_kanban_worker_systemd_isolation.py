"""Optional per-worker CPU cap (kanban.worker_cpu_quota) inside the ONE restart-safe scope.

Regression for hermes-agent#6 review: no second nested ``systemd-run``, default OFF,
invalid values ignored with a warning (never fail every spawn).
"""
from __future__ import annotations

import subprocess
import sys
from unittest.mock import patch

import pytest

from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_worker_scope as kws
from tools import process_registry as pr
from tests.hermes_cli import test_kanban_gateway_restart_handoff as _handoff

worker_setup = _handoff.worker_setup


def _cfg(value):
    return patch("hermes_cli.config.load_config_readonly", return_value={"kanban": {"worker_cpu_quota": value}})


class TestWorkerScopeProperties:
    @pytest.mark.parametrize("value", [None, ""])
    def test_off_by_default(self, value):
        with _cfg(value):
            assert kws.worker_scope_properties() == []

    @pytest.mark.parametrize("cfg", [None, {}, {"kanban": None}, {"kanban": {}}])
    def test_off_when_config_missing(self, cfg):
        with patch("hermes_cli.config.load_config_readonly", return_value=cfg):
            assert kws.worker_scope_properties() == []

    def test_valid_quota(self):
        with _cfg("200%"):
            assert kws.worker_scope_properties() == ["CPUQuota=200%"]

    @pytest.mark.parametrize("bad", ["abc", "200", "0%", "-5%", "1.5%", 100, "100% ; rm", "%"])
    def test_invalid_is_ignored_and_warned(self, bad, caplog):
        with _cfg(bad), caplog.at_level("WARNING"):
            assert kws.worker_scope_properties() == []
        assert any("worker_cpu_quota" in r.getMessage() for r in caplog.records)

    def test_unreadable_config_is_warned_not_raised(self, caplog):
        with patch("hermes_cli.config.load_config_readonly", side_effect=OSError("boom")), caplog.at_level("WARNING"):
            assert kws.worker_scope_properties() == []
        assert any("unreadable" in r.getMessage() for r in caplog.records)


def test_scope_builder_adds_properties_in_single_systemd_run():
    argv = pr._systemd_scope_argv("/usr/bin/systemd-run", "u", "worker", extra_properties=["CPUQuota=100%"])
    assert argv.count("/usr/bin/systemd-run") == 1
    sep = argv.index("--")
    assert ["--property", "CPUQuota=100%"] == argv[argv.index("CPUQuota=100%") - 1 : argv.index("CPUQuota=100%") + 1]
    assert argv.index("CPUQuota=100%") < sep and argv[sep + 1 :] == ["worker"]
    assert "CPUQuota=100%" not in pr._systemd_scope_argv("/usr/bin/systemd-run", "u", "worker")


def _managed_spawn(worker_setup, monkeypatch, quota):
    workspace, task = worker_setup
    spawned: list[list[str]] = []

    class FakeProc:
        pid = 4242

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: spawned.append(list(cmd)) or FakeProc())
    monkeypatch.setenv("INVOCATION_ID", "managed-gateway-test")
    monkeypatch.setattr("tools.process_registry._is_supervised_gateway_process", lambda: True)
    monkeypatch.setattr("tools.process_registry._systemd_run_user_scope_available", lambda: True)
    monkeypatch.setattr("tools.process_registry._worker_memory_max_bytes", lambda: 536_870_912)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/systemd-run")
    with _cfg(quota):
        assert kbd._default_spawn(task, str(workspace)) == 4242
    return spawned[-1]


@pytest.mark.platforms("linux")
def test_managed_spawn_puts_cap_in_the_single_scope(worker_setup, monkeypatch):
    cmd = _managed_spawn(worker_setup, monkeypatch, "100%")
    assert cmd.count("/usr/bin/systemd-run") == 1  # no nested second scope
    sep = cmd.index("--")
    assert "CPUQuota=100%" in cmd[:sep] and "MemoryMax=536870912" in cmd[:sep]
    assert cmd[sep + 1 :] == [sys.executable, "-m", "hermes_cli.kanban_worker_client"]


@pytest.mark.platforms("linux")
def test_managed_spawn_default_has_no_cpu_cap(worker_setup, monkeypatch):
    cmd = _managed_spawn(worker_setup, monkeypatch, None)
    assert not any(a.startswith("CPUQuota=") for a in cmd)
    assert "MemoryMax=536870912" in cmd


@pytest.mark.platforms("linux")
def test_managed_spawn_invalid_quota_does_not_break_spawn(worker_setup, monkeypatch):
    cmd = _managed_spawn(worker_setup, monkeypatch, "200")
    assert not any(a.startswith("CPUQuota=") for a in cmd)
    assert cmd.count("/usr/bin/systemd-run") == 1
