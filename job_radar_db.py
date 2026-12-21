"""Local, versioned SQLite vacancy history for Job Radar."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent
DEFAULT_DB_PATH = ROOT / "data" / "job-radar.sqlite3"
SCHEMA_VERSION = 1
BUSY_TIMEOUT_MS = 5000


class DatabaseError(RuntimeError):
    """Safe, user-facing persistence error."""


SCHEMA = """
CREATE TABLE vacancies (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    employer TEXT,
    location TEXT,
    canonical_url TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_changed_at TEXT NOT NULL,
    current_content_hash TEXT NOT NULL,
    current_record_json TEXT NOT NULL
);
CREATE TABLE vacancy_sources (
    id INTEGER PRIMARY KEY,
    vacancy_id INTEGER NOT NULL REFERENCES vacancies(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    identity_namespace TEXT NOT NULL,
    external_id TEXT,
    source_url TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    UNIQUE(vacancy_id, source, identity_namespace, external_id)
);
CREATE UNIQUE INDEX vacancy_sources_identity_unique
    ON vacancy_sources(identity_namespace, external_id)
    WHERE external_id IS NOT NULL AND identity_namespace <> 'source';
CREATE INDEX vacancy_sources_vacancy_idx ON vacancy_sources(vacancy_id);
CREATE INDEX vacancy_sources_source_idx ON vacancy_sources(source);
CREATE TABLE discovery_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    mode TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','succeeded','partial','failed','interrupted')),
    metrics_json TEXT NOT NULL DEFAULT '{}',
    errors_json TEXT NOT NULL DEFAULT '[]',
    output_directory TEXT
);
CREATE INDEX discovery_runs_started_idx ON discovery_runs(started_at DESC, id DESC);
CREATE INDEX discovery_runs_status_idx ON discovery_runs(status);
CREATE TABLE observations (
    id INTEGER PRIMARY KEY,
    vacancy_id INTEGER NOT NULL REFERENCES vacancies(id) ON DELETE CASCADE,
    run_id INTEGER NOT NULL REFERENCES discovery_runs(id) ON DELETE CASCADE,
    observed_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    record_json TEXT NOT NULL,
    disposition TEXT,
    change_type TEXT NOT NULL CHECK(change_type IN ('new','updated','unchanged')),
    UNIQUE(vacancy_id, run_id)
);
CREATE INDEX observations_run_idx ON observations(run_id);
CREATE INDEX observations_vacancy_idx ON observations(vacancy_id, observed_at DESC);
"""
MIGRATIONS = {1: SCHEMA}

CONTENT_FIELDS = (
    "title", "company", "location", "canonical_url", "posting_date", "description",
    "salary", "employment_type", "work_arrangement", "seniority", "department", "team",
)
SENSITIVE_QUERY_KEYS = {
    "trackingid", "tracking_id", "trk", "li_fat_id", "fbclid", "gclid", "dclid",
    "msclkid", "mc_eid", "mc_cid", "session", "sessionid", "sid", "token",
    "access_token", "auth", "authorization", "ref", "referrer", "campaign", "source",
}
SAFE_ID_QUERY_KEYS = {"jk", "jobid", "job_id", "gh_jid", "postingid", "posting_id"}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _safe_text(value):
    text = str(value or "")
    text = re.sub(r"(?i)https?://[^\s<>\"']+", "[link omitted]", text)
    text = re.sub(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", "[email omitted]", text)
    return " ".join(text.split()).strip()


def _safe_error(value):
    text = _safe_text(value)
    text = re.sub(r"(?i)\b(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|password|secret)\s*[:=]\s*\S+", "[credential omitted]", text)
    return text[:500]


def canonicalize_url(value):
    """Keep only safe HTTP(S) vacancy URLs and remove common personalized parameters."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parts = urlsplit(value.strip())
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            return None
        query = []
        for key, item in parse_qsl(parts.query, keep_blank_values=True):
            folded = key.casefold()
            if folded.startswith("utm_") or folded in SENSITIVE_QUERY_KEYS or folded not in SAFE_ID_QUERY_KEYS:
                continue
            query.append((key, item))
        host = parts.netloc.lower()
        return urlunsplit((parts.scheme.lower(), host, parts.path.rstrip("/"), urlencode(query), ""))
    except (ValueError, UnicodeError):
        return None


