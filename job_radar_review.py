"""Read-only local daily review report generation."""
from __future__ import annotations

import json
import html
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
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
        raise db.DatabaseError(f"Daily review requires SQLite schema version {db.SCHEMA_VERSION}; found {version}. Run --db-init explicitly to migrate.")
    return connection


def load_snapshot(path):
    """Read current facts and personal state without creating or modifying the database."""
    connection = _read_only(path)
    try:
        # Keep all report sections on one SQLite snapshot even if another CLI writer runs concurrently.
        connection.execute("BEGIN")
        rows = db.current_vacancy_observations(connection)
        records=[]
        for row in rows:
            item=dict(row)
            try: item["record"] = json.loads(item.pop("current_record_json"))
            except (TypeError, json.JSONDecodeError): item["record"] = {}
            item["classification"] = None
            try: saved=json.loads(item.get("classification_snapshot_json") or "null")
            except (TypeError,json.JSONDecodeError): saved=None
            if isinstance(saved,dict) and saved.get("format_version")==db.CLASSIFICATION_SNAPSHOT_VERSION and saved.get("recommendation_category")==item.get("disposition"):
                item["classification"]={"relevant":saved.get("relevant_vacancy") if isinstance(saved.get("relevant_vacancy"),bool) else None,
                  "role_category":saved.get("role_category"),"classification_reasons":saved.get("classification_reasons",[]),
                  "verification_requirements":saved.get("verification_requirements",[]),"relevance_score":saved.get("relevance_score"),
                  "information_confidence":saved.get("information_confidence"),
                  "qualification_requirements":saved.get("qualification_requirements"),
                  "qualification_requirements_status":saved.get("qualification_requirements_status","unknown"),
                  "experience_requirement":saved.get("experience_requirement"),"seniority":saved.get("seniority"),
                  "seniority_classification":saved.get("seniority_classification"),"indonesia_eligibility":saved.get("indonesia_eligibility")}
            records.append(item)
        followups=[dict(r) for r in connection.execute("""SELECT a.id AS application_id,a.vacancy_id,a.status,a.next_follow_up_at,
          v.title,v.employer FROM applications a JOIN vacancies v ON v.id=a.vacancy_id
          WHERE a.next_follow_up_at IS NOT NULL AND a.status NOT IN ('accepted','rejected','withdrawn')
          ORDER BY a.next_follow_up_at,a.id""")]
        preparing=[dict(r) for r in connection.execute("""SELECT a.id AS application_id,a.vacancy_id,a.status,a.next_follow_up_at,
          v.title,v.employer FROM applications a JOIN vacancies v ON v.id=a.vacancy_id
          WHERE a.status='preparing' ORDER BY a.updated_at DESC,a.id DESC""")]
        latest=connection.execute("SELECT id,started_at,completed_at,mode,status,metrics_json,errors_json FROM discovery_runs ORDER BY started_at DESC,id DESC LIMIT 1").fetchone()
        latest_run=None
        if latest:
            metrics=json.loads(latest["metrics_json"] or "{}")
            source_statuses=[]
            for source,data in (metrics.get("source_metrics") or {}).items():
                if not isinstance(data,dict): continue
                statuses=data.get("statuses") or {}
                if isinstance(statuses,dict):
                    source_statuses.extend({"source":source,"board":name,"status":str(status)} for name,status in sorted(statuses.items()))
                if "enabled" in data and not statuses:
                    source_statuses.append({"source":source,"board":None,"status":"enabled" if data["enabled"] else "not enabled"})
            latest_run={"run_id":latest["id"],"started_at":latest["started_at"],"completed_at":latest["completed_at"],
              "mode":latest["mode"],"status":latest["status"],"records_observed":metrics.get("records_observed"),
              "requests":metrics.get("requests",{}),"request_budgets":metrics.get("request_budgets",{}),
              "collection_error_count":len(json.loads(latest["errors_json"] or "[]")),"source_statuses":source_statuses}
        return {"records":records,"followups":followups,"preparing":preparing,"latest_run":latest_run}
    except sqlite3.OperationalError as exc:
        raise db.DatabaseError(f"Cannot read daily review data ({type(exc).__name__})") from exc
    finally:
        connection.close()


