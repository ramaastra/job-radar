"""Bounded job discovery experiment. No job sites are scraped."""
import argparse
import html
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
from dotenv import load_dotenv

BRAVE_QUERIES = ["Junior Software Engineer Indonesia", "Full Stack Developer Indonesia", "Backend Developer Indonesia", "Python Developer Indonesia", "Golang Developer Indonesia", "Lowongan Programmer Indonesia", "Software Engineer site:glints.com", "Software Developer site:id.jobstreet.com"]
HIMALAYAS_QUERIES = ["Software Engineer", "Backend Developer", "Full Stack Developer"]
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
HIMALAYAS_URL = "https://himalayas.app/jobs/api/search"


def clean(value):
    if not isinstance(value, str):
        return None
    return html.unescape(re.sub(r"<[^>]*>", " ", value)).strip() or None


def url_key(url):
    if not url:
        return None
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), "", ""))


def relevant(job):
    title = (job["title"] or "").lower()
    excluded = r"\b(senior|sr\.?|lead|principal|staff|manager|director|head of|help desk|it support|network administrator)\b"
    roles = r"\b(engineer|developer|programmer|pengembang)\b"
    return bool(re.search(roles, title) and not re.search(excluded, title) and not re.search(r"\b(network|support|sales|mechanical|civil|electrical)\b", title))


def normalize(source, item, discovered):
    if source == "brave":
        description = clean(" ".join(filter(None, [item.get("description"), *(item.get("extra_snippets") or [])])))
        job = dict(title=clean(item.get("title")), company=None, location=None, work_arrangement=None, employment_type=None, seniority=None, posting_date=None, updated_at=None, description=description, description_completeness="partial" if description else "missing", original_job_url=item.get("url"), application_url=None, source=[source], discovery_timestamp=discovered, vacancy_status="unverified search result", indonesia_eligibility="unknown")
    else:
        restrictions = item.get("locationRestrictions")
        description = clean(item.get("description"))
        excerpt = clean(item.get("excerpt"))
        updated = None
        try:
            if item.get("pubDate") is not None:
                updated = datetime.fromtimestamp(float(item["pubDate"]), timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError, OSError):
            pass
        job = dict(title=clean(item.get("title")), company=clean(item.get("companyName")), location=", ".join(restrictions) if restrictions else ("Worldwide (country restrictions unspecified)" if restrictions == [] else None), work_arrangement="Remote", employment_type=clean(item.get("employmentType")), seniority=clean(item.get("seniority")), posting_date=None, updated_at=updated, description=description or excerpt, description_completeness="complete" if description else ("partial" if excerpt else "missing"), original_job_url=item.get("guid"), application_url=item.get("applicationLink"), source=[source], discovery_timestamp=discovered, vacancy_status="listed vacancy (not independently checked)", indonesia_eligibility=("Indonesia included in country restrictions; verify timezone restrictions" if isinstance(restrictions, list) and any(str(x).lower() in ("indonesia", "id") for x in restrictions) else "No country restrictions specified; verify timezone restrictions" if restrictions == [] else "Indonesia not listed in country restrictions" if isinstance(restrictions, list) else "unknown"), timezone_restrictions=item.get("timezoneRestrictions"))
    job["relevant"] = relevant(job) and not (job["seniority"] and re.search(r"senior|manager|director|executive", job["seniority"], re.I)) and not (job["employment_type"] and re.search(r"part time|intern|volunteer|temporary", job["employment_type"], re.I))
    return job


def collect(client, key, dry_run=False):
    raw = {"brave": [], "himalayas": []}
    errors = []
    requests = {"brave": 0, "himalayas": 0}
    if dry_run:
        return raw, errors, requests
    for source, queries in (("brave", BRAVE_QUERIES), ("himalayas", HIMALAYAS_QUERIES)):
        if source == "brave" and not key:
            errors.append("Brave: BRAVE_API_KEY is missing; no requests attempted.")
            continue
        for query in queries:
            params = {"q": query, "country": "ID", "freshness": "pw", "count": 20, "text_decorations": "false"} if source == "brave" else {"q": query, "sort": "recent", "page": 1}
            headers = {"X-Subscription-Token": key} if source == "brave" else {}
            requests[source] += 1
            try:
                response = client.get(BRAVE_URL if source == "brave" else HIMALAYAS_URL, params=params, headers=headers)
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError("Unexpected response shape")
                raw[source].append({"query": query, "response": data})
            except httpx.HTTPStatusError as exc:
                errors.append(f"{source} query {query!r}: HTTP {exc.response.status_code}")
            except (httpx.RequestError, ValueError) as exc:
                errors.append(f"{source} query {query!r}: {type(exc).__name__}")
    return raw, errors, requests


