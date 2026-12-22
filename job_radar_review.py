"""Read-only local daily review report generation."""
from __future__ import annotations

import json
import html
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import job_radar_db as db


def _read_only(path):
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise db.DatabaseError(f"Database does not exist: {resolved}; run --db-init explicitly first")
    connection = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=db.BUSY_TIMEOUT_MS / 1000)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version != db.SCHEMA_VERSION:
        connection.close()
        raise db.DatabaseError(f"Database schema version {version} is not supported; run --db-init explicitly")
    return connection


def load_snapshot(path):
    """Read current facts and personal state without creating or modifying the database."""
    connection = _read_only(path)
    try:
        rows = db.current_vacancy_observations(connection)
        runs = {r["id"]: r["output_directory"] for r in connection.execute("SELECT id,output_directory FROM discovery_runs")}
        records=[]
        for row in rows:
            item=dict(row)
            try: item["record"] = json.loads(item.pop("current_record_json"))
            except (TypeError, json.JSONDecodeError): item["record"] = {}
            item["classification"] = None
            directory=runs.get(item.get("run_id"))
            report_path=Path(directory)/"jobs.json" if directory else None
            if report_path and report_path.is_file():
                try:
                    for saved in json.loads(report_path.read_text(encoding="utf-8")):
                        if saved.get("persistent_vacancy_id")==item["id"]:
                            item["classification"]={"relevant":saved.get("relevant_vacancy"),
                              "role_category":saved.get("role_category"),
                              "verification_requirements":saved.get("verification_requirements") or [],
                              "relevance_score":saved.get("relevance_score"),
                              "information_confidence":saved.get("information_confidence")}
                            break
                except (OSError, TypeError, json.JSONDecodeError):
                    pass
            records.append(item)
        followups=[dict(r) for r in connection.execute("""SELECT a.id AS application_id,a.vacancy_id,a.status,a.next_follow_up_at,
          v.title,v.employer FROM applications a JOIN vacancies v ON v.id=a.vacancy_id
          WHERE a.next_follow_up_at IS NOT NULL AND a.status NOT IN ('accepted','rejected','withdrawn')
          ORDER BY a.next_follow_up_at,a.id""")]
        return {"records":records,"followups":followups}
    except sqlite3.OperationalError as exc:
        raise db.DatabaseError(f"Cannot read daily review data ({type(exc).__name__})") from exc
    finally:
        connection.close()