def sanitized_record(job):
    """Project a normalized vacancy onto vacancy facts, excluding candidate scoring/profile data."""
    record = {field: job.get(field) for field in CONTENT_FIELDS if job.get(field) not in (None, "", [], {})}
    for field in ("title", "company", "location", "description", "salary", "employment_type", "work_arrangement", "seniority", "department", "team"):
        if isinstance(record.get(field), str):
            record[field] = _safe_text(record[field])
    for key in ("source", "source_ids", "vacancy_id", "provider_job_id", "company_board_id", "company_id", "unresolved_url_reason", "parsing_limitations"):
        value = job.get(key)
        if value not in (None, "", [], {}):
            record[key] = value
    direct = canonicalize_url(job.get("original_job_url"))
    application = canonicalize_url(job.get("application_url"))
    if direct:
        record["original_job_url"] = direct
        if job.get("vacancy_status") == "individual vacancy":
            record["canonical_url"] = direct
    else:
        record.pop("original_job_url", None)
        record.pop("canonical_url", None)
    if application:
        record["application_url"] = application
    return record


def content_hash(record):
    content = {key: record.get(key) for key in CONTENT_FIELDS if record.get(key) not in (None, "", [], {})}
    return hashlib.sha256(_json(content).encode("utf-8")).hexdigest()


def _restrictive_connect(path):
    db_path = Path(path).expanduser().resolve()
    if str(path) == ":memory:":
        connection = sqlite3.connect(":memory:", timeout=BUSY_TIMEOUT_MS / 1000)
    else:
        try:
            parent_existed = db_path.parent.exists()
            db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if os.name == "posix":
                if not parent_existed:
                    db_path.parent.chmod(0o700)
                old_umask = os.umask(0o077)
                try:
                    connection = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_MS / 1000)
                finally:
                    os.umask(old_umask)
                if db_path.exists():
                    db_path.chmod(0o600)
            else:
                connection = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_MS / 1000)
        except (OSError, sqlite3.Error) as exc:
            raise DatabaseError(f"Cannot open SQLite database at {db_path}: {type(exc).__name__}") from exc
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return connection


def connect(path=DEFAULT_DB_PATH, *, create=True):
    if not create and str(path) != ":memory:" and not Path(path).expanduser().exists():
        raise DatabaseError(f"Database does not exist: {Path(path).expanduser().resolve()}")
    try:
        return _restrictive_connect(path)
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise DatabaseError("SQLite database is busy; close the other Job Radar process and retry") from exc
        raise DatabaseError(f"Cannot open SQLite database ({type(exc).__name__})") from exc


def initialize(path=DEFAULT_DB_PATH):
    db_path = Path(path).expanduser().resolve() if str(path) != ":memory:" else path
    connection = connect(path)
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise DatabaseError(f"Database schema version {version} is newer than supported version {SCHEMA_VERSION}")
        if version == SCHEMA_VERSION:
            return db_path
        if version == 0:
            tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
            if tables:
                raise DatabaseError("Unversioned database contains tables; refusing to modify it")
        statements = ["BEGIN EXCLUSIVE;"]
        for target in range(version + 1, SCHEMA_VERSION + 1):
            migration = MIGRATIONS.get(target)
            if migration is None:
                raise DatabaseError(f"No non-destructive migration is defined for schema version {target}")
            statements.extend((migration, f"PRAGMA user_version = {target};"))
        statements.append("COMMIT;")
        try:
            connection.executescript("\n".join(statements))
        except sqlite3.Error as exc:
            connection.rollback()
            raise DatabaseError(f"Could not initialize SQLite schema ({type(exc).__name__})") from exc
        if str(path) != ":memory:" and os.name == "posix":
            Path(path).expanduser().resolve().chmod(0o600)
        return db_path
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise DatabaseError("SQLite database is busy; close the other Job Radar process and retry") from exc
        raise DatabaseError(f"Could not initialize SQLite schema ({type(exc).__name__})") from exc
    finally:
        connection.close()


