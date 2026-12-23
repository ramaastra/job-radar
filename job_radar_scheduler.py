"""Safe local systemd user scheduling for the existing Job Radar pipeline."""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import job_radar_db as db
import job_radar_pipeline as pipeline

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config" / "scheduler.local.toml"
EXAMPLE_CONFIG = ROOT / "config" / "scheduler.example.toml"
SERVICE_NAME = "job-radar-daily.service"
TIMER_NAME = "job-radar-daily.timer"
UNIT_MARKER = "# Managed by Job Radar scheduler; do not edit this installed copy."
DEFAULT_CALENDAR = "*-*-* 08:00:00 Asia/Makassar"
MAX_TIMEOUT_SECONDS = 900
SKIP_EXIT = 4
DBUS_TIMEOUT_SECONDS = 3


class SchedulerError(RuntimeError):
    """Safe scheduler configuration, state, or unit error."""


def _absolute_path(value, name):
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise SchedulerError(f"{name} must be a non-empty absolute path")
    if any(ord(char) < 32 for char in value) or "%" in value:
        raise SchedulerError(f"{name} contains unsupported systemd path characters")
    return Path(value).expanduser().resolve(strict=False)


def _validate_calendar(expression, *, runner=subprocess.run, systemd_analyze=None):
    if not isinstance(expression, str) or not expression.strip() or len(expression) > 160 or "\n" in expression:
        raise SchedulerError("Scheduler calendar expression is empty or malformed")
    executable = systemd_analyze or shutil.which("systemd-analyze")
    if not executable:
        raise SchedulerError("systemd-analyze is unavailable; calendar cannot be verified locally")
    try:
        result = runner([executable, "calendar", "--iterations=1", expression], capture_output=True,
                        text=True, timeout=5, check=False)
    except subprocess.TimeoutExpired as exc:
        raise SchedulerError("Calendar validation timed out") from exc
    except OSError as exc:
        raise SchedulerError(f"Calendar validation could not run ({type(exc).__name__})") from exc
    if result.returncode != 0:
        raise SchedulerError("systemd rejected the configured calendar expression")
    return result.stdout.strip()[:1000]


