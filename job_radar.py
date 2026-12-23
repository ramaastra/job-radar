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
LOCAL_PROFILE = ROOT / "config" / "candidate.local.toml"
DEFAULT_OUTPUT_ROOT = ROOT / "output"
APPLICATION_STATUS_CHOICES = ("preparing","applied","screening","assessment","interview","offer","accepted","rejected","withdrawn")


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
    if Path(path).resolve() == DEFAULT_PROFILE.resolve() and LOCAL_PROFILE.exists():
        profile.update(_read_toml(LOCAL_PROFILE))
    for key in ("primary_roles", "secondary_roles", "preferred_technologies", "additional_technologies", "seniority", "employment", "work_arrangements"):
        if not isinstance(profile.get(key), list) or not profile[key]:
            raise ValueError(f"Candidate profile requires non-empty {key}")
    profile.setdefault("professional_technologies", [])
    profile.setdefault("personal_project_technologies", [])
    profile.setdefault("candidate_timezone", "Asia/Makassar")
    profile.setdefault("experience_years", "unknown")
    profile.setdefault("professional_experience_months", {"full_time": "unknown", "internship": "unknown", "project_based": "unknown"})
    profile.setdefault("confirmed_qualification_gaps", [])
    for key in ("professional_technologies","personal_project_technologies","confirmed_qualification_gaps"):
        if not isinstance(profile[key],list) or any(not isinstance(x,str) or not x.strip() for x in profile[key]):
            raise ValueError(f"Candidate profile {key} must be an array of non-empty strings")
    months=profile["professional_experience_months"]
    if not isinstance(months,dict) or any(k not in months or (months[k] != "unknown" and (not isinstance(months[k],int) or months[k]<0)) for k in ("full_time","internship","project_based")):
        raise ValueError("professional_experience_months must keep full_time, internship, and project_based months separate")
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
    description = clean(metadata.get("description")) or clean(metadata.get("snippet")) or ""
    text = " ".join(str(x or "") for x in (url, title, description)).lower()
    path = (urlsplit(url).path if url else "").lower()
    source = (source_map or {}).get(source_id, {})
    patterns = source.get("vacancy_url_patterns", [])
    if any(re.search(p, url or "", re.I) for p in patterns):
        return "individual vacancy"
    if source_id == "himalayas" and metadata.get("guid"):
        return "individual vacancy"
    host = (urlsplit(url).hostname or "").lower() if url else ""
    if re.search(r"linkedin\.com/company/", (url or "").lower()):
        return "company profile"
    if re.search(r"linkedin\.com/in/", (url or "").lower()):
        return "non-vacancy content"
    if host.endswith("wellfound.com") and path in ("", "/", "/login", "/signup"):
        return "company profile"
    if re.search(r"(?:/jobs?/search|/search|/site/explore/|/jobs/?$|/lowongan(?:-dalam-negeri)?/?$|/opportunities/jobs/?$|/job-search)", path):
        return "generic job search or category page"
    if re.search(r"(?:^|/)careers?(?:/|$)", path) and source_id not in {"linkedin_jobs", "indeed"}:
        return "company career page"
    if "indeed.com" in host and re.search(r"/salar(?:y|ies)(?:/|$)|/cmp/.+/salar(?:y|ies)", path):
        return "non-vacancy content"
    if host.endswith("apple.com") and "/newsroom/" in path:
        return "non-vacancy content"
    if any(x in host for x in ("instagram.com", "tiktok.com")) and not re.search(r"\b(hiring|we are looking|apply now|job opening|vacancy|lowongan)\b", text):
        return "non-vacancy content"
    if re.search(r"/(?:news|article|articles|blog|info|services?)/", path) or re.search(r"\b(?:news article|press release|hosting provider|salary information|developer academy)\b", text):
        return "non-vacancy content"
    recruitment = bool(re.search(r"\b(hiring|we are looking for|job opening|vacancy|vacancies|apply now|lowongan kerja|join our team)\b", text))
    title_looks_role = bool(re.search(r"\b(engineer|developer|programmer|designer|analyst|manager|specialist|intern|driver|staff)\b", title or "", re.I))
    social_domain=any(domain in host for domain in ("threads.net", "facebook.com", "instagram.com", "tiktok.com")) or ("linkedin.com" in host and "/posts/" in path)
    if social_domain and recruitment and (title_looks_role or re.search(r"\b(software engineer|developer|programmer|backend|frontend|full.?stack|web developer)\b", description, re.I)):
        return "potential vacancy requiring verification"
    if social_domain and recruitment:
        return "recruitment announcement"
    if recruitment and title_looks_role and re.search(r"/(?:job|jobs|career|careers|lowongan)/", path):
        return "potential vacancy requiring verification"
    # Public vacancy pages may have provider-specific paths that are not yet verified.
    if re.search(r"/(?:job|jobs)/[^/]+(?:-\d+)?/?$", path) and title_looks_role:
        return "potential vacancy requiring verification"
    if title_looks_role and re.search(r"/lowongan/[^/]+", path):
        return "potential vacancy requiring verification"
    if recruitment and title_looks_role:
        return "recruitment announcement"
    return "unknown" if not title and not description else "non-vacancy content"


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
    structured_country = str(item.get("structured_location_country") or "").strip().lower()
    from job_radar_gmail import is_indonesian_location
    in_indonesia = structured_country in {"id", "indonesia"} or is_indonesian_location(location)
    if isinstance(restrictions, list) and restrictions:
        if any(str(x).strip().lower() in ("indonesia", "id") for x in restrictions):
            status = "remote and explicitly eligible from Indonesia"
        else:
            return "explicitly ineligible", ["structured location restrictions exclude Indonesia"], verification
    elif in_indonesia:
        status = "Indonesia-based"
    elif structured_country and structured_country not in {"id", "indonesia"} and not remote:
        return "explicitly ineligible", [f"structured vacancy country ({item.get('structured_location_country')}) is outside Indonesia"], verification
    elif location and re.search(r"\b(?:india|singapore|malta|united states|usa|philippines|malaysia|united kingdom|uk|canada|australia)\b", location, re.I) and not remote:
        return "explicitly ineligible", ["on-site or hybrid vacancy location is outside Indonesia"], verification
    elif remote and re.search(r"eligible from indonesia|based in indonesia|indonesia residents|applicants in indonesia", text):
        status = "remote and explicitly eligible from Indonesia"
    elif remote and restrictions == []:
        status = "worldwide remote with no known conflicting restrictions"
    else:
        status = "remote with unknown eligibility" if remote else "unknown location"
    if re.search(r"citizen|residen|work authori[sz]ation|right to work|visa|sponsorship", text):
        verification.append("verify residency, citizenship, or work authorization; vacancy location does not establish candidate authorization")
    if re.search(r"(?:overlap|working hours|work hours|business hours|timezone|time zone).{0,40}(?:uk|gmt|bst|pst|est|utc|hours?)", text):
        verification.append("confirm required working-hour overlap; candidate availability is unknown")
    title_country=re.search(r"\((China|United States|US|UK|India|Australia|Canada)\)",str(item.get("title") or ""),re.I)
    if title_country and isinstance(restrictions,list) and any(str(x).lower() in {"indonesia","id"} for x in restrictions):
        verification.append(f"verify title location label ({title_country.group(1)}) against structured Indonesia eligibility")
    return status, reasons, verification


def classify_role(title, metadata=None, profile=None, description=""):
    metadata = metadata or {}; profile = profile or load_profile()
    t = re.sub(r"\s+", " ", f"{title or ''}".lower())
    combined = re.sub(r"\s+", " ", f"{title or ''} {description or ''}".lower())
    if re.search(r"\b(mechanical|civil|electrical|firmware|embedded|help ?desk|network administrator|technical support|sales engineer|engineering manager|engineering director|head of engineering|cto|vp engineering|assistant driver|delivery driver|truck driver|sales operations? analyst|business development (?:associate|representative|manager|executive)|account executive|sales development representative|accountant|accounting(?: intern| assistant| officer| specialist)?|paramedic|human resources?(?: intern| assistant| officer| specialist| manager| coordinator| generalist| business partner)?|hr(?: intern| assistant| officer| specialist| manager| coordinator| business partner)|learning (?:and|&) development(?: intern| specialist| coordinator)?|l&d(?: intern| specialist| coordinator)?|recruit(?:er|ment|ing)(?: intern| coordinator| specialist| manager)?|talent (?:acquisition|coordinator|coordination)(?: specialist| manager| partner)?|procurement(?: specialist| officer| coordinator| manager)?)\b", title or "", re.I):
        return "non_development", "clearly unrelated or management role"
    if re.search(r"\b(not a developer job|not a software development role|ai training|train(?:ing)? .{0,35}(?:ai|language models)|code evaluation|evaluate (?:ai|model|llm)|model evaluation|data annotation|labeling tasks|human feedback|rlhf)\b", combined):
        return "ai_training", "AI training, evaluation, or task-based work rather than conventional development employment"
    if re.search(r"\b(?:ai|artificial intelligence)\b.*\b(?:data|analyst|engineering)\b|\bdata\b.*\b(?:ai|artificial intelligence)\b", t) and not re.search(r"\b(?:full[ -]?stack|front[ -]?end|back[ -]?end|software|it|integration)\s+(?:developer|engineer)\b",t): return "unknown", "mixed AI and data title lacks enough duty evidence"
    if re.search(r"\b(android|ios|iphone|ipad|swift|swiftui|kotlin|jetpack compose)\b", t): return "native_mobile", "native mobile specialization"
    if re.search(r"\b(devops|site reliability|sre|infrastructure engineer|cloud engineer)\b", t): return "infrastructure_devops", "infrastructure or DevOps specialization"
    if re.search(r"\b(security engineer|application security|security analyst)\b", t): return "security_engineering", "security specialization"
    if re.search(r"\b(machine learning engineer|ml engineer|research scientist|deep learning)\b", t): return "specialized_machine_learning", "specialized machine learning role"
    if re.search(r"\b(ai application developer|ai application engineer|ai engineer\s*\(?(?:llm|application))\b", t): return "ai_application", "AI-enabled application development"
    if re.search(r"\b(full[ -]?stack)\b", t): return "full_stack", "full-stack development"
    if re.search(r"\b(front[ -]?end|frontend)\b", t): return "frontend", "frontend development"
    if re.search(r"\b(back[ -]?end|backend)\b", t): return "backend", "backend development"
    if re.search(r"\b(web developer|web engineer)\b", t): return "web_development", "web development"
    if re.search(r"\b(?:it|integration|application|software)?\s*(?:developer|engineer)\b|\bprogrammer\b", t): return "general_software", "explicit software development title"
    if re.search(r"\b(intern|internship)\b", t): return "internship", "internship role; occupational duties are not explicit"
    return "unknown", "role evidence is insufficient"


def classify_seniority(title, seniority, description=""):
    title_text = (title or "").lower(); structured = " ".join(map(str, seniority or [])) if isinstance(seniority,list) else str(seniority or "")
    combined = f"{title_text} {structured.lower()}"
    if re.search(r"\b(executive|director|vp|vice president|head of|manager|management)\b", combined): return "management", "management or executive seniority"
    if re.search(r"\b(principal|architect)\b", title_text): return "principal", "principal or architect seniority"
    if re.search(r"\bstaff\b.*\bengineer\b", title_text): return "staff", "explicit Staff Engineer seniority"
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
    elif source == "gmail":
        from job_radar_gmail import valid_gmail_employer, is_indonesian_location
        desc = clean(item.get("description")); title=clean(item.get("title"))
        company=clean(item.get("company")) if valid_gmail_employer(item.get("company")) else None
        location=clean(item.get("location")) if is_indonesian_location(item.get("location")) else None
        arrangement=item.get("work_arrangement"); employment=item.get("employment_type")
        if not employment and re.search(r"\b(?:intern|internship)\b",title or "",re.I): employment="Internship"
        original=item.get("original_job_url"); app=None; metadata=item
    elif source in {"greenhouse", "lever", "ashby"}:
        desc = clean(item.get("description"))
        title, company, location = clean(item.get("title")), clean(item.get("company")), clean(item.get("location"))
        arrangement, employment = item.get("work_arrangement"), item.get("employment_type")
        original, app, metadata = item.get("original_job_url"), item.get("application_url"), item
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
    vacancy_source=item.get("_source_id") or source
    vacancy = "individual vacancy" if source in {"greenhouse", "lever", "ashby"} or source=="gmail" and (item.get("vacancy_id") or original) else classify_vacancy(vacancy_source, original, title, metadata, source_map)
    patterns=(source_map or {}).get(vacancy_source,{}).get("vacancy_url_patterns",[])
    if any(re.search(p, original or "", re.I) for p in patterns): vacancy_evidence=["matched configured individual-vacancy URL pattern"]
    elif source in {"greenhouse", "lever", "ashby"}: vacancy_evidence=[f"published vacancy returned by {source} public board API"]
    elif vacancy_source=="himalayas" and metadata.get("guid"): vacancy_evidence=["Himalayas API returned a vacancy GUID"]
    elif vacancy=="potential vacancy requiring verification": vacancy_evidence=["job-like URL and/or explicit role and recruitment evidence; page identity needs checking"]
    elif vacancy in {"generic job search or category page","company career page","company profile","recruitment announcement"}: vacancy_evidence=["URL path or page metadata indicates a discovery or recruitment lead"]
    elif vacancy=="non-vacancy content": vacancy_evidence=["URL/title indicates informational, salary, news, or unrelated content"]
    else: vacancy_evidence=["no positive vacancy evidence found"]
    arrangement_key = re.sub(r"[^a-z]", "", str(arrangement or "").lower())
    remote_work = arrangement_key == "remote"
    if arrangement_key in {"onsite", "office"}: arrangement = "On-site"
    elif arrangement_key == "hybrid": arrangement = "Hybrid"
    elif remote_work: arrangement = "Remote"
    employment_key = re.sub(r"[^a-z]", "", str(employment or "").lower())
    if "fulltime" in employment_key and "contract" in employment_key: employment = "Full Time / Contract"
    elif "fulltime" in employment_key: employment = "Full Time"
    elif "contract" in employment_key: employment = "Contract"
    elif employment_key in {"permanent", "regular"}: employment = "Full Time"
    eligibility, eligibility_reasons, eligibility_verification = _eligibility(source, item, location, remote_work, profile)
    updated = None
    if source == "himalayas" and item.get("pubDate") is not None:
        try: updated = datetime.fromtimestamp(float(item["pubDate"]), timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError, OSError): pass
    if source in {"greenhouse", "lever", "ashby"}:
        updated = item.get("updated_at")
    provenance = item.get("_source_id") or source
    exp_matches = list(re.finditer(r"(?i)(\d{1,2})\s*\+?\s*years?\s+(?:of\s+)?experience", desc or ""))
    experience_requirement = None
    if exp_matches:
        match = exp_matches[0]; prefix = (desc or "")[max(0, match.start()-100):match.start()].lower()
        experience_requirement = {"minimum_years": int(match.group(1)), "type": "preferred" if re.search(r"preferred|nice to have|bonus|ideally", prefix) else "mandatory"}
    requirements = extract_requirements(desc, profile)
    return {"title": title, "company": company, "location": location, "work_arrangement": arrangement,
      "employment_type": employment, "seniority": item.get("seniority"), "seniority_status": seniority_status,
      "seniority_reason": seniority_reason, "posting_date": item.get("posting_date") if source in {"greenhouse", "lever", "ashby", "gmail"} else None, "updated_at": updated, "description": desc,
      "description_completeness": "complete" if source in {"himalayas", "greenhouse", "lever", "ashby"} and item.get("description") else ("partial" if desc else "missing"),
      "original_job_url": original, "application_url": app, "source": [provenance], "source_ids": item.get("source_ids", [provenance]),
      "discovery_timestamp": discovered, "vacancy_status": vacancy, "vacancy_evidence": vacancy_evidence, "indonesia_eligibility": eligibility,
      "role_status": role_status, "role_category": role_category, "role_reason": role_reason,
      "eligibility_reasons": eligibility_reasons, "verification_requirements": eligibility_verification,
      "timezone_restrictions": item.get("timezoneRestrictions"), "work_hour_restrictions": extract_work_hour_restrictions(desc),
      "experience_requirement": experience_requirement, "qualification_requirements": requirements,
      "qualification_alignment": "unknown", "qualification_gaps": [], "unconfirmed_qualifications": [],
      "location_restrictions": item.get("locationRestrictions"),
      "vacancy_id": (f"{source}:{item.get('vacancy_id')}" if source in {"greenhouse", "lever", "ashby"} and item.get("vacancy_id") is not None else item.get("vacancy_id") or item.get("guid") or item.get("jobId") or item.get("id")),
      "provider_job_id": item.get("vacancy_id") if source in {"greenhouse", "lever", "ashby"} else None,
      "company_id": item.get("company_id"), "department": item.get("department"), "team": item.get("team"),
      "discovery_query_source": item.get("_query_source_id"),
      "relevant": role_status == "compatible" and seniority_status in {"junior", "associate", "mid_level"}}


