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
SCHEMA_VERSION = 3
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
APPLICATION_SCHEMA = """
CREATE TABLE vacancy_reviews (
    id INTEGER PRIMARY KEY,
    vacancy_id INTEGER NOT NULL REFERENCES vacancies(id) ON DELETE CASCADE,
    review_status TEXT CHECK(review_status IS NULL OR review_status IN ('unreviewed','interested','shortlisted','skipped','archived')),
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX vacancy_reviews_vacancy_idx ON vacancy_reviews(vacancy_id, id DESC);
CREATE INDEX vacancy_reviews_status_idx ON vacancy_reviews(review_status, id DESC);
CREATE TRIGGER vacancy_reviews_no_update BEFORE UPDATE ON vacancy_reviews BEGIN SELECT RAISE(ABORT,'vacancy review history is append-only'); END;
CREATE TRIGGER vacancy_reviews_no_delete BEFORE DELETE ON vacancy_reviews BEGIN SELECT RAISE(ABORT,'vacancy review history is append-only'); END;
CREATE TABLE applications (
    id INTEGER PRIMARY KEY,
    vacancy_id INTEGER NOT NULL REFERENCES vacancies(id) ON DELETE RESTRICT,
    status TEXT NOT NULL CHECK(status IN ('preparing','applied','screening','assessment','interview','offer','accepted','rejected','withdrawn')),
    channel TEXT,
    application_url TEXT,
    submitted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status_changed_at TEXT NOT NULL,
    next_follow_up_at TEXT,
    cv_reference TEXT,
    cover_letter_reference TEXT
);
CREATE INDEX applications_vacancy_idx ON applications(vacancy_id, id DESC);
CREATE INDEX applications_status_idx ON applications(status, updated_at DESC, id DESC);
CREATE INDEX applications_follow_up_idx ON applications(next_follow_up_at, status);
CREATE TABLE application_events (
    id INTEGER PRIMARY KEY,
    application_id INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    previous_status TEXT,
    new_status TEXT,
    note TEXT,
    event_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX application_events_application_idx ON application_events(application_id, id DESC);
CREATE INDEX application_events_type_idx ON application_events(event_type, event_at DESC);
CREATE TRIGGER application_events_no_update BEFORE UPDATE ON application_events BEGIN SELECT RAISE(ABORT,'application event history is append-only'); END;
CREATE TRIGGER application_events_no_delete BEFORE DELETE ON application_events BEGIN SELECT RAISE(ABORT,'application event history is append-only'); END;
"""
CLASSIFICATION_SNAPSHOT_SCHEMA = "ALTER TABLE observations ADD COLUMN classification_snapshot_json TEXT;"
MIGRATIONS = {1: SCHEMA, 2: APPLICATION_SCHEMA, 3: CLASSIFICATION_SNAPSHOT_SCHEMA}
CLASSIFICATION_SNAPSHOT_VERSION = 1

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


def classification_snapshot(job, record):
    """Persist only the classification evidence needed to reproduce local review."""
    relevant=job.get("relevant_vacancy")
    if not isinstance(relevant,bool): relevant=None
    category=job.get("recommendation_category")
    if not isinstance(category,str) or category not in {"Recommended","Stretch opportunity","Requires verification","Secondary opportunity","Excluded"}:
        category=None
    verification=[]
    raw_verification=job.get("verification_requirements")
    if isinstance(raw_verification,list):
        verification=[_safe_classification_text(value)[:500] for value in raw_verification if isinstance(value,str) and _safe_classification_text(value)]
    reasons=[]
    for field in ("exclusion_reasons","eligibility_reasons"):
        values=job.get(field)
        if isinstance(values,list): reasons.extend(_safe_classification_text(value)[:500] for value in values if isinstance(value,str) and _safe_classification_text(value))
    role_reason=job.get("role_reason")
    if isinstance(role_reason,str) and role_reason.strip(): reasons.append(_safe_classification_text(role_reason)[:500])
    private_prefixes=("preferred technology requirements:","professional technology evidence:","personal-project technology evidence:")
    scoring=job.get("scoring_reasons")
    if isinstance(scoring,list):
        for value in scoring:
            if not isinstance(value,str) or value.casefold().startswith(private_prefixes): continue
            safe=_safe_classification_text(value)[:500]
            if safe: reasons.append(safe)
    raw_requirements=job.get("qualification_requirements")
    requirements=[]
    if isinstance(raw_requirements,list):
        for item in raw_requirements:
            if not isinstance(item,dict): continue
            technology=item.get("technology")
            level=item.get("level")
            if isinstance(technology,str) and level in {"mandatory","preferred","contextual"}:
                requirement={"technology":_safe_classification_text(technology)[:100],"level":level}
                alternative=item.get("alternative_group")
                if isinstance(alternative,str): requirement["alternative_group"]=_safe_classification_text(alternative)[:200]
                requirements.append(requirement)
    experience=job.get("experience_requirement")
    if isinstance(experience,dict):
        minimum=experience.get("minimum_years")
        experience={"minimum_years":minimum if isinstance(minimum,int) and not isinstance(minimum,bool) and 0<=minimum<=80 else None,
          "type":experience.get("type") if experience.get("type") in {"mandatory","preferred"} else None}
        if experience["minimum_years"] is None: experience=None
    else: experience=None
    snapshot={"format_version":CLASSIFICATION_SNAPSHOT_VERSION,"recommendation_category":category,
      "relevant_vacancy":relevant,"classification_reasons":list(dict.fromkeys(reasons)),
      "verification_requirements":list(dict.fromkeys(verification)),
      "qualification_requirements":requirements if isinstance(raw_requirements,list) else None,
      "qualification_requirements_status":("extracted" if requirements else "no_explicit_requirements_extracted" if record.get("description") else "description_unavailable") if isinstance(raw_requirements,list) else ("description_available_but_not_extracted" if record.get("description") else "description_unavailable"),
      "experience_requirement":experience,
      "seniority":_safe_classification_text(job.get("seniority"))[:100] if isinstance(job.get("seniority"),str) and job.get("seniority").strip() else None,
      "seniority_classification":_safe_classification_text(job.get("seniority_status"))[:100] if isinstance(job.get("seniority_status"),str) and job.get("seniority_status").strip() else None,
      "indonesia_eligibility":_safe_classification_text(job.get("indonesia_eligibility"))[:160] if isinstance(job.get("indonesia_eligibility"),str) and job.get("indonesia_eligibility").strip() else None,
      "role_category":job.get("role_category") if isinstance(job.get("role_category"),str) else None,
      "relevance_score":job.get("relevance_score") if isinstance(job.get("relevance_score"),int) and not isinstance(job.get("relevance_score"),bool) else None,
      "information_confidence":job.get("information_confidence") if isinstance(job.get("information_confidence"),int) and not isinstance(job.get("information_confidence"),bool) else None,
      "role_relevance_score":job.get("role_relevance_score") if isinstance(job.get("role_relevance_score"),int) and not isinstance(job.get("role_relevance_score"),bool) else None,
      "qualification_alignment_score":job.get("qualification_alignment_score") if isinstance(job.get("qualification_alignment_score"),int) and not isinstance(job.get("qualification_alignment_score"),bool) else None,
      "geographic_eligibility_score":job.get("geographic_eligibility_score") if isinstance(job.get("geographic_eligibility_score"),int) and not isinstance(job.get("geographic_eligibility_score"),bool) else None,
      "evidence_provenance":{"source_ids":list(record.get("source_ids",[])) if isinstance(record.get("source_ids"),list) else [],
        "source":list(record.get("source",[])) if isinstance(record.get("source"),list) else []}}
    rules_version=job.get("classification_rules_version")
    if isinstance(rules_version,(str,int)) and not isinstance(rules_version,bool): snapshot["classification_rules_version"]=rules_version
    return snapshot


