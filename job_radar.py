"""Bounded job discovery and offline analysis. Recruitment sites are never scraped."""
from __future__ import annotations

import argparse
import html
import hashlib
import json
import os
import re
import time
import tomllib
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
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
    profile.setdefault("professional_technologies", [])
    profile.setdefault("personal_project_technologies", [])
    profile.setdefault("candidate_timezone", "Asia/Makassar")
    profile.setdefault("experience_years", "unknown")
    profile.setdefault("available_working_hours", "unknown")
    if profile["candidate_timezone"] != "Asia/Makassar":
        # The timezone remains configurable; validation is performed by ZoneInfo below.
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try: ZoneInfo(profile["candidate_timezone"])
        except (ZoneInfoNotFoundError, TypeError) as exc: raise ValueError("candidate_timezone must be a valid IANA timezone") from exc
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


def _eligibility(source, item, location, remote, profile=None):
    profile = profile or load_profile()
    restrictions = item.get("locationRestrictions") if source == "himalayas" else None
    text = " ".join(str(item.get(k) or "") for k in ("description", "excerpt", "location", "title", "timezoneRestrictions")).lower()
    reasons, verification = [], []
    explicit_ineligible = bool(re.search(r"\b(?:not eligible|cannot hire|unable to hire|must reside|must be located|only candidates? (?:located|based|resident)|residents? only|citizens? only|work authorization required in)\b.{0,100}\b(?:indonesia|asia|united states|u\.s\.|canada|uk|united kingdom|europe|australia)\b|\b(?:indonesia|asia|united states|u\.s\.|canada|uk|united kingdom|europe|australia)\b.{0,70}\b(?:only|not eligible|cannot hire|must be located|must reside|work authorization)\b", text))
    allowed = item.get("timezoneRestrictions")
    if isinstance(allowed, list) and allowed and 8 not in [int(x) if isinstance(x, (int,float)) and float(x).is_integer() else x for x in allowed]:
        explicit_ineligible = True; reasons.append("structured timezone restrictions exclude UTC+8")
    # A residency window is a hard location restriction; working-hour overlap is review-only.
    if re.search(r"(?:located|based|resid(?:e|ency)).{0,35}(?:within|no more than|maximum of)\s*3\s*hours?.{0,25}(?:uk|london|gmt|bst)|(?:within|no more than)\s*3\s*hours?.{0,25}(?:uk|london|gmt|bst).{0,35}(?:located|based|resid)", text):
        explicit_ineligible = True; reasons.append("required residence within three hours of UK time conflicts with Indonesia")
    if explicit_ineligible:
        return "explicitly ineligible", reasons or ["explicit geographic or authorization restriction conflicts with Indonesia"], verification
    if isinstance(restrictions, list) and restrictions:
        if any(str(x).strip().lower() in ("indonesia", "id") for x in restrictions):
            status = "remote and explicitly eligible from Indonesia"
        else:
            return "explicitly ineligible", ["structured location restrictions exclude Indonesia"], verification
    elif location and re.search(r"indonesia|jakarta|bandung|surabaya|bali|yogyakarta", location, re.I) and not remote:
        status = "Indonesia-based"
    elif remote and re.search(r"eligible from indonesia|based in indonesia|indonesia residents|applicants in indonesia", text):
        status = "remote and explicitly eligible from Indonesia"
    elif remote and restrictions == []:
        status = "worldwide remote with no known conflicting restrictions"
    else:
        status = "remote with unknown eligibility" if remote else "unknown location"
    if re.search(r"citizen|residen|work authori[sz]ation|right to work|visa|sponsorship", text) and status not in ("Indonesia-based", "remote and explicitly eligible from Indonesia"):
        verification.append("verify residency, citizenship, or work authorization requirements")
    if re.search(r"(?:overlap|working hours|work hours|business hours|timezone|time zone).{0,40}(?:uk|gmt|bst|pst|est|utc|hours?)", text):
        verification.append("confirm required working-hour overlap; candidate availability is unknown")
    return status, reasons, verification


