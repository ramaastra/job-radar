import json
import os
import socket
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import job_radar as jr
import job_radar_db as db
import job_radar_pipeline as pipeline
import job_radar_scheduler as scheduler


def _runner(output="", code=0):
    return lambda argv, **kwargs: subprocess.CompletedProcess(argv, code, output, "")


def _scheduler_config(tmp_path, *, db_path=None, pipeline_state=None, calendar=scheduler.DEFAULT_CALENDAR):
    root = scheduler.ROOT
    conda = tmp_path / "conda" / "bin"
    conda.mkdir(parents=True)
    python = conda / "python"
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o700)
    runtime = tmp_path / "run-user"
    runtime.mkdir()
    config_path = tmp_path / "scheduler.local.toml"
    daily = root / "config" / "daily.toml"
    values = {
        "repository_directory": root,
        "conda_bin_directory": conda,
        "nvm_bin_directory": tmp_path / "nvm" / "bin",
        "job_radar_executable": "/bin/true",
        "gws_executable": "/bin/true",
        "database_path": db_path or (tmp_path / "daily.sqlite3"),
        "pipeline_output_directory": tmp_path / "pipeline-output",
        "pipeline_state_directory": pipeline_state or (tmp_path / "pipeline-state"),
        "scheduler_state_directory": tmp_path / "scheduler-state",
        "calendar_expression": calendar,
        "execution_timeout_seconds": 900,
        "runtime_directory": runtime,
        "session_bus_address": f"unix:path={runtime / 'bus'}",
        "desktop_session_type": "wayland",
        "wayland_display": "wayland-test-0",
        "daily_config_path": daily,
    }
    config_path.write_text("[scheduler]\n" + "\n".join(
        f'{key} = {json.dumps(str(value))}' if isinstance(value, Path) else
        f'{key} = {json.dumps(value)}' if isinstance(value, str) else f"{key} = {value}"
        for key, value in values.items()) + "\n", encoding="utf-8")
    return config_path, values


def _load(config_path):
    return scheduler.load_config(config_path, runner=_runner("valid"), systemd_analyze="/bin/true")


def _fake_diagnostics(monkeypatch, ready=True):
    monkeypatch.setattr(scheduler, "diagnostics", lambda *args, **kwargs: {
        "ready_for_scheduled_attempt": ready, "daily_plan_error": "synthetic preflight unavailable" if not ready else None})
    monkeypatch.setattr(scheduler.pipeline, "plan_daily", lambda **kwargs: {"offline": True})


def test_scheduler_config_validates_paths_calendar_timeout_and_session_address(tmp_path):
    path, _ = _scheduler_config(tmp_path)
    loaded = scheduler.load_config(path, runner=_runner("normalized"), systemd_analyze="/bin/true")
    assert loaded["python_executable"].name == "python"
    assert loaded["calendar_description"] == "normalized"
    raw = path.read_text(encoding="utf-8").replace('execution_timeout_seconds = 900', 'execution_timeout_seconds = 901')
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(scheduler.SchedulerError, match="execution_timeout_seconds"):
        scheduler.load_config(path, runner=_runner("ok"), systemd_analyze="/bin/true")


def test_scheduler_config_rejects_bad_calendar_and_bus_mismatch(tmp_path):
    path, _ = _scheduler_config(tmp_path)
    with pytest.raises(scheduler.SchedulerError, match="rejected"):
        scheduler.load_config(path, runner=_runner("", 1), systemd_analyze="/bin/true")
    path, _ = _scheduler_config(tmp_path / "other")
    path.write_text(path.read_text().replace("unix:path=", "tcp:host="), encoding="utf-8")
    with pytest.raises(scheduler.SchedulerError, match="unix:path"):
        scheduler.load_config(path, runner=_runner("ok"), systemd_analyze="/bin/true")


def test_unit_rendering_is_user_oneshot_explicit_and_has_no_retry_or_activation(tmp_path):
    path, _ = _scheduler_config(tmp_path)
    config = _load(path)
    units = scheduler.render_units(config)
    service = units[scheduler.SERVICE_NAME]
    timer = units[scheduler.TIMER_NAME]
    assert "Type=oneshot" in service and "--scheduled --live" in service
    assert str(config["python_executable"]) in service and str(config["job_radar_executable"]) in service
    assert "TimeoutStartSec=900s" in service and "KillSignal=SIGINT" in service
    assert f"WorkingDirectory={config['repository_directory']}" in service
    assert f'WorkingDirectory="{config["repository_directory"]}"' not in service
    assert "Restart=no" in service and "SuccessExitStatus=4" in service
    assert "Persistent=true" in timer and "WakeSystem=false" in timer
    assert "OnCalendar=*-*-* 08:00:00 Asia/Makassar" in timer
    assert "WantedBy=timers.target" in timer and f"Unit={scheduler.SERVICE_NAME}" in timer
    assert f"Requires={scheduler.SERVICE_NAME}" not in timer
    assert "systemctl" not in service and "enable" not in timer