def schema_version(path=DEFAULT_DB_PATH):
    connection = connect(path, create=False)
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise DatabaseError(f"Database schema version {version} is newer than supported version {SCHEMA_VERSION}")
        if version != SCHEMA_VERSION:
            raise DatabaseError(f"Database schema is not initialized (version {version})")
        return version
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise DatabaseError("SQLite database is busy; close the other Job Radar process and retry") from exc
        raise DatabaseError(f"Cannot read SQLite schema ({type(exc).__name__})") from exc
    finally:
        connection.close()


def begin_run(path, *, mode, started_at, output_directory):
    initialize(path)
    connection = connect(path)
    try:
        cursor = connection.execute(
            "INSERT INTO discovery_runs(started_at,mode,status,output_directory) VALUES(?,?,'running',?)",
            (started_at, mode, str(Path(output_directory).expanduser().resolve())),
        )
        connection.commit()
        return cursor.lastrowid
    except sqlite3.Error as exc:
        connection.rollback()
        raise DatabaseError(f"Could not record discovery run ({type(exc).__name__})") from exc
    finally:
        connection.close()


def _sources(job, record):
    names = job.get("source_ids") or job.get("source") or []
    if isinstance(names, str): names = [names]
    return sorted({str(name) for name in names if name}) or [str(job.get("provider") or job.get("discovery_channel") or "unknown")]


def _strong_identities(job, record):
    pairs = []
    external = job.get("provider_job_id")
    provider = job.get("provider")
    board = job.get("company_board_id") or job.get("company_id") or "unknown-board"
    if external not in (None, "") and provider:
        pairs.append((str(provider), f"ats:{provider}:{board}", str(external)))
    else:
        external = job.get("vacancy_id")
        if external not in (None, ""):
            platform = job.get("originating_platform")
            if job.get("discovery_channel") == "gmail" and platform:
                source, namespace = f"gmail:{platform}", f"gmail:{platform}"
            elif "himalayas" in _sources(job, record):
                source, namespace = "himalayas", "himalayas"
            else:
                sources = _sources(job, record)
                source = sources[0]
                namespace = f"source:{source}"
            pairs.append((source, namespace, str(external)))
    if record.get("canonical_url"):
        pairs.append(("canonical_url", "url", record["canonical_url"]))
    return pairs


def _fallback_identities(job, record):
    # A long exact description is required so same-employer, same-title roles do not collide casually.
    if record.get("canonical_url") or job.get("provider_job_id") not in (None, "") or job.get("vacancy_id") not in (None, ""):
        return []
    title, employer, location, description = (record.get(key) for key in ("title", "company", "location", "description"))
    if not all(isinstance(value, str) and value.strip() for value in (title, employer, location)):
        return []
    normalized_description = re.sub(r"\s+", " ", description or "").strip().casefold()
    if len(normalized_description) < 80:
        return []
    contexts = _sources(job, record)
    if job.get("discovery_channel") == "gmail" and job.get("originating_platform"):
        contexts = [f"gmail:{job['originating_platform']}"]
    identity = hashlib.sha256(_json([title.casefold(), employer.casefold(), location.casefold(), normalized_description]).encode()).hexdigest()
    return [("fallback", f"fallback:{context}", identity) for context in contexts]


def _all_identities(job, record, *, mode="live"):
    sources = _sources(job, record)
    identities = [(source, "source", source) for source in sources]
    identities.extend(_strong_identities(job, record))
    identities.extend(_fallback_identities(job, record))
    observation_id = job.get("source_observation_id")
    platform = job.get("originating_platform")
    if job.get("discovery_channel") == "gmail" and platform and isinstance(observation_id, str) and re.fullmatch(r"[0-9a-f]{64}", observation_id):
        identities.append((f"gmail-observation:{platform}", f"observation:gmail:{platform}", observation_id))
    elif "replay" in mode.casefold():
        # Stable across identical sanitized replays, strictly namespaced away
        # from source/ATS/Gmail identities. It is never a live vacancy ID.
        replay_digest = hashlib.sha256(_json(["replay-observation-v1", sources, record]).encode()).hexdigest()
        identities.append(("offline-replay", "observation:offline-replay:v1", replay_digest))
    unique, seen = [], set()
    for identity in identities:
        if identity not in seen:
            seen.add(identity); unique.append(identity)
    return unique


def _identity_matches(connection, identities):
    matches = {}
    for source, namespace, external_id in identities:
        row = connection.execute(
            "SELECT vacancy_id FROM vacancy_sources WHERE identity_namespace=? AND external_id=? AND identity_namespace<>'source'",
            (namespace, external_id),
        ).fetchone()
        if row: matches[(source, namespace, external_id)] = row["vacancy_id"]
    return matches