TECH_ALIASES = {
    "JavaScript": (r"javascript", r"(?<![\w])js(?![\w])", r"ecmascript"),
    "TypeScript": (r"typescript", r"(?<![\w])ts(?![\w])"),
    "Node.js": (r"node(?:\.js|js)",), "NestJS": (r"nestjs", r"nest\.js"),
    "React": (r"(?<!native )react(?:\.js)?(?! native)",), "React Native": (r"react native",),
    "Next.js": (r"next(?:\.js|js)",), "PostgreSQL": (r"postgres(?:ql)?",),
    "C#": (r"c\s*#",), ".NET MAUI": (r"\.net\s*maui", r"dotnet\s*maui"),
    ".NET": (r"\.net(?!\s*maui)", r"dotnet(?!\s*maui)"),
    "Go": (r"(?-i:(?<![\w-])Go(?![\w-]|(?i:\s+to\s+market)))", r"(?i:golang)"),
    "Spring Boot": (r"spring boot",), "Spring Security": (r"spring security",),
    "GitHub Actions": (r"github actions",), "CloudWatch": (r"cloudwatch",),
    "Jetpack Compose": (r"jetpack compose",), "SwiftUI": (r"swiftui",),
    "Kotlin": (r"kotlin",), "Swift": (r"swift",), "Android": (r"android",), "iOS": (r"ios",),
}
KNOWN_TECHS = tuple(dict.fromkeys((
    "Python", "Django", "PHP", "Laravel", "JavaScript", "TypeScript", "React", "React Native", "Vue", "Node.js", "NestJS", "Express", "Next.js", "Mantine", "PostgreSQL", "MySQL", "Prisma", "AWS", "CloudWatch", "Docker", "Git", "GitHub Actions", "Claude Code", "Go", "Java", "Spring Boot", "Spring Security", "JDBC", "Flyway", "Testcontainers", "Gin", "Expo", "Nodemailer", "Supabase", "Vercel", "WebSockets", "Gemini API", "TensorFlow", "Keras", "OpenCV", "Scikit-learn", "NumPy", "Codex", "Kotlin", "Swift", "C#", ".NET MAUI", ".NET", "Jetpack Compose", "SwiftUI", "Rust", "DevOps", "AI/ML"
)))

def canonical_technology(value):
    key=re.sub(r"\s+"," ",(value or "").strip().lower())
    aliases={"js":"javascript","ecmascript":"javascript","ts":"typescript","node":"node.js","nodejs":"node.js","nest.js":"nestjs","react.js":"react","postgres":"postgresql","postgresql":"postgresql","dotnet":".net",".net maui":".net maui","golang":"go","github action":"github actions"}
    key=aliases.get(key,key)
    return next((tech for tech in KNOWN_TECHS if tech.lower()==key), (value or "").strip())

def extract_requirements(description, profile=None):
    profile = profile or load_profile(); text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", description or ""))
    evidence = []
    for tech in KNOWN_TECHS:
        patterns = TECH_ALIASES.get(tech, (r"(?<!\w)" + re.escape(tech) + r"(?!\w)",))
        for pattern in patterns:
          for m in re.finditer(r"(?i)" + pattern, text):
            start=max(text.rfind(".",0,m.start()),text.rfind(";",0,m.start()),text.rfind("!",0,m.start()),text.rfind("?",0,m.start()))+1
            ends=[x for x in (text.find(".",m.end()),text.find(";",m.end()),text.find("!",m.end()),text.find("?",m.end())) if x>=0]
            end=min(ends) if ends else len(text)
            span=text[max(start,m.start()-100):min(end,m.end()+100)]; low=span.lower()
            level = "preferred" if re.search(r"preferred|nice to have|bonus|plus|ideally|optional", low) else "mandatory" if re.search(r"required|must have|requirement|proficien|expert.level|strong experience|production|minimum", low) else "contextual"
            group=None
            names="|".join(re.escape(x) for x in sorted(KNOWN_TECHS,key=len,reverse=True))
            alt=re.search(r"(?i)\b("+names+r")\s+or\s+("+names+r")\b",low)
            if alt:
                members={canonical_technology(alt.group(1)),canonical_technology(alt.group(2))}
                if tech in members: group="alternative:" + ",".join(sorted(members))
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
                old_sources=set(old.get("source_ids",old.get("source",[])))
                new_sources=set(job.get("source_ids",job.get("source",[])))
                old_id, new_id=old.get("vacancy_id"), job.get("vacancy_id")
                conflicting_same_source_id=bool(old_id is not None and new_id is not None and str(old_id)!=str(new_id) and old_sources & new_sources)
                a=re.sub(r"\W+"," ",(old.get("description") or "").lower()).strip(); b=re.sub(r"\W+"," ",(job.get("description") or "").lower()).strip()
                if not conflicting_same_source_id and a and b and SequenceMatcher(None,a,b).ratio() >= .82:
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
            incoming_authoritative=bool(job.get("provider_job_id")) and not bool(old.get("provider_job_id"))
            conflicts=old.setdefault("data_conflicts",[])
            for k, v in job.items():
                prior=old.get(k)
                if prior not in (None, "", [], {}) and v not in (None, "", [], {}) and prior != v and k in {"title","company","location","description","employment_type","work_arrangement","posting_date"}:
                    conflicts.append({"field":k,"retained_from":"authoritative ATS board" if incoming_authoritative else "existing record","existing_value":str(prior)[:300],"incoming_value":str(v)[:300]})
                    if incoming_authoritative and k in {"title","company","location","description","employment_type","work_arrangement","posting_date"}:
                        old[k]=v
                elif prior in (None, "", [], {}) and v not in (None, "", [], {}):
                    old[k] = v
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
    internship_allowed=category=="internship" and any("intern" in x.lower() for x in profile["employment"])
    if category in excluded_role_categories: exclusions.append(job.get("role_reason") or "role category is outside candidate preferences")
    elif category in {"infrastructure_devops","security_engineering","specialized_machine_learning"}: verification.append("role category is outside or differs from primary role preferences")
    elif category=="internship":
        if any("intern" in x.lower() for x in profile["employment"]): pass
        elif job.get("employment_type"): exclusions.append("internship employment is outside configured employment preferences")
        else: verification.append("confirm internship employment compatibility")
    elif category=="unknown": verification.append("role category is unknown")
    if elig=="explicitly ineligible": exclusions.extend(job.get("eligibility_reasons") or ["explicit restriction conflicts with Indonesia"])
    elif elig not in {"Indonesia-based","remote and explicitly eligible from Indonesia","worldwide remote with no known conflicting restrictions"}: verification.append("geographic eligibility from Indonesia is unknown")
    if seniority in {"senior","lead","principal","staff","management"}: exclusions.append(job.get("seniority_reason") or f"{seniority} seniority is outside candidate preference")
    elif seniority=="unknown": verification.append("seniority is unknown")
    exp=job.get("experience_requirement")
    if exp and exp["type"]=="mandatory":
        years=profile.get("experience_years","unknown")
        if years=="unknown": verification.append(f"verify mandatory minimum of {exp['minimum_years']} years of experience; candidate experience is unknown")
        elif isinstance(years,(int,float)) and years < exp["minimum_years"]: exclusions.append("mandatory experience requirement exceeds configured candidate experience")
    if job.get("employment_type") and not any(x.lower() in str(job["employment_type"]).lower() or str(job["employment_type"]).lower() in x.lower() for x in profile["employment"]):
        if "intern" in str(job["employment_type"]).lower() and not any("intern" in x.lower() for x in profile["employment"]): exclusions.append("internship employment is outside configured employment preferences")
        else: verification.append("employment type compatibility needs review")
    if job.get("vacancy_status") not in {"individual vacancy","potential vacancy requiring verification"}:
        exclusions.append("result is not an individual or potential vacancy")
    gmail_card_validated=job.get("discovery_channel")=="gmail" and job.get("gmail_card_validated") is True
    if not job.get("original_job_url") and not gmail_card_validated: exclusions.append("no original vacancy URL")
    elif not job.get("original_job_url") and gmail_card_validated: verification.append("manual verification required; no safe direct vacancy URL was available")
    if job.get("vacancy_status")=="potential vacancy requiring verification":
        verification.append("verify that this result is an active individual vacancy")

    professional={canonical_technology(x).lower() for x in profile.get("professional_technologies",[])}
    personal={canonical_technology(x).lower() for x in profile.get("personal_project_technologies",[])}
    preferences={canonical_technology(x).lower() for x in profile.get("preferred_technologies",[])+profile.get("additional_technologies",[])}
    reqs=job.get("qualification_requirements",[]) or []
    mandatory={r["technology"].lower() for r in reqs if r["level"]=="mandatory"}
    preferred={r["technology"].lower() for r in reqs if r["level"]=="preferred"}
    contextual={r["technology"].lower() for r in reqs if r["level"]=="contextual"}
    all_known={r["technology"].lower() for r in reqs}
    contextual-=mandatory|preferred
    confirmed=professional|personal
    unconfirmed=(mandatory|preferred)-confirmed
    unconfirmed_mandatory=mandatory-confirmed
    alternatives={r.get("alternative_group"):{x.lower() for x in r.get("alternative_group","").removeprefix("alternative:").split(",")} for r in reqs if r.get("level")=="mandatory" and r.get("alternative_group")}
    for members in alternatives.values():
        members={x.lower() for x in members}
        if members & confirmed:
            unconfirmed-=members
            unconfirmed_mandatory-=members
    explicit_gaps={canonical_technology(x).lower() for x in profile.get("confirmed_qualification_gaps",[])}
    gaps=sorted(explicit_gaps & all_known)
    if unconfirmed_mandatory: verification.append("assess unconfirmed mandatory technologies: "+", ".join(sorted(unconfirmed_mandatory)))
    professional_matches=sorted((mandatory|preferred) & professional)
    personal_matches=sorted((mandatory|preferred) & personal)
    matched_preferred=preferred & preferences
    role_score=30 if category in primary_role_categories else 12 if category in secondary_role_categories or internship_allowed else 0
    geo_score=25 if elig in {"Indonesia-based","remote and explicitly eligible from Indonesia"} else 12 if elig=="worldwide remote with no known conflicting restrictions" else 0
    senior_score=16 if seniority in {"junior","associate"} else 10 if seniority=="mid_level" else 0
    qualification_score=min(15,3*len((mandatory & confirmed)|(preferred & preferences)))
    if matched_preferred: reasons.append("preferred technology requirements: "+", ".join(sorted(matched_preferred)))
    if mandatory: reasons.append("mandatory technologies identified: "+", ".join(sorted(mandatory)))
    if unconfirmed: reasons.append("mandatory qualifications remain unconfirmed")
    if professional_matches: reasons.append("professional technology evidence: "+", ".join(professional_matches))
    if personal_matches: reasons.append("personal-project technology evidence: "+", ".join(personal_matches))
    if contextual: reasons.append("contextual technology mentions excluded from qualification match: "+", ".join(sorted(contextual)))
    relevance=min(100,role_score+geo_score+senior_score+qualification_score+(8 if job.get("vacancy_status")=="individual vacancy" else 0))
    if role_score: reasons.append("role relevance: "+category.replace("_"," "))
    if geo_score: reasons.append("geographic eligibility: "+elig)
    if senior_score: reasons.append("seniority aligns with configured preference")
    if job.get("work_hour_restrictions"): verification.append("review working-hour requirements against candidate availability")
    language_requirements=sorted(set(re.findall(r"(?i)\b(?:Mandarin|English|Indonesian|Japanese|Korean|Chinese|Cantonese|Arabic|Spanish|French|German)[- ]speaking\b|\b(?:fluent|proficient|proficiency|required|requirement)\b.{0,35}\b(?:Mandarin|English|Indonesian|Japanese|Korean|Chinese|Cantonese|Arabic|Spanish|French|German)\b",job.get("description") or "")))
    if language_requirements: verification.append("verify explicit language requirement(s): "+", ".join(language_requirements)+"; candidate proficiency evidence is not configured")
    completeness=sum(bool(job.get(k)) for k in ("title","company","location","original_job_url")) + bool(job.get("description"))
    confidence=min(80,completeness*14)
    if job.get("vacancy_status")=="individual vacancy": confidence=min(90,confidence+10)
    if verification: reasons.extend(verification)
    if exclusions:
        category_name="Excluded"
    elif verification:
        category_name="Requires verification"
    elif category in secondary_role_categories or internship_allowed or seniority=="mid_level":
        category_name="Secondary opportunity" if category in secondary_role_categories or category=="internship" else "Stretch opportunity"
    elif role_score and geo_score and senior_score:
        category_name="Recommended"
    else:
        category_name="Requires verification"
    return {"relevance_score":relevance,"role_relevance_score":role_score,"qualification_alignment_score":qualification_score,
      "geographic_eligibility_score":geo_score,"information_confidence":confidence,"recommendation_category":category_name,
      "qualification_alignment":"confirmed professional experience" if mandatory and (mandatory<=professional or any(members & professional for members in alternatives.values())) else "confirmed personal-project experience" if mandatory and (mandatory<=personal or any(members & personal for members in alternatives.values())) else "partial confirmed experience" if mandatory & confirmed else "unknown",
      "professional_technology_matches":[next((t for t in profile.get("professional_technologies",[]) if canonical_technology(t).lower()==x),x) for x in professional_matches],
      "personal_project_technology_matches":[next((t for t in profile.get("personal_project_technologies",[]) if canonical_technology(t).lower()==x),x) for x in personal_matches],
      "unconfirmed_qualifications":[next((r["technology"] for r in reqs if r["technology"].lower()==x),x) for x in sorted(unconfirmed)],"qualification_gaps":gaps,
      "scoring_reasons":list(dict.fromkeys(reasons)),"exclusion_reasons":list(dict.fromkeys(exclusions)),
      "verification_requirements":list(dict.fromkeys(verification)),
      "relevant_vacancy":job.get("vacancy_status") in {"individual vacancy","potential vacancy requiring verification"} and (category in primary_role_categories|secondary_role_categories or internship_allowed) and elig!="explicitly ineligible" and seniority not in {"senior","lead","principal","staff","management"}}