def _entry(item,label,*,backlog=False):
    classification=item.get("classification") or {}
    record=item["record"]
    title=record.get("title") or "Unknown title"
    employer=record.get("company") or "Unknown employer"
    location=record.get("location") or "Unknown location"
    employer,location=_display_gmail_metadata(item,employer,location)
    seniority=record.get("seniority") or classification.get("seniority")
    if isinstance(seniority,(list,tuple)): seniority=", ".join(str(x) for x in seniority if x)
    description=record.get("description") or ""
    excerpt=description[:700].strip()
    truncated=len(description)>len(excerpt)
    if truncated: excerpt=excerpt.rsplit(" ",1)[0].rstrip()+"…" if " " in excerpt else excerpt+"…"
    requirements=classification.get("qualification_requirements")
    requirements=[x for x in requirements if isinstance(x,dict)] if isinstance(requirements,list) else None
    experience=classification.get("experience_requirement")
    experience=experience if isinstance(experience,dict) else None
    return {"vacancy_id":item["id"],"category":label,"title":title,
      "employer":employer,"location":location,"location_evidence":record.get("location"),
      "source":record.get("source",[]),"url":item.get("canonical_url"),"review_status":item["review_status"],
      "application_status":item.get("application_status"),"last_observation_mode":item.get("last_observation_mode"),
      "last_change_type":item.get("last_change_type"),"next_follow_up_at":item.get("next_follow_up_at"),
      "last_seen_at":item["last_seen_at"],"first_seen_at":item["first_seen_at"],
      "posting_date":record.get("posting_date"),"description_excerpt":excerpt or None,"description_truncated":truncated,
      "required_technologies":[x["technology"] for x in (requirements or []) if x.get("level")=="mandatory"],
      "preferred_technologies":[x["technology"] for x in (requirements or []) if x.get("level")=="preferred"],
      "qualification_requirements_status":classification.get("qualification_requirements_status","unknown"),
      "experience_requirement":experience,
      "seniority":seniority,
      "employment_type":record.get("employment_type"),"work_arrangement":record.get("work_arrangement"),
      "geographic_eligibility":classification.get("indonesia_eligibility"),"salary":record.get("salary"),
      "classification_reasons":classification.get("classification_reasons",[]) if isinstance(classification.get("classification_reasons",[]),list) else [],
      "verification_requirements":classification.get("verification_requirements",[]) if isinstance(classification.get("verification_requirements",[]),list) else [],
      "relevance_score":classification.get("relevance_score"),"information_confidence":classification.get("information_confidence"),
      "manual_search_hint":None,
      "availability_note":"Older vacancy; current availability needs verification" if backlog else None}


def _display_gmail_metadata(item,employer,location):
    source=item.get("record",{}).get("source",[])
    if not any("gmail:" in str(value).casefold() for value in (source if isinstance(source,list) else [source])):
        return employer,location
    if employer.casefold() in {"actively recruiting","actively hiring","this company is actively hiring"}:
        employer="Unknown employer"
    if employer!="Unknown employer" and " - " in location:
        prefix,possible_location=(x.strip() for x in location.split(" - ",1))
        if prefix.casefold()==employer.casefold() and _is_supported_location(possible_location):
            location=possible_location
    if " · " in location:
        possible_employer,possible_location=(x.strip() for x in location.split(" · ",1))
        locality=re.sub(r"\s*\((?:on[- ]site|hybrid|remote)\)\s*$","",possible_location,flags=re.I)
        if employer=="Unknown employer" and possible_employer and locality and _is_supported_location(locality) and _is_supported_employer(possible_employer):
            employer=possible_employer
            location=possible_location
    return employer,location


def _is_supported_location(value):
    try:
        import job_radar_gmail as gmail
        return gmail.is_indonesian_location(value)
    except (OSError,ValueError):
        return False


def _is_supported_employer(value):
    try:
        import job_radar_gmail as gmail
        return gmail.valid_gmail_employer(value)
    except (OSError,ValueError):
        return False


def _search_hint(item):
    record=item.get("record",{})
    location=record.get("location")
    if location and (str(location).count(",")>=12 or str(location).startswith("Multi-country location list;")):
        location="Multi-country locations"+(" (Indonesia named)" if re.search(r"(?i)\bIndonesia\b",str(location)) else "")
    bits=[record.get("title"),record.get("company"),location]
    terms=[_safe_export_text(x) for x in bits if x and str(x).strip()]
    source=record.get("source",[])
    source_text=", ".join(str(x) for x in source) if isinstance(source,list) else str(source or "")
    if source_text: terms.append(_safe_export_text(source_text))
    return "Search: "+" · ".join(terms) if terms else "Search by vacancy ID and title"


