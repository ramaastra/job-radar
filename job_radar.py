"""Bounded job discovery and offline analysis. Recruitment sites are never scraped."""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import time
import tomllib
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).parent
DEFAULT_MAX_BRAVE = 8
HARD_MAX_BRAVE = 8
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
HIMALAYAS_URL = "https://himalayas.app/jobs/api/search"
TRACKING = {"fbclid", "gclid", "dclid", "msclkid", "ref", "referrer", "source", "campaign", "tracking"}
DEFAULT_SOURCE_CONFIG = ROOT / "config" / "sources.toml"
DEFAULT_PROFILE = ROOT / "config" / "candidate.toml"


def clean(value):
    if not isinstance(value, str):
        return None
    return html.unescape(re.sub(r"<[^>]*>", " ", value)).strip() or None


def url_key(url):
    if not url or not isinstance(url, str):
        return None
    p = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in TRACKING]
    return urlunsplit((p.scheme.lower() or "https", p.netloc.lower(), p.path.rstrip("/"), urlencode(query), ""))


def _read_toml(path):
    try:
        with Path(path).open("rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Cannot read configuration {path}: {exc}") from exc


def load_sources(path=DEFAULT_SOURCE_CONFIG):
    data = _read_toml(path)
    sources = data.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("sources.toml must define at least one [[sources]] entry")
    ids = set()
    for s in sources:
        required = ("id", "name", "domain", "category", "geographic_focus", "priority", "enabled", "discovery_method")
        if any(k not in s or s[k] is None or s[k] == "" for k in required):
            raise ValueError("Each source needs id, name, domain, category, geographic_focus, priority, enabled, discovery_method")
        if s["id"] in ids:
            raise ValueError(f"Duplicate source id: {s['id']}")
        ids.add(s["id"])
        if not isinstance(s["priority"], int) or not isinstance(s["enabled"], bool):
            raise ValueError(f"Invalid priority/enabled value for source {s['id']}")
        if s["discovery_method"] not in ("brave_search", "himalayas_api", "candidate_only"):
            raise ValueError(f"Unsupported discovery method for source {s['id']}")
        tier = s.get("search_tier")
        if s["enabled"] and s["discovery_method"] == "brave_search" and tier not in ("priority", "secondary"):
            raise ValueError(f"Enabled Brave source {s['id']} needs search_tier = priority or secondary")
    return sorted(sources, key=lambda s: (s["priority"], s["id"]))


def load_profile(path=DEFAULT_PROFILE):
    profile = _read_toml(path)
    for key in ("primary_roles", "secondary_roles", "preferred_technologies", "additional_technologies", "seniority", "employment", "work_arrangements"):
        if not isinstance(profile.get(key), list) or not profile[key]:
            raise ValueError(f"Candidate profile requires non-empty {key}")
    return profile


def load_search_allocation(path=DEFAULT_SOURCE_CONFIG):
    data = _read_toml(path)
    allocation = data.get("search_allocation", {"general": 2, "priority": 4, "secondary": 2})
    if any(not isinstance(allocation.get(k), int) or allocation[k] < 0 for k in ("general", "priority", "secondary")):
        raise ValueError("search_allocation general/priority/secondary must be non-negative integers")
    return allocation


def _source_query(source, role, profile, day, slot):
    techs = profile["preferred_technologies"]
    templates = source.get("query_templates") or ["{role} {geography} site:{domain}"]
    template = templates[(day + slot) % len(templates)]
    return template.format(role=role, technology=techs[(day + slot) % len(techs)], geography="Indonesia", domain=source["domain"])