def process(raw, discovered, sources=None, profile=None):
    sources = sources or load_sources(); profile=profile or load_profile(); smap={s["id"]:s for s in sources}
    jobs=[]; totals={"brave":0,"himalayas":0}
    if "gmail" in raw: totals["gmail"]=len(raw.get("gmail", []))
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
    if raw.get("ats"):
        from job_radar_ats import normalize as normalize_ats, response_items
        totals.update({"greenhouse":0,"lever":0,"ashby":0})
        registry = raw.get("companies", {})
        for provider in ("greenhouse", "lever", "ashby"):
            for entry in raw["ats"].get(provider, []):
                board_id = entry.get("company_board_id")
                company = registry.get(board_id) or {"id": board_id or provider, "company_id": entry.get("company_id") or board_id or provider,
                    "name": entry.get("company_name") or board_id or provider}
                try: items = response_items(provider, entry.get("response"))
                except ValueError: continue
                totals[provider] += len(items)
                for vacancy in items:
                    normalized = normalize_ats(provider, vacancy, company, discovered)
                    adapted = {**normalized, "seniority": vacancy.get("seniority")}
                    job = normalize(provider, adapted, discovered, smap, profile)
                    job["country_restrictions"] = normalized.get("country_restrictions")
                    job["structured_location_country"] = normalized.get("structured_location_country")
                    job["provider_job_id"] = normalized.get("vacancy_id")
                    job["company_id"] = normalized.get("company_id")
                    job["company_board_id"] = normalized.get("company_board_id")
                    job["department"] = normalized.get("department")
                    job["team"] = normalized.get("team")
                    job["raw_provider_fields"] = normalized.get("raw_provider_fields",{})
                    job["provider_timestamp_semantics"] = normalized.get("timestamp_semantics")
                    job["provider"] = provider
                    job["collection_timestamp"] = normalized.get("discovery_timestamp")
                    job["source_ids"] = list(dict.fromkeys(job.get("source_ids",[]) + normalized.get("source_ids",[])))
                    result=score(job,profile);job.update(result);jobs.append(job)
    from job_radar_gmail import reject_nonvacancy_title
    for item in raw.get("gmail", []):
        if not isinstance(item,dict): continue
        platform=item.get("originating_platform")
        validated=item.get("gmail_card_validated") is True or item.get("discovery_channel")=="gmail" and platform in {"indeed_digest","indeed_match","linkedin","jobstreet"} and not reject_nonvacancy_title(item.get("title"))
        if not validated: continue
        ids=item.get("source_ids") or ["gmail"]
        adapted={**item,"_source_id":ids[0]}
        job=normalize("gmail",adapted,discovered,smap,profile)
        job["discovery_channel"]="gmail"
        job["originating_platform"]=platform
        job["email_received_at"]=item.get("email_received_at")
        job["collection_timestamp"]=item.get("collection_timestamp") or discovered
        job["salary"]=item.get("salary")
        job["parsing_limitations"]=item.get("parsing_limitations",[])
        job["gmail_card_validated"]=True
        if item.get("source_observation_id"):
            job["source_observation_id"]=item["source_observation_id"]
        safe_company=job.get("company")
        safe_location=job.get("location")
        job["manual_search_hint"]="Search " + " ".join(x for x in (job.get("title"),f"at {safe_company}" if safe_company else None,f"in {safe_location}" if safe_location else None,platform) if x)
        job["unresolved_url_reason"]=item.get("unresolved_url_reason")
        if not item.get("original_job_url"):
            job["vacancy_status"]="potential vacancy requiring verification"
            job["vacancy_evidence"]=["vacancy card matched the verified platform email structure; safe direct vacancy URL unavailable"]
            job["vacancy_id"]=item.get("vacancy_id")
        if item.get("original_job_url"):
            job["vacancy_status"]="individual vacancy"
        result=score(job,profile);job.update(result);jobs.append(job)
    jobs=deduplicate(jobs)
    for job in jobs:
        result=score(job,profile); job.update(result); job["relevant"]=result["relevant_vacancy"]
    return jobs, totals


def collect(client, key, dry_run=False, sources=None, profile=None, max_brave_requests=8, source=None, day=None,
            max_himalayas_requests=3):
    sources=sources or load_sources(); profile=profile or load_profile()
    if type(max_himalayas_requests) is not int or not 0 <= max_himalayas_requests <= 3:
        raise ValueError("max_himalayas_requests must be between 0 and 3")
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
    if (not source or source in {s["id"] for s in himalayas}) and max_himalayas_requests:
        for role in ("Software Engineer", "Backend Developer", "Full Stack Developer")[:max_himalayas_requests]:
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


def collect_with_ats(client, key, companies, *, enable_ats=False, include_existing=True, max_ats_requests=10, provider=None, company=None, planned=None, sources=None, profile=None, max_brave_requests=8, source=None, day=None):
    """Preserve existing collection behavior; direct ATS access is explicit opt-in."""
    if include_existing:
        raw, errors, requests = collect(client, key, False, sources, profile, max_brave_requests, source, day)
    else:
        raw, errors, requests = {"brave": [], "himalayas": []}, [], {"brave": 0, "himalayas": 0}
    from job_radar_ats import collect_ats
    raw["ats"] = {"greenhouse": [], "lever": [], "ashby": []}
    raw["companies"] = {c["id"]: c for c in companies}
    ats_errors=[]; ats_requests=0; statuses={}; ats_plan=[]
    if enable_ats:
        found, ats_errors, ats_requests, statuses, ats_plan = collect_ats(client, companies, max_ats_requests, provider, company, day, planned)
        if not ats_plan:
            ats_errors.append("ATS discovery is enabled but no companies were planned for this selection; check the company registry, filters, and request budget.")
        raw["ats"] = found
    return raw, errors+ats_errors, requests, ats_requests, statuses, ats_plan


def _flatten_raw(directory, fixtures=None, gmail_fixtures=None):
    result={"brave":[],"himalayas":[],"gmail":[],"ats":{"greenhouse":[],"lever":[],"ashby":[]},"companies":{}}
    gmail_replay={"candidate_cards_detected":0,"genuine_vacancies_extracted":0,"non_vacancy_elements_rejected":0,"unsupported":0,"parsing_failures":0,"ignored":0,"unresolved_url_reasons":{},"messages_parsed":0,"messages_listed":0,"messages_retrieved":0}
    for source in ("brave", "himalayas"):
        path=Path(directory)/f"{source}.json"
        if not path.exists(): raise ValueError(f"Replay input is missing {path.name}")
        data=json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data,list): raise ValueError(f"Replay input {path.name} must contain a list")
        result[source]=data
    for provider in result["ats"]:
        path=Path(directory)/f"{provider}.json"
        if path.exists():
            data=json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data,list): raise ValueError(f"Replay input {path.name} must contain a list")
            result["ats"][provider]=data
    gmail_path=Path(directory)/"gmail.json"
    if gmail_path.exists():
        from job_radar_gmail import reject_nonvacancy_title, safe_job_url, valid_gmail_employer, is_indonesian_location
        data=json.loads(gmail_path.read_text(encoding="utf-8"))
        if not isinstance(data,list) or any(not isinstance(x,dict) for x in data): raise ValueError("Replay input gmail.json must contain a list of sanitized records")
        if any(x.get("discovery_channel")!="gmail" or x.get("originating_platform") not in {"indeed_digest","indeed_match","linkedin","jobstreet"} for x in data):
            raise ValueError("Replay input gmail.json must contain sanitized Job Radar Gmail records")
        gmail_replay["non_vacancy_elements_rejected"]+=sum(reject_nonvacancy_title(x.get("title")) for x in data)
        for original in data:
            if reject_nonvacancy_title(original.get("title")): continue
            item=dict(original); platform=item["originating_platform"]
            if not valid_gmail_employer(item.get("company")): item["company"]=None; item["company_validated"]=False
            else: item["company_validated"]=True
            if not is_indonesian_location(item.get("location")): item["location"]=None; item["location_validated"]=False
            else: item["location_validated"]=True
            if item.get("original_job_url"):
                safe_url, stable_id=safe_job_url(item["original_job_url"],platform)
                item["original_job_url"]=safe_url
                if stable_id and not item.get("vacancy_id"): item["vacancy_id"]=stable_id
            if not item.get("original_job_url") and not item.get("unresolved_url_reason"):
                item["unresolved_url_reason"]="opaque_tracking_url" if platform in {"indeed_match","jobstreet"} else "no_supported_stable_vacancy_link"
            if item.get("unresolved_url_reason"):
                reason=item["unresolved_url_reason"]
                gmail_replay["unresolved_url_reasons"][reason]=gmail_replay["unresolved_url_reasons"].get(reason,0)+1
            item["gmail_card_validated"]=True
            item["manual_search_hint"]="Search " + " ".join(x for x in (item.get("title"),f"at {item['company']}" if item.get("company") else None,f"in {item['location']}" if item.get("location") else None,platform) if x)
            result["gmail"].append(item)
        gmail_replay["candidate_cards_detected"]=None
        gmail_replay["genuine_vacancies_extracted"]=len(result["gmail"])
    if fixtures:
        fixture_dir=Path(fixtures)
        for provider in result["ats"]:
            path=fixture_dir/f"{provider}.json"
            if path.exists():
                data=json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data,list): raise ValueError(f"Replay input {path.name} must contain a list")
                result["ats"][provider].extend(data)
    if gmail_fixtures:
        from job_radar_gmail import parse_message
        gdir=Path(gmail_fixtures)
        for path in sorted(gdir.glob("*.json")):
            value=json.loads(path.read_text(encoding="utf-8"))
            messages=value if isinstance(value,list) else [value]
            for message in messages:
                parsed=parse_message(message)
                if parsed["status"]=="parsed":
                    gmail_replay["messages_parsed"]+=1
                    gmail_replay["candidate_cards_detected"]=(gmail_replay["candidate_cards_detected"] or 0)+parsed.get("candidate_cards_detected",0)
                    gmail_replay["genuine_vacancies_extracted"]+=parsed.get("genuine_vacancies_extracted",0)
                    gmail_replay["non_vacancy_elements_rejected"]+=parsed.get("non_vacancy_elements_rejected",0)
                    for item in parsed.get("vacancies",[]):
                        reason=item.get("unresolved_url_reason")
                        if reason: gmail_replay["unresolved_url_reasons"][reason]=gmail_replay["unresolved_url_reasons"].get(reason,0)+1
                elif parsed["status"]=="unsupported": gmail_replay["unsupported"]+=1
                elif parsed["status"]=="ignored": gmail_replay["ignored"]+=1
                else: gmail_replay["parsing_failures"]+=1
                result["gmail"].extend(parsed.get("vacancies",[]))
    result["_gmail_replay_metrics"]=gmail_replay
    return result