def _sort_items(items):
    priority={"Recommended":0,"Stretch opportunity":1,"Relevant verification":2}
    return sorted(items,key=lambda pair:(priority[pair[0]],
      -int((pair[1].get("classification") or {}).get("relevance_score") or 0),
      -int((pair[1].get("classification") or {}).get("information_confidence") or 0),pair[1]["id"]))


def build_report(path, *, window_days=7, limit=10, as_of=None, include_reviewed=False, include_backlog=False, backlog_limit=15, timezone_name="Asia/Makassar"):
    if not 1 <= window_days <= 365: raise db.DatabaseError("Review window must be between 1 and 365 days")
    if not 1 <= limit <= 1000: raise db.DatabaseError("Review detail limit must be between 1 and 1000")
    if not 1 <= backlog_limit <= 1000: raise db.DatabaseError("Backlog detail limit must be between 1 and 1000")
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
    selected=[];backlog=[];filtered={"outside_window":0,"reviewed":0,"terminal_application":0}
    for label,items in buckets:
        for item in items:
            try:
                seen=datetime.fromisoformat(item.get("last_seen_at") or "").astimezone(timezone.utc)
            except (ValueError, TypeError):
                seen=datetime.min.replace(tzinfo=timezone.utc)
            if seen < cutoff:
                if item.get("review_status") in {"skipped","archived"}: continue
                status=item.get("application_status")
                review_status=item.get("review_status")
                if status not in (None,*db.TERMINAL_APPLICATION_STATUSES): continue
                if status in db.TERMINAL_APPLICATION_STATUSES and review_status not in {"interested","shortlisted"}: continue
                backlog.append((label,item));continue
            if not include_reviewed and item.get("review_status") in {"skipped","archived"}:
                filtered["reviewed"]+=1; continue
            if item.get("application_status") in db.TERMINAL_APPLICATION_STATUSES:
                filtered["terminal_application"]+=1; continue
            selected.append((label,item))
    selected=_sort_items(selected)
    backlog=_sort_items(backlog)
    shown=selected[:limit]; omitted=max(0,len(selected)-len(shown))
    backlog_shown=backlog[:backlog_limit] if include_backlog else []
    first_seen_dates=[str(item.get("first_seen_at")) for _,item in backlog if item.get("first_seen_at")]
    backlog_counts={name:sum(label==name for label,_ in backlog) for name,_ in buckets}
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
    entries=[_entry(item,label) for label,item in shown]
    omitted_entries=[]
    for label,item in selected[limit:]:
        compact=_entry(item,label)
        omitted_entries.append({key:compact[key] for key in ("vacancy_id","category","title","employer","location","source","url","manual_search_hint")})
    preparing=[]
    for app in snapshot["preparing"]:
        preparing.append({"application_id":app["application_id"],"vacancy_id":app["vacancy_id"],"status":app["status"],
          "title":app["title"] or "Unknown title","employer":app["employer"] or "Unknown employer","next_follow_up_at":app["next_follow_up_at"]})
    summary={"report_format_version":2,"as_of":as_of.isoformat(),"timezone":timezone_name,"window_days":window_days,
      "baseline_classification_counts":baseline,"eligible_actionable_records":len(selected),"shown_records":len(shown),
      "omitted_actionable_records":omitted,"filtered_records":filtered,
      "omitted_by_category":{name:max(0,sum(1 for label,_ in selected if label==name)-sum(1 for label,_ in shown if label==name)) for name,_ in buckets},
      "omitted_entries":omitted_entries,
      "backlog_summary":{"total_eligible":len(backlog),"unreviewed":sum(item.get("review_status")=="unreviewed" for _,item in backlog),
        "by_classification":backlog_counts,"displayed":len(backlog_shown),"omitted":len(backlog)-len(backlog_shown),
        "oldest_first_seen_at":min(first_seen_dates) if first_seen_dates else None,"newest_first_seen_at":max(first_seen_dates) if first_seen_dates else None},
      "backlog_entries":[_entry(item,label,backlog=True) for label,item in backlog_shown],
      "other_verification_records_not_actionable":len(other_verification),"unknown_relevance_records_not_actionable":len(relevance_unknown),
      "follow_up_counts":followup_counts,"follow_ups":followups,
      "preparing_applications":preparing,"latest_discovery_run":snapshot["latest_run"],"entries":entries,
      "recent_overview":[{"vacancy_id":x["vacancy_id"],"category":x["category"],"title":x["title"],"employer":x["employer"],"location":x["location"],"url":x["url"],"manual_search_hint":x["manual_search_hint"]} for x in entries]}
    _sanitize_summary(summary)
    return summary