def build_report(path, *, window_days=7, limit=10, as_of=None, include_reviewed=False, timezone_name="Asia/Makassar"):
    if not 1 <= window_days <= 365: raise db.DatabaseError("Review window must be between 1 and 365 days")
    if not 1 <= limit <= 1000: raise db.DatabaseError("Review detail limit must be between 1 and 1000")
    try: local_zone=ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError,TypeError) as exc: raise db.DatabaseError("Candidate timezone is invalid") from exc
    as_of=as_of or datetime.now(local_zone)
    cutoff=as_of.astimezone(timezone.utc)-timedelta(days=window_days)
    snapshot=load_snapshot(path)
    records=snapshot["records"]
    dispositions={"Recommended":[],"Stretch opportunity":[],"Requires verification":[],"Excluded":[],"Other":[]}
    for item in records:
        category=item.get("disposition") or "Unknown"
        dispositions.setdefault(category,[]).append(item)
    relevant_verification=[r for r in dispositions["Requires verification"] if (r.get("classification") or {}).get("relevant") is True]
    other_verification=[r for r in dispositions["Requires verification"] if (r.get("classification") or {}).get("relevant") is False]
    relevance_unknown=[r for r in dispositions["Requires verification"] if (r.get("classification") or {}).get("relevant") is None]
    baseline={"recommended":len(dispositions["Recommended"]),"stretch":len(dispositions["Stretch opportunity"]),
      "relevant_verification":len(relevant_verification),"other_verification":len(other_verification),
      "relevance_unknown":len(relevance_unknown),"excluded":len(dispositions["Excluded"]),
      "unclassified":len(dispositions.get("Unknown",[])),"total":len(records)}
    buckets=[("Recommended",dispositions["Recommended"]),("Stretch opportunity",dispositions["Stretch opportunity"]),
      ("Relevant verification",relevant_verification)]
    selected=[]; filtered={"outside_window":0,"reviewed":0,"terminal_application":0}
    for label,items in buckets:
        for item in items:
            try:
                seen=datetime.fromisoformat(item.get("last_seen_at") or "").astimezone(timezone.utc)
            except (ValueError, TypeError):
                seen=datetime.min.replace(tzinfo=timezone.utc)
            if seen < cutoff:
                filtered["outside_window"]+=1; continue
            if not include_reviewed and item.get("review_status") in {"skipped","archived"}:
                filtered["reviewed"]+=1; continue
            if item.get("application_status") in db.TERMINAL_APPLICATION_STATUSES:
                filtered["terminal_application"]+=1; continue
            selected.append((label,item))
    selected.sort(key=lambda pair: ({"Recommended":0,"Stretch opportunity":1,"Relevant verification":2}[pair[0]],
      -int((pair[1].get("classification") or {}).get("relevance_score") or 0),
      -int((pair[1].get("classification") or {}).get("information_confidence") or 0), pair[1]["id"]))
    shown=selected[:limit]; omitted=max(0,len(selected)-len(shown))
    local_today=as_of.astimezone(local_zone).date()
    followups=[]
    for item in snapshot["followups"]:
        try: due_date=datetime.fromisoformat(item["next_follow_up_at"]).date()
        except (ValueError,TypeError): continue
        bucket="overdue" if due_date<local_today else "today" if due_date==local_today else "upcoming"
        followups.append({"application_id":item["application_id"],"vacancy_id":item["vacancy_id"],"status":item["status"],
          "next_follow_up_at":item["next_follow_up_at"],"bucket":bucket,"title":item["title"] or "Unknown title",
          "employer":item["employer"] or "Unknown employer"})
    followup_counts={name:sum(x["bucket"]==name for x in followups) for name in ("overdue","today","upcoming")}
    summary={"as_of":as_of.isoformat(),"timezone":timezone_name,"window_days":window_days,
      "baseline_classification_counts":baseline,"eligible_actionable_records":len(selected),"shown_records":len(shown),
      "omitted_actionable_records":omitted,"filtered_records":filtered,
      "omitted_by_category":{name:max(0,sum(1 for label,_ in selected if label==name)-sum(1 for label,_ in shown if label==name)) for name,_ in buckets},
      "omitted_entries":[{"vacancy_id":item["id"],"category":label,"title":item["record"].get("title") or "Unknown title"} for label,item in selected[limit:]],
      "other_verification_records_not_actionable":len(other_verification),"unknown_relevance_records_not_actionable":len(relevance_unknown),
      "follow_up_counts":followup_counts,"follow_ups":followups,
      "entries":[{"vacancy_id":item["id"],"category":label,"title":item["record"].get("title") or "Unknown title",
       "employer":item["record"].get("company") or "Unknown employer","location":item["record"].get("location") or "Unknown location",
       "source":item["record"].get("source",[]),
       "url":item.get("canonical_url"),"review_status":item["review_status"],"application_status":item.get("application_status"),
       "last_observation_mode":item.get("last_observation_mode"),"last_change_type":item.get("last_change_type"),
       "next_follow_up_at":item.get("next_follow_up_at"),"last_seen_at":item["last_seen_at"],
       "verification_requirements":(item.get("classification") or {}).get("verification_requirements",[])} for label,item in shown]}
    _sanitize_summary(summary)
    return summary