def report(jobs, totals, errors, requests, elapsed, mode, plan=None, sources=None, queried_sources=None, ats_meta=None, gmail_meta=None, persistence=None):
    sources = sources or load_sources()
    queried_sources = queried_sources or {}
    opportunity_statuses={"individual vacancy","potential vacancy requiring verification"}
    opportunities=[j for j in jobs if j.get("vacancy_status") in opportunity_statuses]
    generic_statuses={"generic job search or category page","company career page","company profile","recruitment announcement"}
    leads=[j for j in jobs if j.get("vacancy_status") in generic_statuses]
    career_leads=[j for j in leads if j.get("vacancy_status") in {"generic job search or category page","company career page"}]
    profiles=[j for j in leads if j.get("vacancy_status")=="company profile"]
    recruitment_leads=[j for j in leads if j.get("vacancy_status")=="recruitment announcement"]
    non_vacancies=[j for j in jobs if j.get("vacancy_status") in {"non-vacancy content","unknown"}]
    categories={c:[j for j in opportunities if j.get("recommendation_category")==c] for c in ("Recommended","Stretch opportunity","Requires verification","Secondary opportunity","Excluded")}
    relevant=[j for j in opportunities if j.get("relevant_vacancy")]
    excluded=Counter(r for j in opportunities for r in j.get("exclusion_reasons",[]))
    excluded_records=[j for j in opportunities if j.get("recommendation_category")=="Excluded"]
    dup_groups=Counter(j.get("potential_duplicate_group") for j in jobs if j.get("potential_duplicate_group"))
    historical_brave=sum(v for k,v in queried_sources.items() if k!="himalayas")
    historical_himalayas=queried_sources.get("himalayas",0)
    disposition_total=sum(len(categories[c]) for c in ("Recommended","Stretch opportunity","Requires verification","Secondary opportunity","Excluded"))
    verify_relevant=sum(j.get("relevant_vacancy") for j in categories["Requires verification"])
    verify_other=len(categories["Requires verification"])-verify_relevant
    lines=["# Job Radar report","",f"Mode: {mode}",f"Execution time: {elapsed:.2f} seconds","", "## Discovery metrics","",f"- Raw results: Brave {totals['brave']}, Himalayas {totals['himalayas']}, Gmail {totals.get('gmail',0)}",f"- Unique records: {len(jobs)}",f"- Individual vacancies: {sum(j.get('vacancy_status')=='individual vacancy' for j in jobs)}",f"- Potential vacancies: {sum(j.get('vacancy_status')=='potential vacancy requiring verification' for j in jobs)}",f"- Relevant vacancies: {len(relevant)}",f"- Recommended opportunities: {len(categories['Recommended'])}",f"- Stretch opportunities: {len(categories['Stretch opportunity'])}",f"- Relevant opportunities requiring verification: {verify_relevant}",f"- Non-relevant vacancies requiring verification: {verify_other}",f"- Secondary opportunities: {len(categories['Secondary opportunity'])}",f"- Excluded vacancies: {len(excluded_records)}",f"- Vacancy dispositions accounted for: {disposition_total} / {len(opportunities)}",f"- Generic career leads: {len(career_leads)}",f"- Company profiles: {len(profiles)}",f"- Recruitment announcements: {len(recruitment_leads)}",f"- Non-vacancy results: {len(non_vacancies)}",f"- Potential duplicate groups: {len(dup_groups)}",f"- Requests made this run: Brave {requests['brave']}, Himalayas {requests['himalayas']}, Gmail {requests.get('gmail',0)}",f"- Historical query batches represented in inputs: Brave {historical_brave}, Himalayas {historical_himalayas}",f"- Collection errors this run: {len(errors)}",f"- Estimated Brave credits this run: {requests['brave']} (one per request)","", "## Source performance", "", "Query-target batches are historical input provenance; result-domain counts use the returned URL host. Enabled status in this table refers to the Brave/Himalayas source registry; direct ATS board status is reported separately.","", "| Source / query target | Historical query batches | Unique result-domain records | Relevant vacancies |", "|---|---:|---:|---:|"]
    if persistence:
        lines.extend([
            "", "## SQLite persistence", "",
            f"- Database: `{persistence.get('database_path', 'unknown')}`",
            f"- Run ID: {persistence.get('run_id', 'unknown')}",
            f"- Persistence status: {persistence.get('status', 'unknown')}",
            f"- Unique records persisted this run: {persistence.get('records_observed', 0)}",
            f"- Non-vacancy records skipped: {persistence.get('records_skipped_non_vacancy', 0)}",
            f"- Newly discovered vacancies: {persistence.get('new', 0)}",
            f"- Meaningfully updated vacancies: {persistence.get('updated', 0)}",
            f"- Previously seen unchanged vacancies: {persistence.get('unchanged', 0)}",
            f"- Identity conflicts / ambiguous duplicates: {persistence.get('identity_conflicts', 0)}",
            f"- Cumulative consolidated vacancies: {persistence.get('total_vacancies', 'not available')}",
            f"- Per-run reconciliation: {persistence.get('new', 0)} + {persistence.get('updated', 0)} + {persistence.get('unchanged', 0)} = {persistence.get('records_observed', 0)}",
        ])
        conflict_reasons = Counter(item.get("reason", "identity conflict") for item in persistence.get("conflicts", []))
        if conflict_reasons:
            reasons = "; ".join(f"{reason} ({count})" for reason, count in sorted(conflict_reasons.items()))
            lines.append(f"- Identity conflict reasons: {reasons}")
        if persistence.get("error"):
            lines.append(f"- Persistence error: {persistence['error']}")
    result_counts=Counter(src for j in jobs for src in j.get("source_ids",j.get("source",[])))
    relevant_counts=Counter(src for j in relevant for src in j.get("source_ids",j.get("source",[])))
    registered_ids=set()
    for s in sources:
        sid=s["id"]; registered_ids.add(sid)
        lines.append(f"| {s['name']} (`{sid}`; {'enabled' if s['enabled'] else 'disabled'}) | {queried_sources.get(sid,0)} | {result_counts.get(sid,0)} | {relevant_counts.get(sid,0)} |")
    for sid in sorted(set(result_counts)-registered_ids):
        lines.append(f"| Result domain `{sid}` | — | {result_counts[sid]} | {relevant_counts.get(sid,0)} |")
    if queried_sources.get("general"):
        lines.append(f"| General role query target | {queried_sources['general']} | — | — |")
    if gmail_meta:
        fmt=lambda v: "not available from sanitized replay" if v is None else str(v)
        unresolved_reasons=gmail_meta.get("unresolved_url_reasons",{})
        reason_text=", ".join(f"{k}: {v}" for k,v in sorted(unresolved_reasons.items())) or "None recorded"
        valid_companies=sum(bool(j.get("company")) for j in jobs if j.get("discovery_channel")=="gmail")
        valid_locations=sum(bool(j.get("location")) for j in jobs if j.get("discovery_channel")=="gmail")
        lines.extend(["", "## Gmail collection", "", f"- Configured explicit request budget: {gmail_meta.get('request_budget',0)}", f"- Explicit GWS API invocations: {gmail_meta.get('api_invocations',0)}", f"- Messages listed / retrieved: {fmt(gmail_meta.get('messages_listed'))} / {fmt(gmail_meta.get('messages_retrieved'))}", f"- Messages parsed successfully: {fmt(gmail_meta.get('messages_parsed'))}", f"- Messages ignored by category: {fmt(gmail_meta.get('ignored'))}", f"- Candidate vacancy cards detected: {fmt(gmail_meta.get('candidate_cards_detected'))}", f"- Genuine vacancy records extracted: {gmail_meta.get('genuine_vacancies_extracted',totals.get('gmail',0))}", f"- Non-vacancy elements rejected: {fmt(gmail_meta.get('non_vacancy_elements_rejected'))}", f"- Unsupported email formats: {fmt(gmail_meta.get('unsupported'))}", f"- Parsing failures: {fmt(gmail_meta.get('parsing_failures'))}", f"- Duplicate Gmail vacancies: {gmail_meta.get('duplicate_vacancies',0)}", f"- Stable vacancy URLs recovered: {gmail_meta.get('stable_urls_recovered',0)}", f"- Unresolved vacancy URLs: {gmail_meta.get('unresolved_links',0)} ({reason_text})", f"- Employer completeness: {valid_companies} / {sum(j.get('discovery_channel')=='gmail' for j in jobs)}", f"- Location completeness: {valid_locations} / {sum(j.get('discovery_channel')=='gmail' for j in jobs)}", f"- Relevant verification leads with unresolved URLs: {gmail_meta.get('relevant_verification_unresolved',0)}", f"- Relevant Gmail vacancies: {gmail_meta.get('relevant_vacancies',0)}", f"- Gmail collection errors: {len(gmail_meta.get('errors',[]))}", "- Vacancies extracted by platform: " + (", ".join(f"{k} {v}" for k,v in sorted(gmail_meta.get('by_platform',{}).items())) or "None"), ""])
    if ats_meta:
        planned_companies={p["company"]["company_id"] for p in ats_meta.get("plan",[])}
        status_values=list(ats_meta.get("statuses",{}).values())
        success_count=sum(v.startswith("queried_") for v in status_values)
        attempted_count=sum(v!="provider_restriction" for v in status_values)
        lines.extend(["", "## Direct ATS coverage", "", f"- Direct ATS discovery enabled this run: {'yes' if ats_meta.get('enabled') else 'no'}", f"- ATS requests this run: {ats_meta.get('requests',0)} / {ats_meta.get('budget',10)}", f"- ATS companies planned: {len(planned_companies)}", f"- ATS board requests attempted: {attempted_count}", f"- Successful ATS boards: {success_count}", f"- ATS boards with failures or restrictions: {sum(not v.startswith('queried_') for v in status_values)}", f"- Raw direct ATS vacancies: {sum(totals.get(p,0) for p in ('greenhouse','lever','ashby'))}", f"- Posting dates available from ATS records: {sum(bool(j.get('posting_date')) for j in jobs if j.get('provider_job_id'))}", "", "| Provider | Raw vacancies | Unique records | Relevant vacancies |", "|---|---:|---:|---:|"])
        for provider in ("greenhouse","lever","ashby"):
            records=[j for j in jobs if provider in j.get("source_ids",[]) or j.get("provider_job_id") and j.get("source",[None])[0]==provider]
            lines.append(f"| {provider} | {totals.get(provider,0)} | {sum(provider in j.get('source_ids',[]) for j in records)} | {sum(bool(j.get('relevant_vacancy')) for j in records)} |")
        board_status_lines=[f"- `{k}`: {v}" for k,v in sorted(ats_meta.get("statuses",{}).items())] or ["- None"]
        lines.extend(["", "Board statuses:", *board_status_lines, ""])
    if plan: lines.extend(["", "Planned Brave queries:", *[f"- `{p['query']}`" for p in plan]])
    def location_summary(j):
        loc=j.get("location")
        if isinstance(loc,str) and loc.count(",")>=4:
            parts=[x.strip() for x in loc.split(",") if x.strip()]
            return f"{', '.join(parts[:4])} + {len(parts)-4} more countries"
        return loc or "Unknown"
    def concise(j):
        title=f"{j.get('title') or 'Unknown title'} — {j.get('company') or 'Unknown company'}"
        mandatory=sorted({r['technology'] for r in j.get('qualification_requirements',[]) if r['level']=='mandatory'})
        app=f"[application]({j['application_url']})" if j.get("application_url") else "application URL unavailable"
        hint=f"- Manual search hint: {j.get('manual_search_hint')}" if j.get("discovery_channel")=="gmail" and not j.get("original_job_url") and j.get("manual_search_hint") else None
        original=f"[original]({j['original_job_url']})" if j.get("original_job_url") else "original vacancy URL unavailable"
        db_status=f"- Discovery history: {j['discovery_status']} (vacancy ID {j['persistent_vacancy_id']})" if j.get("discovery_status") and j.get("persistent_vacancy_id") else None
        personal=f"- Personal review: {j['personal_review_status']}" if j.get("personal_review_status") else None
        application=f"- Application progress: #{j['application_id']} {j['application_status']}" if j.get("application_id") and j.get("application_status") else None
        return [f"### {title}","",f"- Location / arrangement: {location_summary(j)} / {j.get('work_arrangement') or 'Unknown'}",f"- Employment / seniority: {j.get('employment_type') or 'Unknown'} / {j.get('seniority') or j.get('seniority_status')}",f"- Role / eligibility: {j.get('role_category')} / {j.get('indonesia_eligibility')}",f"- Mandatory technologies: {', '.join(mandatory) or 'None identified'}",f"- Qualification evidence: professional {', '.join(j.get('professional_technology_matches',[])) or 'none identified'}; projects {', '.join(j.get('personal_project_technology_matches',[])) or 'none identified'}; unconfirmed {', '.join(j.get('unconfirmed_qualifications',[])) or 'none identified'}",f"- Explicit gaps: {', '.join(j.get('qualification_gaps',[])) or 'None recorded'}; posting date: {j.get('posting_date') or 'Unknown'}",f"- Score: relevance {j.get('relevance_score')}; completeness {j.get('information_confidence')}/100",f"- Source: {', '.join(j.get('source',[]))}; {original} | {app}",*([hint] if hint else []),*([db_status] if db_status else []),*([personal] if personal else []),*([application] if application else []),f"- Why / verify: {'; '.join(j.get('scoring_reasons',[])[:3]) or 'Manual assessment'}",*([f"- Verification considerations: {'; '.join(j.get('verification_requirements',[]))}"] if j.get('verification_requirements') else []),""]
    for heading, category in (("Primary recommendations","Recommended"),("Stretch opportunities","Stretch opportunity"),("Relevant vacancies requiring verification","Requires verification"),("Secondary opportunities","Secondary opportunity")):
        lines.extend(["",f"## {heading}",""])
        selected=sorted((j for j in categories[category] if j.get("relevant_vacancy")),key=lambda x:(-x.get('relevance_score',0),-(x.get('information_confidence') or 0)))
        lines.extend(sum((concise(j) for j in selected),[]) if selected else ["- None"])
    other_verification=sorted((j for j in categories["Requires verification"] if not j.get("relevant_vacancy")),key=lambda x:(-x.get('relevance_score',0),x.get('title') or ""))
    lines.extend(["", "## Other vacancies requiring verification", ""])
    lines.extend([f"- {j.get('title') or 'Unknown title'} — {j.get('company') or 'Unknown company'} ({j.get('recommendation_reason') or '; '.join(j.get('verification_requirements',[])[:2]) or 'manual review'})" + (f" — {j.get('discovery_status')} (vacancy ID {j.get('persistent_vacancy_id')})" if j.get("discovery_status") and j.get("persistent_vacancy_id") else "") + (f" — personal review {j['personal_review_status']}" if j.get("personal_review_status") else "") + (f" — application #{j['application_id']} {j['application_status']}" if j.get("application_id") and j.get("application_status") else "") for j in other_verification] or ["- None"])
    exclusion_lines=[f"- {reason}: {count}" for reason,count in excluded.most_common()] or ["- None"]
    lead_lines=[f"- {j.get('title') or 'Untitled'} | {j.get('vacancy_status')} | {j.get('original_job_url') or 'URL unavailable'}" for j in career_leads+profiles] or ["- None"]
    recruitment_lines=[f"- {j.get('title') or 'Untitled'} | {j.get('original_job_url') or 'URL unavailable'}" for j in recruitment_leads] or ["- None"]
    non_vac_lines=[f"- {j.get('title') or 'Untitled'} | {j.get('source_ids',[])} | {j.get('original_job_url') or 'URL unavailable'}" for j in non_vacancies] or ["- None"]
    error_lines=[f"- {error}" for error in errors] or ["- None"]
    lines.extend(["", "## Company and career leads","",*lead_lines,"", "## Recruitment announcements","",*recruitment_lines,"", "## Exclusion summary","",*exclusion_lines,"", "## Non-vacancy results","",*non_vac_lines,"", "## Collection errors","",*error_lines,"", "## Known limitations","", "- Brave snippets can omit employer, location, vacancy status, and requirements; ambiguous records remain potential or unknown.", "- Candidate experience categories are reported separately and are not aggregated into a single years figure.", "- Requirement parsing is deterministic and may miss paraphrases; unconfirmed qualifications are not asserted as gaps.", "- Himalayas pubDate is an update timestamp, not a posting date. Scores are relevance indicators, not hiring probabilities.", "- Greenhouse does not document list pagination; Lever pagination uses its documented skip/limit fields and shares the ATS request cap.", "- Ashby prohibits aggregation tools using the public Job Postings API; adapter fixtures may be replayed offline, but network calls are blocked.", "- Remote flags do not establish applicant-country eligibility; ATS country fields and descriptions are incomplete.", ""])
    return "\n".join(lines)