def _safe_classification_text(value):
    text=_safe_text(value)
    text=re.sub(r"(?<!\w)(?:\+?\d[\d().\-\s]{7,}\d)(?!\w)","[contact omitted]",text)
    text=re.sub(r"(?i)\b(?:bearer\s+\S+|(?:access[_ -]?token|refresh[_ -]?token|client[_ -]?secret|password|api[_ -]?key)\s*[:=]\s*\S+)","[credential omitted]",text)
    text=re.sub(r"(?i)(?:/home/|/Users/|/private/|/tmp/|[A-Z]:\\)[^\s,;]+","[path omitted]",text)
    return text


def _backfill_evidence(job, observation, run, source_run, source_observation, evidence_db_path):
    if not isinstance(job,dict): return "conflicting",None
    if job.get("persistent_vacancy_id")!=observation["vacancy_id"]: return "conflicting",None
    if job.get("discovery_status")!=observation["change_type"]: return "conflicting",None
    if job.get("recommendation_category")!=observation["disposition"]: return "conflicting",None
    if content_hash(sanitized_record(job))!=observation["content_hash"]: return "conflicting",None
    if source_observation is None or source_run is None: return "conflicting",None
    if source_run["mode"]!=run["mode"] or source_run["status"]!=run["status"] or Path(source_run["output_directory"] or "").resolve()!=Path(run["output_directory"] or "").resolve():
        return "conflicting",None
    if tuple(source_observation[key] for key in ("content_hash","disposition","change_type")) != tuple(observation[key] for key in ("content_hash","disposition","change_type")):
        return "conflicting",None
    report_path=Path(run["output_directory"] or "")/"report.md"
    jobs_path=Path(run["output_directory"] or "")/"jobs.json"
    if not report_path.is_file() or not jobs_path.is_file(): return "missing",None
    try:
        report=report_path.read_text(encoding="utf-8")
        db_match=re.search(r"(?m)^- Database: (.+)$",report)
        run_match=re.search(r"(?m)^- Run ID: (\d+)\s*$",report)
        status_match=re.search(r"(?m)^- Persistence status: (\w+)\s*$",report)
        if not db_match or not run_match or not status_match: return "conflicting",None
        recorded_database=db_match.group(1).strip().strip("`")
        if Path(recorded_database).expanduser().resolve()!=Path(evidence_db_path).expanduser().resolve(): return "conflicting",None
        if int(run_match.group(1))!=observation["run_id"] or status_match.group(1)!=run["status"] or run["status"] not in {"succeeded","partial"}: return "conflicting",None
        payload=json.loads(jobs_path.read_text(encoding="utf-8"))
        if not isinstance(payload,list): return "conflicting",None
    except (OSError,ValueError,TypeError,json.JSONDecodeError):
        return "missing",None
    matches=[item for item in payload if isinstance(item,dict) and item.get("persistent_vacancy_id")==observation["vacancy_id"]]
    if not matches: return "missing",None
    if len(matches)>1: return "ambiguous",None
    snapshot=classification_snapshot(matches[0],observation["record"])
    if snapshot["recommendation_category"]!=observation["disposition"]: return "conflicting",None
    return "matched",snapshot