def plan_search(sources=None, profile=None, max_brave_requests=DEFAULT_MAX_BRAVE, source=None, day=None, allocation=None):
    sources = sources or load_sources()
    profile = profile or load_profile()
    if not isinstance(max_brave_requests, int) or max_brave_requests < 0:
        raise ValueError("max_brave_requests must be a non-negative integer")
    # Eight remains the hard budget; larger user values are accepted and safely capped.
    budget = min(max_brave_requests, HARD_MAX_BRAVE)
    day = day if day is not None else datetime.now(timezone.utc).date().toordinal()
    roles = profile["primary_roles"] + profile["secondary_roles"]
    if not roles or not all(isinstance(role, str) and role.strip() for role in roles):
        raise ValueError("Candidate profile role lists must contain non-empty strings")
    enabled = [s for s in sources if s["enabled"] and s["discovery_method"] == "brave_search"]
    if source:
        selected_source = next((s for s in sources if s["id"] == source), None)
        if selected_source is None:
            raise ValueError(f"Unknown source: {source}")
        if selected_source["enabled"] and selected_source["discovery_method"] == "himalayas_api":
            return []
        enabled = [s for s in enabled if s["id"] == source]
        if not enabled:
            raise ValueError(f"Source {source} is not enabled for Brave discovery")
        selected = []
        for slot in range(budget):
            role = roles[(day + slot) % len(roles)]
            selected.append({"query": _source_query(enabled[0], role, profile, day, slot), "source_id": source,
                             "query_type": "platform", "rotation_day": day})
        return selected
    if not budget:
        return []
    allocation = allocation or load_search_allocation()
    priority = sorted((s for s in enabled if s.get("search_tier") == "priority"), key=lambda s: (s["priority"], s["id"]))
    secondary = sorted((s for s in enabled if s.get("search_tier") == "secondary"), key=lambda s: (s["priority"], s["id"]))
    general_n = min(allocation["general"], budget)
    priority_n = min(allocation["priority"], budget - general_n, len(priority))
    secondary_n = min(allocation["secondary"], budget - general_n - priority_n, len(secondary))
    spare = budget - general_n - priority_n - secondary_n
    priority_extra = min(spare, len(priority) - priority_n)
    priority_n += priority_extra
    spare -= priority_extra
    secondary_extra = min(spare, len(secondary) - secondary_n)
    secondary_n += secondary_extra
    spare -= secondary_extra
    general_n += spare

    result = []
    for slot in range(general_n):
        role = roles[((day - 1) * max(1, general_n) + slot) % len(roles)]
        result.append({"query": f"{role} Indonesia", "source_id": None, "query_type": "role_id", "rotation_day": day})
    for tier, pool, count, step in (("priority", priority, priority_n, 4), ("secondary", secondary, secondary_n, 3)):
        if not pool or not count:
            continue
        offset = ((day - 1) * step) % len(pool)
        rotated = pool[offset:] + pool[:offset]
        for slot, src in enumerate(rotated[:count]):
            role = roles[(day - 1 + slot * 2 + (0 if tier == "priority" else 1)) % len(roles)]
            result.append({"query": _source_query(src, role, profile, day - 1, slot), "source_id": src["id"],
                           "query_type": f"{tier}_platform", "rotation_day": day})
    return result


def classify_vacancy(source_id, url, title=None, metadata=None, source_map=None):
    metadata = metadata or {}
    text = " ".join(str(x or "") for x in (url, title)).lower()
    source = (source_map or {}).get(source_id, {})
    patterns = source.get("vacancy_url_patterns", [])
    if any(re.search(p, url or "", re.I) for p in patterns):
        return "individual vacancy"
    if source_id == "himalayas" and metadata.get("guid"):
        return "individual vacancy"
    if any(x in text for x in ("/jobs/search", "/jobs?", "/search?", "/career", "/careers", "job-search", "jobsearch")):
        if "search" in text:
            return "generic job search page"
        return "company career listing page"
    if "/jobs/" in text or "/job/" in text or "/loker/" in text:
        return "unknown"
    if re.search(r"job|hiring|recruit|career|lowongan", text):
        return "recruitment-related content"
    return "unknown"