def test_unit_working_directory_with_spaces_uses_systemd_path_escaping(tmp_path):
    path, values = _scheduler_config(tmp_path)
    values["repository_directory"] = Path("/tmp/Job Radar Checkout")
    rendered = scheduler.render_units({**_load(path), **values})[scheduler.SERVICE_NAME]
    assert r"WorkingDirectory=/tmp/Job\x20Radar\x20Checkout" in rendered


def test_render_install_activation_separation_no_overwrite_and_safe_uninstall(tmp_path):
    path, _ = _scheduler_config(tmp_path)
    config = _load(path)
    unit_dir = tmp_path / "rendered"
    rendered = scheduler.render_to_directory(path, unit_dir, runner=_runner("ok"), systemd_analyze="/bin/true")
    assert rendered["rendered"] and rendered["activated"] is False
    with pytest.raises(scheduler.SchedulerError, match="already exist"):
        scheduler.render_to_directory(path, unit_dir, runner=_runner("ok"), systemd_analyze="/bin/true")
    install_dir = tmp_path / "user-systemd"
    install_dir.mkdir(mode=0o750)
    install_dir.chmod(0o750)
    installed = scheduler.install_units(config, install_dir)
    assert installed["activated"] is False and installed["daemon_reloaded"] is False
    assert install_dir.stat().st_mode & 0o777 == 0o750
    with pytest.raises(scheduler.SchedulerError, match="refusing to overwrite"):
        scheduler.install_units(config, tmp_path / "user-systemd")
    removed = scheduler.uninstall_units(tmp_path / "user-systemd")
    assert len(removed["removed"]) == 2 and not list((tmp_path / "user-systemd").glob("*.service"))


def test_uninstall_refuses_unrelated_systemd_unit(tmp_path):
    target = tmp_path / scheduler.SERVICE_NAME
    target.write_text("[Unit]\nDescription=Unrelated unit\n", encoding="utf-8")
    with pytest.raises(scheduler.SchedulerError, match="nothing was removed"):
        scheduler.uninstall_units(tmp_path)
    assert target.exists()


def test_systemd_unit_validation_is_read_only_and_bounded(tmp_path):
    path, _ = _scheduler_config(tmp_path)
    scheduler.render_to_directory(path, tmp_path / "units", runner=_runner("ok"), systemd_analyze="/bin/true")
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "units verified", "")
    result = scheduler.validate_units(tmp_path / "units", runner=run, systemd_analyze="/bin/true")
    assert result["valid"] and "verify" in calls[0][0]
    assert calls[0][1]["timeout"] == 10


def _secret_runner(alias='o "/org/freedesktop/secrets/collection/login"', locked="b false"):
    def run(argv, **kwargs):
        if "ReadAlias" in argv:
            return subprocess.CompletedProcess(argv, 0, alias, "")
        if "get-property" in argv:
            return subprocess.CompletedProcess(argv, 0, locked, "")
        return subprocess.CompletedProcess(argv, 0, 's "synthetic-bus"', "")
    return run


def test_secret_service_readonly_alias_and_unlocked_metadata_are_provider_independent(tmp_path):
    path, _ = _scheduler_config(tmp_path)
    config = _load(path)
    state = scheduler.secret_service_status(config, runner=_secret_runner(), busctl="/bin/true")
    assert state["registered"] and state["collection"] == "available" and state["unlocked"] is True
    assert "GWS access is not verified" in state["reason"]