def backfill_classification(path, *, evidence_db_path=None, dry_run=False):
    """Backfill snapshots only from run-associated report evidence matching stored observations."""
    schema_version(path)
    evidence_path=Path(evidence_db_path or path).expanduser().resolve()
    db_path=Path(path).expanduser().resolve()
    if dry_run:
        try:
            target=sqlite3.connect(f"file:{db_path}?mode=ro",uri=True,timeout=BUSY_TIMEOUT_MS/1000)
        except sqlite3.OperationalError as exc:
            raise DatabaseError("Could not open database for read-only classification backfill") from exc
        target.row_factory=sqlite3.Row
    else:
        target=connect(path,create=False)
    evidence=None
    try:
        evidence=sqlite3.connect(f"file:{evidence_path}?mode=ro",uri=True,timeout=BUSY_TIMEOUT_MS/1000)
        evidence.row_factory=sqlite3.Row
        source_schema=evidence.execute("PRAGMA user_version").fetchone()[0]
        if source_schema not in {2,3}:
            raise DatabaseError(f"Evidence database schema version {source_schema} is unsupported for backfill")
        target_rows=target.execute("""SELECT o.*,r.output_directory,r.mode,r.status,v.current_record_json
          FROM observations o JOIN discovery_runs r ON r.id=o.run_id JOIN vacancies v ON v.id=o.vacancy_id ORDER BY o.id""").fetchall()
        source_rows={}
        source_runs={}
        for row in target_rows:
            source_rows[(row["run_id"],row["vacancy_id"])]=evidence.execute("SELECT content_hash,disposition,change_type FROM observations WHERE id=? AND run_id=? AND vacancy_id=?",(row["id"],row["run_id"],row["vacancy_id"])).fetchone()
            source_runs[row["run_id"]]=evidence.execute("SELECT mode,status,output_directory FROM discovery_runs WHERE id=?",(row["run_id"],)).fetchone()
        counts={key:0 for key in ("eligible","matched","backfilled","already_populated","missing","ambiguous","conflicting")}
        pending=[]
        for row in target_rows:
            if row["classification_snapshot_json"]:
                try: existing=json.loads(row["classification_snapshot_json"])
                except json.JSONDecodeError: existing=None
                if isinstance(existing,dict) and existing.get("format_version")==CLASSIFICATION_SNAPSHOT_VERSION and existing.get("recommendation_category")==row["disposition"]:
                    counts["already_populated"]+=1
                else: counts["conflicting"]+=1
                continue
            counts["eligible"]+=1
            source_observation=source_rows[(row["run_id"],row["vacancy_id"])]
            run={"id":row["run_id"],"output_directory":row["output_directory"],"mode":row["mode"],"status":row["status"]}
            path_to_jobs=Path(run["output_directory"] or "")/"jobs.json"
            if not path_to_jobs.is_file():
                counts["missing"]+=1;continue
            try: data=json.loads(path_to_jobs.read_text(encoding="utf-8"))
            except (OSError,json.JSONDecodeError):
                counts["missing"]+=1;continue
            if not isinstance(data,list):
                counts["conflicting"]+=1;continue
            matches=[item for item in data if isinstance(item,dict) and item.get("persistent_vacancy_id")==row["vacancy_id"]]
            if len(matches)>1:
                counts["ambiguous"]+=1;continue
            if not matches:
                counts["missing"]+=1;continue
            record=json.loads(row["record_json"] or "{}")
            classification={key:row[key] for key in ("content_hash","disposition","change_type","run_id","vacancy_id")}
            classification["record"]=record
            outcome,snapshot=_backfill_evidence(matches[0],classification,run,source_runs.get(row["run_id"]),source_observation,evidence_path)
            counts[outcome]+=1
            if outcome=="matched": pending.append((row["id"],_json(snapshot)))
        if not dry_run and pending:
            evidence.close();evidence=None
            target.execute("BEGIN IMMEDIATE")
            for observation_id,snapshot_json in pending:
                updated=target.execute("UPDATE observations SET classification_snapshot_json=? WHERE id=? AND classification_snapshot_json IS NULL",(snapshot_json,observation_id)).rowcount
                if updated!=1: raise DatabaseError("Observation changed while classification backfill was being applied")
            target.commit();counts["backfilled"]=len(pending)
        return {**counts,"total_observations":len(target_rows),"dry_run":bool(dry_run),"database_path":str(db_path)}
    except DatabaseError:
        if target.in_transaction: target.rollback()
        raise
    except sqlite3.Error as exc:
        if target.in_transaction: target.rollback()
        raise DatabaseError(f"Could not backfill classification snapshots ({type(exc).__name__})") from exc
    finally:
        if evidence is not None: evidence.close()
        target.close()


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
    schema_version(path)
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
            snapshot=classification_snapshot(job,incoming)
            if snapshot["recommendation_category"] is not None and snapshot["recommendation_category"] != job.get("recommendation_category"):
                raise DatabaseError("Classification snapshot disposition does not match the observation")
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
                "INSERT INTO observations(vacancy_id,run_id,observed_at,content_hash,record_json,disposition,change_type,classification_snapshot_json) VALUES(?,?,?,?,?,?,?,?)",
                (vacancy_id, run_id, observed_at, digest, _json(incoming), disposition, change, _json(snapshot)),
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