def _merge_record(old, incoming):
    merged = dict(old)
    conflicts = []
    strict = {"company", "location", "canonical_url"}
    for key, value in incoming.items():
        if value in (None, "", [], {}):
            continue
        prior = merged.get(key)
        if prior in (None, "", [], {}):
            merged[key] = value
        elif prior != value:
            if key in strict:
                conflicts.append(key)
            elif key == "description" and len(str(value)) < len(str(prior)):
                continue
            else:
                merged[key] = value
    return merged, conflicts


def persist_run(path, run_id, jobs, *, completed_at, mode, metrics, errors, output_directory):
    """Persist every unique observation in one transaction and return only after commit."""
    connection = connect(path, create=False)
    observed_at = completed_at
    counts = {"new": 0, "updated": 0, "unchanged": 0}
    conflicts = []
    outcomes = []
    skipped_non_vacancy = 0
    try:
        connection.execute("BEGIN IMMEDIATE")
        run = connection.execute("SELECT status FROM discovery_runs WHERE id=?", (run_id,)).fetchone()
        if not run or run["status"] != "running":
            raise DatabaseError("Discovery run is missing or no longer active")
        seen_ids = set()
        for index, job in enumerate(jobs):
            if job.get("vacancy_status") not in {"individual vacancy", "potential vacancy requiring verification"}:
                skipped_non_vacancy += 1
                continue
            incoming = sanitized_record(job)
            if not incoming.get("title"):
                conflicts.append({"index": index, "reason": "record has no usable title; skipped"})
                continue
            digest = content_hash(incoming)
            identities = _all_identities(job, incoming, mode=mode)
            matches = _identity_matches(connection, identities)
            external_matches = {vid for (_, namespace, _), vid in matches.items() if namespace not in {"source", "url"} and not namespace.startswith("fallback:")}
            url_matches = {vid for (_, namespace, _), vid in matches.items() if namespace == "url"}
            fallback_matches = {vid for (_, namespace, _), vid in matches.items() if namespace.startswith("fallback:")}
            all_matches = external_matches | url_matches | fallback_matches
            internal_conflict = False
            if len(all_matches) == 1:
                matched_candidate = next(iter(all_matches))
                for source, namespace, external_id in identities:
                    if namespace in {"source", "url"} or namespace.startswith(("fallback:", "observation:")):
                        continue
                    attached = connection.execute("SELECT external_id FROM vacancy_sources WHERE vacancy_id=? AND identity_namespace=? AND external_id IS NOT NULL", (matched_candidate, namespace)).fetchall()
                    if attached and external_id not in {row["external_id"] for row in attached}:
                        internal_conflict = True
                old_record_row = connection.execute("SELECT canonical_url FROM vacancies WHERE id=?", (matched_candidate,)).fetchone()
                if incoming.get("canonical_url") and old_record_row["canonical_url"] and old_record_row["canonical_url"] != incoming["canonical_url"]:
                    internal_conflict = True
            if len(all_matches) > 1 or internal_conflict:
                conflicts.append({"index": index, "reason": "identity evidence points to multiple existing vacancies; retained as separate record"})
                matched_id = None
                conflicting_identity_keys = set(matches)
            else:
                matched_id = next(iter(external_matches or url_matches or fallback_matches), None)
                conflicting_identity_keys = set()
            if matched_id is not None and matched_id in seen_ids:
                conflicts.append({"index": index, "vacancy_id": matched_id, "reason": "duplicate consolidated record in one run; observation already recorded"})
                outcomes.append({"index": index, "vacancy_id": matched_id, "change_type": "unchanged", "duplicate": True})
                continue
            change = "new"
            if matched_id is None:
                cursor = connection.execute(
                    "INSERT INTO vacancies(title,employer,location,canonical_url,first_seen_at,last_seen_at,last_changed_at,current_content_hash,current_record_json) VALUES(?,?,?,?,?,?,?,?,?)",
                    (incoming["title"], incoming.get("company"), incoming.get("location"), incoming.get("canonical_url"), observed_at, observed_at, observed_at, digest, _json(incoming)),
                )
                vacancy_id = cursor.lastrowid
            else:
                vacancy_id = matched_id
                old_row = connection.execute("SELECT * FROM vacancies WHERE id=?", (vacancy_id,)).fetchone()
                old = json.loads(old_row["current_record_json"])
                merged, field_conflicts = _merge_record(old, incoming)
                if field_conflicts:
                    conflicts.append({"index": index, "vacancy_id": vacancy_id, "reason": "conflicting reliable fields retained from existing record: " + ", ".join(sorted(field_conflicts))})
                new_hash = content_hash(merged)
                change = "unchanged" if new_hash == old_row["current_content_hash"] else "updated"
                connection.execute(
                    "UPDATE vacancies SET title=?,employer=?,location=?,canonical_url=?,last_seen_at=?,last_changed_at=?,current_content_hash=?,current_record_json=? WHERE id=?",
                    (merged["title"], merged.get("company"), merged.get("location"), merged.get("canonical_url"), observed_at,
                     old_row["last_changed_at"] if change == "unchanged" else observed_at, new_hash, _json(merged), vacancy_id),
                )
                incoming = merged
                digest = new_hash
            seen_ids.add(vacancy_id)
            field_conflicts = set()
            for source, namespace, external_id in identities:
                if (source, namespace, external_id) in conflicting_identity_keys:
                    continue
                existing = connection.execute(
                    "SELECT vacancy_id FROM vacancy_sources WHERE identity_namespace=? AND external_id=? AND identity_namespace<>'source'",
                    (namespace, external_id),
                ).fetchone()
                if existing and existing["vacancy_id"] != vacancy_id:
                    conflicts.append({"index": index, "reason": "identity is already attached elsewhere; skipped conflicting identity"})
                    continue
                row = connection.execute(
                    "SELECT id FROM vacancy_sources WHERE vacancy_id=? AND source=? AND identity_namespace=? AND external_id IS ?",
                    (vacancy_id, source, namespace, external_id),
                ).fetchone()
                if row:
                    connection.execute("UPDATE vacancy_sources SET last_seen_at=?,source_url=COALESCE(?,source_url) WHERE id=?", (observed_at, incoming.get("canonical_url"), row["id"]))
                else:
                    connection.execute(
                        "INSERT INTO vacancy_sources(vacancy_id,source,identity_namespace,external_id,source_url,first_seen_at,last_seen_at) VALUES(?,?,?,?,?,?,?)",
                        (vacancy_id, source, namespace, external_id, incoming.get("canonical_url"), observed_at, observed_at),
                    )
            disposition = job.get("recommendation_category")
            connection.execute(
                "INSERT INTO observations(vacancy_id,run_id,observed_at,content_hash,record_json,disposition,change_type) VALUES(?,?,?,?,?,?,?)",
                (vacancy_id, run_id, observed_at, digest, _json(incoming), disposition, change),
            )
            counts[change] += 1
            outcomes.append({"index": index, "vacancy_id": vacancy_id, "change_type": change})
        request_metrics = metrics.get("requests", {})
        conflict_reasons=dict(Counter(item.get("reason","identity conflict") for item in conflicts))
        run_metrics = {"records_observed": sum(counts.values()), "records_skipped_non_vacancy": skipped_non_vacancy, "new": counts["new"], "updated": counts["updated"], "unchanged": counts["unchanged"], "identity_conflicts": len(conflicts), "identity_conflict_reasons": conflict_reasons, "requests": request_metrics, "request_budgets": metrics.get("request_budgets", {}), "duration_seconds": metrics.get("duration_seconds"), "raw_counts": metrics.get("raw_counts", {}), "source_metrics": metrics.get("source_metrics", {})}
        status = "partial" if errors else "succeeded"
        connection.execute(
            "UPDATE discovery_runs SET completed_at=?,status=?,metrics_json=?,errors_json=?,output_directory=? WHERE id=?",
            (completed_at, status, _json(run_metrics), _json([_safe_error(error) for error in errors]), str(Path(output_directory).expanduser().resolve()), run_id),
        )
        total = connection.execute("SELECT COUNT(*) FROM vacancies").fetchone()[0]
        connection.commit()
        return {"run_id": run_id, "status": status, "records_observed": sum(counts.values()), "records_skipped_non_vacancy": skipped_non_vacancy, **counts,
                "identity_conflicts": len(conflicts), "conflicts": conflicts, "outcomes": outcomes,
                "total_vacancies": total, "database_path": str(Path(path).expanduser().resolve())}
    except Exception as exc:
        connection.rollback()
        if isinstance(exc, DatabaseError):
            raise
        if isinstance(exc, sqlite3.OperationalError) and ("locked" in str(exc).lower() or "busy" in str(exc).lower()):
            raise DatabaseError("SQLite database is busy; no vacancy changes were committed") from exc
        raise DatabaseError(f"Vacancy persistence failed; transaction rolled back ({type(exc).__name__})") from exc
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise DatabaseError("SQLite database is busy; close the other Job Radar process and retry") from exc
        raise DatabaseError(f"Could not initialize SQLite schema ({type(exc).__name__})") from exc
    finally:
        connection.close()