def test_secret_service_locked_missing_malformed_and_timeout_fail_conservatively(tmp_path):
    path, _ = _scheduler_config(tmp_path)
    config = _load(path)
    locked = scheduler.secret_service_status(config, runner=_secret_runner(locked="b true"), busctl="/bin/true")
    missing = scheduler.secret_service_status(config, runner=_secret_runner(alias='o "/"'), busctl="/bin/true")
    malformed = scheduler.secret_service_status(config, runner=_secret_runner(alias="garbage"), busctl="/bin/true")
    def timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 1))
    timed_out = scheduler.secret_service_status(config, runner=timeout, busctl="/bin/true")
    assert locked["unlocked"] is False
    assert missing["collection"] == "missing"
    assert malformed["unlocked"] is None
    assert timed_out["registered"] is False and "TimeoutExpired" in timed_out["reason"]


def _bind_unix_socket(path):
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    return listener


def test_local_diagnostics_readiness_uses_mocked_session_bus_graphical_session_and_collection(tmp_path, monkeypatch):
    path, values = _scheduler_config(tmp_path)
    database = values["database_path"]
    db.initialize(database)
    bus_socket = _bind_unix_socket(values["runtime_directory"] / "bus")
    wayland_socket = _bind_unix_socket(values["runtime_directory"] / values["wayland_display"])
    monkeypatch.setattr(scheduler.pipeline, "plan_daily", lambda **kwargs: {"external_requests": 0})
    def run(argv, **kwargs):
        if "calendar" in argv:
            return subprocess.CompletedProcess(argv, 0, "calendar valid", "")
        if "ReadAlias" in argv:
            output = 'o "/org/freedesktop/secrets/collection/login"'
        elif "get-property" in argv:
            output = "b false"
        elif "GetId" in argv:
            output = 's "synthetic-bus"'
        elif "is-active" in argv:
            output = "active"
        else:
            output = "calendar valid"
        return subprocess.CompletedProcess(argv, 0, output, "")
    try:
        result = scheduler.diagnostics(path, runner=run, busctl="/bin/true", systemctl="/bin/true", systemd_analyze="/bin/true")
    finally:
        bus_socket.close()
        wayland_socket.close()
        (values["runtime_directory"] / "bus").unlink(missing_ok=True)
        (values["runtime_directory"] / values["wayland_display"]).unlink(missing_ok=True)
    assert result["ready_for_scheduled_attempt"] is True
    assert result["session_bus"]["available"] and result["user_graphical_session"]["graphical_session_active"]
    assert result["database"]["compatible"] and result["external_requests"] == 0


def test_diagnostics_missing_database_or_locked_secret_service_is_not_ready(tmp_path, monkeypatch):
    path, values = _scheduler_config(tmp_path)
    monkeypatch.setattr(scheduler.pipeline, "plan_daily", lambda **kwargs: {"external_requests": 0})
    result = scheduler.diagnostics(path, runner=_runner("b true"), busctl="/bin/true", systemctl="/bin/true", systemd_analyze="/bin/true")
    assert result["ready_for_scheduled_attempt"] is False
    assert result["database"]["exists"] is False
    assert not values["database_path"].exists()


def test_diagnostics_missing_executable_or_session_bus_fails_before_live_attempt(tmp_path, monkeypatch):
    path, values = _scheduler_config(tmp_path)
    raw = path.read_text(encoding="utf-8").replace('job_radar_executable = "/bin/true"',
                                                     'job_radar_executable = "/missing/job-radar"')
    path.write_text(raw, encoding="utf-8")
    monkeypatch.setattr(scheduler.pipeline, "plan_daily", lambda **kwargs: {"external_requests": 0})
    def run(argv, **kwargs):
        if "calendar" in argv:
            return subprocess.CompletedProcess(argv, 0, "calendar valid", "")
        if "ReadAlias" in argv:
            return subprocess.CompletedProcess(argv, 0, 'o "/org/freedesktop/secrets/collection/login"', "")
        if "get-property" in argv:
            return subprocess.CompletedProcess(argv, 0, "b false", "")
        if "GetId" in argv:
            return subprocess.CompletedProcess(argv, 0, 's "synthetic"', "")
        return subprocess.CompletedProcess(argv, 1, "", "inactive")
    result = scheduler.diagnostics(path, runner=run, busctl="/bin/true", systemctl="/bin/true", systemd_analyze="/bin/true")
    assert result["ready_for_scheduled_attempt"] is False
    assert result["executables"]["job_radar"] is False
    assert result["session_bus"]["available"] is False
    assert not values["database_path"].exists()