def load_config(path=DEFAULT_CONFIG, *, runner=subprocess.run, systemd_analyze=None):
    import tomllib

    source = Path(path).expanduser()
    if source.is_symlink() or not source.is_file():
        raise SchedulerError("Local scheduler configuration is missing or unsafe; copy config/scheduler.example.toml and edit it")
    try:
        with source.open("rb") as stream:
            data = tomllib.load(stream).get("scheduler")
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SchedulerError(f"Cannot read scheduler configuration ({type(exc).__name__})") from exc
    required = {"repository_directory", "conda_bin_directory", "nvm_bin_directory", "job_radar_executable",
                "gws_executable", "database_path", "pipeline_output_directory", "pipeline_state_directory",
                "scheduler_state_directory", "calendar_expression", "execution_timeout_seconds",
                "runtime_directory", "session_bus_address", "desktop_session_type", "wayland_display",
                "daily_config_path"}
    if not isinstance(data, dict) or set(data) != required:
        raise SchedulerError("Scheduler configuration must contain exactly the documented [scheduler] settings")
    values = {key: _absolute_path(data[key], key) for key in (
        "repository_directory", "conda_bin_directory", "nvm_bin_directory", "job_radar_executable",
        "gws_executable", "database_path", "pipeline_output_directory", "pipeline_state_directory",
        "scheduler_state_directory", "runtime_directory", "daily_config_path")}
    if type(data["execution_timeout_seconds"]) is not int or not 60 <= data["execution_timeout_seconds"] <= MAX_TIMEOUT_SECONDS:
        raise SchedulerError(f"execution_timeout_seconds must be between 60 and {MAX_TIMEOUT_SECONDS}")
    if data["desktop_session_type"] != "wayland":
        raise SchedulerError("This scheduler configuration currently supports the verified Wayland session only")
    display = data["wayland_display"]
    if not isinstance(display, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", display):
        raise SchedulerError("wayland_display must be a simple local Wayland socket name")
    bus = data["session_bus_address"]
    if not isinstance(bus, str) or "\n" in bus or not bus.startswith("unix:path="):
        raise SchedulerError("session_bus_address must use a local unix:path address")
    bus_path = Path(bus.removeprefix("unix:path="))
    if not bus_path.is_absolute() or bus_path != values["runtime_directory"] / "bus":
        raise SchedulerError("session_bus_address must point to the configured runtime directory's bus socket")
    if type(data.get("calendar_expression")) is not str:
        raise SchedulerError("calendar_expression must be a string")
    calendar = _validate_calendar(data["calendar_expression"], runner=runner, systemd_analyze=systemd_analyze)
    conda_bin = values["conda_bin_directory"]
    python_executable = conda_bin / "python"
    if values["repository_directory"] != ROOT:
        raise SchedulerError("Scheduler repository_directory must identify this Job Radar checkout")
    return {**values, "python_executable": python_executable,
            "calendar_expression": data["calendar_expression"], "calendar_description": calendar,
            "execution_timeout_seconds": data["execution_timeout_seconds"],
            "desktop_session_type": data["desktop_session_type"], "wayland_display": display,
            "session_bus_address": bus, "config_path": source.resolve(),
            "daily_config_path": values["daily_config_path"]}


def _unit_quote(value):
    text = str(value)
    if any(ord(char) < 32 for char in text) or "%" in text:
        raise SchedulerError("A path contains characters unsafe for a systemd unit")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unit_path(value):
    """Encode a unit-file path value (unlike ExecStart, it is not shell-quoted)."""
    path = str(value)
    if not Path(path).is_absolute() or any(ord(char) < 32 for char in path) or "%" in path:
        raise SchedulerError("A systemd path is not a safe absolute path")
    return path.replace("\\", "\\x5c").replace(" ", "\\x20").replace('"', "\\x22")


def render_units(config):
    executable_paths = (config["python_executable"], config["job_radar_executable"], config["gws_executable"])
    for executable in executable_paths:
        if not Path(executable).is_absolute():
            raise SchedulerError("Scheduler executable paths must be absolute")
    path = ":".join((str(config["conda_bin_directory"]), str(config["nvm_bin_directory"]), "/usr/local/bin", "/usr/bin"))
    if any(char in path for char in "\n%"):
        raise SchedulerError("Scheduler PATH contains unsupported characters")
    service = f"""{UNIT_MARKER}
[Unit]
Description=Job Radar daily discovery and review
After=graphical-session.target

[Service]
Type=oneshot
WorkingDirectory={_unit_path(config['repository_directory'])}
Environment=HOME=%h
Environment=PATH={_unit_quote(path)}
Environment=XDG_RUNTIME_DIR={_unit_quote(config['runtime_directory'])}
Environment=DBUS_SESSION_BUS_ADDRESS={_unit_quote(config['session_bus_address'])}
Environment=XDG_SESSION_TYPE=wayland
Environment=WAYLAND_DISPLAY={_unit_quote(config['wayland_display'])}
Environment=PYTHONUNBUFFERED=1
UMask=0077
ExecStart={_unit_quote(config['python_executable'])} {_unit_quote(config['job_radar_executable'])} --scheduled --live --scheduler-config {_unit_quote(config['config_path'])}
TimeoutStartSec={config['execution_timeout_seconds']}s
TimeoutStopSec=30s
KillSignal=SIGINT
Restart=no
SuccessExitStatus={SKIP_EXIT}
StandardOutput=journal
StandardError=journal
"""
    timer = f"""{UNIT_MARKER}
[Unit]
Description=Run Job Radar daily according to its configured calendar

[Timer]
OnCalendar={config['calendar_expression']}
Persistent=true
WakeSystem=false
Unit={SERVICE_NAME}

[Install]
WantedBy=timers.target
"""
    return {SERVICE_NAME: service, TIMER_NAME: timer}


def _write_units(destination, units, *, no_overwrite=True):
    destination = Path(destination).expanduser().resolve(strict=False)
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    existing = [destination / name for name in units if (destination / name).exists() or (destination / name).is_symlink()]
    if no_overwrite and existing:
        raise SchedulerError("One or more scheduler unit files already exist; refusing to overwrite")
    created = []
    try:
        for name, content in units.items():
            path = destination / name
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            created.append(path)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        directory_fd = os.open(destination, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
        for path in created:
            try:
                if path.is_file() and UNIT_MARKER in path.read_text(encoding="utf-8"):
                    path.unlink()
            except OSError:
                pass
        raise SchedulerError(f"Could not safely write scheduler unit files ({type(exc).__name__})") from exc
    return [str(destination / name) for name in units]


def install_units(config, unit_directory=None):
    destination = Path(unit_directory or (Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user"))
    paths = _write_units(destination, render_units(config), no_overwrite=True)
    return {"installed": paths, "activated": False, "daemon_reloaded": False,
            "next_action": "Review units, then explicitly run systemctl --user daemon-reload and enable the timer"}


def uninstall_units(unit_directory=None):
    directory = Path(unit_directory or (Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user")).expanduser().resolve()
    paths = [directory / SERVICE_NAME, directory / TIMER_NAME]
    present = [path for path in paths if path.exists() or path.is_symlink()]
    for path in present:
        if path.is_symlink() or not path.is_file() or UNIT_MARKER not in path.read_text(encoding="utf-8"):
            raise SchedulerError("An existing unit is not a Job Radar managed file; nothing was removed")
    for path in present:
        path.unlink()
    return {"removed": [str(path) for path in present], "activated": False,
            "next_action": "If previously active, explicitly disable/stop first and run systemctl --user daemon-reload"}


def validate_units(unit_directory, *, runner=subprocess.run, systemd_analyze=None):
    executable = systemd_analyze or shutil.which("systemd-analyze")
    if not executable:
        raise SchedulerError("systemd-analyze is unavailable")
    directory = Path(unit_directory).expanduser().resolve()
    paths = [directory / SERVICE_NAME, directory / TIMER_NAME]
    if any(path.is_symlink() or not path.is_file() for path in paths):
        raise SchedulerError("Both generated unit files must be regular files")
    try:
        result = runner([executable, "verify", *(str(path) for path in paths)], capture_output=True,
                        text=True, timeout=10, check=False)
    except subprocess.TimeoutExpired as exc:
        raise SchedulerError("systemd unit verification timed out") from exc
    except OSError as exc:
        raise SchedulerError(f"systemd unit verification could not run ({type(exc).__name__})") from exc
    return {"valid": result.returncode == 0, "return_code": result.returncode,
            "diagnostics": (result.stdout + result.stderr).strip()[:4000]}


def _bounded_call(argv, *, runner=subprocess.run, timeout=DBUS_TIMEOUT_SECONDS, env=None):
    try:
        result = runner(argv, capture_output=True, text=True, timeout=timeout, check=False, env=env)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, type(exc).__name__
    if result.returncode != 0:
        return None, "unavailable"
    output = (result.stdout or "").strip()
    if len(output) > 4096:
        return None, "malformed"
    return output, None


def secret_service_status(config, *, runner=subprocess.run, busctl=None):
    executable = busctl or shutil.which("busctl")
    if not executable:
        return {"registered": False, "collection": "unavailable", "unlocked": None, "reason": "busctl unavailable"}
    address = config["session_bus_address"]
    output, error = _bounded_call([executable, f"--address={address}", "--timeout=2s", "call",
        "org.freedesktop.secrets", "/org/freedesktop/secrets", "org.freedesktop.Secret.Service", "ReadAlias", "s", "default"],
        runner=runner)
    if error:
        return {"registered": False, "collection": "unavailable", "unlocked": None, "reason": f"Secret Service {error}"}
    match = re.fullmatch(r'o\s+"(/(?:[A-Za-z0-9_]+/?)+)"', output or "")
    if not match:
        if output.strip() in {"o /", "o \"/\""}:
            return {"registered": True, "collection": "missing", "unlocked": None, "reason": "default collection alias is empty"}
        return {"registered": True, "collection": "unverifiable", "unlocked": None, "reason": "malformed ReadAlias response"}
    collection_path = match.group(1)
    prop, error = _bounded_call([executable, f"--address={address}", "--timeout=2s", "get-property",
        "org.freedesktop.secrets", collection_path, "org.freedesktop.Secret.Collection", "Locked"], runner=runner)
    if error:
        return {"registered": True, "collection": "unavailable", "unlocked": None, "reason": f"collection metadata {error}"}
    if prop == "b false":
        return {"registered": True, "collection": "available", "unlocked": True, "reason": "default collection reports unlocked; GWS access is not verified"}
    if prop == "b true":
        return {"registered": True, "collection": "available", "unlocked": False, "reason": "default collection is locked"}
    return {"registered": True, "collection": "unverifiable", "unlocked": None, "reason": "malformed collection Locked property"}


def _runtime_directory_status(config):
    path = config["runtime_directory"]
    try:
        info = path.stat()
        valid = stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
    except OSError:
        valid = False
    bus_path = Path(config["session_bus_address"].removeprefix("unix:path="))
    try:
        bus_socket = stat.S_ISSOCK(bus_path.stat().st_mode)
    except OSError:
        bus_socket = False
    display_path = path / config["wayland_display"]
    try:
        display_socket = stat.S_ISSOCK(display_path.stat().st_mode)
    except OSError:
        display_socket = False
    return {"runtime_directory": valid, "session_bus_socket": bus_socket,
            "wayland_socket": display_socket}


def _user_manager_status(*, runner=subprocess.run, systemctl=None, env=None):
    executable = systemctl or shutil.which("systemctl")
    if not executable:
        return {"available": False, "graphical_session_active": False}
    output, error = _bounded_call([executable, "--user", "is-active", "graphical-session.target"],
                                  runner=runner, timeout=3, env=env)
    return {"available": error is None or error == "unavailable",
            "graphical_session_active": output == "active" if error is None else False}


def _unresolved_pipeline(config, report_date):
    directory = config["pipeline_state_directory"]
    if not directory.exists():
        return []
    found = []
    for path in directory.glob("*.json"):
        try:
            item = pipeline._load_manifest(path)
        except pipeline.PipelineError:
            found.append({"kind": "malformed_manifest", "path": path.name})
            continue
        if (Path(item["database_path"]).resolve() == config["database_path"]
                and item["reference_date"] == report_date and item["status"] != "complete"):
            found.append({"kind": "unresolved_pipeline", "run_id": item["run_id"], "status": item["status"]})
    return found


def _guard_path(config, local_date):
    scope = pipeline._sha(str(config["database_path"]).encode())[:20]
    return config["scheduler_state_directory"] / f"{local_date}-{scope}.json"


class SchedulerLock:
    def __init__(self, config):
        self.path = config["scheduler_state_directory"] / ".scheduled-run.lock"
        self.fd = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            info = self.path.parent.stat()
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise SchedulerError("Scheduler state directory must be owned by this user and private")
            self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
            raise SchedulerError("Another scheduled invocation is already active") from exc
        return self

    def __exit__(self, *_):
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


def _read_guard(path, database):
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise SchedulerError("Daily scheduler guard is unsafe or malformed; manual inspection is required")
    info = path.stat()
    if info.st_size > 64 * 1024 or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise SchedulerError("Daily scheduler guard is unsafe or malformed; manual inspection is required")
    try:
        item = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SchedulerError("Daily scheduler guard is malformed; refusing another live attempt") from exc
    if (not isinstance(item, dict) or item.get("format_version") != 1
            or item.get("database_path") != str(database)
            or item.get("status") not in {"authorized", "complete", "partial", "failed", "interrupted", "preflight_skipped"}
            or type(item.get("external_attempt_possible")) is not bool
            or type(item.get("preflight_skip_count")) is not int):
        raise SchedulerError("Daily scheduler guard identity is inconsistent; manual inspection is required")
    return item


def _write_guard(path, item):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.parent.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise SchedulerError("Scheduler state directory must be owned by this user and private")
    payload = (json.dumps(item, sort_keys=True, indent=2) + "\n").encode()
    fd, temporary = tempfile.mkstemp(prefix=".scheduled-", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
        raise SchedulerError(f"Could not durably write scheduled-run guard ({type(exc).__name__})") from exc
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _env_for(config, base=None):
    environment = dict(os.environ if base is None else base)
    environment.update({"XDG_RUNTIME_DIR": str(config["runtime_directory"]),
                        "DBUS_SESSION_BUS_ADDRESS": config["session_bus_address"],
                        "XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": config["wayland_display"]})
    return environment


def diagnostics(config_path=DEFAULT_CONFIG, *, runner=subprocess.run, env=None, busctl=None, systemctl=None,
                systemd_analyze=None):
    config = load_config(config_path, runner=runner, systemd_analyze=systemd_analyze)
    executable_status = {}
    for name, path in (("python", config["python_executable"]), ("job_radar", config["job_radar_executable"]),
                       ("gws", config["gws_executable"])):
        executable_status[name] = path.is_file() and os.access(path, os.X_OK)
    executable_status["systemd_analyze"] = bool(systemd_analyze or shutil.which("systemd-analyze"))
    executable_status["busctl"] = bool(busctl or shutil.which("busctl"))
    executable_status["systemctl"] = bool(systemctl or shutil.which("systemctl"))
    directory_status = _runtime_directory_status(config)
    environment = _env_for(config, env)
    manager = _user_manager_status(runner=runner, systemctl=systemctl, env=environment)
    bus_status = {"available": False}
    if directory_status["runtime_directory"] and directory_status["session_bus_socket"] and busctl:
        output, error = _bounded_call([busctl, f"--address={config['session_bus_address']}", "--timeout=2s",
                                       "call", "org.freedesktop.DBus", "/org/freedesktop/DBus",
                                       "org.freedesktop.DBus", "GetId"], runner=runner, env=environment)
        bus_status = {"available": error is None, "reason": "connected" if error is None else error}
    elif directory_status["runtime_directory"] and directory_status["session_bus_socket"]:
        executable = shutil.which("busctl")
        if executable:
            output, error = _bounded_call([executable, f"--address={config['session_bus_address']}", "--timeout=2s",
                                           "call", "org.freedesktop.DBus", "/org/freedesktop/DBus",
                                           "org.freedesktop.DBus", "GetId"], runner=runner, env=environment)
            bus_status = {"available": error is None, "reason": "connected" if error is None else error}
    secret = secret_service_status(config, runner=runner, busctl=busctl)
    database = {"exists": config["database_path"].is_file(), "schema_version": None, "compatible": False}
    if database["exists"]:
        try:
            database["schema_version"] = db.schema_version(config["database_path"])
            database["compatible"] = True
        except db.DatabaseError as exc:
            database["reason"] = str(exc)
    date = datetime.now(ZoneInfo("Asia/Makassar")).date().isoformat()
    guard = _read_guard(_guard_path(config, date), config["database_path"])
    unresolved = _unresolved_pipeline(config, date)
    daily_plan = None
    plan_error = None
    try:
        daily_plan = pipeline.plan_daily(db_path=config["database_path"], output_dir=config["pipeline_output_directory"] / date,
                                        state_dir=config["pipeline_state_directory"], config_path=config["daily_config_path"],
                                        gws_executable=config["gws_executable"])
    except pipeline.PipelineError as exc:
        plan_error = str(exc)
    session_ready = all(directory_status.values()) and bus_status["available"] and manager["graphical_session_active"]
    secret_ready = secret.get("registered") is True and secret.get("collection") == "available" and secret.get("unlocked") is True
    local_ready = all(executable_status.values()) and database["compatible"] and session_ready and secret_ready and daily_plan is not None and not unresolved
    return {"ready_for_scheduled_attempt": local_ready, "effective_paths": {key: str(config[key]) for key in (
                "repository_directory", "python_executable", "job_radar_executable", "gws_executable", "database_path",
                "pipeline_output_directory", "pipeline_state_directory", "scheduler_state_directory")},
            "executables": executable_status, "runtime": directory_status, "session_bus": bus_status,
            "user_graphical_session": manager, "secret_service": secret, "database": database,
            "daily_plan": daily_plan, "daily_plan_error": plan_error, "daily_guard": guard,
            "unresolved_pipeline_runs": unresolved, "calendar_expression": config["calendar_expression"],
            "authentication": "not probed; GWS authentication and credential availability are unverified",
            "external_requests": 0}


def plan_scheduler(config_path=DEFAULT_CONFIG, *, runner=subprocess.run, systemd_analyze=None):
    config = load_config(config_path, runner=runner, systemd_analyze=systemd_analyze)
    return {"offline": True, "calendar_expression": config["calendar_expression"],
            "calendar_description": config["calendar_description"], "execution_timeout_seconds": config["execution_timeout_seconds"],
            "database_schema_required": db.SCHEMA_VERSION, "service_file": SERVICE_NAME, "timer_file": TIMER_NAME,
            "activation_required": True, "automated_retries": False, "daily_source_budgets": pipeline.load_config(config["daily_config_path"]),
            "external_requests": 0, "gws_invocations": 0}


def _unresolved_same_day(config, local_date):
    found = _unresolved_pipeline(config, local_date)
    return found


def run_scheduled(config_path=DEFAULT_CONFIG, *, runner=subprocess.run, env=None, busctl=None, systemctl=None,
                  systemd_analyze=None, pipeline_runner=None, now=None):
    config = load_config(config_path, runner=runner, systemd_analyze=systemd_analyze)
    report_date = (now or datetime.now(ZoneInfo("Asia/Makassar"))).astimezone(ZoneInfo("Asia/Makassar")).date().isoformat()
    readiness = diagnostics(config_path, runner=runner, env=env, busctl=busctl, systemctl=systemctl,
                            systemd_analyze=systemd_analyze)
    if not readiness["ready_for_scheduled_attempt"]:
        guard_path = _guard_path(config, report_date)
        try:
            with SchedulerLock(config):
                prior = _read_guard(guard_path, config["database_path"])
                if prior is None or prior["status"] == "preflight_skipped":
                    state = {"format_version": 1, "report_date": report_date, "database_path": str(config["database_path"]),
                             "status": "preflight_skipped", "external_attempt_possible": False,
                             "preflight_skip_count": (prior or {}).get("preflight_skip_count", 0) + 1,
                             "updated_at": datetime.now(ZoneInfo("Asia/Makassar")).isoformat(),
                             "skip_reason": readiness.get("daily_plan_error") or "desktop, session bus, or Secret Service readiness checks failed"}
                    _write_guard(guard_path, state)
        except SchedulerError:
            pass
        print("Scheduled run skipped before live authorization: local session, database, executable, or pipeline preflight is not ready.")
        print(json.dumps({"external_requests": 0, "ready": False, "plan_error": readiness["daily_plan_error"]}, sort_keys=True))
        return SKIP_EXIT, {"status": "preflight_skipped", "external_attempt_possible": False, "report_date": report_date}
    guard_path = _guard_path(config, report_date)
    with SchedulerLock(config):
        prior = _read_guard(guard_path, config["database_path"])
        if prior and prior["status"] != "preflight_skipped" and prior["external_attempt_possible"]:
            print(f"Scheduled run skipped: a same-day {prior['status']} attempt already exists; manual recovery is required.")
            return SKIP_EXIT, prior
        unresolved = _unresolved_same_day(config, report_date)
        if unresolved:
            print("Scheduled run skipped: an unresolved same-day pipeline exists; inspect pipeline manifests before manual recovery.")
            return SKIP_EXIT, {"status": "preflight_skipped", "external_attempt_possible": False,
                               "unresolved_pipeline_runs": unresolved, "report_date": report_date}
        output_directory = config["pipeline_output_directory"] / report_date
        try:
            pipeline.plan_daily(db_path=config["database_path"], output_dir=output_directory,
                                state_dir=config["pipeline_state_directory"], config_path=config["daily_config_path"],
                                gws_executable=config["gws_executable"])
        except pipeline.PipelineError as exc:
            count = (prior or {}).get("preflight_skip_count", 0) + 1
            state = {"format_version": 1, "report_date": report_date, "database_path": str(config["database_path"]),
                     "status": "preflight_skipped", "external_attempt_possible": False,
                     "preflight_skip_count": count, "updated_at": datetime.now(ZoneInfo("Asia/Makassar")).isoformat(),
                     "skip_reason": str(exc)[:300]}
            _write_guard(guard_path, state)
            print(f"Scheduled run skipped before live collection: {state['skip_reason']}")
            return SKIP_EXIT, state
        state = {"format_version": 1, "report_date": report_date, "database_path": str(config["database_path"]),
                 "status": "authorized", "external_attempt_possible": True,
                 "preflight_skip_count": (prior or {}).get("preflight_skip_count", 0),
                 "authorized_at": datetime.now(ZoneInfo("Asia/Makassar")).isoformat(), "pipeline_run_id": None,
                 "request_usage": None}
        _write_guard(guard_path, state)
        execute = pipeline_runner or pipeline.run_daily
        try:
            code, manifest = execute(db_path=config["database_path"], output_dir=output_directory,
                state_dir=config["pipeline_state_directory"], config_path=config["daily_config_path"],
                gws_executable=config["gws_executable"])
        except pipeline.PipelineError as exc:
            state.update({"status": "preflight_skipped", "external_attempt_possible": False,
                          "preflight_skip_count": state["preflight_skip_count"] + 1,
                          "skip_reason": str(exc)[:300], "finished_at": datetime.now(ZoneInfo("Asia/Makassar")).isoformat()})
            _write_guard(guard_path, state)
            print("Scheduled run skipped before a pipeline manifest or external request was started.")
            return SKIP_EXIT, state
        except Exception as exc:
            state.update({"status": "failed", "failure_category": type(exc).__name__,
                          "finished_at": datetime.now(ZoneInfo("Asia/Makassar")).isoformat()})
            _write_guard(guard_path, state)
            print(f"Scheduled pipeline wrapper failed ({type(exc).__name__}); the same-day guard remains set.")
            return 1, state
        state.update({"status": manifest.get("status", "failed"), "pipeline_run_id": manifest.get("run_id"),
                      "finished_at": datetime.now(ZoneInfo("Asia/Makassar")).isoformat(),
                      "exit_code": code, "request_usage": manifest.get("request_usage")})
        _write_guard(guard_path, state)
        print(f"Scheduled pipeline run {manifest.get('run_id')}: {manifest.get('status')} (exit {code})")
        return code, state


def render_to_directory(config_path=DEFAULT_CONFIG, unit_directory=None, *, runner=subprocess.run, systemd_analyze=None):
    config = load_config(config_path, runner=runner, systemd_analyze=systemd_analyze)
    destination = Path(unit_directory or (ROOT / "output" / "scheduler-units"))
    paths = _write_units(destination, render_units(config), no_overwrite=True)
    return {"rendered": paths, "installed": False, "activated": False}