def finish_failed_run(path, run_id, *, completed_at, error, status="failed", metrics=None, errors=None):
    if status not in {"failed", "partial", "interrupted"}:
        raise ValueError("status must be failed, partial, or interrupted")
    connection = connect(path, create=False)
    try:
        all_errors=[*(_safe_error(item) for item in (errors or [])),_safe_error(error)]
        connection.execute("UPDATE discovery_runs SET completed_at=?,status=?,metrics_json=?,errors_json=? WHERE id=? AND status='running'",
                           (completed_at, status, _json(metrics or {}), _json(all_errors), run_id))
        connection.commit()
    except sqlite3.Error as exc:
        connection.rollback()
        raise DatabaseError(f"Could not record failed discovery run ({type(exc).__name__})") from exc
    finally:
        connection.close()


def _run_summary(row):
    metrics = json.loads(row["metrics_json"] or "{}")
    status = "interrupted" if row["status"] == "running" else row["status"]
    return {"id": row["id"], "started_at": row["started_at"], "completed_at": row["completed_at"],
            "mode": row["mode"], "status": status, "metrics": metrics,
            "errors": json.loads(row["errors_json"] or "[]"), "output_directory": row["output_directory"]}


def status(path=DEFAULT_DB_PATH):
    version = schema_version(path)
    connection = connect(path, create=False)
    try:
        counts = {table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                  for table in ("vacancies", "vacancy_sources", "observations", "discovery_runs")}
        statuses = {row["status"]: row["n"] for row in connection.execute("SELECT status,COUNT(*) AS n FROM discovery_runs GROUP BY status")}
        if statuses.get("running"): statuses["interrupted"] = statuses.get("interrupted",0) + statuses.pop("running")
        recent_row = connection.execute("SELECT * FROM discovery_runs ORDER BY started_at DESC,id DESC LIMIT 1").fetchone()
        successful = connection.execute("SELECT * FROM discovery_runs WHERE status='succeeded' ORDER BY started_at DESC,id DESC LIMIT 1").fetchone()
        dispositions = {}
        for row in connection.execute("SELECT disposition,COUNT(*) AS n FROM observations WHERE id IN (SELECT MAX(id) FROM observations GROUP BY vacancy_id)"):
            dispositions[row["disposition"] or "Unknown"] = row["n"]
        return {"path": str(Path(path).expanduser().resolve()), "schema_version": version, **counts,
                "run_status_counts": statuses, "most_recent_run": _run_summary(recent_row) if recent_row else None,
                "most_recent_successful_run": _run_summary(successful) if successful else None,
                "current_dispositions": dispositions}
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise DatabaseError("SQLite database is busy; close the other Job Radar process and retry") from exc
        raise DatabaseError(f"Cannot read SQLite database status ({type(exc).__name__})") from exc
    finally:
        connection.close()


def history(path=DEFAULT_DB_PATH, limit=10):
    if not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise DatabaseError("History limit must be between 1 and 1000")
    schema_version(path)
    connection = connect(path, create=False)
    try:
        return [_run_summary(row) for row in connection.execute("SELECT * FROM discovery_runs ORDER BY started_at DESC,id DESC LIMIT ?", (limit,))]
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise DatabaseError("SQLite database is busy; close the other Job Radar process and retry") from exc
        raise DatabaseError(f"Cannot read SQLite history ({type(exc).__name__})") from exc
    finally:
        connection.close()