def test_diagnostics_inactive_graphical_session_is_not_ready(tmp_path, monkeypatch):
    path, values = _scheduler_config(tmp_path)
    db.initialize(values["database_path"])
    bus_socket = _bind_unix_socket(values["runtime_directory"] / "bus")
    wayland_socket = _bind_unix_socket(values["runtime_directory"] / values["wayland_display"])
    monkeypatch.setattr(scheduler.pipeline, "plan_daily", lambda **kwargs: {"external_requests": 0})
    def run(argv, **kwargs):
        if "ReadAlias" in argv:
            output = 'o "/org/freedesktop/secrets/collection/login"'
        elif "get-property" in argv:
            output = "b false"
        elif "GetId" in argv:
            output = 's "synthetic"'
        elif "is-active" in argv:
            return subprocess.CompletedProcess(argv, 3, "inactive", "")
        else:
            output = "valid"
        return subprocess.CompletedProcess(argv, 0, output, "")
    try:
        result = scheduler.diagnostics(path, runner=run, busctl="/bin/true", systemctl="/bin/true", systemd_analyze="/bin/true")
    finally:
        bus_socket.close(); wayland_socket.close()
        (values["runtime_directory"] / "bus").unlink(missing_ok=True)
        (values["runtime_directory"] / values["wayland_display"]).unlink(missing_ok=True)
    assert result["session_bus"]["available"] is True
    assert result["user_graphical_session"]["graphical_session_active"] is False
    assert result["ready_for_scheduled_attempt"] is False


def test_scheduler_state_guard_is_private_scoped_and_persisted_before_pipeline(tmp_path, monkeypatch):
    path, values = _scheduler_config(tmp_path)
    config = _load(path)
    _fake_diagnostics(monkeypatch)
    when = datetime(2026, 12, 24, 8, 0, tzinfo=ZoneInfo("Asia/Makassar"))
    calls = []
    def run_pipeline(**kwargs):
        guard = scheduler._guard_path(config, Path(kwargs["output_dir"]).name)
        state = json.loads(guard.read_text(encoding="utf-8"))
        calls.append(state)
        assert state["status"] == "authorized" and state["external_attempt_possible"] is True
        return 0, {"run_id": "synthetic-pipeline-run", "status": "complete", "request_usage": {"gmail": 1}}
    code, state = scheduler.run_scheduled(path, runner=_runner("ok"), pipeline_runner=run_pipeline, now=when)
    guard_path = scheduler._guard_path(config, "2026-12-24")
    assert code == 0 and state["status"] == "complete" and len(calls) == 1
    assert guard_path.stat().st_mode & 0o777 == 0o600
    code, again = scheduler.run_scheduled(path, runner=_runner("ok"), pipeline_runner=run_pipeline, now=when)
    assert code == scheduler.SKIP_EXIT and len(calls) == 1
    next_day = when + timedelta(days=1)
    code, next_state = scheduler.run_scheduled(path, runner=_runner("ok"), pipeline_runner=run_pipeline, now=next_day)
    assert code == 0 and next_state["report_date"] == "2026-12-25" and len(calls) == 2
    other = dict(config)
    other["database_path"] = values["database_path"].parent / "different.sqlite3"
    assert scheduler._guard_path(other, "2026-12-24") != guard_path


@pytest.mark.parametrize("exit_code,status", [(pipeline.EXIT_OK, "complete"), (pipeline.EXIT_PARTIAL, "partial"),
                                                (pipeline.EXIT_FAILED, "failed"), (pipeline.EXIT_INTERRUPTED, "interrupted")])
def test_all_pipeline_outcomes_block_second_same_day_attempt(tmp_path, monkeypatch, exit_code, status):
    path, _ = _scheduler_config(tmp_path)
    _fake_diagnostics(monkeypatch)
    now = datetime(2026, 12, 24, 8, 0, tzinfo=ZoneInfo("Asia/Makassar"))
    calls = []
    def run_pipeline(**kwargs):
        calls.append(1)
        return exit_code, {"run_id": "synthetic", "status": status, "request_usage": {}}
    scheduler.run_scheduled(path, pipeline_runner=run_pipeline, now=now)
    code, state = scheduler.run_scheduled(path, pipeline_runner=run_pipeline, now=now)
    assert code == scheduler.SKIP_EXIT and state["status"] == status and len(calls) == 1