def current_vacancy_observations(connection):
    """Return exactly one latest observation (or an explicit unknown) per vacancy."""
    return connection.execute("""SELECT v.*, COALESCE(o.disposition,'Unknown') AS disposition,
      o.run_id, o.observed_at, o.change_type AS last_change_type, o.classification_snapshot_json, dr.mode AS last_observation_mode,
      COALESCE((SELECT r.review_status FROM vacancy_reviews r WHERE r.vacancy_id=v.id AND r.review_status IS NOT NULL ORDER BY r.id DESC LIMIT 1),'unreviewed') AS review_status,
      (SELECT r.note FROM vacancy_reviews r WHERE r.vacancy_id=v.id AND r.note IS NOT NULL ORDER BY r.id DESC LIMIT 1) AS review_note,
      a.id AS application_id, a.status AS application_status, a.next_follow_up_at
      FROM vacancies v
      LEFT JOIN observations o ON o.id=(SELECT MAX(x.id) FROM observations x WHERE x.vacancy_id=v.id)
      LEFT JOIN discovery_runs dr ON dr.id=o.run_id
      LEFT JOIN applications a ON a.id=(SELECT MAX(x.id) FROM applications x WHERE x.vacancy_id=v.id)
      ORDER BY v.last_seen_at DESC, v.id DESC""").fetchall()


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
        dispositions = dict(Counter(row["disposition"] for row in current_vacancy_observations(connection)))
        reviews={row["review_status"]:row["n"] for row in connection.execute("SELECT COALESCE((SELECT r.review_status FROM vacancy_reviews r WHERE r.vacancy_id=v.id AND r.review_status IS NOT NULL ORDER BY r.id DESC LIMIT 1),'unreviewed') AS review_status,COUNT(*) AS n FROM vacancies v GROUP BY review_status")}
        applications={row["status"]:row["n"] for row in connection.execute("SELECT status,COUNT(*) AS n FROM applications GROUP BY status")}
        application_events=connection.execute("SELECT COUNT(*) FROM application_events").fetchone()[0]
        followups=connection.execute("SELECT COUNT(*) FROM applications WHERE next_follow_up_at IS NOT NULL AND status NOT IN ('accepted','rejected','withdrawn')").fetchone()[0]
        return {"path": str(Path(path).expanduser().resolve()), "schema_version": version, **counts,
                "run_status_counts": statuses, "most_recent_run": _run_summary(recent_row) if recent_row else None,
                "most_recent_successful_run": _run_summary(successful) if successful else None,
                "current_dispositions": dispositions,"review_status_counts":reviews,"application_status_counts":applications,
                "application_events":application_events,"actionable_followups":followups}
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


REVIEW_STATUSES = {"unreviewed", "interested", "shortlisted", "skipped", "archived"}
APPLICATION_STATUSES = {"preparing", "applied", "screening", "assessment", "interview", "offer", "accepted", "rejected", "withdrawn"}
TERMINAL_APPLICATION_STATUSES = {"accepted", "rejected", "withdrawn"}


def _require_status(value, choices, label):
    if value not in choices:
        raise DatabaseError(f"Invalid {label}: {value}")
    return value


def _local_date(value, label):
    if value is None:
        return None
    from datetime import date
    try:
        parsed = date.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise DatabaseError(f"{label} must be an ISO date (YYYY-MM-DD)") from exc
    if parsed.isoformat() != str(value):
        raise DatabaseError(f"{label} must be an ISO date (YYYY-MM-DD)")
    return parsed.isoformat()


def _bounded_text(value, label, maximum=4000, *, empty_none=True):
    if value is None:
        return None
    if not isinstance(value, str):
        raise DatabaseError(f"{label} must be text")
    value=value.strip()
    if len(value)>maximum or any(ord(ch)<32 and ch not in "\n\t\r" for ch in value):
        raise DatabaseError(f"{label} is too long or contains control characters")
    return value or (None if empty_none else "")


def _document_reference(value, label):
    value=_bounded_text(value,label,1000)
    if value is None: return None
    if re.match(r"(?i)^https?://",value):
        normalized=canonicalize_url(value)
        if normalized is None: raise DatabaseError(f"{label} must be a safe HTTP(S) URL or local path")
        return normalized
    if re.match(r"(?i)^[a-z][a-z0-9+.-]*:",value) and not re.match(r"^[A-Za-z]:[\\/]",value):
        raise DatabaseError(f"{label} has an unsupported URL scheme")
    return value


def _review_status(connection, vacancy_id):
    row=connection.execute("SELECT review_status FROM vacancy_reviews WHERE vacancy_id=? AND review_status IS NOT NULL ORDER BY id DESC LIMIT 1",(vacancy_id,)).fetchone()
    return row["review_status"] if row else "unreviewed"


def _event(connection, application_id, event_type, *, previous=None, new=None, note=None, metadata=None, event_at=None):
    connection.execute("INSERT INTO application_events(application_id,event_type,previous_status,new_status,note,event_at,metadata_json) VALUES(?,?,?,?,?,?,?)",
                       (application_id,event_type,previous,new,note,event_at or utc_now(),_json(metadata or {})))