def classify_role(title, metadata=None, profile=None, description=""):
    metadata = metadata or {}; profile = profile or load_profile()
    t = re.sub(r"\s+", " ", f"{title or ''} {description or ''}".lower())
    if re.search(r"\b(mechanical|civil|electrical|firmware|embedded|help ?desk|network administrator|technical support|sales engineer|engineering manager|engineering director|head of engineering|cto|vp engineering)\b", title or "", re.I):
        return "non_development", "clearly unrelated or management role"
    if re.search(r"\b(not a developer job|not a software development role|ai training|train(?:ing)? .{0,35}(?:ai|language models)|code evaluation|evaluate (?:ai|model|llm)|model evaluation|data annotation|labeling tasks|human feedback|rlhf)\b", t):
        return "ai_training", "AI training, evaluation, or task-based work rather than conventional development employment"
    if re.search(r"\b(intern|internship)\b", t): return "internship", "internship role"
    if re.search(r"\b(android|ios|iphone|ipad|swift|swiftui|kotlin|jetpack compose)\b", t): return "native_mobile", "native mobile specialization"
    if re.search(r"\b(devops|site reliability|sre|infrastructure engineer|cloud engineer)\b", t): return "infrastructure_devops", "infrastructure or DevOps specialization"
    if re.search(r"\b(security engineer|application security|security analyst)\b", t): return "security_engineering", "security specialization"
    if re.search(r"\b(machine learning engineer|ml engineer|research scientist|deep learning)\b", t): return "specialized_machine_learning", "specialized machine learning role"
    if re.search(r"\b(ai application developer|ai application engineer)\b", t): return "ai_application", "AI-enabled application development"
    if re.search(r"\b(full[ -]?stack)\b", t): return "full_stack", "full-stack development"
    if re.search(r"\b(front[ -]?end|frontend)\b", t): return "frontend", "frontend development"
    if re.search(r"\b(back[ -]?end|backend)\b", t): return "backend", "backend development"
    if re.search(r"\b(web developer|web engineer)\b", t): return "web_development", "web development"
    if re.search(r"\b(ai application|application developer|software developer|software engineer|programmer)\b", t): return "general_software", "general software development"
    return "unknown", "role evidence is insufficient"


def classify_seniority(title, seniority, description=""):
    title_text = (title or "").lower(); structured = " ".join(map(str, seniority or [])) if isinstance(seniority,list) else str(seniority or "")
    combined = f"{title_text} {structured.lower()}"
    if re.search(r"\b(executive|director|vp|vice president|head of|manager|management)\b", combined): return "management", "management or executive seniority"
    if re.search(r"\b(principal|architect|staff engineer)\b", title_text): return "principal", "principal, architect, or Staff Engineer seniority"
    if re.search(r"\b(lead|team lead)\b", title_text): return "lead", "lead seniority"
    if re.search(r"\b(senior|sr\.?|expert)\b", title_text) or "senior" in structured.lower(): return "senior", "explicit senior or expert seniority"
    if re.search(r"\b(mid[ -]?level|intermediate)\b", combined): return "mid_level", "mid-level seniority"
    if re.search(r"\b(associate|junior|entry[ -]?level|graduate|trainee)\b", combined): return ("junior" if re.search(r"junior|entry|graduate|trainee", combined) else "associate"), "entry, junior, or associate seniority"
    # In Indonesian titles, Staff denotes a position rank, not Staff Engineer.
    if re.search(r"\b(it programmer|programmer|backend developer|software developer|software engineer)\s+staff\b", title_text): return "unknown", "Indonesian staff title; seniority not specified"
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
    role_category, role_reason = classify_role(title, item, profile, desc)
    primary_categories = set(profile.get("preferred_role_categories", ["backend", "full_stack", "general_software", "web_development", "ai_application"]))
    secondary_categories = set(profile.get("secondary_role_categories", ["frontend"]))
    excluded_categories = set(profile.get("excluded_role_categories", ["non_development", "ai_training", "native_mobile"]))
    role_status = "compatible" if role_category in primary_categories else "secondary" if role_category in secondary_categories else "excluded" if role_category in excluded_categories else "unknown"
    seniority_status, seniority_reason = classify_seniority(title, item.get("seniority"), desc)
    vacancy = classify_vacancy(item.get("_source_id") or source, original, title, metadata, source_map)
    eligibility, eligibility_reasons, eligibility_verification = _eligibility(source, item, location, arrangement == "Remote", profile)
    updated = None
    if source == "himalayas" and item.get("pubDate") is not None:
        try: updated = datetime.fromtimestamp(float(item["pubDate"]), timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError, OSError): pass
    provenance = item.get("_source_id") or source
    exp_matches = list(re.finditer(r"(?i)(\d{1,2})\s*\+?\s*years?\s+(?:of\s+)?experience", desc or ""))
    experience_requirement = None
    if exp_matches:
        match = exp_matches[0]; prefix = (desc or "")[max(0, match.start()-100):match.start()].lower()
        experience_requirement = {"minimum_years": int(match.group(1)), "type": "preferred" if re.search(r"preferred|nice to have|bonus|ideally", prefix) else "mandatory"}
    requirements = extract_requirements(desc, profile)
    return {"title": title, "company": company, "location": location, "work_arrangement": arrangement,
      "employment_type": employment, "seniority": item.get("seniority"), "seniority_status": seniority_status,
      "seniority_reason": seniority_reason, "posting_date": None, "updated_at": updated, "description": desc,
      "description_completeness": "complete" if source == "himalayas" and item.get("description") else ("partial" if desc else "missing"),
      "original_job_url": original, "application_url": app, "source": [provenance], "source_ids": [provenance],
      "discovery_timestamp": discovered, "vacancy_status": vacancy, "indonesia_eligibility": eligibility,
      "role_status": role_status, "role_category": role_category, "role_reason": role_reason,
      "eligibility_reasons": eligibility_reasons, "verification_requirements": eligibility_verification,
      "timezone_restrictions": item.get("timezoneRestrictions"), "work_hour_restrictions": extract_work_hour_restrictions(desc),
      "experience_requirement": experience_requirement, "qualification_requirements": requirements,
      "qualification_alignment": "unknown", "qualification_gaps": [],
      "timezone_restrictions": item.get("timezoneRestrictions"), "location_restrictions": item.get("locationRestrictions"),
      "vacancy_id": item.get("guid") or item.get("jobId") or item.get("id"),
      "discovery_query_source": item.get("_query_source_id"),
      "relevant": role_status == "compatible" and seniority_status in {"junior", "associate", "mid_level"}}