def render_markdown(summary):
    counts=summary["baseline_classification_counts"]
    lines=["# Local Daily Review", "", f"As of {summary['as_of']} · last {summary['window_days']} days", "",
      "## Baseline classification totals", "", "These totals cover the database before report-window, personal-state, and detail-limit filters.", "",
      "| Category | Vacancies |", "|---|---:|", f"| Recommended | {counts['recommended']} |",f"| Stretch opportunities | {counts['stretch']} |",
      f"| Relevant verification leads | {counts['relevant_verification']} |",f"| Other verification records | {counts['other_verification']} |",
      f"| Verification relevance unavailable | {counts['relevance_unknown']} |",f"| Excluded | {counts['excluded']} |",
      f"| Unclassified | {counts['unclassified']} |",f"| Total consolidated | {counts['total']} |", "",
      f"Actionable entries after filters: {summary['eligible_actionable_records']}; shown: {summary['shown_records']}; omitted by detail limit: {summary['omitted_actionable_records']}.",
      f"Excluded from actionable sections: {summary['other_verification_records_not_actionable']} other verification and {summary['unknown_relevance_records_not_actionable']} with unavailable relevance evidence.", ""]
    for category in ("Recommended","Stretch opportunity","Relevant verification"):
        entries=[x for x in summary["entries"] if x["category"]==category]
        lines.extend([f"## {category}",""])
        if not entries: lines.extend(["No entries in this report window.",""]); continue
        for item in entries:
            lines.extend([f"### #{item['vacancy_id']} {_md(item['title'])}","",f"- Employer: {_md(item['employer'])}",f"- Location: {_md(item['location'])}",
              f"- Source: {_md(', '.join(item['source']) if isinstance(item['source'],list) else str(item['source']))}",
              f"- Vacancy URL: {item['url'] or 'Unavailable'}",f"- Personal review: {item['review_status']}",
              f"- Application: {item['application_status'] or 'None recorded'}",f"- Last seen: {item['last_seen_at']}"])
            if item["last_observation_mode"]: lines.append(f"- Latest observation mode: {_md(item['last_observation_mode'])}")
            if item["last_change_type"]: lines.append(f"- Latest vacancy change: {_md(item['last_change_type'])}")
            if item["next_follow_up_at"]: lines.append(f"- Follow-up date: {item['next_follow_up_at']}")
            if item["verification_requirements"]: lines.append("- Verification considerations: "+"; ".join(_md(x) for x in item["verification_requirements"]))
            lines.append("")
    if summary["omitted_actionable_records"]:
        counts=", ".join(f"{name}: {count}" for name,count in summary["omitted_by_category"].items() if count)
        lines.extend(["## Omitted entries", "", f"{summary['omitted_actionable_records']} actionable entries were omitted by the detail limit ({counts}).", ""])
        lines.extend([f"- #{item['vacancy_id']} {_md(item['title'])} ({item['category']})" for item in summary["omitted_entries"]])
        lines.append("")
    lines.extend(["## Application follow-ups", "", f"Overdue: {summary['follow_up_counts']['overdue']} · due today: {summary['follow_up_counts']['today']} · upcoming: {summary['follow_up_counts']['upcoming']}", ""])
    for item in summary["follow_ups"]:
        lines.append(f"- {item['bucket'].title()} · #{item['application_id']} ({item['status']}) · vacancy #{item['vacancy_id']} {_md(item['title'])} — {_md(item['employer'])} · {item['next_follow_up_at']}")
    if not summary["follow_ups"]: lines.append("- No active follow-ups.")
    lines.append("")
    lines.extend(["## Other verification records", "", f"{summary['other_verification_records_not_actionable']} records are classified as Requires verification but are not currently marked relevant to target roles. They are not presented as actionable leads.", ""])
    return "\n".join(lines)


def _md(value):
    text=html.escape(_safe_export_text(value),quote=False)
    for char in "\\`*_{}[]()#+-.!|>":
        text=text.replace(char,"\\"+char)
    return " ".join(text.split())


def _safe_export_text(value):
    text=str(value or "Unknown")
    text=re.sub(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b","[contact redacted]",text)
    text=re.sub(r"(?<!\w)(?:\+?\d[\d().\-\s]{7,}\d)(?!\w)","[contact redacted]",text)
    text=re.sub(r"(?i)(?:/home/|/Users/|/private/|/tmp/|[A-Z]:\\)[^\s,;]+","[path redacted]",text)
    return text


def _sanitize_summary(summary):
    for item in summary["entries"]:
        for key in ("title","employer","location"):
            item[key]=_safe_export_text(item[key])
        item["source"]=[_safe_export_text(x) for x in item["source"]] if isinstance(item["source"],list) else _safe_export_text(item["source"])
        item["verification_requirements"]=[_safe_export_text(x) for x in item["verification_requirements"]]
        canonical=db.canonicalize_url(item["url"]) if item["url"] else None
        item["url"]=_safe_export_text(canonical) if canonical else None
    for item in summary["omitted_entries"]:
        item["title"]=_safe_export_text(item["title"])
    for item in summary["follow_ups"]:
        for key in ("title","employer"):
            item[key]=_safe_export_text(item[key])