def source_for_url(url, sources):
    """Return attribution based on the result URL host, never its query template."""
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except (TypeError, ValueError):
        host = ""
    if not host:
        return "brave_index_unattributed"
    matches = [s for s in sources if host == s["domain"].lower() or host.endswith("." + s["domain"].lower())]
    if matches:
        return max(matches, key=lambda s: (len(s["domain"]), -s["priority"]))["id"]
    return f"domain:{host}"


def _eligibility(source, item, location, remote):
    restrictions = item.get("locationRestrictions") if source == "himalayas" else None
    if isinstance(restrictions, list):
        if not restrictions:
            return "worldwide remote with no known conflicting restrictions"
        if any(str(x).strip().lower() in ("indonesia", "id") for x in restrictions):
            return "remote and explicitly eligible from Indonesia"
        return "explicitly ineligible"
    text = " ".join(str(item.get(k) or "") for k in ("description", "excerpt", "location", "title")).lower()
    if any(x in text for x in ("not eligible in indonesia", "cannot hire in indonesia", "must reside in the us", "us citizens only", "us work authorization required")):
        return "explicitly ineligible"
    if location and re.search(r"indonesia|jakarta|bandung|surabaya|bali|yogyakarta", location, re.I) and not remote:
        return "Indonesia-based"
    if remote and re.search(r"eligible from indonesia|based in indonesia|indonesia residents|applicants in indonesia", text):
        return "remote and explicitly eligible from Indonesia"
    if remote and any(k in item for k in ("locationRestrictions",)) and item.get("locationRestrictions") == []:
        return "worldwide remote with no known conflicting restrictions"
    return "remote with unknown eligibility" if remote else "unknown location"


def classify_role(title, metadata=None, profile=None):
    metadata = metadata or {}; profile = profile or load_profile()
    t = (title or "").lower()
    bad = r"\b(mechanical|civil|electrical|firmware|embedded|help ?desk|network administrator|technical support|engineering manager|engineering director|head of engineering|cto|vp engineering)\b"
    if re.search(bad, t): return "excluded", "clearly unrelated or management role"
    role_terms = [x.lower() for x in profile["primary_roles"] + profile["secondary_roles"]]
    if any(x in t for x in role_terms) or re.search(r"\b(programmer|software engineer|backend|front.?end|full.?stack|web developer|ai engineer|mobile engineer|ios engineer|android engineer)\b", t):
        status = "ambiguous" if re.search(r"\b(senior|principal|lead|director|manager|head|executive)\b", t) else "compatible"
        return status, "software development title" if status == "compatible" else "seniority needs review"
    if "engineer" in t and not re.search(r"\b(software|backend|frontend|full.?stack|web|application|ai|mobile|ios|android)\b", t):
        return "unknown", "engineering discipline is not stated"
    return "unknown", "role evidence is insufficient"


def classify_seniority(title, seniority, description=""):
    combined = " ".join(str(x or "") for x in (title, seniority)).lower()
    if re.search(r"\b(executive|director|vp|vice president|head of|engineering manager|manager)\b", combined): return "excluded", "management or executive seniority"
    if re.search(r"\b(principal|staff engineer|senior|sr\.?|lead engineer)\b", combined): return "ambiguous", "seniority exceeds preferred range or is unclear"
    if re.search(r"\b(entry.level|junior|associate|graduate|mid.level|mid level|intermediate)\b", combined): return "compatible", "entry, junior, associate, or selected mid-level evidence"
    # 'staff' in Indonesian titles is an employee rank, not Staff Engineer.
    if re.search(r"\b(it programmer|programmer|backend developer|software developer|software engineer)\s+staff\b", (title or "").lower()): return "compatible", "Indonesian staff-level title; not Staff Engineer"
    return "unknown", "seniority not stated"