def render_markdown(summary):
    counts=summary["baseline_classification_counts"]
    lines=["# Local Daily Review", "", f"As of {_local_time(summary['as_of'],summary['timezone'])} · last {summary['window_days']} days", ""]
    run=summary.get("latest_discovery_run")
    if run:
        budgets=run.get("request_budgets") or {}
        requests=", ".join(f"{k} {v}"+(f"/{budgets[k]}" if k in budgets else "") for k,v in sorted((run.get("requests") or {}).items())) or "none recorded"
        lines.extend(["## Latest discovery run", "",f"Run #{run['run_id']} · {run['mode']} · {run['status']} · {_local_time(run['started_at'],summary['timezone'])}",
          f"Records: {run.get('records_observed') if run.get('records_observed') is not None else 'unknown'} · Requests: {requests} · Errors: {run['collection_error_count']}"])
        if run["source_statuses"]:
            lines.append("Source health: "+"; ".join(f"{x['source']} {x['board']+': ' if x['board'] else ''}{x['status']}" for x in run["source_statuses"]))
        lines.append("")
    lines.extend(["## Application follow-ups", "", f"Overdue: {summary['follow_up_counts']['overdue']} · due today: {summary['follow_up_counts']['today']} · upcoming: {summary['follow_up_counts']['upcoming']}", ""])
    for item in summary["follow_ups"]:
        lines.append(f"- {item['bucket'].title()} · application #{item['application_id']} ({item['status']}) · vacancy #{item['vacancy_id']} {_md(item['title'])} — {_md(item['employer'])} · {item['next_follow_up_at']}")
    if not summary["follow_ups"]: lines.append("- None.")
    lines.extend(["", "## Preparing applications", ""])
    for item in summary["preparing_applications"]:
        due=f" · follow-up {item['next_follow_up_at']}" if item.get("next_follow_up_at") else " · no follow-up date"
        lines.append(f"- Application #{item['application_id']} · vacancy #{item['vacancy_id']} {_md(item['title'])} — {_md(item['employer'])}{due}")
    if not summary["preparing_applications"]: lines.append("- None.")
    lines.extend(["", "## Recent opportunity overview", "", "| ID | Category | Vacancy | Employer | Location |", "|---:|---|---|---|---|"])
    for item in summary["recent_overview"]:
        lines.append(f"| #{item['vacancy_id']} | {_md(item['category'])} | {_md(item['title'])} | {_md(item['employer'])} | {_md(item['location'])} |")
    if not summary["recent_overview"]: lines.append("| — | — | No recent actionable opportunities | — | — |")
    lines.extend(["", "## Baseline classification totals", "", "These totals precede report-window, personal-state, and detail-limit filtering.", "",
      "| Category | Vacancies |", "|---|---:|", f"| Recommended | {counts['recommended']} |",f"| Stretch opportunities | {counts['stretch']} |",
      f"| Relevant verification leads | {counts['relevant_verification']} |",f"| Other verification records | {counts['other_verification']} |",
      f"| Verification relevance unavailable | {counts['relevance_unknown']} |",f"| Excluded | {counts['excluded']} |",
      f"| Unclassified | {counts['unclassified']} |",f"| Total consolidated | {counts['total']} |", "",
      f"Actionable: {summary['eligible_actionable_records']}; detailed: {summary['shown_records']}; omitted: {summary['omitted_actionable_records']}.", ""])
    for category in ("Recommended","Stretch opportunity","Relevant verification"):
        entries=[x for x in summary["entries"] if x["category"]==category]
        lines.extend([f"## {category}",""])
        if not entries: lines.extend(["No entries in this report window.",""]); continue
        for item in entries:
            lines.extend([f"### #{item['vacancy_id']} {_md(item['title'])}","",f"- Employer: {_md(item['employer'])}",f"- Location: {_md(item['location'])}",
              f"- Category: {item['category']} · review: {item['review_status']} · application: {item['application_status'] or 'none recorded'}",
              f"- Source: {_md(', '.join(item['source']) if isinstance(item['source'],list) else str(item['source']))}",
              f"- Vacancy URL: {item['url'] or 'Unavailable'}"])
            if not item["url"]: lines.append(f"- {_md(item['manual_search_hint'])}")
            lines.extend([f"- Posting date: {item['posting_date'] or 'Unknown'}",
              f"- First seen: {_local_time(item['first_seen_at'],summary['timezone'])} · last seen: {_local_time(item['last_seen_at'],summary['timezone'])}",
              f"- Employment: {item['employment_type'] or 'Unknown'} · arrangement: {item['work_arrangement'] or 'Unknown'} · seniority: {item['seniority'] or 'Unknown'}",
              f"- Geographic eligibility: {item['geographic_eligibility'] or 'Unknown'}",f"- Salary: {_md(item['salary']) if item['salary'] else 'Unknown'}"])
            if item["required_technologies"]: lines.append("- Required technologies: "+", ".join(_md(x) for x in item["required_technologies"]))
            elif item["qualification_requirements_status"]=="no_explicit_requirements_extracted": lines.append("- Required technologies: None extracted from available description.")
            else: lines.append("- Required technologies: Unknown; qualification evidence was unavailable or not extracted.")
            if item["preferred_technologies"]: lines.append("- Preferred technologies: "+", ".join(_md(x) for x in item["preferred_technologies"]))
            exp=item["experience_requirement"]
            lines.append(f"- Experience requirement: {exp['minimum_years']}+ years ({exp['type']})" if exp else "- Experience requirement: Unknown")
            lines.append(f"- Score evidence: relevance {item['relevance_score'] if item['relevance_score'] is not None else 'unknown'} · confidence {item['information_confidence'] if item['information_confidence'] is not None else 'unknown'}/100")
            if item["description_excerpt"]: lines.append("- Description: "+_md(item["description_excerpt"])+(" (excerpt truncated)" if item["description_truncated"] else ""))
            else: lines.append("- Description: Unavailable")
            if item["classification_reasons"]: lines.append("- Classification evidence: "+"; ".join(_md(x) for x in item["classification_reasons"][:3]))
            if item["verification_requirements"]: lines.append("- Verify: "+"; ".join(_md(x) for x in item["verification_requirements"]))
            lines.append(f"- Latest discovery: {_md(item['last_observation_mode'] or 'unknown')} · {_md(item['last_change_type'] or 'unknown')}")
            if item["next_follow_up_at"]: lines.append(f"- Follow-up: {item['next_follow_up_at']}")
            lines.append("")
    if summary["omitted_entries"]:
        lines.extend(["## Omitted actionable entries", "", "| ID | Category | Vacancy | Employer | Location | Link or search hint |", "|---:|---|---|---|---|---|"])
        for item in summary["omitted_entries"]:
            link_or_hint=f"<{item['url']}>" if item["url"] else _md(item["manual_search_hint"])
            lines.append(f"| #{item['vacancy_id']} | {_md(item['category'])} | {_md(item['title'])} | {_md(item['employer'])} | {_md(item['location'])} | {link_or_hint} |")
        lines.append("")
    backlog=summary["backlog_summary"]
    lines.extend(["## Older vacancy backlog", "",f"Eligible older vacancies: {backlog['total_eligible']} (unreviewed: {backlog['unreviewed']}).",
      "By classification: "+", ".join(f"{name}: {count}" for name,count in backlog["by_classification"].items())+".",
      f"Detailed entries: {backlog['displayed']} shown; {backlog['omitted']} omitted.",
      f"First-seen range: {_local_time(backlog['oldest_first_seen_at'],summary['timezone']) if backlog['oldest_first_seen_at'] else 'Unknown'} to {_local_time(backlog['newest_first_seen_at'],summary['timezone']) if backlog['newest_first_seen_at'] else 'Unknown'}.",""])
    if not summary["backlog_entries"] and backlog["total_eligible"]: lines.extend(["Detailed entries are hidden by default; use `--include-backlog` to display them.",""])
    for item in summary["backlog_entries"]:
        lines.extend([f"### Backlog #{item['vacancy_id']} {_md(item['title'])}","",f"- Classification: {item['category']}",
          f"- Employer: {_md(item['employer'])}",f"- Location: {_md(item['location'])}",
          f"- Vacancy URL: {item['url'] or 'Unavailable'}",f"- Personal review: {item['review_status']}",
          f"- First seen: {_local_time(item['first_seen_at'],summary['timezone'])} · last seen: {_local_time(item['last_seen_at'],summary['timezone'])}",
          f"- {item['availability_note']}",""])
        if not item["url"]: lines.append(f"- {_md(item['manual_search_hint'])}")
    lines.extend(["## Other verification records", "", f"{summary['other_verification_records_not_actionable']} records are not currently marked relevant to target roles; {summary['unknown_relevance_records_not_actionable']} have unknown relevance. They are not actionable leads.", ""])
    return "\n".join(lines)