def write_outputs(output_dir, raw, jobs, text):
    out=Path(output_dir);out.mkdir(parents=True,exist_ok=True)
    for name,value in (("brave",raw["brave"]),("himalayas",raw["himalayas"]),("jobs",jobs)):
        (out/f"{name}.json").write_text(json.dumps(value,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    for provider in ("greenhouse", "lever", "ashby"):
        (out/f"{provider}.json").write_text(json.dumps(raw.get("ats",{}).get(provider,[]),indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    (out/"gmail.json").write_text(json.dumps(raw.get("gmail",[]),indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    (out/"report.md").write_text(text,encoding="utf-8")


def _resolve_output_dir(requested, *, kind, explicit):
    """Choose a collision-free default, or reject explicit artifact collisions."""
    if kind not in {"discovery", "daily-review"}:
        raise ValueError("Unknown output type")
    names=("brave.json","himalayas.json","jobs.json","greenhouse.json","lever.json","ashby.json","gmail.json","report.md") if kind=="discovery" else ("review.md","review.json")
    if explicit:
        path=Path(requested).expanduser()
        if path.exists() and any((path/name).exists() for name in names):
            raise ValueError(f"Output directory already contains {kind} artifacts: {path}; choose a new --output-dir")
        return path
    root=DEFAULT_OUTPUT_ROOT
    now=datetime.now().astimezone()
    group=root/"daily-review" if kind=="daily-review" else root/"discovery"
    parent=group/now.strftime("%Y-%m-%d")
    base=parent/(("review-" if kind=="daily-review" else "run-")+now.strftime("%H%M%S"))
    candidate=base
    suffix=1
    while candidate.exists():
        candidate=parent/f"{base.name}-{suffix}"
        suffix+=1
    return candidate


def _print_database_status(value):
    print(f"Database: {value['path']}")
    print(f"Schema version: {value['schema_version']}")
    print(f"Consolidated vacancies: {value['vacancies']}")
    print(f"Source identities: {value['vacancy_sources']}")
    print(f"Observations: {value['observations']}")
    print(f"Discovery runs: {value['discovery_runs']}")
    print(f"Application events: {value.get('application_events',0)}")
    for status in ("succeeded", "partial", "failed", "interrupted"):
        print(f"Runs {status}: {value['run_status_counts'].get(status,0)}")
    recent=value["most_recent_run"]
    successful=value["most_recent_successful_run"]
    print("Most recent run: " + (f"#{recent['id']} {recent['mode']} {recent['status']} ({recent['started_at']})" if recent else "none"))
    print("Most recent successful run: " + (f"#{successful['id']} {successful['mode']} ({successful['started_at']})" if successful else "none"))
    print("Current dispositions: " + (", ".join(f"{key} {count}" for key,count in sorted(value["current_dispositions"].items())) or "none"))
    print("Personal reviews: " + (", ".join(f"{key} {count}" for key,count in sorted(value.get("review_status_counts",{}).items())) or "none"))
    print("Applications: " + (", ".join(f"{key} {count}" for key,count in sorted(value.get("application_status_counts",{}).items())) or "none"))
    print(f"Actionable follow-ups: {value.get('actionable_followups',0)}")


def _print_history(rows):
    if not rows:
        print("No discovery history.")
        return
    for row in rows:
        metrics=row["metrics"]
        requests=metrics.get("requests",{})
        request_text=", ".join(f"{key} {count}" for key,count in sorted(requests.items())) or "none"
        duration=metrics.get("duration_seconds")
        elapsed=f"; duration {duration:.2f}s" if isinstance(duration,(int,float)) else ""
        print(f"#{row['id']} | {row['started_at']} | {row['mode']} | {row['status']} | observed {metrics.get('records_observed',0)}; new {metrics.get('new',0)}; updated {metrics.get('updated',0)}; unchanged {metrics.get('unchanged',0)}{elapsed} | requests: {request_text} | collection errors: {len(row['errors'])}")


def _print_local_vacancy(row):
    print(f"#{row['id']} | {row.get('review_status','unreviewed')} | {row.get('title') or 'Unknown title'} | {row.get('employer') or 'Unknown employer'} | {row.get('location') or 'Unknown location'} | automated: {row.get('disposition') or 'Unknown'} | applications: {row.get('application_count',len(row.get('applications',[])))}")


def _print_vacancy_detail(row):
    print(f"Vacancy #{row['id']}: {row.get('title') or 'Unknown title'}")
    print(f"Employer: {row.get('employer') or 'Unknown'}")
    print(f"Location: {row.get('location') or 'Unknown'}")
    print(f"Original URL: {row.get('canonical_url') or 'Unavailable'}")
    print(f"Discovery provenance: {row.get('sources') or 'Unknown'}")
    print(f"First seen: {row.get('first_seen_at') or 'Not recorded'}")
    print(f"Last seen: {row.get('last_seen_at') or 'Not recorded'}")
    print(f"Automated classification: {row.get('disposition') or 'Unknown'}")
    print(f"Personal review status: {row.get('review_status','unreviewed')}")
    description=row.get('record',{}).get('description')
    print(f"Description: {description or 'Unavailable'}")
    print("Review history:")
    for event in row.get('review_history',[]):
        print(f"  {event['created_at']} | {event.get('review_status') or 'note only'} | {event.get('note') or ''}")
    if not row.get('review_history'): print("  None")
    print("Applications:")
    for app in row.get('applications',[]): print(f"  #{app['id']} | {app['status']} | submitted {app.get('submitted_at') or 'Unknown'}")
    if not row.get('applications'): print("  None")


def _print_application_detail(app):
    print(f"Application #{app['id']} for vacancy #{app['vacancy_id']}: {app.get('title') or 'Unknown title'}")
    print(f"Status: {app['status']} | Employer: {app.get('employer') or 'Unknown'} | Location: {app.get('location') or 'Unknown'}")
    print(f"Channel: {app.get('channel') or 'Unknown'} | Submitted: {app.get('submitted_at') or 'Unknown'}")
    print(f"Application URL: {app.get('application_url') or 'Unavailable'}")
    print(f"Next follow-up: {app.get('next_follow_up_at') or 'None'}")
    print(f"CV reference: {app.get('cv_reference') or 'None'}")
    print(f"Cover-letter reference: {app.get('cover_letter_reference') or 'None'}")
    print("Application history:")
    for event in app.get('events',[]):
        print(f"  {event['event_at']} | {event['event_type']} | {event.get('previous_status') or '—'} -> {event.get('new_status') or '—'} | {event.get('note') or ''}")


def _local_tracking_command(args, db):
    path=args.db_path or db.DEFAULT_DB_PATH
    db.schema_version(path)  # local commands are read-only until a concrete operation writes.
    profile=load_profile(args.profile)
    timezone_name=profile.get('candidate_timezone','Asia/Makassar')
    if args.add_vacancy:
        if not args.title: raise db.DatabaseError("--add-vacancy requires --title")
        note=args.note[0] if args.note and len(args.note)==1 else None
        if args.note and len(args.note)!=1: raise db.DatabaseError("Manual entry uses --note TEXT")
        result=db.add_manual_vacancy(path,title=args.title,employer=args.employer,location=args.location,url=args.url,source=args.manual_source,description=args.description,note=note)
        print(f"Manual vacancy {'reused' if not result['created'] else 'saved'} as #{result['vacancy_id']}")
        if result.get('possible_identity_conflict'): print("Possible identity conflict; existing records were retained conservatively.")
        return 0
    if args.edit_vacancy is not None:
        result=db.edit_vacancy(path,args.edit_vacancy,title=args.title,employer=args.employer,location=args.location,url=args.url,description=args.description,source=args.manual_source)
        print(f"Vacancy #{result['id']} updated locally; discovery provenance and applications remain linked.")
        return 0
    if args.vacancies:
        rows=db.list_vacancies(path,review_status=args.review_status,classification=args.classification,search=args.search,source=args.vacancy_source,application_filter=args.application_filter,limit=args.limit)
        for row in rows: _print_local_vacancy(row)
        if not rows: print("No matching vacancies.")
        return 0
    if args.vacancy is not None:
        _print_vacancy_detail(db.get_vacancy(path,args.vacancy));return 0
    if args.review:
        vacancy_id,status=args.review
        note=None
        if args.note:
            if len(args.note)==1: note=args.note[0]
            elif len(args.note)==2 and int(args.note[0])==int(vacancy_id): note=args.note[1]
            else: raise db.DatabaseError("Review note must be --note TEXT or --note VACANCY_ID TEXT")
        current=db.add_review_event(path,int(vacancy_id),review_status=status,note=note)
        print(f"Vacancy #{vacancy_id} personal review status: {current}");return 0
    if args.note and not args.update_application:
        if len(args.note)!=2: raise db.DatabaseError("Use --note VACANCY_ID TEXT")
        vacancy_id,note=args.note
        current=db.add_review_event(path,int(vacancy_id),note=note)
        print(f"Review note added to vacancy #{vacancy_id}; status remains {current}.");return 0
    if args.apply is not None:
        if args.note: raise db.DatabaseError("Use --application-note for application notes")
        result=db.create_application(path,args.apply,status=args.application_status or "preparing",channel=args.channel,application_url=args.application_url,submitted_at=args.submitted_at,cv_reference=args.cv_reference,cover_letter_reference=args.cover_letter_reference,follow_up_date=args.follow_up_date,timezone_name=timezone_name,reapply=args.reapply)
        if result["created"]: print(f"Local application #{result['id']} recorded with status {result['status']}.")
        else: print(f"Application already recorded as #{result['id']} with status {result['status']}."+(" Use --reapply after a terminal application to record a new attempt." if result.get('reapply_required') else ""))
        return 0
    if args.applications:
        rows=db.list_applications(path,status=args.application_status,active=args.active,limit=args.limit)
        for app in rows: print(f"#{app['id']} | vacancy #{app['vacancy_id']} | {app['status']} | {app.get('title') or 'Unknown title'} | {app.get('employer') or 'Unknown employer'} | submitted {app.get('submitted_at') or 'Unknown'}")
        if not rows: print("No matching applications.")
        return 0
    if args.application is not None:
        _print_application_detail(db.get_application(path,args.application));return 0
    if args.update_application:
        application_id=int(args.update_application[0]);status=args.update_application[1] if len(args.update_application)>1 else None
        if len(args.update_application)>2: raise db.DatabaseError("Use --update-application ID [STATUS]")
        note=None
        if args.note:
            if len(args.note)==1: note=args.note[0]
            elif len(args.note)==2 and int(args.note[0])==application_id: note=args.note[1]
            else: raise db.DatabaseError("Application note must be --note TEXT or --note APPLICATION_ID TEXT")
        follow=args.follow_up_date
        result=db.update_application(path,application_id,status=status,note=note,channel=args.channel,application_url=args.application_url,submitted_at=args.submitted_at,cv_reference=args.cv_reference,cover_letter_reference=args.cover_letter_reference,follow_up_date=None if follow and follow.casefold()=="none" else follow,clear_follow_up=bool(follow and follow.casefold()=="none"),reopen=args.reopen,correct_status=args.correct_status,timezone_name=timezone_name)
        print(f"Application #{application_id} is {result['status']}.");return 0
    if args.application_note:
        application_id,note=args.application_note
        result=db.update_application(path,int(application_id),note=note,timezone_name=timezone_name)
        print(f"Note added to application #{application_id}; status remains {result['status']}.");return 0
    if args.follow_ups:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        today=datetime.now(ZoneInfo(timezone_name)).date().isoformat()
        rows=db.list_followups(path,today=today,due=args.due,include_terminal=args.include_terminal,limit=args.limit)
        for app in rows: print(f"#{app['id']} | {app['follow_up_bucket']} | {app.get('next_follow_up_at') or 'No follow-up date'} | {app['status']} | {app.get('title') or 'Unknown title'} | {app.get('employer') or 'Unknown employer'}")
        if not rows: print("No matching follow-ups.")
        return 0
    raise db.DatabaseError("No local tracking command was selected")


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live",action="store_true",help="Authorize live source collection for this invocation")
    parser.add_argument("--offline",action="store_true",help="Prohibit live collection; use replay, fixtures, planning, or dry-run")
    parser.add_argument("--dry-run",action="store_true",help="Write empty outputs without network requests")
    parser.add_argument("--plan",action="store_true",help="Print planned Brave queries without requests")
    parser.add_argument("--replay",type=Path,metavar="INPUT_DIR",help="Reprocess saved brave.json and himalayas.json offline")
    parser.add_argument("--output-dir",type=Path,help="Output directory; existing run artifacts are never overwritten")
    parser.add_argument("--config",type=Path,default=DEFAULT_SOURCE_CONFIG)
    parser.add_argument("--profile",type=Path,default=DEFAULT_PROFILE)
    parser.add_argument("--source",help="Select one configured source id")
    parser.add_argument("--max-brave-requests",type=int,default=8,help="Brave request budget (default 8; values above 8 are capped)")
    parser.add_argument("--ats",action="store_true",help="Explicitly enable public ATS board discovery")
    parser.add_argument("--ats-only",action="store_true",help="Run only selected direct ATS boards (explicit live API opt-in)")
    parser.add_argument("--max-ats-requests",type=int,default=10,help="Total ATS request budget, including Lever pages (maximum 10)")
    parser.add_argument("--ats-provider",choices=("greenhouse","lever","ashby"),help="Limit ATS plan or collection to one provider")
    parser.add_argument("--company",help="Limit ATS plan or collection to a configured company/board ID")
    parser.add_argument("--plan-ats",action="store_true",help="Print configured ATS board plan without requests")
    parser.add_argument("--list-companies",action="store_true",help="List company board registry entries without requests")
    parser.add_argument("--ats-fixtures",type=Path,help="Add provider JSON fixtures during offline replay")
    parser.add_argument("--gmail",action="store_true",help="Opt in to read-only Gmail job alert discovery")
    parser.add_argument("--gmail-only",action="store_true",help="Run Gmail discovery without Brave, Himalayas, or ATS")
    parser.add_argument("--plan-gmail",action="store_true",help="Print Gmail collection plan without invoking GWS")
    parser.add_argument("--gmail-fixtures",type=Path,help="Parse local Gmail API JSON fixtures offline")
    parser.add_argument("--max-gmail-messages",type=int)
    parser.add_argument("--max-gmail-requests",type=int)
    parser.add_argument("--gmail-lookback-days",type=int)
    parser.add_argument("--gmail-label")
    parser.add_argument("--gws-executable",help="GWS executable path (default: PATH or GWS_EXECUTABLE)")
    parser.add_argument("--persist",action="store_true",help="Persist this discovery run and vacancy observations to local SQLite")
    parser.add_argument("--db-init",action="store_true",help="Initialize or validate the local SQLite schema without discovery")
    parser.add_argument("--db-status",action="store_true",help="Show local SQLite database statistics without discovery")
    parser.add_argument("--history",action="store_true",help="Show recent persisted discovery runs")
    parser.add_argument("--backfill-classification",action="store_true",help="Backfill missing observation snapshots from verified local run artifacts")
    parser.add_argument("--evidence-db-path",type=Path,help="Original database path recorded in historical discovery reports for backfill verification")
    parser.add_argument("--daily-review",action="store_true",help="Generate a read-only local daily review report from SQLite")
    parser.add_argument("--plan-drive-upload",action="store_true",help="Validate and plan a Drive upload without GWS or network access")
    parser.add_argument("--upload-review",action="store_true",help="Upload one validated daily review pair to Drive; requires --live")
    parser.add_argument("--plan-daily",action="store_true",help="Plan the bounded daily pipeline entirely offline")
    parser.add_argument("--daily",action="store_true",help="Run discovery, persistence, daily review, and optional Drive upload; requires --live")
    parser.add_argument("--skip-upload",action="store_true",help="Skip Drive upload for --daily")
    parser.add_argument("--resume-daily",metavar="RUN_ID",help="Resume a safely recoverable pipeline run; requires --live")
    parser.add_argument("--pipeline-status",nargs="?",const="latest",metavar="RUN_ID",help="Inspect a pipeline manifest without network access")
    parser.add_argument("--daily-config",type=Path,help="Daily pipeline TOML configuration")
    parser.add_argument("--pipeline-state-dir",type=Path,help="Local directory for private pipeline manifests")
    parser.add_argument("--plan-scheduler",action="store_true",help="Validate and describe local scheduler setup without contacting external services")
    parser.add_argument("--scheduler-diagnose",action="store_true",help="Check local session, Secret Service, database, and executable readiness only")
    parser.add_argument("--render-scheduler",action="store_true",help="Render systemd user units to an ignored local directory")
    parser.add_argument("--validate-scheduler-units",action="store_true",help="Run systemd-analyze verify on rendered units")
    parser.add_argument("--install-scheduler",action="store_true",help="Install user units only; does not reload, enable, or start them")
    parser.add_argument("--uninstall-scheduler",action="store_true",help="Remove only unmodified Job Radar managed user units")
    parser.add_argument("--scheduled",action="store_true",help="Run the guarded scheduled pipeline; requires --live and scheduler config")
    parser.add_argument("--scheduler-config",type=Path,help="Ignored local scheduler TOML configuration")
    parser.add_argument("--scheduler-unit-dir",type=Path,help="Unit output, validation, or install directory")
    parser.add_argument("--report-dir",type=Path,help="Existing daily review directory containing review.md and review.json")
    parser.add_argument("--max-drive-requests",type=int,help="Maximum explicit GWS invocations for one Drive upload (1..20)")
    parser.add_argument("--drive-root-folder-id",help="Configured private My Drive Job Radar root folder ID")
    parser.add_argument("--review-window-days",type=int,default=7,help="Daily review lookback window (1..365 days)")
    parser.add_argument("--review-limit",type=int,default=30,help="Maximum actionable entries in daily review (1..1000)")
    parser.add_argument("--include-backlog",action="store_true",help="Include older actionable vacancies in the separate daily-review backlog")
    parser.add_argument("--backlog-limit",type=int,default=15,help="Independent maximum detail entries for an included backlog (1..1000)")
    parser.add_argument("--include-reviewed",action="store_true",help="Include skipped or archived vacancies in daily review")
    parser.add_argument("--history-limit",type=int,default=10,help="Maximum discovery history rows to display (1..1000)")
    parser.add_argument("--db-path",type=Path,help="SQLite database path (default: <repository>/data/job-radar.sqlite3)")
    parser.add_argument("--add-vacancy",action="store_true",help="Add a manual vacancy locally; no URL is fetched")
    parser.add_argument("--edit-vacancy",type=int,metavar="ID",help="Correct or enrich local vacancy metadata")
    parser.add_argument("--vacancies",action="store_true",help="List local vacancies")
    parser.add_argument("--vacancy",type=int,metavar="ID",help="Show local vacancy details and history")
    parser.add_argument("--title",help="Vacancy title (manual add/edit)")
    parser.add_argument("--employer",help="Employer name (manual add/edit)")
    parser.add_argument("--location",help="Vacancy location (manual add/edit)")
    parser.add_argument("--url",help="Original vacancy URL (stored locally after safe normalization; never fetched)")
    parser.add_argument("--description",help="Vacancy description for manual add/edit")
    parser.add_argument("--manual-source",help="Manual provenance label (for example threads or referral)")
    parser.add_argument("--review",nargs=2,metavar=("VACANCY_ID","STATUS"),help="Set personal review status")
    parser.add_argument("--note",nargs="+",help="Review note: TEXT with --review/add-vacancy, or VACANCY_ID TEXT")
    parser.add_argument("--review-status",choices=("unreviewed","interested","shortlisted","skipped","archived"),help="Filter vacancies by personal review status")
    parser.add_argument("--classification",help="Filter by latest automated disposition")
    parser.add_argument("--search",help="Search vacancy title or employer")
    parser.add_argument("--vacancy-source",help="Filter by discovery provenance")
    parser.add_argument("--application-filter",choices=("yes","no"),help="Filter vacancies by application presence")
    parser.add_argument("--apply",type=int,metavar="VACANCY_ID",help="Record a local application; never submits externally")
    parser.add_argument("--application-status",choices=APPLICATION_STATUS_CHOICES,help="Initial application status or application list filter")
    parser.add_argument("--reapply",action="store_true",help="Record a new attempt after previous applications are terminal")
    parser.add_argument("--applications",action="store_true",help="List local applications")
    parser.add_argument("--active",action="store_true",help="Show only non-terminal applications")
    parser.add_argument("--application",type=int,metavar="ID",help="Show local application details and history")
    parser.add_argument("--update-application",nargs="+",metavar="VALUE",help="Update application: ID [STATUS]")
    parser.add_argument("--application-note",nargs=2,metavar=("ID","TEXT"),help="Append a note to an application")
    parser.add_argument("--channel",help="Application channel (for example email or job board)")
    parser.add_argument("--application-url",help="Application reference URL; never fetched")
    parser.add_argument("--submitted-at",help="Actual submission date, YYYY-MM-DD")
    parser.add_argument("--cv-reference",help="Local or document reference only; no file is opened")
    parser.add_argument("--cover-letter-reference",help="Local or document reference only; no file is opened")
    parser.add_argument("--follow-up-date",help="Follow-up date YYYY-MM-DD; use none to clear on update")
    parser.add_argument("--reopen",action="store_true",help="Explicitly reopen a terminal application to an active status")
    parser.add_argument("--correct-status",action="store_true",help="Record an explicit application status correction")
    parser.add_argument("--follow-ups",action="store_true",help="List local follow-up dates")
    parser.add_argument("--due",action="store_true",help="Show overdue and due-today follow-ups")
    parser.add_argument("--include-terminal",action="store_true",help="Include terminal applications in follow-up lists")
    parser.add_argument("--limit",type=int,default=50,help="Bounded local list output (1..1000)")
    args=parser.parse_args(argv)
    scheduler_modes=(args.plan_scheduler,args.scheduler_diagnose,args.render_scheduler,args.validate_scheduler_units,
                     args.install_scheduler,args.uninstall_scheduler,args.scheduled)
    scheduler_requested=any(scheduler_modes) or args.scheduler_config is not None or args.scheduler_unit_dir is not None
    if scheduler_requested:
        if sum(bool(item) for item in scheduler_modes)!=1:
            parser.error("Choose one scheduler operation: plan, diagnose, render, validate, install, uninstall, or scheduled execution")
        scheduler_mode=("plan" if args.plan_scheduler else "diagnose" if args.scheduler_diagnose else
                        "render" if args.render_scheduler else "validate" if args.validate_scheduler_units else
                        "install" if args.install_scheduler else "uninstall" if args.uninstall_scheduler else "scheduled")
        if scheduler_mode=="scheduled" and not args.live:
            parser.error("--scheduled requires explicit --live authorization")
        if scheduler_mode=="scheduled" and args.offline:
            parser.error("--scheduled --live cannot be combined with --offline")
        if scheduler_mode!="scheduled" and args.live:
            parser.error("Scheduler planning, diagnostics, unit management, and validation cannot use --live")
        if (args.dry_run or args.plan or args.replay or args.ats or args.ats_only or args.gmail or args.gmail_only or args.persist
            or args.plan_ats or args.plan_gmail or args.list_companies or args.backfill_classification or args.db_init or args.db_status or args.history
            or args.daily_review or args.plan_drive_upload or args.upload_review or args.plan_daily or args.daily or args.skip_upload
            or args.resume_daily is not None or args.pipeline_status is not None or args.output_dir is not None or args.db_path is not None
            or args.application_status is not None or args.apply is not None or args.applications or args.application is not None
            or args.vacancies or args.vacancy is not None or args.add_vacancy or args.edit_vacancy is not None or args.review is not None
            or args.application_note is not None or args.follow_ups or args.follow_up_date is not None or args.note or args.title is not None
            or args.employer is not None or args.location is not None or args.url is not None or args.description is not None
            or args.source or args.company or args.ats_provider or args.gmail_fixtures or args.ats_fixtures
            or args.max_brave_requests!=8 or args.max_ats_requests!=10 or args.max_gmail_messages is not None
            or args.max_gmail_requests is not None or args.gmail_lookback_days is not None or args.gmail_label is not None
            or args.max_drive_requests is not None or args.drive_root_folder_id is not None or args.gws_executable is not None
            or args.config!=DEFAULT_SOURCE_CONFIG or args.profile!=DEFAULT_PROFILE or args.daily_config is not None
            or args.pipeline_state_dir is not None or args.report_dir is not None or args.review is not None
            or args.reapply or args.reopen or args.correct_status or args.channel is not None or args.application_url is not None
            or args.submitted_at is not None or args.cv_reference is not None or args.cover_letter_reference is not None
            or args.review_status is not None or args.classification is not None or args.search is not None
            or args.vacancy_source is not None or args.application_filter is not None or args.active or args.due
            or args.include_terminal or args.include_backlog or args.include_reviewed or args.limit!=50
            or args.review_window_days!=7 or args.review_limit!=30 or args.backlog_limit!=15 or args.history_limit!=10):
            parser.error("Scheduler operations cannot be combined with standalone discovery, persistence, or vacancy commands")
        if scheduler_mode=="validate" and args.scheduler_unit_dir is None:
            parser.error("--validate-scheduler-units requires --scheduler-unit-dir")
        if scheduler_mode=="uninstall" and args.scheduler_unit_dir is None:
            parser.error("--uninstall-scheduler requires --scheduler-unit-dir so removal is explicit")
        if scheduler_mode not in {"render", "validate", "uninstall"} and args.scheduler_unit_dir is not None:
            parser.error("--scheduler-unit-dir is only valid with render, validate, or uninstall")
        if scheduler_mode=="install" and args.scheduler_unit_dir is not None:
            parser.error("--install-scheduler uses the standard per-user systemd unit directory")
        try:
            import job_radar_scheduler as scheduler
            scheduler_config=args.scheduler_config or scheduler.DEFAULT_CONFIG
            if scheduler_mode=="plan":
                print(json.dumps(scheduler.plan_scheduler(scheduler_config),sort_keys=True))
                return 0
            if scheduler_mode=="diagnose":
                print(json.dumps(scheduler.diagnostics(scheduler_config),sort_keys=True))
                return 0
            if scheduler_mode=="render":
                result=scheduler.render_to_directory(scheduler_config,args.scheduler_unit_dir)
                print(json.dumps(result,sort_keys=True))
                return 0
            if scheduler_mode=="validate":
                result=scheduler.validate_units(args.scheduler_unit_dir)
                print(json.dumps(result,sort_keys=True))
                return 0 if result["valid"] else 1
            if scheduler_mode=="install":
                print(json.dumps(scheduler.install_units(scheduler.load_config(scheduler_config)),sort_keys=True))
                return 0
            if scheduler_mode=="uninstall":
                print(json.dumps(scheduler.uninstall_units(args.scheduler_unit_dir),sort_keys=True))
                return 0
            code,_=scheduler.run_scheduled(scheduler_config)
            return code
        except scheduler.SchedulerError as exc:
            print(f"Scheduler operation error: {exc}")
            return 2
    pipeline_requested=bool(args.plan_daily or args.daily or args.resume_daily is not None or args.pipeline_status is not None)
    if pipeline_requested:
        modes=sum(bool(x) for x in (args.plan_daily,args.daily,args.resume_daily is not None,args.pipeline_status is not None))
        if modes!=1:
            parser.error("Choose exactly one of --plan-daily, --daily, --resume-daily RUN_ID, or --pipeline-status [RUN_ID]")
        mode="plan" if args.plan_daily else "daily" if args.daily else "resume" if args.resume_daily is not None else "status"
        if mode in {"daily","resume"} and not args.live:
            parser.error("--daily and --resume-daily require explicit --live authorization")
        if mode in {"plan","status"} and args.live:
            parser.error("Planning and pipeline status are offline and cannot use --live")
        if args.offline or args.dry_run or args.plan or args.replay or args.ats or args.ats_only or args.gmail or args.gmail_only or args.persist:
            parser.error("Daily pipeline commands cannot be combined with standalone discovery, replay, or persistence flags")
        if args.plan_ats or args.plan_gmail or args.list_companies or args.backfill_classification or args.db_init or args.db_status or args.history:
            parser.error("Daily pipeline commands cannot be combined with standalone plans, listings, or database commands")
        local_selectors=(args.add_vacancy,args.edit_vacancy is not None,args.vacancies,args.vacancy is not None,args.review is not None,
                         bool(args.note),args.apply is not None,args.applications,args.application is not None,args.update_application is not None,
                         args.application_note is not None,args.application_status is not None,args.reapply,args.channel is not None,
                         args.application_url is not None,args.submitted_at is not None,args.cv_reference is not None,
                         args.cover_letter_reference is not None,args.follow_up_date is not None,args.reopen,args.correct_status,
                         args.follow_ups,args.daily_review,args.plan_drive_upload,args.upload_review,
                         args.report_dir is not None,args.review_status is not None,args.classification is not None,args.search is not None,
                         args.vacancy_source is not None,args.application_filter is not None,args.active,args.due,args.include_terminal,
                         args.include_backlog,args.include_reviewed,args.limit!=50,args.review_window_days!=7,args.review_limit!=30,
                         args.backlog_limit!=15)
        if any(local_selectors):
            parser.error("Daily pipeline commands cannot be combined with vacancy tracking or standalone report/upload commands")
        if args.gmail_fixtures or args.ats_fixtures or args.company or args.ats_provider or args.source or args.evidence_db_path:
            parser.error("Daily pipeline uses configured source selection; standalone provider and fixture selectors are incompatible")
        if args.max_brave_requests!=8 or args.max_ats_requests!=10 or args.max_gmail_messages is not None or args.max_gmail_requests is not None or args.gmail_lookback_days is not None or args.gmail_label is not None or args.max_drive_requests is not None:
            parser.error("Daily pipeline budgets come from config/daily.toml and existing source limits")
        if args.config!=DEFAULT_SOURCE_CONFIG or args.profile!=DEFAULT_PROFILE:
            parser.error("Daily pipeline uses the existing source and candidate configuration")
        if mode=="resume" and (args.output_dir is not None or args.skip_upload):
            parser.error("Resume uses the saved report path and original upload policy")
        if mode=="status" and (args.db_path is not None or args.output_dir is not None or args.skip_upload or args.drive_root_folder_id or args.gws_executable or args.daily_config):
            parser.error("--pipeline-status accepts only an optional RUN_ID and --pipeline-state-dir")
        try:
            import job_radar_pipeline as pipeline
            if mode=="plan":
                plan=pipeline.plan_daily(db_path=args.db_path,output_dir=args.output_dir,state_dir=args.pipeline_state_dir,
                    config_path=args.daily_config or pipeline.DEFAULT_CONFIG,skip_upload=args.skip_upload,
                    gws_executable=args.gws_executable,drive_root_folder_id=args.drive_root_folder_id)
                print("Daily pipeline plan (offline): "+json.dumps(plan,sort_keys=True))
                return 0
            if mode=="status":
                pipeline.print_summary(pipeline.pipeline_status(args.pipeline_status,state_dir=args.pipeline_state_dir))
                return 0
            if mode=="daily":
                code,manifest=pipeline.run_daily(db_path=args.db_path,output_dir=args.output_dir,state_dir=args.pipeline_state_dir,
                    config_path=args.daily_config or pipeline.DEFAULT_CONFIG,skip_upload=args.skip_upload,
                    gws_executable=args.gws_executable,drive_root_folder_id=args.drive_root_folder_id)
            else:
                code,manifest=pipeline.resume_daily(args.resume_daily,db_path=args.db_path,state_dir=args.pipeline_state_dir,
                    config_path=args.daily_config or pipeline.DEFAULT_CONFIG,gws_executable=args.gws_executable,
                    drive_root_folder_id=args.drive_root_folder_id)
            pipeline.print_summary(manifest)
            return code
        except pipeline.PipelineError as exc:
            print(f"Daily pipeline preflight/recovery error: {exc}")
            return pipeline.EXIT_INVALID if mode in {"plan","resume","daily"} else pipeline.EXIT_FAILED
    from job_radar_gmail import load_gmail_config
    try:
        gmail_defaults=load_gmail_config()
    except ValueError as exc:
        parser.error(str(exc))
    args.max_gmail_messages = gmail_defaults["max_messages"] if args.max_gmail_messages is None else args.max_gmail_messages
    args.max_gmail_requests = gmail_defaults["max_requests"] if args.max_gmail_requests is None else args.max_gmail_requests
    args.gmail_lookback_days = gmail_defaults["lookback_days"] if args.gmail_lookback_days is None else args.gmail_lookback_days
    args.gmail_label = gmail_defaults["label_name"] if args.gmail_label is None else args.gmail_label
    run_id=None
    persistence_db_path=None
    try:
        db_command=sum(bool(x) for x in (args.db_init,args.db_status,args.history))
        discovery_flags=(args.dry_run,args.plan,args.plan_ats,args.plan_gmail,args.list_companies,args.ats,args.ats_only,args.gmail,args.gmail_only,args.replay is not None,args.gmail_fixtures is not None,args.ats_fixtures is not None)
        local_note_action=bool(args.note and not args.add_vacancy and not args.review and not args.update_application)
        local_actions=(args.add_vacancy,args.edit_vacancy is not None,args.vacancies,args.vacancy is not None,args.review is not None,local_note_action,args.apply is not None,args.applications,args.application is not None,args.update_application is not None,args.application_note is not None,args.follow_ups,args.daily_review)
        local_requested=any(local_actions)
        drive_requested=args.plan_drive_upload or args.upload_review
        if drive_requested:
            if args.plan_drive_upload and args.upload_review:
                raise ValueError("Choose either --plan-drive-upload or --upload-review")
            if args.report_dir is None:
                raise ValueError("Drive planning and upload require --report-dir PATH")
            if args.upload_review and not args.live:
                raise ValueError("Drive upload requires explicit --live authorization")
            if args.plan_drive_upload and args.live:
                raise ValueError("--plan-drive-upload is offline and cannot be combined with --live")
            if args.upload_review and args.offline:
                raise ValueError("--upload-review cannot be combined with --offline")
            incompatible=(args.dry_run,args.plan,args.plan_ats,args.plan_gmail,args.list_companies,args.ats,args.ats_only,args.gmail,args.gmail_only,
              args.replay is not None,args.gmail_fixtures is not None,args.ats_fixtures is not None,args.persist,db_command>0,args.backfill_classification,
              local_requested,args.source is not None,args.company is not None,args.ats_provider is not None,args.output_dir is not None,args.db_path is not None,args.evidence_db_path is not None)
            if any(incompatible):
                raise ValueError("Drive planning/upload cannot be combined with discovery, replay, persistence, database, or vacancy tracking options")
            import job_radar_drive as drive
            try:
                config=drive.load_drive_config()
                root_id=args.drive_root_folder_id or config["root_folder_id"]
                request_limit=config["max_requests"] if args.max_drive_requests is None else args.max_drive_requests
                if args.plan_drive_upload:
                    plan=drive.plan_upload(args.report_dir,root_folder_id=root_id,max_requests=request_limit)
                    print("Drive upload plan (offline): " + json.dumps(plan,sort_keys=True))
                    return 0
                receipt=drive.upload_review(args.report_dir,root_folder_id=root_id,max_requests=request_limit,executable=args.gws_executable,
                  trusted_accounts=config["trusted_accounts"],permitted_roles=config["permitted_roles"])
                print("Drive upload receipt: " + json.dumps(receipt,sort_keys=True))
                return 0 if receipt["status"]=="complete" and receipt["complete_pair_available"] else 1
            except drive.DriveUploadError as exc:
                print(f"Drive upload error: {exc}")
                return 1
        if args.report_dir is not None or args.max_drive_requests is not None or args.drive_root_folder_id is not None:
            raise ValueError("--report-dir, --max-drive-requests, and --drive-root-folder-id require --plan-drive-upload or --upload-review")
        if not args.daily_review and (args.include_backlog or args.backlog_limit!=15):
            raise ValueError("--include-backlog and --backlog-limit require --daily-review")
        if args.evidence_db_path and not args.backfill_classification:
            raise ValueError("--evidence-db-path requires --backfill-classification")
        if args.backfill_classification:
            if args.db_path is None: raise ValueError("Classification backfill requires an explicit isolated --db-path")
            if args.live or args.replay or args.gmail_fixtures or args.ats_fixtures or args.gmail or args.gmail_only or args.ats or args.ats_only or args.plan or args.plan_ats or args.plan_gmail or args.list_companies or args.persist or args.daily_review or local_requested or db_command or args.source or args.output_dir:
                raise ValueError("--backfill-classification is local-only and cannot be combined with discovery, report, tracking, or database commands")
            import job_radar_db as db
            try:
                result=db.backfill_classification(args.db_path,evidence_db_path=args.evidence_db_path or args.db_path,dry_run=args.dry_run)
                print("Classification backfill " + ("dry-run" if args.dry_run else "complete") + ": " + json.dumps({key:value for key,value in result.items() if key!="database_path"},sort_keys=True))
                return 0
            except db.DatabaseError as exc:
                print(f"Classification backfill error: {exc}")
                return 1
        if args.live and args.offline: raise ValueError("--live and --offline cannot be combined")
        if not args.history and args.history_limit!=10: raise ValueError("--history-limit can only be used with --history")
        if args.live and args.replay: raise ValueError("--live and --replay cannot be combined")
        if args.live and (args.gmail_fixtures or args.ats_fixtures): raise ValueError("Fixture inputs are offline only")
        if (args.gmail_fixtures or args.ats_fixtures) and not args.replay:
            raise ValueError("Fixture inputs require --replay INPUT_DIR; they never authorize live collection")
        if args.replay:
            if not args.replay.is_dir(): raise ValueError("Replay input path must be an existing directory")
            missing=[name for name in ("brave.json","himalayas.json") if not (args.replay/name).is_file()]
            if missing: raise ValueError("Replay input is missing " + ", ".join(missing))
            if args.gmail_fixtures and not args.gmail_fixtures.is_dir(): raise ValueError("--gmail-fixtures must point to an existing directory")
            if args.ats_fixtures and not args.ats_fixtures.is_dir(): raise ValueError("--ats-fixtures must point to an existing directory")
        if args.daily_review:
            if args.live or args.persist or args.replay or args.gmail_fixtures or args.ats_fixtures or args.gmail or args.gmail_only or args.ats or args.ats_only or args.plan or args.plan_ats or args.plan_gmail or args.list_companies or args.dry_run or args.source or db_command:
                raise ValueError("--daily-review is local-only and cannot be combined with discovery, replay, database commands, or persistence")
            if args.limit != 50 or args.review_status or args.classification or args.search or args.vacancy_source or args.application_filter:
                raise ValueError("Vacancy list filters do not apply to --daily-review; use --review-window-days and --review-limit")
            import job_radar_review as review
            import job_radar_db as db
            try:
                path=args.db_path or db.DEFAULT_DB_PATH
                timezone_name=load_profile(args.profile).get("candidate_timezone","Asia/Makassar")
                summary=review.build_report(path,window_days=args.review_window_days,limit=args.review_limit,include_reviewed=args.include_reviewed,
                  include_backlog=args.include_backlog,backlog_limit=args.backlog_limit,timezone_name=timezone_name)
                out=_resolve_output_dir(args.output_dir, kind="daily-review", explicit=args.output_dir is not None)
                out.mkdir(parents=True,exist_ok=True)
                (out/"review.json").write_text(json.dumps(summary,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
                (out/"review.md").write_text(review.render_markdown(summary),encoding="utf-8")
                print(f"Daily review written: {out/'review.md'} and {out/'review.json'}")
                print(f"Baseline: {summary['baseline_classification_counts']}; actionable {summary['eligible_actionable_records']}, shown {summary['shown_records']}, omitted {summary['omitted_actionable_records']}; backlog {summary['backlog_summary']['total_eligible']} eligible")
                return 0
            except (db.DatabaseError,ValueError,OSError) as exc:
                print(f"Daily review error: {exc}")
                return 1
        if local_requested:
            if args.live or args.persist or db_command or args.replay or args.gmail_fixtures or args.ats_fixtures or args.gmail or args.gmail_only or args.ats or args.ats_only or args.plan or args.plan_ats or args.plan_gmail or args.list_companies or args.dry_run or args.source:
                raise ValueError("Local tracking commands cannot be combined with discovery, replay, planning, --persist, or --live options")
            if sum(bool(value) for value in local_actions)!=1: raise ValueError("Choose exactly one local tracking command per invocation")
            metadata=(args.channel,args.application_url,args.submitted_at,args.cv_reference,args.cover_letter_reference,args.follow_up_date)
            vacancy_fields=(args.title,args.employer,args.location,args.url,args.description,args.manual_source)
            if any(value is not None for value in vacancy_fields) and not (args.add_vacancy or args.edit_vacancy is not None): raise ValueError("Vacancy fields require --add-vacancy or --edit-vacancy ID")
            if any(value is not None for value in metadata) and not (args.apply is not None or args.update_application): raise ValueError("Application metadata requires --apply or --update-application")
            if args.application_status and not (args.apply is not None or args.applications): raise ValueError("--application-status requires --apply or --applications")
            if args.reapply and args.apply is None: raise ValueError("--reapply requires --apply")
            if (args.reopen or args.correct_status) and not args.update_application: raise ValueError("--reopen/--correct-status require --update-application")
            if (args.due or args.include_terminal) and not args.follow_ups: raise ValueError("--due and --include-terminal require --follow-ups")
            if args.active and not args.applications: raise ValueError("--active requires --applications")
            if any((args.review_status,args.classification,args.search,args.vacancy_source,args.application_filter)) and not args.vacancies: raise ValueError("Vacancy filters require --vacancies")
            if args.limit!=50 and not (args.vacancies or args.applications or args.follow_ups): raise ValueError("--limit requires a local list command")
            import job_radar_db as db
            try: return _local_tracking_command(args,db)
            except (db.DatabaseError,ValueError) as exc:
                print(f"Local tracking error: {exc}")
                return 1
        if args.live and (args.dry_run or args.plan or args.plan_ats or args.plan_gmail or args.list_companies):
            raise ValueError("--live cannot be combined with planning, listing, or dry-run commands")
        safe_mode = bool(args.replay or args.dry_run or args.plan or args.plan_ats or args.plan_gmail or args.list_companies or db_command)
        if args.offline and (args.gmail or args.gmail_only or args.ats or args.ats_only):
            raise ValueError("Offline mode cannot select live Gmail, ATS, or discovery collection; use --replay for fixtures")
        if not args.live and not args.offline and not (args.replay or args.dry_run or args.plan or args.plan_ats or args.plan_gmail or args.list_companies or db_command):
            if not any((args.ats,args.ats_only,args.gmail,args.gmail_only,args.gmail_fixtures,args.ats_fixtures,args.persist,args.db_path,args.source)):
                parser.print_help()
                print("\nLive source collection requires explicit --live authorization. Use --offline --replay INPUT_DIR for saved data.")
                return 0
            raise ValueError("Live source collection requires --live; offline fixtures require --replay INPUT_DIR")
        if not args.live and not args.offline and not safe_mode and any((args.ats,args.ats_only,args.gmail,args.gmail_only,args.gmail_fixtures,args.ats_fixtures)):
            raise ValueError("Source collection requires --live; fixtures require --offline --replay INPUT_DIR")
        if args.offline and not (args.replay or args.dry_run or args.plan or args.plan_ats or args.plan_gmail or args.list_companies or db_command):
            raise ValueError("--offline requires --replay, planning, listing, or --dry-run")
        if args.replay and not (args.offline or not args.live):
            raise ValueError("Replay mode is offline and cannot be authorized with --live")
        if db_command>1: raise ValueError("Choose only one database-only command: --db-init, --db-status, or --history")
        if args.db_path and not (db_command or args.persist): raise ValueError("--db-path requires --persist, --db-init, --db-status, or --history")
        if db_command:
            if args.live or args.persist or any(discovery_flags): raise ValueError("Database-only commands cannot be combined with discovery or --live/--persist options")
            import job_radar_db as db
            path=args.db_path or db.DEFAULT_DB_PATH
            if args.db_init:
                resolved=db.initialize(path)
                print(f"Database initialized or validated: {resolved} (schema {db.SCHEMA_VERSION})")
            elif args.db_status:
                _print_database_status(db.status(path))
            else:
                db.schema_version(path)
                print(f"Database: {Path(path).expanduser().resolve()}")
                _print_history(db.history(path,args.history_limit))
            return 0
        if args.persist and (args.dry_run or args.plan or args.plan_ats or args.plan_gmail or args.list_companies):
            raise ValueError("--persist cannot be combined with planning, listing, or dry-run commands")
        if args.replay and args.persist:
            import job_radar_db as db
            if args.db_path is None: raise ValueError("Replay persistence requires an explicit isolated --db-path")
            persistence_db_path=Path(args.db_path).expanduser().resolve()
            if persistence_db_path==db.DEFAULT_DB_PATH.resolve(): raise ValueError("Replay persistence cannot target the default production database")
        elif args.persist:
            import job_radar_db as db
            persistence_db_path=(args.db_path or db.DEFAULT_DB_PATH).expanduser().resolve()
        sources=load_sources(args.config);profile=load_profile(args.profile)
        from job_radar_ats import load_companies, plan_ats
        companies=load_companies(ROOT/"config"/"companies.toml")
        if not 0 <= args.max_ats_requests <= 10: raise ValueError("--max-ats-requests must be between 0 and 10")
        if not 0 <= args.max_gmail_requests <= 40 or not 0 <= args.max_gmail_messages <= 30 or args.gmail_lookback_days<0: raise ValueError("Gmail limits must be: requests 0..40, messages 0..30, lookback >=0")
        plan=plan_search(sources,profile,args.max_brave_requests,args.source)
        ats_plan=plan_ats(companies,args.max_ats_requests,args.ats_provider,args.company)
        if args.list_companies:
            for c in companies: print(f"{c['id']} [{c['ats_provider']}; {'enabled' if c['enabled'] else 'disabled'}; {c['verification_status']}]: {c['name']} / board={c['board_identifier'] or 'unverified'}")
            return 0
        if args.plan_gmail:
            print(f"Gmail label: {args.gmail_label}; lookback: {args.gmail_lookback_days} days; messages: {args.max_gmail_messages}; explicit API invocation budget: {args.max_gmail_requests}")
            print("Read-only operations: gmail users labels list; gmail users messages list; gmail users messages get. No external URL fetching.")
            return 0
        if args.plan_ats:
            print(f"Company registry: {(ROOT/'config'/'companies.toml').resolve()}")
            print(f"ATS request budget: {args.max_ats_requests} (hard maximum 10)")
            if args.ats_provider=="ashby": print("Ashby discovery is blocked: its official integration guidance does not support tools aggregating Job Postings API postings.")
            if not ats_plan: print("No enabled verified boards match the selection.")
            for p in ats_plan: print(f"{p['provider']} [{p['company']['id']}]: {p['company']['name']} board={p['company']['board_identifier']}")
            return 0
        if args.plan:
            print(f"Sources config: {args.config.resolve()}")
            print(f"Candidate profile: {args.profile.resolve()}")
            if args.profile.resolve()==DEFAULT_PROFILE.resolve() and LOCAL_PROFILE.exists(): print(f"Private candidate override: {LOCAL_PROFILE.resolve()}")
            if args.source == "himalayas":
                for q in ("Software Engineer", "Backend Developer", "Full Stack Developer"):
                    print(f"himalayas [q={q}; country=Indonesia; seniority=Entry-level,Junior,Mid-level; employment_type=Full Time,Contractor]")
            for p in plan: print(f"{p['source_id'] or 'general'} [{p['query_type']}]: {p['query']}")
            return 0
        if args.ats_provider=="ashby" and (args.ats or args.ats_only) and not args.dry_run:
            from job_radar_ats import ASHBY_AGGREGATION_RESTRICTION
            raise ValueError(ASHBY_AGGREGATION_RESTRICTION)
        start=time.monotonic();discovered=datetime.now(timezone.utc).isoformat();gmail_meta=None
        args.output_dir=_resolve_output_dir(args.output_dir,kind="discovery",explicit=args.output_dir is not None)
        mode="offline replay" if args.replay else "dry run" if args.dry_run else "live"
        # Every collection branch reports the same optional-source shape, even when a source is skipped.
        ats_meta={"enabled":False,"requests":0,"budget":args.max_ats_requests,"plan":ats_plan,"statuses":{}}
        if args.persist:
            import job_radar_db as db
            run_id=db.begin_run(persistence_db_path,mode=mode,started_at=discovered,output_directory=args.output_dir)
        if args.replay:
            raw=_flatten_raw(args.replay,args.ats_fixtures,args.gmail_fixtures);raw["companies"]={c["id"]:c for c in companies};errors=[];requests={"brave":0,"himalayas":0};mode="offline replay"
            if raw.get("gmail") or args.gmail_fixtures:
                counts=Counter(j.get("originating_platform","unknown") for j in raw["gmail"])
                gm=raw.get("_gmail_replay_metrics",{})
                gmail_meta={"request_budget":0,"api_invocations":0,"messages_listed":gm.get("messages_listed") if args.gmail_fixtures else None,"messages_retrieved":gm.get("messages_retrieved") if args.gmail_fixtures else None,"messages_parsed":gm.get("messages_parsed") if args.gmail_fixtures else None,"ignored":gm.get("ignored") if args.gmail_fixtures else None,"candidate_cards_detected":gm.get("candidate_cards_detected"),"genuine_vacancies_extracted":len(raw["gmail"]),"non_vacancy_elements_rejected":gm.get("non_vacancy_elements_rejected"),"unsupported":gm.get("unsupported") if args.gmail_fixtures else None,"parsing_failures":gm.get("parsing_failures") if args.gmail_fixtures else None,"unresolved_url_reasons":gm.get("unresolved_url_reasons",{}),"stable_urls_recovered":sum(bool(j.get("original_job_url")) for j in raw["gmail"]),"unresolved_links":sum(not j.get("original_job_url") for j in raw["gmail"]),"employer_complete":sum(j.get("company_validated") is True for j in raw["gmail"]),"location_complete":sum(j.get("location_validated") is True for j in raw["gmail"]),"by_platform":dict(counts),"errors":[]}
            queried=Counter()
            for entry in raw["brave"]:
                queried[entry.get("query_source_id",entry.get("source_id")) or "general"]+=1
            queried["himalayas"]+=len(raw["himalayas"])
            ats_meta={"enabled":False,"requests":0,"budget":args.max_ats_requests,"plan":[],"statuses":{}}
        else:
            load_dotenv();api_key=os.getenv("BRAVE_API_KEY")
            with httpx.Client(timeout=15.0,follow_redirects=False) as client:
                if args.gmail_only and not args.dry_run:
                    raw={"brave":[],"himalayas":[],"ats":{"greenhouse":[],"lever":[],"ashby":[]},"companies":{c["id"]:c for c in companies}}
                    errors=[];requests={"brave":0,"himalayas":0}
                elif (args.ats or args.ats_only) and not args.dry_run:
                    raw,errors,requests,ats_requests,ats_statuses,actual_ats_plan=collect_with_ats(client,api_key,companies,enable_ats=True,max_ats_requests=args.max_ats_requests,include_existing=not args.ats_only,provider=args.ats_provider,company=args.company,planned=ats_plan,sources=sources,profile=profile,max_brave_requests=args.max_brave_requests,source=args.source)
                    requests["ats"]=ats_requests
                    ats_meta={"enabled":True,"requests":ats_requests,"budget":args.max_ats_requests,"plan":actual_ats_plan,"statuses":ats_statuses}
                else:
                    raw,errors,requests=collect(client,api_key,args.dry_run,sources,profile,args.max_brave_requests,args.source)
                    ats_meta={"enabled":False,"requests":0,"budget":args.max_ats_requests,"plan":ats_plan,"statuses":{}}
            if not args.replay and args.gmail and not args.dry_run or args.gmail_only and not args.dry_run:
                from job_radar_gmail import collect_gmail
                graw,gmetrics=collect_gmail(executable=args.gws_executable,label_name=args.gmail_label,lookback_days=args.gmail_lookback_days,max_messages=args.max_gmail_messages,request_budget=args.max_gmail_requests)
                raw["gmail"]=graw
                gmetrics["by_platform"]=dict(Counter(j.get("originating_platform","unknown") for j in graw))
                gmetrics["unresolved_links"]=sum(not j.get("original_job_url") for j in graw)
                gmail_meta=gmetrics
                errors.extend(f"Gmail: {e}" for e in gmetrics["errors"])
                requests["gmail"]=gmetrics["api_invocations"]
            elif not raw.get("gmail"): raw["gmail"]=[]
            queried=Counter()
            for p in (plan[:requests["brave"]] if api_key and not args.dry_run else []):
                queried[p["source_id"] or "general"]+=1
            if requests["himalayas"]:
                queried["himalayas"]+=requests["himalayas"]
        jobs,totals=process(raw,discovered,sources,profile)
        if gmail_meta:
            gmail_jobs=[j for j in jobs if any(str(s).startswith("gmail:") for s in j.get("source_ids",[]))]
            gmail_meta["duplicate_vacancies"]=max(0,len(raw.get("gmail",[]))-len(gmail_jobs))
            gmail_meta["relevant_vacancies"]=sum(bool(j.get("relevant_vacancy")) for j in gmail_jobs)
            gmail_meta["relevant_verification_unresolved"]=sum(bool(j.get("relevant_vacancy")) and j.get("recommendation_category")=="Requires verification" and not j.get("original_job_url") for j in gmail_jobs)
        if args.replay:
            ats_meta={"enabled":False,"requests":0,"budget":args.max_ats_requests,"plan":[],"statuses":{}}
        persistence=None
        text=report(jobs,totals,errors,requests,time.monotonic()-start,mode,None,sources,queried,ats_meta,gmail_meta,persistence)
        write_outputs(args.output_dir,raw,jobs,text)
        if args.persist:
            import job_radar_db as db
            try:
                result=db.persist_run(persistence_db_path,run_id,jobs,completed_at=datetime.now(timezone.utc).isoformat(),mode=mode,
                                      metrics={"requests":{key:requests.get(key,0) for key in ("brave","himalayas","ats","gmail")},"request_budgets":{"brave":args.max_brave_requests,"ats":args.max_ats_requests,"gmail":gmail_meta.get("request_budget") if gmail_meta else 0},"duration_seconds":round(time.monotonic()-start,2),"raw_counts":totals,"source_metrics":{"ats":{"enabled":bool(ats_meta.get("enabled")),"statuses":ats_meta.get("statuses",{})},
                                      "gmail":{key:gmail_meta.get(key) for key in ("request_budget","api_invocations","messages_listed","messages_retrieved","messages_parsed","unsupported","parsing_failures")} if gmail_meta else {}}},
                                      errors=errors,output_directory=args.output_dir)
            except db.DatabaseError as exc:
                failed_metrics={"requests":{key:requests.get(key,0) for key in ("brave","himalayas","ats","gmail")},"raw_counts":totals}
                try: db.finish_failed_run(persistence_db_path,run_id,completed_at=datetime.now(timezone.utc).isoformat(),error=str(exc),metrics=failed_metrics,errors=errors)
                except db.DatabaseError: pass
                errors.append(f"Persistence: {exc}")
                persistence={"database_path":str(persistence_db_path),"run_id":run_id,"status":"failed","error":str(exc)}
                text=report(jobs,totals,errors,requests,time.monotonic()-start,mode,None,sources,queried,ats_meta,gmail_meta,persistence)
                write_outputs(args.output_dir,raw,jobs,text)
                print(f"Persistence failed: {exc}")
                return 1
            persistence=result
            for outcome in result["outcomes"]:
                if outcome.get("duplicate"): continue
                index=outcome["index"]
                if 0<=index<len(jobs):
                    jobs[index]["persistent_vacancy_id"]=outcome["vacancy_id"]
                    jobs[index]["discovery_status"]=outcome["change_type"]
                    personal=db.personal_state(persistence_db_path,outcome["vacancy_id"])
                    jobs[index]["personal_review_status"]=personal["review_status"]
                    jobs[index]["application_id"]=personal["application_id"]
                    jobs[index]["application_status"]=personal["application_status"]
            text=report(jobs,totals,errors,requests,time.monotonic()-start,mode,None,sources,queried,ats_meta,gmail_meta,persistence)
            write_outputs(args.output_dir,raw,jobs,text)
        print(f"Processed {len(jobs)} unique results; requests: Brave {requests['brave']}, Himalayas {requests['himalayas']}, ATS {requests.get('ats',0)}, Gmail {requests.get('gmail',0)}; errors: {len(errors)}. See {args.output_dir/'report.md'}")
        return 1 if errors else 0
    except KeyboardInterrupt:
        if run_id is not None and persistence_db_path is not None:
            import job_radar_db as db
            try: db.finish_failed_run(persistence_db_path,run_id,completed_at=datetime.now(timezone.utc).isoformat(),error="interrupted by user",status="interrupted")
            except db.DatabaseError: pass
        print("Interrupted; any persisted run remains marked interrupted or running.")
        return 130
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        if run_id is not None and persistence_db_path is not None:
            import job_radar_db as db
            try: db.finish_failed_run(persistence_db_path,run_id,completed_at=datetime.now(timezone.utc).isoformat(),error=str(exc),metrics={"requests":{key:requests.get(key,0) for key in ("brave","himalayas","ats","gmail")}} if "requests" in locals() else {},errors=errors if "errors" in locals() else [])
            except db.DatabaseError: pass
        parser.error(str(exc))
    except Exception as exc:
        import job_radar_db as db
        if run_id is not None and persistence_db_path is not None and not isinstance(exc,db.DatabaseError):
            try: db.finish_failed_run(persistence_db_path,run_id,completed_at=datetime.now(timezone.utc).isoformat(),error=f"Unhandled discovery failure ({type(exc).__name__})",metrics={"requests":{key:requests.get(key,0) for key in ("brave","himalayas","ats","gmail")}} if "requests" in locals() else {},errors=errors if "errors" in locals() else [])
            except db.DatabaseError: pass
        if isinstance(exc,db.DatabaseError):
            if run_id is not None and persistence_db_path is not None:
                try: db.finish_failed_run(persistence_db_path,run_id,completed_at=datetime.now(timezone.utc).isoformat(),error=str(exc))
                except db.DatabaseError: pass
            print(f"Persistence error: {exc}")
            return 1
        raise


if __name__ == "__main__": raise SystemExit(main())