def test_unexpected_pipeline_wrapper_exception_is_sanitized_and_blocks_repeat(tmp_path, monkeypatch, capsys):
    path, _ = _scheduler_config(tmp_path)
    _fake_diagnostics(monkeypatch)
    now = datetime(2026, 12, 24, 8, 0, tzinfo=ZoneInfo("Asia/Makassar"))
    def fail(**kwargs):
        raise RuntimeError("sensitive synthetic detail")
    code, state = scheduler.run_scheduled(path, pipeline_runner=fail, now=now)
    assert code == 1 and state["status"] == "failed" and state["external_attempt_possible"] is True
    assert "sensitive synthetic detail" not in capsys.readouterr().out
    again, _ = scheduler.run_scheduled(path, pipeline_runner=fail, now=now)
    assert again == scheduler.SKIP_EXIT


def test_preflight_skip_is_durable_and_can_retry_same_day_without_request_use(tmp_path, monkeypatch):
    path, _ = _scheduler_config(tmp_path)
    _fake_diagnostics(monkeypatch, ready=False)
    now = datetime(2026, 12, 24, 8, 0, tzinfo=ZoneInfo("Asia/Makassar"))
    code, skipped = scheduler.run_scheduled(path, now=now)
    guard = scheduler._guard_path(_load(path), "2026-12-24")
    assert code == scheduler.SKIP_EXIT and skipped["status"] == "preflight_skipped"
    assert json.loads(guard.read_text())["external_attempt_possible"] is False
    _fake_diagnostics(monkeypatch, ready=True)
    calls = []
    code, state = scheduler.run_scheduled(path, pipeline_runner=lambda **kwargs: calls.append(1) or (0, {
        "run_id": "synthetic", "status": "complete", "request_usage": {}}), now=now)
    assert code == 0 and len(calls) == 1 and state["preflight_skip_count"] == 1


def test_same_day_unresolved_pipeline_and_malformed_guard_block_live_execution(tmp_path, monkeypatch):
    path, values = _scheduler_config(tmp_path)
    config = _load(path)
    db.initialize(config["database_path"])
    run_id = "21e4bd10-7869-4f9d-b441-8f98f2bcd429"
    runtime = {"run_id": run_id, "reference_date": "2026-12-24", "reference_at": "2026-12-24T08:00:00+08:00",
               "timezone": "Asia/Makassar", "database": config["database_path"], "output": config["pipeline_output_directory"],
               "fingerprint": "a" * 64, "skip_upload": True,
               "config": {"max_gmail_requests": 0, "max_himalayas_requests": 3, "max_ats_requests": 0, "max_drive_requests": 0},
               "raw_daily_config": {"drive_enabled": False}}
    manifest_path = config["pipeline_state_directory"] / f"{run_id}.json"
    manifest = pipeline._new_manifest(runtime)
    manifest["status"] = "failed"
    pipeline._save_manifest(manifest_path, manifest)
    _fake_diagnostics(monkeypatch)
    now = datetime(2026, 12, 24, 8, 0, tzinfo=ZoneInfo("Asia/Makassar"))
    calls = []
    code, result = scheduler.run_scheduled(path, pipeline_runner=lambda **kwargs: calls.append(1), now=now)
    assert code == scheduler.SKIP_EXIT and result["unresolved_pipeline_runs"] and not calls
    guard = scheduler._guard_path(config, "2026-12-24")
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text("not-json", encoding="utf-8")
    guard.chmod(0o600)
    with pytest.raises(scheduler.SchedulerError, match="malformed"):
        scheduler.run_scheduled(path, pipeline_runner=lambda **kwargs: calls.append(1), now=now)
    assert not calls


def test_scheduler_lock_rejects_overlapping_invocations(tmp_path):
    path, _ = _scheduler_config(tmp_path)
    config = _load(path)
    with scheduler.SchedulerLock(config):
        with pytest.raises(scheduler.SchedulerError, match="already active"):
            with scheduler.SchedulerLock(config):
                pass


def test_cli_scheduler_modes_are_offline_and_scheduled_mode_requires_live(tmp_path, monkeypatch, capsys):
    path, _ = _scheduler_config(tmp_path)
    with pytest.raises(SystemExit) as missing_live:
        jr.main(["--scheduled", "--scheduler-config", str(path)])
    assert missing_live.value.code == 2
    called = []
    monkeypatch.setattr(scheduler, "run_scheduled", lambda *args, **kwargs: called.append(args) or (0, {}))
    assert jr.main(["--scheduled", "--live", "--scheduler-config", str(path)]) == 0
    assert called
    with pytest.raises(SystemExit) as conflict:
        jr.main(["--scheduled", "--live", "--replay", str(tmp_path)])
    assert conflict.value.code == 2