def _record_and_add_source(connection, vacancy_id, record, source, now):
    connection.execute("INSERT OR IGNORE INTO vacancy_sources(vacancy_id,source,identity_namespace,external_id,source_url,first_seen_at,last_seen_at) VALUES(?,?,'source',?,?,?,?)",
                       (vacancy_id,source,source,record.get("canonical_url"),now,now))
    connection.execute("UPDATE vacancy_sources SET last_seen_at=?,source_url=COALESCE(?,source_url) WHERE vacancy_id=? AND source=? AND identity_namespace='source' AND external_id=?",
                       (now,record.get("canonical_url"),vacancy_id,source,source))


def add_manual_vacancy(path, *, title, employer=None, location=None, url=None, source="manual", description=None, note=None):
    schema_version(path)
    title=_bounded_text(title,"Title",180,empty_none=False)
    if not title:
        raise DatabaseError("Vacancy title is required")
    source_slug=re.sub(r"[^a-z0-9._-]+","-",str(source or "manual").strip().casefold()).strip("-._") or "manual"
    source_id=f"manual:{source_slug[:60]}"
    employer=_bounded_text(employer,"Employer",160)
    location=_bounded_text(location,"Location",160)
    description=_bounded_text(description,"Description",10000)
    if url is not None and canonicalize_url(url) is None:
        raise DatabaseError("Vacancy URL must be a safe HTTP(S) URL without credentials")
    canonical=canonicalize_url(url)
    note=_bounded_text(note,"Review note",4000)
    now=utc_now()
    incoming={"title":title,"company":employer,"location":location,"description":description,"canonical_url":canonical,"source_ids":[source_id]}
    incoming={k:v for k,v in incoming.items() if v not in (None,"")}
    identities=_all_identities({"source_ids":[source_id]},incoming,mode="manual")
    connection=connect(path,create=False)
    try:
        connection.execute("BEGIN IMMEDIATE")
        matches=_identity_matches(connection,identities)
        ids={vid for (_,namespace,_),vid in matches.items() if namespace!="source"}
        conflict= len(ids)>1
        vacancy_id=None if conflict else next(iter(ids),None)
        created=vacancy_id is None
        if created:
            digest=content_hash(incoming)
            cursor=connection.execute("INSERT INTO vacancies(title,employer,location,canonical_url,first_seen_at,last_seen_at,last_changed_at,current_content_hash,current_record_json) VALUES(?,?,?,?,?,?,?,?,?)",
                                      (title,employer,location,canonical,now,now,now,digest,_json(incoming)))
            vacancy_id=cursor.lastrowid
        else:
            row=connection.execute("SELECT * FROM vacancies WHERE id=?",(vacancy_id,)).fetchone()
            old=json.loads(row["current_record_json"])
            if old.get("title") and incoming.get("title") and old["title"]!=incoming["title"]:
                incoming.pop("title",None)
                conflict=True
            merged,field_conflicts=_merge_record(old,incoming)
            digest=content_hash(merged)
            changed=digest!=row["current_content_hash"]
            connection.execute("UPDATE vacancies SET title=?,employer=?,location=?,canonical_url=?,last_changed_at=?,current_content_hash=?,current_record_json=? WHERE id=?",
                               (merged["title"],merged.get("company"),merged.get("location"),merged.get("canonical_url"),now if changed else row["last_changed_at"],digest,_json(merged),vacancy_id))
            if field_conflicts:
                conflict=True
        _record_and_add_source(connection,vacancy_id,incoming,source_id,now)
        if note:
            connection.execute("INSERT INTO vacancy_reviews(vacancy_id,review_status,note,created_at) VALUES(?,NULL,?,?)",(vacancy_id,note,now))
        connection.commit()
        return {"vacancy_id":vacancy_id,"created":created,"possible_identity_conflict":conflict}
    except sqlite3.Error as exc:
        connection.rollback()
        raise DatabaseError(f"Could not save manual vacancy ({type(exc).__name__})") from exc
    finally:
        connection.close()


def edit_vacancy(path, vacancy_id, *, title=None, employer=None, location=None, url=None, description=None, source=None):
    schema_version(path)
    updates={}
    if title is not None:
        updates["title"]=_bounded_text(title,"Title",180,empty_none=False)
        if not updates["title"]: raise DatabaseError("Vacancy title cannot be empty")
    if employer is not None: updates["company"]=_bounded_text(employer,"Employer",160)
    if location is not None: updates["location"]=_bounded_text(location,"Location",160)
    if description is not None: updates["description"]=_bounded_text(description,"Description",10000)
    if url is not None:
        if url and canonicalize_url(url) is None: raise DatabaseError("Vacancy URL must be a safe HTTP(S) URL without credentials")
        updates["canonical_url"]=canonicalize_url(url)
    if not updates and source is None:
        raise DatabaseError("Provide at least one vacancy field to edit")
    now=utc_now(); connection=connect(path,create=False)
    try:
        connection.execute("BEGIN IMMEDIATE")
        row=connection.execute("SELECT * FROM vacancies WHERE id=?",(vacancy_id,)).fetchone()
        if not row: raise DatabaseError(f"Vacancy {vacancy_id} does not exist")
        record=json.loads(row["current_record_json"])
        for key,value in updates.items():
            if value is None: record.pop(key,None)
            else: record[key]=value
        digest=content_hash(record)
        connection.execute("UPDATE vacancies SET title=?,employer=?,location=?,canonical_url=?,last_changed_at=?,current_content_hash=?,current_record_json=? WHERE id=?",
                           (record.get("title",row["title"]),record.get("company"),record.get("location"),record.get("canonical_url"),now if digest!=row["current_content_hash"] else row["last_changed_at"],digest,_json(record),vacancy_id))
        if source is not None:
            source_slug=re.sub(r"[^a-z0-9._-]+","-",str(source).strip().casefold()).strip("-._") or "manual"
            _record_and_add_source(connection,vacancy_id,record,f"manual:{source_slug[:60]}",now)
        connection.commit()
        return get_vacancy(path,vacancy_id)
    except sqlite3.Error as exc:
        connection.rollback()
        raise DatabaseError(f"Could not update vacancy ({type(exc).__name__})") from exc
    finally:
        connection.close()