def _md(value):
    text=_safe_export_text(value).replace("\r"," ").replace("\n"," ")
    text=text.replace("<","&lt;").replace(">","&gt;").replace("[","&#91;").replace("]","&#93;").replace("|","\\|").replace("`","&#96;")
    return " ".join(text.split())


def _local_time(value,timezone_name):
    if not value: return "Unknown"
    try: return datetime.fromisoformat(str(value)).astimezone(ZoneInfo(timezone_name)).strftime("%Y-%m-%d %H:%M %Z")
    except (ValueError,TypeError,ZoneInfoNotFoundError): return "Unknown"


def _safe_export_url(value):
    canonical=db.canonicalize_url(value) if value else None
    if not canonical: return None
    try: parts=urlsplit(canonical)
    except ValueError: return None
    host=(parts.hostname or "").casefold(); path=parts.path
    if "linkedin.com" in host:
        return canonical if re.fullmatch(r"/(?:comm/)?jobs/view/\d{6,}/?",path,re.I) else None
    if host=="himalayas.app":
        return canonical if re.fullmatch(r"/companies/[a-z0-9-]+/jobs/[a-z0-9-]+",path,re.I) else None
    if host=="id.indeed.com":
        query=dict(parse_qsl(parts.query))
        return canonical if path=="/rc/clk/dl" and re.fullmatch(r"[A-Za-z0-9_-]{6,80}",query.get("jk", "")) else None
    if host.endswith(("jobstreet.com","seek.com.au")):
        return canonical if re.search(r"/(?:job|jobs)/[a-z0-9-]{3,}(?:/|$)",path,re.I) else None
    if host in {"boards.greenhouse.io","job-boards.greenhouse.io"}:
        return canonical if re.search(r"/jobs/\d{5,}(?:/|$)",path) else None
    if host=="jobs.lever.co":
        return canonical if re.fullmatch(r"/[a-z0-9-]+/[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}/?",path,re.I) else None
    segments=[x for x in path.split("/") if x]
    if any(re.search(r"(?i)(?:token|tracking|redirect|session|clickid)",part) for part in segments): return None
    if any(re.fullmatch(r"[A-Fa-f0-9]{32,}",part) for part in segments): return None
    return canonical