def process(raw, discovered):
    jobs, seen, totals = [], {}, {"brave": 0, "himalayas": 0}
    for source in ("himalayas", "brave"):
        for entry in raw[source]:
            response = entry["response"]
            items = (response.get("web") or {}).get("results", []) if source == "brave" else response.get("jobs", [])
            if not isinstance(items, list):
                continue
            totals[source] += len(items)
            for item in items:
                if not isinstance(item, dict):
                    continue
                job = normalize(source, item, discovered)
                keys = [url_key(job.get(k)) for k in ("original_job_url", "application_url") if job.get(k)]
                duplicate = next((seen[k] for k in keys if k in seen), None)
                if duplicate is not None:
                    existing = jobs[duplicate]
                    if source not in existing["source"]:
                        existing["source"].append(source)
                    for k in keys:
                        seen[k] = duplicate
                else:
                    for k in keys:
                        seen[k] = len(jobs)
                    jobs.append(job)
    return jobs, totals


def report(jobs, totals, errors, requests, elapsed, dry_run):
    lines = ["# Job Radar discovery report", "", f"Run: {'dry run' if dry_run else 'live'}", f"Execution time: {elapsed:.2f} seconds", "", "## Metrics", "", f"- Brave results (before deduplication): {totals['brave']}", f"- Himalayas results (before deduplication): {totals['himalayas']}", f"- Unique potential vacancies/search results: {len(jobs)}", f"- Relevant opportunities (title-based heuristic): {sum(j['relevant'] for j in jobs)}", f"- Confirmed postings within the last seven days: {sum(bool(j['posting_date']) for j in jobs)}", f"- Opportunities with unknown posting dates: {sum(not j['posting_date'] for j in jobs)}", f"- Complete descriptions (as supplied by source): {sum(j['description_completeness'] == 'complete' for j in jobs)}", f"- Partial descriptions: {sum(j['description_completeness'] == 'partial' for j in jobs)}", f"- API requests attempted: Brave {requests['brave']}, Himalayas {requests['himalayas']}", "", "## Errors and limitations", "", *(f"- {e}" for e in errors), "- Brave results are unverified web pages, including possible search pages and duplicates; freshness is not a posting date.", "- Himalayas listings are not independently checked for current availability. Its pubDate is last updated, not posting date; confirmed recent postings cannot be inferred.", "- Only the first page per query was collected. URL deduplication misses different URLs for the same vacancy and removes query strings.", "- Relevance is a coarse title heuristic, not a qualification assessment. Location, seniority, employment, and Indonesia eligibility require verification; remote roles may restrict applicant countries or timezones.", "- Full descriptions mean the API supplied its description field; their actual completeness has not been independently verified.", "", "## Results", ""]
    for n, j in enumerate(jobs, 1):
        lines.extend([f"### {n}. {j['title'] or 'Unknown title'}", "", *[f"- {label}: {value if value is not None and value != '' else 'Unknown'}" for label, value in (("Source", ', '.join(j['source'])), ("Status", j['vacancy_status']), ("Relevant heuristic", 'yes' if j['relevant'] else 'no'), ("Company", j['company']), ("Location", j['location']), ("Indonesia eligibility", j['indonesia_eligibility']), ("Work arrangement", j['work_arrangement']), ("Employment type", j['employment_type']), ("Seniority", j['seniority']), ("Posting date", j['posting_date']), ("Last updated", j['updated_at']), ("Original URL", j['original_job_url']), ("Application URL", j['application_url']), ("Discovered", j['discovery_timestamp']), ("Description quality", j['description_completeness']), ("Description/snippet", j['description']))], ""])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Write empty output without network requests")
    parser.add_argument("--output-dir", type=Path, default=Path("output"))
    args = parser.parse_args()
    load_dotenv()
    start = time.monotonic()
    discovered = datetime.now(timezone.utc).isoformat()
    with httpx.Client(timeout=15.0, follow_redirects=False) as client:
        raw, errors, requests = collect(client, os.getenv("BRAVE_API_KEY"), args.dry_run)
    jobs, totals = process(raw, discovered)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, value in (("brave", raw["brave"]), ("himalayas", raw["himalayas"]), ("jobs", jobs)):
        (args.output_dir / f"{name}.json").write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (args.output_dir / "report.md").write_text(report(jobs, totals, errors, requests, time.monotonic() - start, args.dry_run), encoding="utf-8")
    print(f"Collected {len(jobs)} unique results; requests: Brave {requests['brave']}, Himalayas {requests['himalayas']}; errors: {len(errors)}. See {args.output_dir / 'report.md'}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