def add_review_event(path, vacancy_id, *, review_status=None, note=None):
    schema_version(path)
    if review_status is not None: _require_status(review_status,REVIEW_STATUSES,"review status")
    note=_bounded_text(note,"Review note",4000)
    if review_status is None and note is None: raise DatabaseError("A review status or note is required")
    now=utc_now(); connection=connect(path,create=False)
    try:
        connection.execute("BEGIN IMMEDIATE")
        if not connection.execute("SELECT 1 FROM vacancies WHERE id=?",(vacancy_id,)).fetchone(): raise DatabaseError(f"Vacancy {vacancy_id} does not exist")
        connection.execute("INSERT INTO vacancy_reviews(vacancy_id,review_status,note,created_at) VALUES(?,?,?,?)",(vacancy_id,review_status,note,now))
        connection.commit()
        return _review_status(connection,vacancy_id)
    except sqlite3.Error as exc:
        connection.rollback(); raise DatabaseError(f"Could not save vacancy review ({type(exc).__name__})") from exc
    finally: connection.close()


def _vacancy_summary(row, review_status=None):
    return {"id":row["id"],"title":row["title"],"employer":row["employer"],"location":row["location"],"canonical_url":row["canonical_url"],"first_seen_at":row["first_seen_at"],"last_seen_at":row["last_seen_at"],"review_status":review_status or "unreviewed","disposition":row["disposition"],"sources":row["sources"],"application_count":row["application_count"]}


def list_vacancies(path=DEFAULT_DB_PATH, *, review_status=None, classification=None, search=None, source=None, application_filter=None, limit=50):
    schema_version(path)
    if review_status is not None: _require_status(review_status,REVIEW_STATUSES,"review status")
    if not 1<=int(limit)<=1000: raise DatabaseError("Vacancy limit must be 1..1000")
    if application_filter not in (None,"yes","no"): raise DatabaseError("Application filter must be yes or no")
    sql="""SELECT v.*,COALESCE((SELECT o.disposition FROM observations o WHERE o.vacancy_id=v.id ORDER BY o.id DESC LIMIT 1),'Unknown') AS disposition,
      COALESCE((SELECT group_concat(DISTINCT vs.source) FROM vacancy_sources vs WHERE vs.vacancy_id=v.id),'unknown') AS sources,
      (SELECT COUNT(*) FROM applications a WHERE a.vacancy_id=v.id) AS application_count
      FROM vacancies v WHERE 1=1"""
    args=[]
    if review_status is not None:
        sql+=" AND COALESCE((SELECT r.review_status FROM vacancy_reviews r WHERE r.vacancy_id=v.id AND r.review_status IS NOT NULL ORDER BY r.id DESC LIMIT 1),'unreviewed')=?";args.append(review_status)
    if classification is not None: sql+=" AND COALESCE((SELECT o.disposition FROM observations o WHERE o.vacancy_id=v.id ORDER BY o.id DESC LIMIT 1),'Unknown')=?";args.append(classification)
    if search:
        sql+=" AND (v.title LIKE ? OR COALESCE(v.employer,'') LIKE ?)";args.extend((f"%{search}%",f"%{search}%"))
    if source:
        sql+=" AND EXISTS(SELECT 1 FROM vacancy_sources vs WHERE vs.vacancy_id=v.id AND vs.source LIKE ?)";args.append(f"%{source}%")
    if application_filter=="yes": sql+=" AND EXISTS(SELECT 1 FROM applications a WHERE a.vacancy_id=v.id)"
    if application_filter=="no": sql+=" AND NOT EXISTS(SELECT 1 FROM applications a WHERE a.vacancy_id=v.id)"
    sql+=" ORDER BY v.last_seen_at DESC,v.id DESC LIMIT ?";args.append(int(limit))
    connection=connect(path,create=False)
    try:
        rows=connection.execute(sql,args).fetchall()
        return [_vacancy_summary(row,_review_status(connection,row["id"])) for row in rows]
    finally: connection.close()