def normalize(source, item, discovered, source_map=None, profile=None):
    profile = profile or load_profile()
    if source == "brave":
        desc = clean(" ".join(filter(None, [item.get("description"), *(item.get("extra_snippets") or [])])))
        title, company, location, arrangement, employment = clean(item.get("title")), None, None, None, None
        original = item.get("url"); app = None; metadata = item
    else:
        restrictions = item.get("locationRestrictions")
        desc = clean(item.get("description")) or clean(item.get("excerpt"))
        title, company = clean(item.get("title")), clean(item.get("companyName"))
        location = ", ".join(restrictions) if restrictions else ("Worldwide (country restrictions unspecified)" if restrictions == [] else clean(item.get("location")))
        arrangement, employment = "Remote", clean(item.get("employmentType"))
        original, app, metadata = item.get("guid"), item.get("applicationLink"), item
    role_status, role_reason = classify_role(title, item, profile)
    seniority_status, seniority_reason = classify_seniority(title, item.get("seniority"), desc)
    vacancy = classify_vacancy(item.get("_source_id") or source, original, title, metadata, source_map)
    eligibility = _eligibility(source, item, location, arrangement == "Remote")
    updated = None
    if source == "himalayas" and item.get("pubDate") is not None:
        try: updated = datetime.fromtimestamp(float(item["pubDate"]), timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError, OSError): pass
    provenance = item.get("_source_id") or source
    return {"title": title, "company": company, "location": location, "work_arrangement": arrangement,
      "employment_type": employment, "seniority": item.get("seniority"), "seniority_status": seniority_status,
      "seniority_reason": seniority_reason, "posting_date": None, "updated_at": updated, "description": desc,
      "description_completeness": "complete" if source == "himalayas" and item.get("description") else ("partial" if desc else "missing"),
      "original_job_url": original, "application_url": app, "source": [provenance], "source_ids": [provenance],
      "discovery_timestamp": discovered, "vacancy_status": vacancy, "indonesia_eligibility": eligibility,
      "role_status": role_status, "role_reason": role_reason,
      "timezone_restrictions": item.get("timezoneRestrictions"), "location_restrictions": item.get("locationRestrictions"),
      "vacancy_id": item.get("guid") or item.get("jobId") or item.get("id"),
      "discovery_query_source": item.get("_query_source_id"),
      "relevant": role_status == "compatible" and seniority_status == "compatible"}


def _norm_company(v): return re.sub(r"\W+", " ", (v or "").lower()).strip()
def _norm_title(v): return re.sub(r"\W+", " ", (v or "").lower()).strip()


def duplicate_key(job):
    if job.get("vacancy_id"): return ("id", str(job["vacancy_id"]).lower())
    company, title, location = map(lambda k: _norm_company(job.get(k)), ("company", "title", "location"))
    if company and title and location: return ("job", company, title, location)
    return None


def deduplicate(jobs):
    unique, urls, fingerprints = [], {}, {}
    for job in jobs:
        keys = [url_key(job.get(k)) for k in ("original_job_url", "application_url") if job.get(k)]
        fp = duplicate_key(job)
        ix = next((urls[k] for k in keys if k in urls), None)
        if ix is None and fp: ix = fingerprints.get(fp)
        if ix is None:
            ix = len(unique); unique.append(job)
        else:
            old = unique[ix]
            old["source"] = list(dict.fromkeys(old.get("source", []) + job.get("source", [])))
            old["source_ids"] = list(dict.fromkeys(old.get("source_ids", []) + job.get("source_ids", [])))
            old["alternative_urls"] = list(dict.fromkeys(old.get("alternative_urls", []) + [u for u in [job.get("original_job_url"), job.get("application_url")] if u and u not in (old.get("original_job_url"), old.get("application_url"))]))
            for k, v in job.items():
                if old.get(k) in (None, "", [], {}) and v not in (None, "", [], {}): old[k] = v
        for k in keys: urls[k] = ix
        if fp: fingerprints[fp] = ix
    return unique


