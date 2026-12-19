"""Public ATS board adapters. Ashby aggregation is intentionally blocked by provider terms."""
from __future__ import annotations

import html
import json
import re
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import httpx

PROVIDERS = {"greenhouse", "lever", "ashby"}
MAX_ATS_REQUESTS = 10
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
ASHBY_AGGREGATION_RESTRICTION = "Ashby does not support tools that aggregate postings from its Job Postings API; requests are disabled for this discovery use."


def load_companies(path):
    import tomllib
    try:
        with Path(path).open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Cannot read company registry {path}: {exc}") from exc
    companies = data.get("companies")
    if not isinstance(companies, list):
        raise ValueError("companies.toml must define [[companies]] entries")
    ids = set()
    for company in companies:
        required = ("id", "company_id", "name", "website_url", "careers_page_url", "ats_provider", "board_identifier", "priority", "enabled", "verification_status", "verification_evidence", "verification_date")
        if any(key not in company for key in required):
            raise ValueError("Each company board needs all registry fields")
        if company["id"] in ids:
            raise ValueError(f"Duplicate company board id: {company['id']}")
        ids.add(company["id"])
        if company["ats_provider"] not in PROVIDERS:
            raise ValueError(f"Unsupported ATS provider for {company['id']}")
        if not all(isinstance(company[k], str) and company[k].strip() for k in ("id", "company_id", "name")):
            raise ValueError("Company board id, company_id, and name must be non-empty strings")
        if not isinstance(company.get("geographic_focus"), list) or not company["geographic_focus"]:
            raise ValueError(f"geographic_focus must be a non-empty array for {company['id']}")
        if not isinstance(company["enabled"], bool) or not isinstance(company["priority"], int):
            raise ValueError(f"Invalid enabled/priority value for {company['id']}")
        if not isinstance(company["board_identifier"], str):
            raise ValueError(f"board_identifier must be a string for {company['id']}")
        if company["board_identifier"] and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", company["board_identifier"]):
            raise ValueError(f"Invalid public board identifier for {company['id']}")
        if company["enabled"] and (not company["board_identifier"] or company["verification_status"] != "verified" or not company["verification_evidence"]):
            raise ValueError(f"Enabled board {company['id']} needs a verified identifier and evidence")
        if company["ats_provider"] == "ashby" and company["enabled"]:
            raise ValueError("Ashby aggregation is not supported by its official public API terms")
        if company["verification_status"] == "verified" and not company["verification_evidence"]:
            raise ValueError(f"Verified board {company['id']} needs verification evidence")
        for url_key in ("website_url", "careers_page_url"):
            if not isinstance(company[url_key], str) or not company[url_key].startswith("https://"):
                raise ValueError(f"{url_key} must be an HTTPS URL for {company['id']}")
        if not isinstance(company["verification_evidence"], list):
            raise ValueError(f"verification_evidence must be an array for {company['id']}")
        if not isinstance(company["verification_date"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", company["verification_date"]):
            raise ValueError(f"verification_date must be YYYY-MM-DD for {company['id']}")
    return sorted(companies, key=lambda item: (item["priority"], item["id"]))


def plan_ats(companies, max_requests=MAX_ATS_REQUESTS, provider=None, company=None, day=None):
    if not isinstance(max_requests, int) or not 0 <= max_requests <= MAX_ATS_REQUESTS:
        raise ValueError(f"max_ats_requests must be between 0 and {MAX_ATS_REQUESTS}")
    if provider and provider not in PROVIDERS:
        raise ValueError(f"Unknown ATS provider: {provider}")
    enabled = [c for c in companies if c["enabled"] and (not provider or c["ats_provider"] == provider)
               and (not company or company in (c["id"], c["company_id"]))]
    if company and not any(company in (c["id"], c["company_id"]) for c in companies):
        raise ValueError(f"Unknown company or board: {company}")
    if max_requests == 0:
        return []
    if day is None:
        day=datetime.now(timezone.utc).date().toordinal()
    if enabled and len(enabled) > max_requests:
        # Deterministic weighted calendar: ranks receive decreasing frequency,
        # while each board still has at least one slot in the repeating cycle.
        ranked=sorted(enabled,key=lambda item:(item["priority"],item["id"]))
        count=len(ranked)
        priorities=sorted({entry["priority"] for entry in ranked})
        weights={priority:max(1,(count + priorities.index(priority)) // (priorities.index(priority)+1)) for priority in priorities}
        schedule=[]
        for layer in range(max(weights.values())):
            schedule.extend(entry for entry in ranked if weights[entry["priority"]] > layer)
        offset=(day * max_requests) % len(schedule)
        ordered=[]; seen=set()
        for step in range(len(schedule)):
            entry=schedule[(offset+step)%len(schedule)]
            if entry["id"] not in seen:
                ordered.append(entry); seen.add(entry["id"])
                if len(ordered)==max_requests: break
        enabled=ordered
    elif enabled:
        offset = day % len(enabled)
        enabled = enabled[offset:] + enabled[:offset]
    # One request per board on the first page; Lever pagination consumes the same budget in collect_ats.
    return [{"company": c, "provider": c["ats_provider"], "page": 0} for c in enabled[:max_requests]]


def request_spec(provider, board_identifier, page=0, page_size=100):
    token = quote(board_identifier, safe="")
    if provider == "greenhouse":
        return f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs", {"content": "true"}
    if provider == "lever":
        return f"https://api.lever.co/v0/postings/{token}", {"mode": "json", "skip": page * page_size, "limit": page_size}
    if provider == "ashby":
        return f"https://api.ashbyhq.com/posting-api/job-board/{token}", {}
    raise ValueError(f"Unknown ATS provider: {provider}")


def _text(value):
    if not isinstance(value, str):
        return None
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]*>", " ", value))).strip() or None


def _lever_description(item):
    """Combine distinct Lever description sections while avoiding HTML/plain duplicates."""
    sections = []
    for label, key in (("Overview", "descriptionPlain"), ("Role description", "descriptionBodyPlain"),
                       ("Opening", "openingPlain"), ("Responsibilities and qualifications", None),
                       ("Additional information", "additionalPlain")):
        if key:
            value = _text(item.get(key))
        else:
            parts = []
            for entry in item.get("lists") or []:
                if isinstance(entry, dict):
                    heading = _text(entry.get("text"))
                    content = _text(entry.get("content"))
                    if heading or content: parts.append(" — ".join(x for x in (heading, content) if x))
            value = "\n".join(parts) or None
        if value and all(value not in prior and prior not in value for _, prior in sections):
            sections.append((label, value))
    return "\n\n".join(f"{label}:\n{value}" for label, value in sections) or _text(item.get("description"))


def normalize(provider, item, company, collected_at):
    if not isinstance(item, dict):
        raise ValueError("Vacancy must be a JSON object")
    common = {"provider": provider, "company_id": company["company_id"], "company": company["name"],
              "department": None, "team": None, "employment_type": None, "work_arrangement": None,
              "country_restrictions": None, "posting_date": None, "updated_at": None,
              "application_url": None, "vacancy_id": item.get("id"), "discovery_timestamp": collected_at,
              "source": [provider], "source_ids": [provider], "company_board_id": company.get("id"),
              "timestamp_semantics": "posting and update dates undocumented; kept unknown" if provider == "lever" else None,
              "vacancy_status": "individual vacancy", "vacancy_evidence": [f"published vacancy returned by {provider} public board API"],
              "raw_provider_fields": {}}
    if provider == "greenhouse":
        loc = (item.get("location") or {}).get("name") if isinstance(item.get("location"), dict) else None
        offices = item.get("offices") or []
        locations = [x.get("location") for x in offices if isinstance(x, dict) and x.get("location")]
        common.update({"title": _text(item.get("title")), "description": _text(item.get("content")),
                       "location": loc or ", ".join(locations) or None, "original_job_url": item.get("absolute_url"),
                       "posting_date": item.get("first_published"), "updated_at": item.get("updated_at"),
                       "department": ", ".join(x.get("name", "") for x in item.get("departments", []) if isinstance(x, dict)) or None,
                       "vacancy_id": item.get("id") or item.get("requisition_id") or item.get("internal_job_id"),
                       "timestamp_semantics": "first_published is posting date; updated_at is provider update timestamp",
                       "raw_provider_fields": {"first_published": item.get("first_published"), "updated_at": item.get("updated_at"), "metadata": item.get("metadata")}})
    elif provider == "lever":
        cats = item.get("categories") or {}
        locations = cats.get("allLocations") or ([cats.get("location")] if cats.get("location") else [])
        common.update({"title": _text(item.get("text")), "description": _lever_description(item),
                       "location": ", ".join(locations) or None, "original_job_url": item.get("hostedUrl"),
                       "application_url": item.get("applyUrl"), "employment_type": cats.get("commitment"),
                       "work_arrangement": item.get("workplaceType"),
                       "department": cats.get("department"), "team": cats.get("team"),
                       "structured_location_country": item.get("country"),
                       "raw_provider_fields": {"country": item.get("country"), "workplaceType": item.get("workplaceType"),
                           "description_section_fields": [key for key in ("descriptionPlain", "descriptionBodyPlain", "openingPlain", "lists", "additionalPlain") if item.get(key)]},
                       "description_completeness": "complete" if item.get("descriptionBodyPlain") and (item.get("lists") or item.get("additionalPlain")) else "partial" if any(item.get(key) for key in ("descriptionPlain", "descriptionBodyPlain", "openingPlain", "lists", "additionalPlain")) else "missing"})
    elif provider == "ashby":
        locations = [item.get("location")] + [x.get("location") for x in item.get("secondaryLocations", []) if isinstance(x, dict)]
        common.update({"title": _text(item.get("title")), "description": _text(item.get("descriptionPlain") or item.get("descriptionHtml")),
                       "location": ", ".join(x for x in locations if x) or None, "original_job_url": item.get("jobUrl"),
                       "application_url": item.get("applyUrl"), "employment_type": item.get("employmentType"),
                       "work_arrangement": item.get("workplaceType") or ("remote" if item.get("isRemote") else None),
                       "department": item.get("department"), "team": item.get("team"),
                       "updated_at": item.get("publishedAt"),
                       "timestamp_semantics": "publishedAt means last published; it is not labeled a posting date",
                       "raw_provider_fields": {"publishedAt_semantics": "last published", "publishedAt": item.get("publishedAt"), "isRemote": item.get("isRemote")}})
    else:
        raise ValueError(f"Unknown ATS provider: {provider}")
    if provider != "lever":
        common["description_completeness"] = "complete" if common["description"] else "missing"
    common["indonesia_eligibility"] = "unknown location" if not common["location"] else "remote with unknown eligibility" if str(common["work_arrangement"] or "").lower() == "remote" else "unknown location"
    return common


def response_items(provider, data):
    if provider == "lever":
        if not isinstance(data, list) or any(not isinstance(x, dict) for x in data):
            raise ValueError("Lever response must be an array of postings")
        return data
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list) or any(not isinstance(x, dict) for x in data["jobs"]):
        raise ValueError(f"{provider} response must contain a jobs array")
    items=data["jobs"]
    return [item for item in items if provider != "ashby" or item.get("isListed") is not False]


def collect_ats(client, companies, max_requests=MAX_ATS_REQUESTS, provider=None, company=None, day=None, planned=None):
    # CLI inspection and collection can pass the same precomputed plan, preventing drift.
    plan = plan_ats(companies, max_requests, provider, company, day) if planned is None else planned
    raw = {p: [] for p in PROVIDERS}
    errors, statuses, requests = [], {}, 0
    pages=deque((entry["company"], entry["provider"], 0) for entry in plan if entry["provider"] != "ashby")
    for entry in plan:
        if entry["provider"] == "ashby":
            statuses[entry["company"]["id"]] = "provider_restriction"
            errors.append(f"{entry['company']['id']}: {ASHBY_AGGREGATION_RESTRICTION}")
    board_has_results = set()
    while pages and requests < max_requests:
        board, p, page = pages.popleft()
        board_id=board["id"]
        url, params = request_spec(p, board["board_identifier"], page)
        requests += 1
        try:
            with client.stream("GET", url, params=params) as res:
                if res.status_code == 429:
                    statuses[board_id] = "rate_limited"
                    retry_after = res.headers.get("Retry-After")
                    errors.append(f"{board_id}: HTTP 429 rate limited; Retry-After={retry_after or 'unspecified'}; not retried")
                    continue
                if res.status_code in (400, 404):
                    statuses[board_id] = "invalid_or_unavailable_board"
                    errors.append(f"{board_id}: HTTP {res.status_code} invalid or unavailable board")
                    continue
                if res.status_code >= 500:
                    statuses[board_id] = "temporary_server_failure"
                    errors.append(f"{board_id}: HTTP {res.status_code} temporary server failure")
                    continue
                res.raise_for_status()
                body=bytearray()
                for chunk in res.iter_bytes():
                    body.extend(chunk)
                    if len(body)>MAX_RESPONSE_BYTES:
                        raise ValueError("response exceeds configured size limit")
                data=json.loads(body); items=response_items(p,data)
            raw[p].append({"company_board_id": board_id, "company_id": board["company_id"], "company_name": board["name"], "response": data})
            if items: board_has_results.add(board_id)
            statuses[board_id] = "queried_with_results" if board_id in board_has_results else "queried_zero_vacancies"
            if p == "lever" and len(items) == 100:
                pages.append((board,p,page+1))
        except httpx.TimeoutException:
            statuses[board_id] = "network_timeout"; errors.append(f"{board_id}: network timeout")
        except httpx.RequestError as exc:
            statuses[board_id] = "network_error"; errors.append(f"{board_id}: {type(exc).__name__}")
        except (ValueError, httpx.HTTPStatusError) as exc:
            statuses[board_id] = "malformed_response" if isinstance(exc, ValueError) else "http_error"
            errors.append(f"{board_id}: {type(exc).__name__}: {str(exc)[:180]}")
    return raw, errors, requests, statuses, plan