def get_vacancy(path, vacancy_id):
    schema_version(path)
    connection=connect(path,create=False)
    try:
        row=connection.execute("""SELECT v.*,COALESCE((SELECT o.disposition FROM observations o WHERE o.vacancy_id=v.id ORDER BY o.id DESC LIMIT 1),'Unknown') AS disposition,
        COALESCE((SELECT group_concat(DISTINCT source) FROM vacancy_sources WHERE vacancy_id=v.id),'unknown') AS sources FROM vacancies v WHERE id=?""",(vacancy_id,)).fetchone()
        if not row: raise DatabaseError(f"Vacancy {vacancy_id} does not exist")
        result=dict(row);result["record"]=json.loads(result.pop("current_record_json"));result["review_status"]=_review_status(connection,vacancy_id)
        result["review_history"]=[dict(item) for item in connection.execute("SELECT id,review_status,note,created_at FROM vacancy_reviews WHERE vacancy_id=? ORDER BY id",(vacancy_id,))]
        result["applications"]=[dict(item) for item in connection.execute("SELECT id,status,channel,application_url,submitted_at,created_at,updated_at,status_changed_at,next_follow_up_at,cv_reference,cover_letter_reference FROM applications WHERE vacancy_id=? ORDER BY id DESC",(vacancy_id,))]
        return result
    finally: connection.close()