def _sanitize_error_body(body, secret=None, limit=400):
    text = str(body or "")
    if secret:
        text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"(?i)(authorization|api[_-]?key|token|password|secret)(\s*[=:]\s*|\"\s*:\s*\")([^&\s,}\"]+)", r"\1\2[REDACTED]", text)
    text = re.sub(r"(?i)bearer\s+[a-z0-9._~+/-]+=*", "Bearer [REDACTED]", text)
    text = " ".join("".join(ch for ch in text if ch.isprintable()).split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _http_error(provider, query, params, exc, secret=None):
    safe_params = {k: v for k, v in params.items() if k.lower() not in {"key", "api_key", "token", "authorization", "password"}}
    body = _sanitize_error_body(exc.response.text, secret)
    return f"{provider} HTTP {exc.response.status_code}; query={query!r}; params={safe_params!r}; response={body!r}"


def score(job, profile=None):
    profile = profile or load_profile(); reasons=[]; exclusions=[]; relevance=0; confidence=0
    role = job.get("title") or ""
    if job.get("role_status") == "compatible": relevance += 30; reasons.append("software development role matches preferred titles")
    elif job.get("role_status") == "excluded": exclusions.append(job.get("role_reason") or "unsuitable role")
    else: relevance += 8; reasons.append("role needs manual classification")
    elig=job.get("indonesia_eligibility")
    if elig in ("Indonesia-based", "remote and explicitly eligible from Indonesia"): relevance += 25; reasons.append("Indonesia eligibility is explicit")
    elif elig == "worldwide remote with no known conflicting restrictions": relevance += 18; reasons.append("worldwide remote; verify other restrictions")
    elif elig == "explicitly ineligible": exclusions.append("explicitly ineligible for applicants in Indonesia")
    else: reasons.append("Indonesia eligibility needs verification")
    if job.get("seniority_status") == "compatible": relevance += 18; reasons.append("seniority is within preferred range")
    elif job.get("seniority_status") == "excluded": exclusions.append(job.get("seniority_reason") or "unsuitable seniority")
    else: reasons.append("seniority needs verification")
    if job.get("employment_type") and any(x.lower() in str(job["employment_type"]).lower() for x in profile["employment"]): relevance += 7; reasons.append("employment type matches preference")
    tech_text = " ".join(str(job.get(k) or "") for k in ("title", "description")).lower()
    matches = [t for t in profile["preferred_technologies"] if t.lower() in tech_text]
    if matches: relevance += min(12, len(matches)*3); reasons.append("technology alignment: " + ", ".join(matches[:4]))
    elif any(t.lower() in tech_text for t in profile["additional_technologies"]): relevance += 3; reasons.append("additional technology alignment")
    if job.get("posting_date"): relevance += 5; reasons.append("confirmed posting date available")
    elif job.get("updated_at"): reasons.append("last updated is available but is not a posting date")
    if job.get("vacancy_status") == "individual vacancy": relevance += 10; reasons.append("individual vacancy URL pattern or source metadata")
    elif job.get("vacancy_status") in ("generic job search page", "company career listing page"): exclusions.append("generic discovery page, not an individual vacancy")
    else: relevance += 2; reasons.append("vacancy type needs verification")
    completeness= sum(bool(job.get(k)) for k in ("title", "company", "location", "description", "original_job_url"))
    confidence = completeness*20
    if job.get("company"): relevance += 3; reasons.append("company identified")
    if not job.get("original_job_url"): exclusions.append("no original vacancy URL")
    return {"relevance_score": relevance, "information_confidence": confidence, "scoring_reasons": reasons, "exclusion_reasons": exclusions}


def process(raw, discovered, sources=None, profile=None):
    sources = sources or load_sources(); profile=profile or load_profile(); smap={s["id"]:s for s in sources}
    jobs=[]; totals={"brave":0,"himalayas":0}
    for source in ("himalayas", "brave"):
        for entry in raw.get(source, []):
            resp=entry.get("response", {}); items=(resp.get("web") or {}).get("results",[]) if source=="brave" else resp.get("jobs",[])
            if not isinstance(items,list): continue
            totals[source]+=len(items)
            for item in items:
                if isinstance(item,dict):
                    item=dict(item)
                    if source == "brave":
                        item["_source_id"] = source_for_url(item.get("url"), sources)
                        item["_query_source_id"] = entry.get("query_source_id", entry.get("source_id"))
                    elif source == "himalayas":
                        item["_source_id"] = "himalayas"
                        item["_query_source_id"] = entry.get("query_source_id", "himalayas")
                    job=normalize(source,item,discovered,smap,profile); result=score(job,profile); job.update(result); jobs.append(job)
    jobs=deduplicate(jobs)
    for job in jobs:
        result=score(job,profile); job.update(result); job["relevant"]=not result["exclusion_reasons"] and result["relevance_score"]>=55
    return jobs, totals


def collect(client, key, dry_run=False, sources=None, profile=None, max_brave_requests=8, source=None, day=None):
    sources=sources or load_sources(); profile=profile or load_profile()
    raw={"brave":[],"himalayas":[]}; errors=[]; requests={"brave":0,"himalayas":0}
    if dry_run: return raw, errors, requests
    plan=plan_search(sources,profile,max_brave_requests,source,day)
    if plan and not key: errors.append("Brave: BRAVE_API_KEY is missing; no requests attempted.")
    for p in plan if key else []:
        requests["brave"]+=1
        params={"q":p["query"],"country":"ID","freshness":"pw","count":20,"text_decorations":"false"}
        try:
            res=client.get(BRAVE_URL,params=params,headers={"X-Subscription-Token":key}); res.raise_for_status(); data=res.json()
            if not isinstance(data,dict): raise ValueError("Unexpected response shape")
            raw["brave"].append({"query":p["query"],"source_id":p["source_id"],"query_source_id":p["source_id"],"response":data})
        except httpx.HTTPStatusError as exc: errors.append(_http_error("Brave",p["query"],params,exc,key))
        except (httpx.RequestError,ValueError) as exc: errors.append(f"brave query {p['query']!r}: {type(exc).__name__}")
    himalayas=[s for s in sources if s["enabled"] and s["discovery_method"]=="himalayas_api"]
    if not source or source in {s["id"] for s in himalayas}:
        for role in ("Software Engineer", "Backend Developer", "Full Stack Developer"):
            requests["himalayas"]+=1
            # Keep the proven POC v1 request shape. Seniority/employment preferences are applied locally.
            params={"q":role,"country":"ID","sort":"recent","page":1}
            try:
                res=client.get(HIMALAYAS_URL,params=params);res.raise_for_status();data=res.json()
                if not isinstance(data,dict): raise ValueError("Unexpected response shape")
                raw["himalayas"].append({"query":role,"query_source_id":"himalayas","response":data})
            except httpx.HTTPStatusError as exc: errors.append(_http_error("Himalayas",role,params,exc,key))
            except (httpx.RequestError,ValueError) as exc: errors.append(f"himalayas query {role!r}: {type(exc).__name__}")
    return raw, errors, requests


def _flatten_raw(directory):
    result={"brave":[],"himalayas":[]}
    for source in result:
        path=Path(directory)/f"{source}.json"
        if not path.exists(): raise ValueError(f"Replay input is missing {path.name}")
        data=json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data,list): raise ValueError(f"Replay input {path.name} must contain a list")
        result[source]=data
    return result