TECH_ALIASES = {"node.js":r"node(?:\.js|js)", "c#":r"c\s*#", ".net":r"\.net", "typescript":r"typescript", "javascript":r"javascript"}
KNOWN_TECHS = ("Python", "Django", "PHP", "Laravel", "JavaScript", "TypeScript", "React", "Vue", "Node.js", "NestJS", "PostgreSQL", "MySQL", "Go", "Java", "Spring Boot", "Kotlin", "Jetpack Compose", "Swift", "SwiftUI", "C#", ".NET", "Rust", "DevOps")

def extract_requirements(description, profile=None):
    profile = profile or load_profile(); text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", description or ""))
    evidence = []
    for tech in KNOWN_TECHS:
        pattern = TECH_ALIASES.get(tech.lower(), re.escape(tech))
        for m in re.finditer(r"(?i)(?<!\w)" + pattern + r"(?!\w)", text):
            start=max(text.rfind(".",0,m.start()),text.rfind(";",0,m.start()),text.rfind("!",0,m.start()),text.rfind("?",0,m.start()))+1
            ends=[x for x in (text.find(".",m.end()),text.find(";",m.end()),text.find("!",m.end()),text.find("?",m.end())) if x>=0]
            end=min(ends) if ends else len(text)
            span=text[max(start,m.start()-100):min(end,m.end()+100)]; low=span.lower()
            level = "preferred" if re.search(r"preferred|nice to have|bonus|plus|ideally|optional", low) else "mandatory" if re.search(r"required|must have|requirement|proficien|expert.level|strong experience|production|minimum", low) else "contextual"
            group=None
            if re.search(r"\bor\b|either", low):
                group="alternative:" + ",".join(sorted({tech, *(x for x in KNOWN_TECHS if re.search(r"(?i)\b"+re.escape(x)+r"\b",low))}))
            record={"technology":tech,"level":level,"evidence":span.strip()}
            if group: record["alternative_group"]=group
            if not any(x["technology"]==tech and x["level"]==level and x.get("alternative_group")==record.get("alternative_group") for x in evidence): evidence.append(record)
    return evidence

def extract_work_hour_restrictions(description):
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", description or ""))
    hits = re.findall(r"(?i)([^.]{0,80}(?:overlap|working hours|business hours|UK hours|US hours|timezone|time zone)[^.]{0,100})", text)
    return [x.strip() for x in hits[:5]]


def _norm_company(v): return re.sub(r"\W+", " ", unicodedata.normalize("NFKD", (v or "")).encode("ascii","ignore").decode().lower()).strip()
def _norm_title(v):
    t=unicodedata.normalize("NFKD", (v or "")).encode("ascii","ignore").decode().lower()
    t=re.sub(r"\b(sr|jr|swe|sde)\b", lambda m:{"sr":"senior","jr":"junior","swe":"software engineer","sde":"software development engineer"}[m.group(1)], t)
    t=re.sub(r"\bfull\s+stack\b","fullstack",t)
    return re.sub(r"\W+", " ", t).strip()