def create_application(path, vacancy_id, *, status="preparing", channel=None, application_url=None, submitted_at=None, cv_reference=None, cover_letter_reference=None, follow_up_date=None, timezone_name="Asia/Makassar", reapply=False):
    schema_version(path);_require_status(status,APPLICATION_STATUSES,"application status")
    submitted_at=_local_date(submitted_at,"Submission date");follow_up_date=_local_date(follow_up_date,"Follow-up date")
    channel=_bounded_text(channel,"Application channel",120)
    for label,value in (("Application URL",application_url),):
        if value is not None and value and canonicalize_url(value) is None: raise DatabaseError(f"{label} must be a safe HTTP(S) URL without credentials")
    application_url=canonicalize_url(application_url)
    cv_reference=_document_reference(cv_reference,"CV reference");cover_letter_reference=_document_reference(cover_letter_reference,"Cover-letter reference")
    if status=="applied" and submitted_at is None:
        from zoneinfo import ZoneInfo
        from datetime import datetime
        try: submitted_at=datetime.now(ZoneInfo(timezone_name)).date().isoformat()
        except Exception as exc: raise DatabaseError("Candidate timezone is invalid") from exc
    now=utc_now();connection=connect(path,create=False)
    try:
        connection.execute("BEGIN IMMEDIATE")
        if not connection.execute("SELECT 1 FROM vacancies WHERE id=?",(vacancy_id,)).fetchone(): raise DatabaseError(f"Vacancy {vacancy_id} does not exist")
        existing=connection.execute("SELECT id,status FROM applications WHERE vacancy_id=? ORDER BY id DESC",(vacancy_id,)).fetchall()
        active=next((item for item in existing if item["status"] not in TERMINAL_APPLICATION_STATUSES),None)
        if active: connection.rollback();return {"created":False,"id":active["id"],"status":active["status"]}
        if existing and not reapply:
            item=existing[0];connection.rollback();return {"created":False,"id":item["id"],"status":item["status"],"reapply_required":True}
        cursor=connection.execute("INSERT INTO applications(vacancy_id,status,channel,application_url,submitted_at,created_at,updated_at,status_changed_at,next_follow_up_at,cv_reference,cover_letter_reference) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                  (vacancy_id,status,channel,application_url,submitted_at,now,now,now,follow_up_date,cv_reference,cover_letter_reference))
        app_id=cursor.lastrowid
        _event(connection,app_id,"created",new=status,metadata={"channel":channel,"application_url":application_url,"submitted_at":submitted_at,"next_follow_up_at":follow_up_date,"cv_reference":cv_reference,"cover_letter_reference":cover_letter_reference},event_at=now)
        if submitted_at is not None: _event(connection,app_id,"submission_recorded",new=status,metadata={"submitted_at":submitted_at},event_at=now)
        connection.commit();return {"created":True,"id":app_id,"status":status}
    except sqlite3.Error as exc:
        connection.rollback();raise DatabaseError(f"Could not create application ({type(exc).__name__})") from exc
    finally: connection.close()


def update_application(path, application_id, *, status=None, note=None, channel=None, application_url=None, submitted_at=None, cv_reference=None, cover_letter_reference=None, follow_up_date=None, clear_follow_up=False, reopen=False, correct_status=False, timezone_name="Asia/Makassar"):
    schema_version(path)
    if status is not None: _require_status(status,APPLICATION_STATUSES,"application status")
    note=_bounded_text(note,"Application note",4000)
    updates={}
    if channel is not None: updates["channel"]=_bounded_text(channel,"Application channel",120)
    if application_url is not None:
        if application_url and canonicalize_url(application_url) is None: raise DatabaseError("Application URL must be a safe HTTP(S) URL without credentials")
        updates["application_url"]=canonicalize_url(application_url)
    if submitted_at is not None: updates["submitted_at"]=_local_date(submitted_at,"Submission date")
    if cv_reference is not None: updates["cv_reference"]=_document_reference(cv_reference,"CV reference")
    if cover_letter_reference is not None: updates["cover_letter_reference"]=_document_reference(cover_letter_reference,"Cover-letter reference")
    if clear_follow_up and follow_up_date is not None: raise DatabaseError("Choose a follow-up date or clear it")
    if clear_follow_up: updates["next_follow_up_at"]=None
    elif follow_up_date is not None: updates["next_follow_up_at"]=_local_date(follow_up_date,"Follow-up date")
    if status is None and not updates and note is None: raise DatabaseError("Provide an application status, metadata change, or note")
    now=utc_now();connection=connect(path,create=False)
    try:
        connection.execute("BEGIN IMMEDIATE")
        row=connection.execute("SELECT * FROM applications WHERE id=?",(application_id,)).fetchone()
        if not row: raise DatabaseError(f"Application {application_id} does not exist")
        previous=row["status"]; status_changed=status is not None and status!=previous
        if status_changed and previous in TERMINAL_APPLICATION_STATUSES:
            if status in TERMINAL_APPLICATION_STATUSES and not correct_status: raise DatabaseError("Changing a terminal application status requires --correct-status")
            if status not in TERMINAL_APPLICATION_STATUSES and not (reopen or correct_status): raise DatabaseError("Reopening a terminal application requires --reopen or --correct-status")
        if status_changed:
            event_type="status_corrected" if correct_status else "status_reopened" if previous in TERMINAL_APPLICATION_STATUSES else "status_changed"
            _event(connection,application_id,event_type,previous=previous,new=status,event_at=now)
            updates["status"]=status;updates["status_changed_at"]=now
        if status=="applied" and not row["submitted_at"] and "submitted_at" not in updates:
            from zoneinfo import ZoneInfo
            from datetime import datetime
            try: updates["submitted_at"]=datetime.now(ZoneInfo(timezone_name)).date().isoformat()
            except Exception as exc: raise DatabaseError("Candidate timezone is invalid") from exc
        changed={key:value for key,value in updates.items() if row[key]!=value}
        if changed:
            assignments=", ".join(f"{key}=?" for key in changed)
            connection.execute(f"UPDATE applications SET {assignments},updated_at=? WHERE id=?",(*changed.values(),now,application_id))
            event_type="submission_recorded" if "submitted_at" in changed else "follow_up_cleared" if changed=={"next_follow_up_at":None} else "follow_up_set" if set(changed)=={"next_follow_up_at"} else "document_reference_changed" if set(changed)&{"cv_reference","cover_letter_reference"} else "metadata_changed"
            _event(connection,application_id,event_type,metadata=changed,event_at=now)
        if note is not None: _event(connection,application_id,"note",note=note,event_at=now)
        connection.commit()
        return get_application(path,application_id)
    except sqlite3.Error as exc:
        connection.rollback();raise DatabaseError(f"Could not update application ({type(exc).__name__})") from exc
    finally: connection.close()


def get_application(path, application_id):
    schema_version(path);connection=connect(path,create=False)
    try:
        row=connection.execute("SELECT a.*,v.title,v.employer,v.location,v.canonical_url FROM applications a JOIN vacancies v ON v.id=a.vacancy_id WHERE a.id=?",(application_id,)).fetchone()
        if not row: raise DatabaseError(f"Application {application_id} does not exist")
        result=dict(row);result["events"]=[dict(item) for item in connection.execute("SELECT * FROM application_events WHERE application_id=? ORDER BY id",(application_id,))]
        return result
    finally: connection.close()


def list_applications(path=DEFAULT_DB_PATH, *, status=None, active=False, limit=50):
    schema_version(path)
    if status is not None: _require_status(status,APPLICATION_STATUSES,"application status")
    if not 1<=int(limit)<=1000: raise DatabaseError("Application limit must be 1..1000")
    sql="SELECT a.*,v.title,v.employer,v.location,v.canonical_url FROM applications a JOIN vacancies v ON v.id=a.vacancy_id WHERE 1=1";args=[]
    if status is not None: sql+=" AND a.status=?";args.append(status)
    if active: sql+=" AND a.status NOT IN ('accepted','rejected','withdrawn')"
    sql+=" ORDER BY a.updated_at DESC,a.id DESC LIMIT ?";args.append(int(limit))
    connection=connect(path,create=False)
    try:return [dict(row) for row in connection.execute(sql,args)]
    finally:connection.close()


def list_followups(path=DEFAULT_DB_PATH, *, today, due=False, include_terminal=False, limit=100):
    schema_version(path);today=_local_date(today,"Current local date")
    if not 1<=int(limit)<=1000: raise DatabaseError("Follow-up limit must be 1..1000")
    sql="SELECT a.*,v.title,v.employer,v.location FROM applications a JOIN vacancies v ON v.id=a.vacancy_id WHERE 1=1";args=[]
    if not include_terminal: sql+=" AND a.status NOT IN ('accepted','rejected','withdrawn')"
    if due: sql+=" AND a.next_follow_up_at IS NOT NULL AND a.next_follow_up_at<=?";args.append(today)
    sql+=" ORDER BY CASE WHEN a.next_follow_up_at IS NULL THEN 1 ELSE 0 END,a.next_follow_up_at,a.id LIMIT ?";args.append(int(limit))
    connection=connect(path,create=False)
    try:
        result=[]
        for row in connection.execute(sql,args):
            item=dict(row);date_value=item["next_follow_up_at"]
            item["follow_up_bucket"]="none" if not date_value else "overdue" if date_value<today else "today" if date_value==today else "upcoming"
            result.append(item)
        return result
    finally:connection.close()


def personal_state(path, vacancy_id):
    schema_version(path);connection=connect(path,create=False)
    try:
        review=_review_status(connection,vacancy_id)
        application=connection.execute("SELECT id,status FROM applications WHERE vacancy_id=? ORDER BY CASE WHEN status IN ('accepted','rejected','withdrawn') THEN 1 ELSE 0 END,id DESC LIMIT 1",(vacancy_id,)).fetchone()
        return {"review_status":review,"application_id":application["id"] if application else None,"application_status":application["status"] if application else None}
    finally:connection.close()