def report(jobs, totals, errors, requests, elapsed, mode, plan=None, sources=None, queried_sources=None):
    sources = sources or load_sources()
    queried_sources = queried_sources or {}
    known_eligibility={"Indonesia-based", "remote and explicitly eligible from Indonesia", "worldwide remote with no known conflicting restrictions"}
    eligible=[j for j in jobs if not j["exclusion_reasons"] and j["relevance_score"]>=55 and j["indonesia_eligibility"] in known_eligibility]
    verify=[j for j in jobs if not j["exclusion_reasons"] and j not in eligible]
    excluded=Counter(r for j in jobs for r in j["exclusion_reasons"])
    leads=[j for j in jobs if j["vacancy_status"] in ("generic job search page","company career listing page")]
    lines=["# Job Radar report","",f"Mode: {mode}",f"Execution time: {elapsed:.2f} seconds","", "## Summary","",f"- Raw results: Brave {totals['brave']}, Himalayas {totals['himalayas']}",f"- Unique records: {len(jobs)}",f"- Recommended opportunities: {len(eligible)}",f"- Require verification: {len(verify)}",f"- Generic career/search leads: {len(leads)}",f"- Excluded records: {sum(bool(j['exclusion_reasons']) for j in jobs)}",f"- Requests: Brave {requests['brave']}, Himalayas {requests['himalayas']}",f"- Estimated Brave credits: {requests['brave']} (one per request; check provider billing)","", "## Source coverage", "", "| Source | Registered | Enabled | Queried | Results from URL | Relevant vacancies |", "|---|---:|---:|---:|---:|---:|"]
    result_counts=Counter(src for j in jobs for src in j.get("source_ids",j.get("source",[])))
    relevant_counts=Counter(src for j in jobs if j.get("relevant") and j.get("vacancy_status")=="individual vacancy" for src in j.get("source_ids",j.get("source",[])))
    registered_ids=set()
    for s in sources:
        sid=s["id"]; registered_ids.add(sid)
        lines.append(f"| {s['name']} (`{sid}`) | yes | {'yes' if s['enabled'] else 'no'} | {queried_sources.get(sid,0)} | {result_counts.get(sid,0)} | {relevant_counts.get(sid,0)} |")
    for sid in sorted(set(result_counts)-registered_ids):
        lines.append(f"| `{sid}` | no | no | {queried_sources.get(sid,0)} | {result_counts[sid]} | {relevant_counts.get(sid,0)} |")
    if queried_sources.get("general"):
        lines.append(f"| General role searches | no | enabled by allocation | {queried_sources['general']} | — | — |")
    if plan: lines.extend(["", "Planned Brave queries:", *[f"- `{p['query']}`" for p in plan]])
    lines.extend(["", "## Recommended opportunities",""])
    for n,j in enumerate(sorted(eligible,key=lambda x:(-x["relevance_score"],-x["information_confidence"])),1):
        lines.extend([f"### {n}. {j.get('title') or 'Unknown title'}","",f"- Company: {j.get('company') or 'Unknown'}",f"- Location: {j.get('location') or 'Unknown'}",f"- Source: {', '.join(j.get('source',[]))}",f"- Original URL: {j.get('original_job_url') or 'Unknown'}",f"- Application URL: {j.get('application_url') or 'Unknown'}",f"- Eligibility: {j.get('indonesia_eligibility')}",f"- Seniority: {j.get('seniority') or j.get('seniority_status')}",f"- Posting date: {j.get('posting_date') or 'Unknown'}",f"- Relevance score: {j.get('relevance_score')} (information confidence {j.get('information_confidence')}/100)",f"- Reasons: {'; '.join(j.get('scoring_reasons',[]))}",f"- Verify: eligibility, restrictions, vacancy availability, and any unknown fields",f"- Snippet: {j.get('description') or 'Unknown'}",""])
    verify_lines=[f"- {j.get('title') or 'Unknown'} | {', '.join(j.get('source',[]))} | {j.get('original_job_url') or 'no URL'}: {'; '.join(j.get('scoring_reasons',[]))}" for j in verify] or ["- None"]
    exclusion_lines=[f"- {reason}: {count}" for reason,count in excluded.most_common()] or ["- None"]
    lead_lines=[f"- {j.get('title') or 'Unknown'} | {j.get('vacancy_status')} | {j.get('original_job_url')}" for j in leads] or ["- None"]
    error_lines=[f"- {error}" for error in errors] or ["- None"]
    lines.extend(["## Opportunities requiring verification","",*verify_lines,"", "## Exclusions","",*exclusion_lines,"", "## Generic career-page leads","",*lead_lines,"", "## Collection errors","",*error_lines,"", "## Limitations","", "- Brave snippets can identify leads but do not verify vacancy status, applicant eligibility, or posting date.", "- Himalayas pubDate is an update timestamp, not a posting date; location and timezone restrictions require checking.", "- Search indexing dates are never treated as posting dates. Unknown fields remain unknown.", "- Ranking is deterministic rule-based relevance, not hiring probability or a CV match percentage.", "- Candidate sources are registry entries only; no direct integrations or restricted-site scraping are performed.", "- No automatic pagination or retries are used.", ""])
    return "\n".join(lines)


