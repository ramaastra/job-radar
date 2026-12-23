"""Offline-plannable, bounded daily orchestration for Job Radar."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import tomllib
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

import job_radar as jr
import job_radar_ats as ats
import job_radar_db as db
import job_radar_drive as drive
import job_radar_gmail as gmail
import job_radar_review as review

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config" / "daily.toml"
LOCAL_CONFIG = ROOT / "config" / "daily.local.toml"
DEFAULT_STATE_DIR = ROOT / "output" / "daily-pipeline-runs"
SCHEMA_VERSION = 1
MAX_GMAIL_REQUESTS = 40
MAX_GMAIL_MESSAGES = 30
MAX_HIMALAYAS_REQUESTS = 3
MAX_ATS_REQUESTS = 10
MAX_DRIVE_REQUESTS = 20
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INVALID = 2
EXIT_PARTIAL = 3
EXIT_INTERRUPTED = 130


class PipelineError(RuntimeError):
    """Sanitized pipeline preflight, state, or recovery error."""


def load_config(path=DEFAULT_CONFIG):
    try:
        with Path(path).open("rb") as stream:
            data = tomllib.load(stream).get("daily")
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PipelineError(f"Cannot read daily configuration ({type(exc).__name__})") from exc
    if Path(path).resolve() == DEFAULT_CONFIG.resolve() and LOCAL_CONFIG.exists():
        try:
            with LOCAL_CONFIG.open("rb") as stream:
                local = tomllib.load(stream).get("daily")
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise PipelineError(f"Cannot read local daily configuration ({type(exc).__name__})") from exc
        if not isinstance(local, dict):
            raise PipelineError("Local daily configuration must define a [daily] table")
        data = {**(data or {}), **local}
    if not isinstance(data, dict):
        raise PipelineError("Daily configuration must define a [daily] table")
    allowed = {"sources", "max_gmail_messages", "max_gmail_requests", "max_himalayas_requests",
               "max_ats_requests", "drive_enabled", "max_drive_requests"}
    if set(data) - allowed:
        raise PipelineError("Daily configuration contains unsupported keys")
    sources = data.get("sources")
    if (not isinstance(sources, list) or not sources or any(not isinstance(item, str) for item in sources)
            or len(set(sources)) != len(sources) or any(item not in {"gmail", "himalayas", "ats"} for item in sources)):
        raise PipelineError("Daily sources must be a unique non-empty subset of gmail, himalayas, and ats; Brave is not allowed")
    bounds = (("max_gmail_messages", MAX_GMAIL_MESSAGES), ("max_gmail_requests", MAX_GMAIL_REQUESTS),
              ("max_himalayas_requests", MAX_HIMALAYAS_REQUESTS), ("max_ats_requests", MAX_ATS_REQUESTS),
              ("max_drive_requests", MAX_DRIVE_REQUESTS))
    values = {}
    for key, maximum in bounds:
        value = data.get(key, maximum)
        if type(value) is not int or not 0 <= value <= maximum:
            raise PipelineError(f"Daily {key} must be between 0 and {maximum}")
        values[key] = value
    if any(values[key] < 1 for key, source in (("max_gmail_messages", "gmail"), ("max_gmail_requests", "gmail"),
                                               ("max_himalayas_requests", "himalayas"), ("max_ats_requests", "ats")) if source in sources):
        raise PipelineError("An enabled daily source has a zero message or request budget")
    drive_enabled = data.get("drive_enabled", True)
    if type(drive_enabled) is not bool:
        raise PipelineError("Daily drive_enabled must be true or false")
    if drive_enabled and values["max_drive_requests"] < 1:
        raise PipelineError("Enabled daily Drive upload requires at least one explicit invocation")
    return {"sources": list(sources), **values, "drive_enabled": drive_enabled}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _file_hash(path):
    return _sha(Path(path).read_bytes())


def _safe_error(value):
    text = str(value or "")[:500]
    text = re.sub(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", "[account redacted]", text)
    text = re.sub(r"https?://[^\s]+", "[link redacted]", text)
    text = re.sub(r"(?:/home/|/Users/|/private/|/tmp/)[^\s,;]+", "[path redacted]", text)
    return text or "Unspecified pipeline error"


def _resolve_executable(configured=None):
    executable = configured or os.environ.get("GWS_EXECUTABLE") or shutil.which("gws")
    if not executable:
        raise PipelineError("GWS executable unavailable; configure PATH or GWS_EXECUTABLE")
    candidate = Path(executable).expanduser()
    if candidate.parent != Path(".") or candidate.is_absolute():
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise PipelineError("Configured GWS executable is unavailable or not executable")
        return str(candidate.resolve())
    resolved = shutil.which(str(candidate))
    if not resolved:
        raise PipelineError("GWS executable unavailable; configure PATH or GWS_EXECUTABLE")
    return resolved


def _fingerprint(config, gmail_config, drive_config, sources_path, profile_path, companies_path, executable):
    def path_digest(path):
        path = Path(path)
        return _sha(path.read_bytes()) if path.is_file() else None
    stable = {"daily": config, "gmail": gmail_config, "drive": {"root": drive_config.get("root_folder_id"),
              "accounts": drive_config.get("trusted_accounts"), "roles": drive_config.get("permitted_roles"),
              "max_requests": drive_config.get("max_requests")},
              "source_config_sha256": path_digest(sources_path), "profile_sha256": path_digest(profile_path),
              "companies_sha256": path_digest(companies_path), "gws_path_sha256": _sha(str(executable).encode())}
    encoded = json.dumps(stable, sort_keys=True, separators=(",", ":")).encode()
    return _sha(encoded)


def _resolve_paths(*, db_path=None, output_dir=None, state_dir=None, reference_date=None, run_id=None,
                   allow_existing_reports=False):
    database = Path(db_path or db.DEFAULT_DB_PATH).expanduser().resolve()
    if state_dir is not None and Path(state_dir).expanduser().is_symlink():
        raise PipelineError("Pipeline state directory may not be a symlink")
    state_root = Path(state_dir or DEFAULT_STATE_DIR).expanduser().resolve()
    if run_id is None:
        run_id = str(uuid.uuid4())
    try:
        date = reference_date or datetime.now(ZoneInfo("Asia/Makassar")).date().isoformat()
        if datetime.strptime(date, "%Y-%m-%d").date().isoformat() != date:
            raise ValueError("date is not canonical")
    except (ValueError, TypeError) as exc:
        raise PipelineError("Pipeline reference date is invalid") from exc
    if output_dir is not None and Path(output_dir).expanduser().is_symlink():
        raise PipelineError("Daily output directory may not be a symlink")
    output = Path(output_dir).expanduser().resolve() if output_dir else (ROOT / "output" / "daily" / date / run_id).resolve()
    if output.exists() and not output.is_dir():
        raise PipelineError("Daily output path must be a directory")
    if not allow_existing_reports and output.exists() and any((output / name).exists() for name in ("review.md", "review.json")):
        raise PipelineError("Daily output directory already contains report artifacts; choose a new output directory")
    return database, output, state_root, run_id, date


def _runtime(*, config_path=DEFAULT_CONFIG, db_path=None, output_dir=None, state_dir=None,
             skip_upload=False, gws_executable=None, drive_root_folder_id=None, planning=False, reference_date=None,
             allow_existing_reports=False):
    config = load_config(config_path)
    try:
        sources = jr.load_sources()
        profile = jr.load_profile()
        companies_path = ROOT / "config" / "companies.toml"
        companies = ats.load_companies(companies_path)
        gmail_config = gmail.load_gmail_config()
    except Exception as exc:
        raise PipelineError(f"Required local source or candidate configuration is invalid ({type(exc).__name__})") from exc
    if "himalayas" in config["sources"] and not any(
            item.get("enabled") and item.get("discovery_method") == "himalayas_api" for item in sources):
        raise PipelineError("Daily Himalayas is selected but no enabled Himalayas source is configured")
    companies = [c for c in companies if c["enabled"] and c["ats_provider"] in {"greenhouse", "lever"}]
    effective = dict(config)
    if "gmail" in config["sources"]:
        effective["max_gmail_messages"] = min(config["max_gmail_messages"], gmail_config["max_messages"])
        effective["max_gmail_requests"] = min(config["max_gmail_requests"], gmail_config["max_requests"])
        effective["gmail_label"] = gmail_config["label_name"]
        effective["gmail_lookback_days"] = gmail_config["lookback_days"]
        if effective["max_gmail_messages"] < 1 or effective["max_gmail_requests"] < 1:
            raise PipelineError("Existing Gmail configuration disables a selected daily source")
    else:
        effective["max_gmail_messages"] = 0
        effective["max_gmail_requests"] = 0
        effective["gmail_label"] = gmail_config["label_name"]
        effective["gmail_lookback_days"] = gmail_config["lookback_days"]
    if "ats" in config["sources"] and not companies:
        raise PipelineError("No enabled verified Greenhouse or Lever boards are available for the daily pipeline")
    effective["max_ats_requests"] = min(config["max_ats_requests"], ats.MAX_ATS_REQUESTS) if "ats" in config["sources"] else 0
    effective["max_himalayas_requests"] = config["max_himalayas_requests"] if "himalayas" in config["sources"] else 0
    effective["max_drive_requests"] = 0
    drive_config = {"enabled_by_default": False, "root_folder_id": "", "max_requests": MAX_DRIVE_REQUESTS,
                    "trusted_accounts": [], "permitted_roles": ["owner"]}
    if config["drive_enabled"] and not skip_upload:
        try:
            drive_config = drive.load_drive_config()
        except drive.DriveUploadError as exc:
            raise PipelineError(f"Drive preflight failed: {_safe_error(exc)}") from exc
        root = drive_root_folder_id or drive_config["root_folder_id"]
        if not root:
            raise PipelineError("Drive upload is enabled but no private My Drive root folder is configured")
        effective["max_drive_requests"] = min(config["max_drive_requests"], drive_config["max_requests"], drive.MAX_REQUESTS)
        if effective["max_drive_requests"] < 1:
            raise PipelineError("Existing Drive configuration disables upload")
        drive_config = {**drive_config, "root_folder_id": root}
    needs_gws = "gmail" in config["sources"] or (config["drive_enabled"] and not skip_upload)
    executable = _resolve_executable(gws_executable) if needs_gws else None
    timezone_name = profile.get("candidate_timezone", "Asia/Makassar")
    try:
        zone = ZoneInfo(timezone_name)
    except Exception as exc:
        raise PipelineError("Candidate timezone is unavailable") from exc
    reference_at = datetime.now(zone).replace(microsecond=0)
    reference_date = reference_date or reference_at.date().isoformat()
    database, output, state_root, run_id, reference_date = _resolve_paths(
        db_path=db_path, output_dir=output_dir, state_dir=state_dir, reference_date=reference_date,
        allow_existing_reports=allow_existing_reports)
    if not database.is_file() and not planning:
        raise PipelineError(f"Daily database does not exist at the selected path; run --db-init explicitly before daily execution")
    if database.is_file():
        try:
            db.schema_version(database)
        except db.DatabaseError as exc:
            raise PipelineError(_safe_error(exc)) from exc
    if planning:
        writable_parent = output.parent
        while not writable_parent.exists() and writable_parent != writable_parent.parent:
            writable_parent = writable_parent.parent
        if not writable_parent.is_dir() or not os.access(writable_parent, os.W_OK | os.X_OK):
            raise PipelineError("Daily output location is not writable")
    else:
        try:
            output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not os.access(output.parent, os.W_OK | os.X_OK):
                raise PipelineError("Daily output parent is not writable")
            state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            state_root.chmod(0o700)
        except OSError as exc:
            raise PipelineError(f"Cannot prepare private pipeline output/state directories ({type(exc).__name__})") from exc
    fingerprint = _fingerprint(effective, gmail_config, drive_config, jr.DEFAULT_SOURCE_CONFIG, jr.DEFAULT_PROFILE,
                               companies_path, executable)
    rotation_day = datetime.strptime(reference_date, "%Y-%m-%d").date().toordinal()
    ats_plan = ats.plan_ats(companies, effective["max_ats_requests"], day=rotation_day) if "ats" in config["sources"] else []
    return {"config": effective, "raw_daily_config": config, "sources": sources, "profile": profile,
            "companies": companies, "gmail_config": gmail_config, "drive_config": drive_config,
            "ats_plan": ats_plan,
            "executable": executable, "database": database, "output": output, "state_root": state_root,
            "run_id": run_id, "reference_date": reference_date, "reference_at": reference_at.isoformat(),
            "timezone": timezone_name, "fingerprint": fingerprint, "skip_upload": bool(skip_upload),
            "planning": planning}


class ExecutionLock:
    """Linux advisory lock scoped to one resolved SQLite database path."""
    def __init__(self, database):
        self.path = database.parent / f".{database.name}.job-radar-pipeline.lock"
        self.fd = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(self.fd)
            self.fd = None
            raise PipelineError("Another daily pipeline execution holds the database lock") from exc
        os.ftruncate(self.fd, 0)
        os.write(self.fd, json.dumps({"pid": os.getpid(), "started_at": datetime.now().astimezone().isoformat()}).encode())
        os.fsync(self.fd)
        return self

    def __exit__(self, *_):
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


def _manifest_path(state_root, run_id):
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", run_id):
        raise PipelineError("Pipeline run ID is invalid")
    return state_root / f"{run_id}.json"


def _save_manifest(path, manifest):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = (json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()
    fd, temporary = tempfile.mkstemp(prefix=".pipeline-", suffix=".tmp", dir=path.parent)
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
        raise PipelineError(f"Could not write private pipeline state ({type(exc).__name__})") from exc
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _load_manifest(path):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise PipelineError("Pipeline manifest is missing, unsafe, or too large")
        item = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PipelineError("Pipeline manifest is unreadable or malformed") from exc
    required = {"format_version", "run_id", "status", "reference_date", "reference_at", "timezone", "started_at", "finished_at",
                "database_path", "output_directory", "config_fingerprint", "stages", "request_usage", "request_budgets", "request_reservations",
                "drive_reserved_invocations", "discovery_run_id", "source_outcomes", "persistence", "report_artifacts",
                "upload_receipt", "failure_category", "failure_summary", "resume_eligible", "skip_upload"}
    if not isinstance(item, dict) or set(item) != required or item.get("format_version") != SCHEMA_VERSION:
        raise PipelineError("Pipeline manifest has an unsupported or incomplete structure")
    if (item.get("run_id") != path.stem or item.get("status") not in {"running", "complete", "partial", "failed", "interrupted"}
            or not isinstance(item.get("database_path"), str) or not isinstance(item.get("output_directory"), str)
            or not isinstance(item.get("config_fingerprint"), str) or not re.fullmatch(r"[0-9a-f]{64}", item["config_fingerprint"])
            or not isinstance(item.get("stages"), dict) or not isinstance(item.get("request_usage"), dict)
            or not isinstance(item.get("request_budgets"), dict)
            or not isinstance(item.get("request_reservations"), dict) or type(item.get("drive_reserved_invocations")) is not int
            or item["drive_reserved_invocations"] < 0 or type(item.get("resume_eligible")) is not bool
            or type(item.get("skip_upload")) is not bool or not isinstance(item.get("source_outcomes"), dict)):
        raise PipelineError("Pipeline manifest identity is inconsistent")
    if set(item["stages"]) != {"preflight", "discovery", "persistence", "report", "upload"}:
        raise PipelineError("Pipeline manifest stage structure is incomplete")
    for stage in item["stages"].values():
        if not isinstance(stage, dict) or stage.get("status") not in {"pending", "running", "succeeded", "partial", "failed", "skipped"}:
            raise PipelineError("Pipeline manifest stage state is malformed")
    try:
        reference = datetime.fromisoformat(item["reference_at"])
        zone = ZoneInfo(item["timezone"])
        if reference.tzinfo is None or reference.astimezone(zone).date().isoformat() != item["reference_date"]:
            raise ValueError("inconsistent report reference")
    except (TypeError, ValueError, KeyError) as exc:
        raise PipelineError("Pipeline manifest date/timezone identity is malformed") from exc
    except Exception as exc:
        raise PipelineError("Pipeline manifest timezone is unavailable") from exc
    if not isinstance(item["request_usage"], dict) or set(item["request_usage"]) != {"brave", "himalayas", "ats", "gmail", "drive"}:
        raise PipelineError("Pipeline manifest request accounting is incomplete")
    if set(item["request_budgets"]) != {"brave", "himalayas", "ats", "gmail", "drive"} or any(
            type(count) is not int or count < 0 for count in item["request_budgets"].values()):
        raise PipelineError("Pipeline manifest request budgets are malformed")
    for key, count in item["request_usage"].items():
        if key not in {"brave", "himalayas", "ats", "gmail", "drive"} or type(count) is not int or count < 0:
            raise PipelineError("Pipeline manifest request accounting is malformed")
    for key, count in item["request_reservations"].items():
        if key not in {"himalayas", "ats", "gmail"} or type(count) is not int or count < 0:
            raise PipelineError("Pipeline manifest request reservations are malformed")
    return item


def _new_manifest(runtime):
    return {"format_version": SCHEMA_VERSION, "run_id": runtime["run_id"], "status": "running",
            "reference_date": runtime["reference_date"], "reference_at": runtime["reference_at"], "timezone": runtime["timezone"],
            "started_at": runtime.get("pipeline_started_at", datetime.now().astimezone().isoformat()), "finished_at": None,
            "database_path": str(runtime["database"]), "output_directory": str(runtime["output"]),
            "config_fingerprint": runtime["fingerprint"], "stages": {name: {"status": "pending", "duration_seconds": None}
                for name in ("preflight", "discovery", "persistence", "report", "upload")},
            "discovery_run_id": None, "source_outcomes": {}, "request_usage": {"brave": 0, "gmail": 0, "himalayas": 0, "ats": 0, "drive": 0},
            "request_budgets": {"brave": 0, "gmail": runtime["config"]["max_gmail_requests"],
                                "himalayas": runtime["config"]["max_himalayas_requests"],
                                "ats": runtime["config"]["max_ats_requests"],
                                "drive": runtime["config"]["max_drive_requests"]},
            "request_reservations": {}, "drive_reserved_invocations": 0, "persistence": None,
            "report_artifacts": None, "upload_receipt": None,
            "failure_category": None, "failure_summary": None, "resume_eligible": False,
            "skip_upload": bool(runtime["skip_upload"] or not runtime["raw_daily_config"]["drive_enabled"])}


def _set_stage(manifest, name, status, started=None, detail=None):
    stage = manifest["stages"][name]
    if started is not None:
        stage["duration_seconds"] = round(max(0.0, time.monotonic() - started), 3)
    stage["status"] = status
    if detail is not None:
        stage["detail"] = _safe_error(detail) if status in {"failed", "partial"} else str(detail)[:200]


def _source_state(name, requests, successful_batches, errors, details=None, *, has_results=None):
    if errors and successful_batches:
        status = "partial"
    elif errors:
        status = "failed"
    else:
        status = "queried_with_results" if (successful_batches if has_results is None else has_results) else "queried_zero_vacancies"
    return {"status": status, "requests": requests, "successful_batches": successful_batches,
            "error_count": len(errors), "details": details or {}}


def _collect(runtime):
    config = runtime["config"]
    raw = {"brave": [], "himalayas": [], "gmail": [],
           "ats": {"greenhouse": [], "lever": [], "ashby": []},
           "companies": {c["id"]: c for c in runtime["companies"]}}
    errors = []
    requests = {"brave": 0, "himalayas": 0, "ats": 0, "gmail": 0}
    states = {}
    if "himalayas" in config["sources"]:
        begin = time.monotonic()
        try:
            with httpx.Client(timeout=15.0, follow_redirects=False) as client:
                found, herrors, hcounts = jr.collect(client, None, False, runtime["sources"], runtime["profile"],
                                                      max_brave_requests=0, source="himalayas",
                                                      max_himalayas_requests=config["max_himalayas_requests"])
            raw["himalayas"] = found.get("himalayas", [])
            requests["himalayas"] = hcounts.get("himalayas", 0)
            herrors = [e for e in herrors if str(e).lower().startswith("himalayas")]
            errors.extend(herrors)
            found_count = sum(len(bundle.get("response", {}).get("jobs", []))
                              for bundle in raw["himalayas"] if isinstance(bundle, dict)
                              and isinstance(bundle.get("response"), dict)
                              and isinstance(bundle["response"].get("jobs", []), list))
            successful_queries = max(0, requests["himalayas"] - len(herrors))
            states["himalayas"] = _source_state("himalayas", requests["himalayas"], successful_queries, herrors,
                                                 has_results=found_count > 0)
        except Exception as exc:
            error = f"Himalayas: {_safe_error(type(exc).__name__)}"
            errors.append(error)
            states["himalayas"] = _source_state("himalayas", requests["himalayas"], 0, [error])
        states["himalayas"]["duration_seconds"] = round(time.monotonic() - begin, 3)
    if "ats" in config["sources"]:
        begin = time.monotonic()
        try:
            planned = runtime["ats_plan"]
            with httpx.Client(timeout=15.0, follow_redirects=False) as client:
                found, aerrors, count, board_statuses, _ = ats.collect_ats(client, runtime["companies"],
                    config["max_ats_requests"], planned=planned)
            raw["ats"] = found
            requests["ats"] = count
            errors.extend(f"ATS: {e}" for e in aerrors)
            successful = sum(status.startswith("queried_") for status in board_statuses.values())
            batch_errors = [e for e in aerrors]
            if not board_statuses:
                batch_errors.append("No enabled Greenhouse or Lever boards were attempted")
            state = _source_state("ats", count, successful, batch_errors,
                                  {"boards": board_statuses, "planned_boards": len(planned)})
            if successful and not aerrors:
                state["status"] = "queried_with_results" if any(s == "queried_with_results" for s in board_statuses.values()) else "queried_zero_vacancies"
            states["ats"] = state
        except Exception as exc:
            error = f"ATS: {_safe_error(type(exc).__name__)}"
            errors.append(error)
            states["ats"] = _source_state("ats", requests["ats"], 0, [error])
        states["ats"]["duration_seconds"] = round(time.monotonic() - begin, 3)
    if "gmail" in config["sources"]:
        begin = time.monotonic()
        try:
            found, metrics = gmail.collect_gmail(executable=runtime["executable"], label_name=config["gmail_label"],
                lookback_days=config["gmail_lookback_days"], max_messages=config["max_gmail_messages"],
                request_budget=config["max_gmail_requests"])
            raw["gmail"] = found
            requests["gmail"] = metrics.get("api_invocations", 0)
            gerrors = [f"Gmail: {x}" for x in metrics.get("errors", [])]
            errors.extend(gerrors)
            successful = metrics.get("messages_retrieved", 0) or (metrics.get("messages_listed", 0) if not gerrors else 0)
            has_vacancies = bool(found)
            states["gmail"] = _source_state("gmail", requests["gmail"], int(bool(successful)), gerrors,
                {"messages_listed": metrics.get("messages_listed", 0), "messages_retrieved": metrics.get("messages_retrieved", 0),
                 "messages_parsed": metrics.get("messages_parsed", 0), "unsupported": metrics.get("unsupported", 0),
                 "vacancies_extracted": len(found)}, has_results=has_vacancies)
            runtime["gmail_metrics"] = {key: metrics.get(key) for key in ("request_budget", "api_invocations", "messages_listed",
                "messages_retrieved", "messages_parsed", "ignored", "unsupported", "parsing_failures", "genuine_vacancies_extracted")}
        except Exception as exc:
            error = f"Gmail: {_safe_error(type(exc).__name__)}"
            errors.append(error)
            states["gmail"] = _source_state("gmail", requests["gmail"], 0, [error])
        states["gmail"]["duration_seconds"] = round(time.monotonic() - begin, 3)
    return raw, errors, requests, states


def _all_sources_failed(states):
    return bool(states) and all(item["status"] == "failed" for item in states.values())


def _persist_metrics(runtime, requests, states, totals, duration):
    return {"requests": requests, "request_budgets": {"brave": 0,
            "himalayas": runtime["config"]["max_himalayas_requests"], "ats": runtime["config"]["max_ats_requests"],
            "gmail": runtime["config"]["max_gmail_requests"]}, "duration_seconds": round(duration, 2),
            "raw_counts": totals, "source_metrics": {
                name: {"enabled": True, "statuses": ({name: state["status"]} if name != "ats" else state.get("details", {}).get("boards", {}))}
                for name, state in states.items()}}


def _atomic_report_pair(output, contents, expected_hashes=None):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    output.parent.chmod(0o700)
    if output.is_symlink():
        raise PipelineError("Daily report output directory may not be a symlink")
    output.mkdir(mode=0o700, exist_ok=True)
    output.chmod(0o700)
    stage = Path(tempfile.mkdtemp(prefix=".job-radar-report-", dir=output.parent))
    try:
        hashes = {name: _sha(data) for name, data in contents.items()}
        if expected_hashes and hashes != expected_hashes:
            raise PipelineError("Regenerated report differs from the saved report identity; refusing replacement")
        for name, data in contents.items():
            staged = stage / name
            fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        for name in ("review.md", "review.json"):
            target = output / name
            if target.is_symlink():
                raise PipelineError("Daily report artifact may not be a symlink")
            if target.exists():
                if not target.is_file() or _file_hash(target) != hashes[name]:
                    raise PipelineError("Existing daily report artifact hash does not match the saved pipeline state")
            else:
                os.link(stage / name, target)
        directory_fd = os.open(output, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return hashes
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _find_db_run(database, discovery_run_id, pipeline_run_id):
    connection = db.connect(database, create=False)
    try:
        row = connection.execute("SELECT id,mode,status,metrics_json,errors_json FROM discovery_runs WHERE id=?",
                                 (discovery_run_id,)).fetchone()
    finally:
        connection.close()
    if not row or row["mode"] != f"daily pipeline:{pipeline_run_id}":
        raise PipelineError("Database discovery run identity does not match this pipeline manifest")
    try:
        metrics = json.loads(row["metrics_json"] or "{}")
        errors = json.loads(row["errors_json"] or "[]")
    except (TypeError, json.JSONDecodeError) as exc:
        raise PipelineError("Database discovery run metadata is malformed; manual reconciliation is required") from exc
    return {"id": row["id"], "mode": row["mode"], "status": row["status"], "metrics": metrics, "errors": errors}


def _generate_report(runtime, manifest, manifest_path):
    run = _find_db_run(runtime["database"], manifest["discovery_run_id"], manifest["run_id"])
    if run["status"] not in {"succeeded", "partial"}:
        raise PipelineError("Persisted discovery run is not complete; automatic recovery would be ambiguous")
    stage_started = time.monotonic()
    _set_stage(manifest, "report", "running")
    manifest["resume_eligible"] = True
    _save_manifest(manifest_path, manifest)
    reference = datetime.fromisoformat(manifest["reference_at"])
    summary = review.build_report(runtime["database"], as_of=reference, timezone_name=manifest["timezone"])
    latest = summary.get("latest_discovery_run") if isinstance(summary, dict) else None
    if not isinstance(latest, dict) or latest.get("run_id") != manifest.get("discovery_run_id"):
        raise PipelineError("Current database state no longer matches the pipeline discovery run; report recovery is ambiguous")
    markdown = review.render_markdown(summary)
    contents = {"review.md": markdown.encode("utf-8"),
                "review.json": (json.dumps(summary, indent=2, ensure_ascii=False) + "\n").encode("utf-8")}
    hashes = {name: _sha(data) for name, data in contents.items()}
    saved = manifest.get("report_artifacts")
    expected = saved.get("sha256") if isinstance(saved, dict) else None
    if expected and hashes != expected:
        raise PipelineError("Current database report differs from the saved report identity; refusing regeneration")
    manifest["report_artifacts"] = {"output_directory": manifest["output_directory"], "sha256": hashes,
                                    "database_discovery_run_id": manifest["discovery_run_id"]}
    _save_manifest(manifest_path, manifest)
    published = _atomic_report_pair(runtime["output"], contents, expected_hashes=hashes)
    manifest["report_artifacts"]["sha256"] = published
    _set_stage(manifest, "report", "succeeded", stage_started, "Markdown and JSON pair published and hash-verified")
    _save_manifest(manifest_path, manifest)
    return summary


def _existing_pair(runtime, manifest):
    info = manifest.get("report_artifacts")
    if not isinstance(info, dict) or not isinstance(info.get("sha256"), dict):
        raise PipelineError("Saved report pair identity is unavailable")
    directory = Path(info.get("output_directory", ""))
    if directory.resolve() != runtime["output"].resolve():
        raise PipelineError("Saved report output path does not match the pipeline state")
    for name in ("review.md", "review.json"):
        path = directory / name
        if not path.is_file() or path.is_symlink() or _file_hash(path) != info["sha256"].get(name):
            raise PipelineError("Saved report artifact is missing or its hash changed; refusing upload")
    try:
        verified = drive.validate_report_pair(directory)
    except drive.DriveUploadError as exc:
        raise PipelineError(f"Saved report pair is invalid: {_safe_error(exc)}") from exc
    if verified["date"] != manifest["reference_date"]:
        raise PipelineError("Saved report date does not match the pipeline reference date")
    latest = verified["model"].get("latest_discovery_run")
    if not isinstance(latest, dict) or latest.get("run_id") != manifest.get("discovery_run_id"):
        raise PipelineError("Saved report does not reference the committed discovery run")
    return verified


def _upload(runtime, manifest, manifest_path):
    config = runtime["config"]
    spent = int(manifest["request_usage"].get("drive", 0))
    if manifest.get("drive_reserved_invocations", 0):
        raise PipelineError("Drive invocation usage is uncertain after interruption; remaining budget is reserved and manual review is required")
    remaining = config["max_drive_requests"] - spent
    if remaining <= 0:
        raise PipelineError("Drive invocation budget is exhausted; separate authorization is required before another upload")
    _existing_pair(runtime, manifest)
    started = time.monotonic()
    manifest["stages"]["upload"]["status"] = "running"
    manifest["drive_reserved_invocations"] = remaining
    manifest["resume_eligible"] = True
    _save_manifest(manifest_path, manifest)
    receipt = drive.upload_review(runtime["output"], root_folder_id=runtime["drive_config"]["root_folder_id"],
        max_requests=remaining, executable=runtime["executable"], trusted_accounts=runtime["drive_config"]["trusted_accounts"],
        permitted_roles=runtime["drive_config"]["permitted_roles"])
    used = receipt.get("explicit_gws_invocations") if isinstance(receipt, dict) else None
    if type(used) is not int or not 0 <= used <= remaining:
        manifest["upload_receipt"] = {"status": "unverified", "complete_pair_available": False}
        _save_manifest(manifest_path, manifest)
        raise PipelineError("Drive invocation accounting was missing or exceeded the remaining budget; usage is reserved for manual review")
    manifest["drive_reserved_invocations"] = 0
    manifest["request_usage"]["drive"] = spent + used
    manifest["upload_receipt"] = receipt
    success = receipt.get("status") == "complete" and receipt.get("complete_pair_available") is True
    _set_stage(manifest, "upload", "succeeded" if success else "failed", started,
               "Complete report pair confirmed in Drive" if success else receipt.get("error_summary") or "Upload did not confirm both reports")
    _save_manifest(manifest_path, manifest)
    return success


def _finalize(manifest, path, status, failure_category=None, failure_summary=None, *, resumable=False):
    manifest["status"] = status
    manifest["finished_at"] = datetime.now().astimezone().isoformat()
    manifest["failure_category"] = failure_category
    manifest["failure_summary"] = _safe_error(failure_summary) if failure_summary else None
    manifest["resume_eligible"] = bool(resumable)
    _save_manifest(path, manifest)


def run_daily(*, db_path=None, output_dir=None, state_dir=None, config_path=DEFAULT_CONFIG,
              skip_upload=False, gws_executable=None, drive_root_folder_id=None):
    preflight_started = time.monotonic()
    pipeline_started_at = datetime.now().astimezone().isoformat()
    runtime = _runtime(config_path=config_path, db_path=db_path, output_dir=output_dir, state_dir=state_dir,
                       skip_upload=skip_upload, gws_executable=gws_executable,
                       drive_root_folder_id=drive_root_folder_id)
    runtime["pipeline_started_at"] = pipeline_started_at
    manifest_path = _manifest_path(runtime["state_root"], runtime["run_id"])
    with ExecutionLock(runtime["database"]), ExecutionLock(runtime["state_root"] / "pipeline-state"):
        if manifest_path.exists():
            raise PipelineError("Pipeline run ID collision; refusing to overwrite execution state")
        manifest = _new_manifest(runtime)
        _set_stage(manifest, "preflight", "succeeded", started=preflight_started,
                   detail="Local configuration, schema, paths, and executable checks passed")
        db_run_id = None
        try:
            _save_manifest(manifest_path, manifest)
            db_run_id = db.begin_run(runtime["database"], mode=f"daily pipeline:{runtime['run_id']}",
                                     started_at=db.utc_now(), output_directory=runtime["output"])
            manifest["discovery_run_id"] = db_run_id
            discovery_started = time.monotonic()
            _set_stage(manifest, "discovery", "running")
            manifest["request_reservations"] = {"gmail": runtime["config"]["max_gmail_requests"],
                "himalayas": runtime["config"]["max_himalayas_requests"], "ats": runtime["config"]["max_ats_requests"]}
            _save_manifest(manifest_path, manifest)
            raw, errors, requests, states = _collect(runtime)
            budgets = {"himalayas": runtime["config"]["max_himalayas_requests"],
                       "ats": runtime["config"]["max_ats_requests"], "gmail": runtime["config"]["max_gmail_requests"]}
            if any(type(requests.get(name)) is not int or requests.get(name) < 0 or requests.get(name) > budget
                   for name, budget in budgets.items()):
                raise PipelineError("A discovery adapter returned request accounting outside its configured budget")
            manifest["source_outcomes"] = states
            manifest["request_usage"].update(requests)
            manifest["request_reservations"] = {}
            if _all_sources_failed(states):
                metrics = {"requests": requests, "request_budgets": {"himalayas": runtime["config"]["max_himalayas_requests"],
                    "ats": runtime["config"]["max_ats_requests"], "gmail": runtime["config"]["max_gmail_requests"]},
                    "source_metrics": {name: {"enabled": True, "statuses": ({name: state["status"]} if name != "ats" else state.get("details", {}).get("boards", {}))} for name,state in states.items()}}
                db.finish_failed_run(runtime["database"], db_run_id, completed_at=db.utc_now(),
                                     error="All enabled daily discovery sources failed", metrics=metrics, errors=errors)
                _set_stage(manifest, "discovery", "failed", discovery_started, "All enabled sources failed")
                _set_stage(manifest, "persistence", "failed", detail="No discovery data was persisted")
                _finalize(manifest, manifest_path, "failed", "discovery", "All enabled daily discovery sources failed")
                return EXIT_FAILED, manifest
            discovered = db.utc_now()
            jobs, totals = jr.process(raw, discovered, runtime["sources"], runtime["profile"])
            source_partial = bool(errors)
            _set_stage(manifest, "discovery", "partial" if source_partial else "succeeded", discovery_started,
                       f"{len(jobs)} normalized records; {sum(requests.values())} source requests/invocations")
            manifest["stages"]["persistence"]["status"] = "running"
            _save_manifest(manifest_path, manifest)
            persist_started = time.monotonic()
            result = db.persist_run(runtime["database"], db_run_id, jobs, completed_at=db.utc_now(),
                mode=f"daily pipeline:{runtime['run_id']}", metrics=_persist_metrics(runtime, requests, states, totals, time.monotonic()-discovery_started),
                errors=errors, output_directory=runtime["output"])
            manifest["persistence"] = {key: result[key] for key in ("status", "records_observed", "new", "updated", "unchanged", "identity_conflicts", "total_vacancies")}
            _set_stage(manifest, "persistence", "partial" if result["status"] == "partial" else "succeeded", persist_started,
                       f"{result['records_observed']} observations committed")
            _save_manifest(manifest_path, manifest)
            try:
                _generate_report(runtime, manifest, manifest_path)
            except Exception as exc:
                _set_stage(manifest, "report", "failed", detail=_safe_error(type(exc).__name__))
                _finalize(manifest, manifest_path, "failed", "report", _safe_error(exc), resumable=True)
                return EXIT_FAILED, manifest
            if runtime["skip_upload"] or not runtime["raw_daily_config"]["drive_enabled"]:
                _set_stage(manifest, "upload", "skipped", detail="Upload disabled for this pipeline run")
                final = "partial" if source_partial else "complete"
                _finalize(manifest, manifest_path, final, "source" if source_partial else None,
                          "; ".join(errors) if errors else None)
                return (EXIT_PARTIAL if source_partial else EXIT_OK), manifest
            try:
                upload_ok = _upload(runtime, manifest, manifest_path)
            except Exception as exc:
                _set_stage(manifest, "upload", "failed", detail=_safe_error(type(exc).__name__))
                _finalize(manifest, manifest_path, "partial", "upload", _safe_error(exc), resumable=True)
                return EXIT_PARTIAL, manifest
            final = "complete" if upload_ok and not source_partial else "partial"
            _finalize(manifest, manifest_path, final, "source" if source_partial else (None if upload_ok else "upload"),
                      "; ".join(errors) if source_partial else (manifest["stages"]["upload"].get("detail") if not upload_ok else None),
                      resumable=not upload_ok)
            return (EXIT_OK if final == "complete" else EXIT_PARTIAL), manifest
        except KeyboardInterrupt:
            if db_run_id is not None:
                try:
                    db.finish_failed_run(runtime["database"], db_run_id, completed_at=db.utc_now(),
                                         error="Pipeline interrupted", status="interrupted")
                except Exception:
                    pass
            durable = (manifest["stages"].get("discovery", {}).get("status") in {"succeeded", "partial"}
                       and manifest["stages"].get("persistence", {}).get("status") in {"succeeded", "partial"}
                       and not manifest.get("request_reservations") and not manifest.get("drive_reserved_invocations"))
            try:
                _finalize(manifest, manifest_path, "interrupted", "interrupted",
                          "Pipeline interrupted; discovery outcome may require manual reconciliation", resumable=durable)
            except PipelineError:
                manifest["status"] = "interrupted"
                manifest["failure_category"] = "state"
                manifest["failure_summary"] = "Pipeline state could not be durably written after interruption; reconcile database and request usage manually"
            return EXIT_INTERRUPTED, manifest
        except Exception as exc:
            if db_run_id is not None:
                try:
                    run = _find_db_run(runtime["database"], db_run_id, runtime["run_id"])
                    if run["status"] == "running":
                        db.finish_failed_run(runtime["database"], db_run_id, completed_at=db.utc_now(),
                                             error=_safe_error(exc), status="failed")
                except Exception:
                    pass
            try:
                _finalize(manifest, manifest_path, "failed", "pipeline", _safe_error(exc), resumable=False)
            except PipelineError:
                manifest["status"] = "failed"
                manifest["failure_category"] = "state"
                manifest["failure_summary"] = "Pipeline state could not be durably written; inspect the database run before retrying"
            return EXIT_FAILED, manifest


def resume_daily(run_id, *, db_path=None, state_dir=None, config_path=DEFAULT_CONFIG, gws_executable=None,
                 drive_root_folder_id=None):
    state_root = Path(state_dir or DEFAULT_STATE_DIR).expanduser().resolve()
    manifest_path = _manifest_path(state_root, run_id)
    manifest = _load_manifest(manifest_path)
    if manifest["status"] == "complete":
        raise PipelineError("Pipeline run is already complete")
    if manifest["status"] not in {"failed", "partial", "interrupted"} or not manifest.get("resume_eligible"):
        raise PipelineError("Pipeline run is not marked as safely resumable")
    database = Path(db_path).expanduser().resolve() if db_path else Path(manifest["database_path"]).resolve()
    if database != Path(manifest["database_path"]).resolve():
        raise PipelineError("Resume database path differs from the original pipeline run")
    runtime = _runtime(config_path=config_path, db_path=database, output_dir=manifest["output_directory"],
                       state_dir=state_root, skip_upload=manifest["skip_upload"], gws_executable=gws_executable,
                       drive_root_folder_id=drive_root_folder_id, reference_date=manifest["reference_date"],
                       allow_existing_reports=True)
    if runtime["fingerprint"] != manifest["config_fingerprint"]:
        raise PipelineError("Pipeline configuration changed since the saved run; resume is not compatible")
    runtime["run_id"] = run_id
    runtime["reference_date"] = manifest["reference_date"]
    runtime["reference_at"] = manifest["reference_at"]
    runtime["timezone"] = manifest["timezone"]
    runtime["output"] = Path(manifest["output_directory"])
    with ExecutionLock(database), ExecutionLock(state_root / "pipeline-state"):
        if manifest.get("request_reservations"):
            raise PipelineError("Discovery invocation usage is uncertain after interruption; manual reconciliation is required")
        if manifest.get("drive_reserved_invocations"):
            raise PipelineError("Drive invocation usage is uncertain after interruption; manual reconciliation is required")
        discovery_status = manifest["stages"].get("discovery", {}).get("status")
        persistence_status = manifest["stages"].get("persistence", {}).get("status")
        if discovery_status not in {"succeeded", "partial"} or persistence_status not in {"succeeded", "partial"}:
            if manifest.get("discovery_run_id") is not None:
                run = _find_db_run(database, manifest["discovery_run_id"], run_id)
                if run["status"] in {"succeeded", "partial"}:
                    manifest["stages"]["discovery"]["status"] = run["status"]
                    manifest["stages"]["persistence"]["status"] = run["status"]
                    manifest["persistence"] = run.get("metrics", {})
                else:
                    raise PipelineError("Discovery/persistence completion cannot be reconciled safely; do not repeat live collection")
            else:
                raise PipelineError("No durable discovery run identity is available for safe resume")
        try:
            report_status = manifest["stages"].get("report", {}).get("status")
            if report_status != "succeeded":
                _generate_report(runtime, manifest, manifest_path)
            else:
                _existing_pair(runtime, manifest)
            if manifest["skip_upload"]:
                _set_stage(manifest, "upload", "skipped", detail="Upload was skipped in the original run")
                _finalize(manifest, manifest_path, "complete", resumable=False)
                return EXIT_OK, manifest
            if manifest["stages"].get("upload", {}).get("status") != "succeeded":
                if manifest["request_usage"].get("drive", 0) >= runtime["config"]["max_drive_requests"]:
                    raise PipelineError("Drive invocation budget is exhausted; separate authorization is required")
                if not _upload(runtime, manifest, manifest_path):
                    _finalize(manifest, manifest_path, "partial", "upload", manifest["stages"]["upload"].get("detail"), resumable=True)
                    return EXIT_PARTIAL, manifest
            source_partial = manifest["stages"]["discovery"]["status"] == "partial"
            _finalize(manifest, manifest_path, "partial" if source_partial else "complete",
                      "source" if source_partial else None, "Some sources failed or were partial" if source_partial else None,
                      resumable=False)
            return EXIT_PARTIAL if source_partial else EXIT_OK, manifest
        except Exception as exc:
            final_status = "partial" if manifest["stages"].get("report", {}).get("status") == "succeeded" else "failed"
            try:
                _finalize(manifest, manifest_path, final_status, "resume", _safe_error(exc), resumable=True)
            except PipelineError:
                manifest["status"] = final_status
                manifest["failure_category"] = "state"
                manifest["failure_summary"] = "Pipeline state could not be durably written; inspect local artifacts before retrying"
            return EXIT_PARTIAL if manifest["stages"].get("report", {}).get("status") == "succeeded" else EXIT_FAILED, manifest


def plan_daily(*, db_path=None, output_dir=None, state_dir=None, config_path=DEFAULT_CONFIG,
               skip_upload=False, gws_executable=None, drive_root_folder_id=None):
    runtime = _runtime(config_path=config_path, db_path=db_path, output_dir=output_dir, state_dir=state_dir,
                       skip_upload=skip_upload, gws_executable=gws_executable,
                       drive_root_folder_id=drive_root_folder_id, planning=True)
    config = runtime["config"]
    return {"offline": True, "database_exists": runtime["database"].is_file(),
            "database_schema_required": db.SCHEMA_VERSION, "sources": config["sources"], "brave_requests": 0,
            "gmail_message_limit": config["max_gmail_messages"], "gmail_explicit_gws_invocations": config["max_gmail_requests"] if "gmail" in config["sources"] else 0,
            "himalayas_requests": config["max_himalayas_requests"], "ats_requests": config["max_ats_requests"],
            "planned_ats_boards": [item["company"]["id"] for item in runtime["ats_plan"]],
            "drive_enabled": bool(config["drive_enabled"] and not skip_upload),
            "drive_explicit_gws_invocations": config["max_drive_requests"] if config["drive_enabled"] and not skip_upload else 0,
            "database_path": str(runtime["database"]), "output_directory": str(runtime["output"]),
            "report_reference_date": runtime["reference_date"], "pipeline_state_directory": str(runtime["state_root"]),
            "network_requests": 0, "database_created_or_migrated": False}


def pipeline_status(run_id="latest", *, state_dir=None):
    state_root = Path(state_dir or DEFAULT_STATE_DIR).expanduser().resolve()
    if run_id in (None, "latest"):
        paths = sorted(state_root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if state_root.is_dir() else []
        if not paths:
            raise PipelineError("No pipeline execution manifests are available")
        path = paths[0]
    else:
        path = _manifest_path(state_root, run_id)
    manifest = _load_manifest(path)
    return manifest


def print_summary(manifest):
    print(f"Pipeline {manifest['run_id']}: {manifest['status']}")
    for name in ("preflight", "discovery", "persistence", "report", "upload"):
        stage = manifest["stages"].get(name, {})
        duration = stage.get("duration_seconds")
        suffix = f" ({duration:.3f}s)" if isinstance(duration, (int, float)) else ""
        print(f"  {name}: {stage.get('status', 'unknown')}{suffix}")
    print("  request usage: " + ", ".join(f"{name} {count}/{manifest['request_budgets'].get(name, 0)}" for name, count in manifest["request_usage"].items()))
    if manifest.get("source_outcomes"):
        print("  source health: " + ", ".join(f"{name} {item['status']}" for name, item in manifest["source_outcomes"].items()))
    if manifest.get("report_artifacts"):
        print(f"  report date: {manifest['reference_date']} · output: {manifest['output_directory']}")
    persistence = manifest.get("persistence")
    if isinstance(persistence, dict):
        print(f"  persisted observations: {persistence.get('records_observed', 0)} · new {persistence.get('new', 0)} · updated {persistence.get('updated', 0)} · unchanged {persistence.get('unchanged', 0)}")
    if manifest.get("upload_receipt"):
        receipt = manifest["upload_receipt"]
        folder = receipt.get("destination_folder_id")
        print(f"  Drive: {receipt.get('status')} · complete pair: {receipt.get('complete_pair_available')}" + (f" · folder {folder}" if folder else ""))
    if manifest.get("failure_summary"):
        print(f"  detail: {manifest['failure_summary']}")
    print(f"  resumable: {'yes' if manifest.get('resume_eligible') else 'no'}")