def duplicate_key(job):
    company, location = _norm_company(job.get("company")), _norm_company(job.get("location"))
    title=_norm_title(job.get("title"))
    title=re.sub(r"\b(senior|sr|junior|jr|remote|global|contract|contractor|full time|part time)\b", " ", title or "")
    title=re.sub(r"\s+", " ", title).strip()
    return ("job", company, title, location) if company and title and location else None


def deduplicate(jobs):
    unique, urls, fingerprints, identifiers = [], {}, {}, {}
    for job in jobs:
        keys = [url_key(job.get(k)) for k in ("original_job_url", "application_url") if job.get(k)]
        fp = duplicate_key(job)
        ix = next((urls[k] for k in keys if k in urls), None)
        if ix is None and job.get("vacancy_id") is not None:
            ix=identifiers.get(str(job["vacancy_id"]).lower())
        if ix is None and fp:
            candidates=fingerprints.get(fp,[])
            for candidate_ix in candidates:
                old=unique[candidate_ix]
                a=re.sub(r"\W+"," ",(old.get("description") or "").lower()).strip(); b=re.sub(r"\W+"," ",(job.get("description") or "").lower()).strip()
                if a and b and SequenceMatcher(None,a,b).ratio() >= .82:
                    ix=candidate_ix; break
            if ix is None and candidates:
                group="potential:"+hashlib.sha1("|".join(fp).encode()).hexdigest()[:12]
                job["potential_duplicate_group"]=group
                for candidate_ix in candidates:
                    unique[candidate_ix]["potential_duplicate_group"]=group
                    unique[candidate_ix].setdefault("potential_duplicate_reasons",["same normalized company, title, and location; descriptions do not confirm identity"])
                job["potential_duplicate_reasons"]=["same normalized company, title, and location; descriptions do not confirm identity"]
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
        if job.get("vacancy_id") is not None: identifiers[str(job["vacancy_id"]).lower()]=ix
        if fp: fingerprints.setdefault(fp,[]).append(ix)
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
    profile = profile or load_profile(); reasons=[]; exclusions=[]; gaps=[]; verification=list(job.get("verification_requirements",[]))
    category=job.get("role_category","unknown"); elig=job.get("indonesia_eligibility"); seniority=job.get("seniority_status","unknown")
    excluded_role_categories=set(profile.get("excluded_role_categories", ["non_development","ai_training","native_mobile"]))
    primary_role_categories=set(profile.get("preferred_role_categories", ["backend","full_stack","general_software","web_development","ai_application"]))
    secondary_role_categories=set(profile.get("secondary_role_categories", ["frontend"]))
    if category in excluded_role_categories: exclusions.append(job.get("role_reason") or "role category is outside candidate preferences")
    elif category in {"infrastructure_devops","security_engineering","specialized_machine_learning","internship"}: verification.append("role category is outside or differs from primary role preferences")
    elif category=="unknown": verification.append("role category is unknown")
    if elig=="explicitly ineligible": exclusions.extend(job.get("eligibility_reasons") or ["explicit restriction conflicts with Indonesia"])
    elif elig not in {"Indonesia-based","remote and explicitly eligible from Indonesia","worldwide remote with no known conflicting restrictions"}: verification.append("geographic eligibility from Indonesia is unknown")
    if seniority in {"senior","lead","principal","management"}: exclusions.append(job.get("seniority_reason") or f"{seniority} seniority is outside candidate preference")
    elif seniority=="unknown": verification.append("seniority is unknown")
    exp=job.get("experience_requirement")
    if exp and exp["type"]=="mandatory":
        years=profile.get("experience_years","unknown")
        if years=="unknown": verification.append(f"verify mandatory minimum of {exp['minimum_years']} years of experience; candidate experience is unknown")
        elif isinstance(years,(int,float)) and years < exp["minimum_years"]: exclusions.append("mandatory experience requirement exceeds configured candidate experience")
    if job.get("employment_type") and not any(x.lower() in str(job["employment_type"]).lower() for x in profile["employment"]): verification.append("employment type compatibility needs review")
    if job.get("vacancy_status") in {"generic job search page","company career listing page"}: exclusions.append("generic discovery page, not an individual vacancy")
    if not job.get("original_job_url"): exclusions.append("no original vacancy URL")

    confirmed={x.lower() for x in profile.get("professional_technologies",[])}
    personal={x.lower() for x in profile.get("personal_project_technologies",[])}
    preferences={x.lower() for x in profile.get("preferred_technologies",[])+profile.get("additional_technologies",[])}
    reqs=job.get("qualification_requirements",[]) or []
    mandatory={r["technology"].lower() for r in reqs if r["level"]=="mandatory"}
    preferred={r["technology"].lower() for r in reqs if r["level"]=="preferred"}
    contextual={r["technology"].lower() for r in reqs if r["level"]=="contextual"}
    all_known={r["technology"].lower() for r in reqs}
    missing_mandatory=mandatory-confirmed-personal
    alternatives={r.get("alternative_group"):set(r.get("alternative_group","").removeprefix("alternative:").split(",")) for r in reqs if r.get("level")=="mandatory" and r.get("alternative_group")}
    for members in alternatives.values():
        members={x.lower() for x in members}
        if members & (confirmed|personal): missing_mandatory-=members
    if missing_mandatory:
        gaps.extend(sorted(missing_mandatory)); verification.append("assess mandatory technologies: "+", ".join(sorted(missing_mandatory)))
    matched_preferred=preferred & preferences
    role_score=30 if category in primary_role_categories else 12 if category in secondary_role_categories else 0
    geo_score=25 if elig in {"Indonesia-based","remote and explicitly eligible from Indonesia"} else 12 if elig=="worldwide remote with no known conflicting restrictions" else 0
    senior_score=16 if seniority in {"junior","associate"} else 10 if seniority=="mid_level" else 0
    qualification_score=min(15,3*len((mandatory & confirmed)|(preferred & preferences)))
    if mandatory and not missing_mandatory: qualification_score=min(15,3*len(mandatory))
    if matched_preferred: reasons.append("preferred technology requirements: "+", ".join(sorted(matched_preferred)))
    if mandatory: reasons.append("mandatory technologies identified: "+", ".join(sorted(mandatory)))
    if missing_mandatory: reasons.append("candidate qualifications are unconfirmed for mandatory technologies")
    if contextual: reasons.append("contextual technology mentions excluded from qualification match: "+", ".join(sorted(contextual)))
    relevance=min(100,role_score+geo_score+senior_score+qualification_score+(8 if job.get("vacancy_status")=="individual vacancy" else 0))
    if role_score: reasons.append("role relevance: "+category.replace("_"," "))
    if geo_score: reasons.append("geographic eligibility: "+elig)
    if senior_score: reasons.append("seniority aligns with configured preference")
    if job.get("work_hour_restrictions"): verification.append("review working-hour requirements against candidate availability")
    completeness=sum(bool(job.get(k)) for k in ("title","company","location","original_job_url")) + bool(job.get("description"))
    confidence=min(80,completeness*14)
    if job.get("vacancy_status")=="individual vacancy": confidence=min(90,confidence+10)
    if verification: reasons.extend(verification)
    if exclusions:
        category_name="Excluded"
    elif verification:
        category_name="Requires verification"
    elif category in secondary_role_categories or seniority=="mid_level" or missing_mandatory:
        category_name="Secondary opportunity" if category in secondary_role_categories else "Stretch opportunity"
    elif role_score and geo_score and senior_score:
        category_name="Recommended"
    else:
        category_name="Requires verification"
    return {"relevance_score":relevance,"role_relevance_score":role_score,"qualification_alignment_score":qualification_score,
      "geographic_eligibility_score":geo_score,"information_confidence":confidence,"recommendation_category":category_name,
      "qualification_alignment":"confirmed" if mandatory and not missing_mandatory else "partial" if mandatory & (confirmed|personal) else "unknown",
      "qualification_gaps":gaps,"scoring_reasons":list(dict.fromkeys(reasons)),"exclusion_reasons":list(dict.fromkeys(exclusions)),
      "verification_requirements":list(dict.fromkeys(verification))}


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
        result=score(job,profile); job.update(result); job["relevant"]=result["recommendation_category"]=="Recommended"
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
    categories={c:[j for j in jobs if j.get("recommendation_category")==c] for c in ("Recommended","Stretch opportunity","Requires verification","Secondary opportunity","Excluded")}
    excluded=Counter(r for j in jobs for r in j.get("exclusion_reasons",[]))
    leads=[j for j in jobs if j["vacancy_status"] in ("generic job search page","company career listing page")]
    dup_groups=Counter(j.get("potential_duplicate_group") for j in jobs if j.get("potential_duplicate_group"))
    lines=["# Job Radar report","",f"Mode: {mode}",f"Execution time: {elapsed:.2f} seconds","", "## Run summary","",f"- Raw results: Brave {totals['brave']}, Himalayas {totals['himalayas']}",f"- Unique records: {len(jobs)}",f"- Recommended: {len(categories['Recommended'])}",f"- Stretch opportunities: {len(categories['Stretch opportunity'])}",f"- Require verification: {len(categories['Requires verification'])}",f"- Secondary opportunities: {len(categories['Secondary opportunity'])}",f"- Excluded: {len(categories['Excluded'])}",f"- Potential duplicate groups: {len(dup_groups)}",f"- Generic career/search leads: {len(leads)}",f"- Requests: Brave {requests['brave']}, Himalayas {requests['himalayas']}",f"- Estimated Brave credits: {requests['brave']} (one per request; confirm billing with provider)","", "## Source coverage and performance", "", "| Source | Registered | Enabled | Queried | Results from URL | Relevant vacancies |", "|---|---:|---:|---:|---:|---:|"]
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
    def concise(j):
        title=f"{j.get('title') or 'Unknown title'} — {j.get('company') or 'Unknown company'}"
        mandatory=sorted({r['technology'] for r in j.get('qualification_requirements',[]) if r['level']=='mandatory'})
        return [f"### {title}","",f"- Location / arrangement: {j.get('location') or 'Unknown'} / {j.get('work_arrangement') or 'Unknown'}",f"- Employment: {j.get('employment_type') or 'Unknown'}; seniority: {j.get('seniority') or j.get('seniority_status')}",f"- Role / eligibility: {j.get('role_category')} / {j.get('indonesia_eligibility')}",f"- Relevant preferences: {', '.join(sorted({r['technology'] for r in j.get('qualification_requirements',[]) if r['technology'].lower() in {x.lower() for x in load_profile()['preferred_technologies']}})) or 'Unknown'}",f"- Mandatory requirements: {', '.join(mandatory) or 'None identified'}",f"- Qualification gaps: {', '.join(j.get('qualification_gaps',[])) or 'Unconfirmed / none identified'}",f"- Posting date: {j.get('posting_date') or 'Unknown'}",f"- Score: relevance {j.get('relevance_score')}; information completeness {j.get('information_confidence')}/100",f"- Source: {', '.join(j.get('source',[]))}; [original]({j.get('original_job_url') or '#'}) | [application]({j.get('application_url') or '#'})",f"- Why / verify: {'; '.join(j.get('scoring_reasons',[])[:4]) or 'No confirmed reason'}",""]
    for heading, category in (("Primary recommendations","Recommended"),("Stretch opportunities","Stretch opportunity"),("Opportunities requiring verification","Requires verification"),("Secondary opportunities","Secondary opportunity")):
        lines.extend(["",f"## {heading}",""])
        selected=sorted(categories[category],key=lambda x:(-x.get('relevance_score',0),-(x.get('information_confidence') or 0)))
        lines.extend(sum((concise(j) for j in selected),[]) if selected else ["- None"])
    verify_lines=[f"- {j.get('title') or 'Unknown'} | {', '.join(j.get('source',[]))} | {j.get('original_job_url') or 'no URL'}: {'; '.join(j.get('exclusion_reasons',[]))}" for j in categories['Excluded']] or ["- None"]
    exclusion_lines=[f"- {reason}: {count}" for reason,count in excluded.most_common()] or ["- None"]
    lead_lines=[f"- {j.get('title') or 'Unknown'} | {j.get('vacancy_status')} | {j.get('original_job_url')}" for j in leads] or ["- None"]
    error_lines=[f"- {error}" for error in errors] or ["- None"]
    lines.extend(["", "## Exclusions and exclusion reasons","",*exclusion_lines,"", "## Potential duplicate groups","",f"- {len(dup_groups)} possible duplicate groups retained for review.","", "## Generic career-page leads","",*lead_lines,"", "## Collection errors","",*error_lines,"", "## Known limitations","", "- Brave snippets may omit job requirements and can be insufficient to classify vacancies.", "- Himalayas pubDate is an update timestamp, not a posting date; unknown experience and qualifications remain unconfirmed.", "- Rule-based requirement parsing is conservative and may miss paraphrases or distinguish alternatives imperfectly.", "- Numerical scores are deterministic relevance indicators, not hiring probability or a CV match percentage.", "- Candidate sources are registry entries only; no direct integrations or restricted-site scraping are performed.", "- No automatic pagination, retries, or live requests are used during replay.", ""])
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