def write_outputs(output_dir, raw, jobs, text):
    out=Path(output_dir);out.mkdir(parents=True,exist_ok=True)
    for name,value in (("brave",raw["brave"]),("himalayas",raw["himalayas"]),("jobs",jobs)):
        (out/f"{name}.json").write_text(json.dumps(value,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    (out/"report.md").write_text(text,encoding="utf-8")


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run",action="store_true",help="Write empty outputs without network requests")
    parser.add_argument("--plan",action="store_true",help="Print planned Brave queries without requests")
    parser.add_argument("--replay",type=Path,metavar="INPUT_DIR",help="Reprocess saved brave.json and himalayas.json offline")
    parser.add_argument("--output-dir",type=Path,default=Path("output"))
    parser.add_argument("--config",type=Path,default=DEFAULT_SOURCE_CONFIG)
    parser.add_argument("--profile",type=Path,default=DEFAULT_PROFILE)
    parser.add_argument("--source",help="Select one configured source id")
    parser.add_argument("--max-brave-requests",type=int,default=8,help="Brave request budget (default 8; values above 8 are capped)")
    args=parser.parse_args(argv)
    try:
        sources=load_sources(args.config);profile=load_profile(args.profile)
        plan=plan_search(sources,profile,args.max_brave_requests,args.source)
        if args.plan:
            print(f"Sources config: {args.config.resolve()}")
            print(f"Candidate profile: {args.profile.resolve()}")
            if args.source == "himalayas":
                for q in ("Software Engineer", "Backend Developer", "Full Stack Developer"):
                    print(f"himalayas [q={q}; country=Indonesia; seniority=Entry-level,Junior,Mid-level; employment_type=Full Time,Contractor]")
            for p in plan: print(f"{p['source_id'] or 'general'} [{p['query_type']}]: {p['query']}")
            return 0
        start=time.monotonic();discovered=datetime.now(timezone.utc).isoformat()
        if args.replay:
            raw=_flatten_raw(args.replay);errors=[];requests={"brave":0,"himalayas":0};mode="offline replay"
            queried=Counter()
            for entry in raw["brave"]:
                queried[entry.get("query_source_id",entry.get("source_id")) or "general"]+=1
            queried["himalayas"]+=len(raw["himalayas"])
        else:
            load_dotenv();mode="dry run" if args.dry_run else "live"; api_key=os.getenv("BRAVE_API_KEY")
            with httpx.Client(timeout=15.0,follow_redirects=False) as client:
                raw,errors,requests=collect(client,api_key,args.dry_run,sources,profile,args.max_brave_requests,args.source)
            queried=Counter()
            for p in (plan[:requests["brave"]] if api_key and not args.dry_run else []):
                queried[p["source_id"] or "general"]+=1
            if requests["himalayas"]:
                queried["himalayas"]+=requests["himalayas"]
        jobs,totals=process(raw,discovered,sources,profile)
        text=report(jobs,totals,errors,requests,time.monotonic()-start,mode,None,sources,queried)
        write_outputs(args.output_dir,raw,jobs,text)
        print(f"Processed {len(jobs)} unique results; requests: Brave {requests['brave']}, Himalayas {requests['himalayas']}; errors: {len(errors)}. See {args.output_dir/'report.md'}")
        return 1 if errors else 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__": raise SystemExit(main())