def _safe_export_text(value):
    text=str(value or "Unknown")
    text=re.sub(r"(?i)https?://[^\s<>\"']+","[link omitted]",text)
    text=re.sub(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b","[contact redacted]",text)
    text=re.sub(r"(?<!\w)(?:\+?\d[\d().\-\s]{7,}\d)(?!\w)","[contact redacted]",text)
    text=re.sub(r"(?i)(?:/home/|/Users/|/private/|/tmp/|[A-Z]:\\)[^\s,;]+","[path redacted]",text)
    return text


def _safe_salary(value):
    text=str(value or "")
    # Shield only explicit currency amounts and their attached range/payment
    # period before applying the ordinary contact-number redactor. This keeps
    # salary values intact while phone numbers elsewhere in the field remain
    # redacted. Bare numeric strings are deliberately not treated as salary.
    amount=r"(?:\d{1,3}(?:[,.\s]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    currency=r"(?:IDR|USD|EUR|GBP|AUD|CAD|SGD|MYR|JPY|CNY|INR|Rp\.?|US\s*\$|A\$|C\$|S\$|\$|€|£|¥)"
    period=r"(?:\s*(?:/|per\s+)(?:month|mo\.?|year|yr\.?|week|hour|hr\.?|day)|\s*(?:monthly|annually|yearly|per\s+month|per\s+year))?"
    salary_re=re.compile(rf"(?ix)(?<!\w)(?:{currency}\s*{amount}(?:\s*(?:-|–|—|to)\s*(?:{currency}\s*)?{amount})?|{amount}(?:\s*(?:-|–|—|to)\s*{amount})?\s*{currency}){period}(?!\w)")
    protected=[]
    def shield(match):
        protected.append(match.group(0))
        return f"\x00SALARY{len(protected)-1}\x00"
    text=salary_re.sub(shield,text)
    text=re.sub(r"(?i)https?://[^\s<>\"']+","[link omitted]",text)
    text=re.sub(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b","[contact redacted]",text)
    text=re.sub(r"(?<!\w)(?:\+?\d[\d().\-\s]{7,}\d)(?!\w)","[contact redacted]",text)
    text=re.sub(r"(?i)(?:/home/|/Users/|/private/|/tmp/|[A-Z]:\\)[^\s,;]+","[path redacted]",text)
    for index,value in enumerate(protected):
        text=text.replace(f"\x00SALARY{index}\x00",value)
    return text


def _location_summary(value,eligibility):
    text=str(value or "Unknown")
    if text.count(",")>=12:
        named="Indonesia is named; " if re.search(r"(?i)\bIndonesia\b",text) else ""
        return f"Multi-country location list; {named}eligibility: {eligibility or 'unknown'}"
    return _safe_export_text(text)


def _sanitize_summary(summary):
    url_counts={"valid_intact":0,"unavailable":0,"unsafe_suppressed":0,"corrupted_by_sanitization":0}
    for item in summary["entries"]+summary["backlog_entries"]:
        for key in ("title","employer"):
            item[key]=_safe_export_text(item[key])
        item["location_evidence"]=_safe_export_text(item.get("location_evidence")) if item.get("location_evidence") else None
        item["location"]=_location_summary(item.get("location"),item.get("geographic_eligibility"))
        item["source"]=[_safe_export_text(x) for x in item["source"]] if isinstance(item["source"],list) else _safe_export_text(item["source"])
        for key in ("seniority","employment_type","work_arrangement","geographic_eligibility"):
            item[key]=_safe_export_text(item[key]) if item.get(key) else None
        item["salary"]=_safe_salary(item["salary"]) if item.get("salary") else None
        item["description_excerpt"]=_safe_export_text(re.sub(r"https?://[^\s<>\"']+","[link omitted]",item["description_excerpt"])) if item.get("description_excerpt") else None
        for key in ("required_technologies","preferred_technologies","classification_reasons","verification_requirements"):
            item[key]=[_safe_export_text(x) for x in item.get(key,[]) if isinstance(x,str)]
        raw_url=item.get("url")
        item["url"]=_safe_export_url(raw_url)
        if item["url"]: url_counts["valid_intact"]+=1
        elif raw_url: url_counts["unsafe_suppressed"]+=1
        else: url_counts["unavailable"]+=1
        item["manual_search_hint"]=_search_hint({"record":{"title":item["title"],"company":item["employer"],"location":item["location"],"source":item["source"]}}) if not item["url"] else None
        if item.get("location_evidence") and item["location_evidence"].count(",")>=12:
            conflict=any(re.search(r"(?i)(?:conflict|title location|verify.+against)",x) for x in item["verification_requirements"])
            if conflict:
                item["geographic_eligibility"]="Conflicting location evidence; verify eligibility"
                item["location"]=_location_summary(item["location_evidence"],item["geographic_eligibility"])
    for item in summary["omitted_entries"]:
        for key in ("title","employer","location"): item[key]=_safe_export_text(item[key])
        item["url"]=_safe_export_url(item["url"])
        item["manual_search_hint"]=_search_hint({"record":{"title":item["title"],"company":item["employer"],"location":item["location"],"source":item.get("source",[])}}) if not item["url"] else None
    for item in summary["recent_overview"]:
        detailed=next((entry for entry in summary["entries"] if entry["vacancy_id"]==item["vacancy_id"]),None)
        for key in ("title","employer"): item[key]=_safe_export_text(item[key])
        item["location"]=detailed["location"] if detailed else _safe_export_text(item["location"])
        item["url"]=_safe_export_url(item["url"])
        item["manual_search_hint"]=_safe_export_text(item.get("manual_search_hint"))
    for collection in (summary["follow_ups"],summary["preparing_applications"]):
        for item in collection:
            for key in ("title","employer"): item[key]=_safe_export_text(item[key])
    run=summary.get("latest_discovery_run")
    if run:
        run["mode"]=_safe_export_text(run["mode"])
        for item in run["source_statuses"]:
            for key in ("source","board","status"):
                if item.get(key): item[key]=_safe_export_text(item[key])
    summary["url_export_counts"]={**url_counts,"corrupted_by_sanitization":0}

