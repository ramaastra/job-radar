# Job Radar POC

A bounded, personal job discovery experiment. It uses the Brave Web Search API and Himalayas public search API; it never scrapes job sites. Python 3.12 or newer is required.

## Setup

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
```

Create `.env` in the project root with `BRAVE_API_KEY=your_key`. Do not share or commit the key. A missing key skips Brave and is reported as an error. Himalayas requires no key. On Debian, install the matching `python3-venv` package if virtual environment creation fails.

## Run

```sh
job-radar --dry-run  # no network requests or API credits; writes empty outputs
job-radar            # live experiment, up to 8 Brave + 3 Himalayas requests
pytest
```

Each run overwrites `output/brave.json`, `output/himalayas.json`, `output/jobs.json`, and `output/report.md`. Use `--output-dir PATH` to choose a different directory; do not commit outputs. A live run makes one request per fixed query, no pagination or retries, with a 15-second timeout. The CLI exits nonzero if any collection errors occur. Request counts are attempts, not necessarily billable calls; consult the provider dashboard for billing. The raw files wrap each successful response with its query; failures are listed in the report.

Brave uses country ID and a one-week page freshness filter. Himalayas searches remote roles globally without a country filter, using recent sort. Applicant country and timezone restrictions still apply and must be checked. Only first pages are sampled. See the [Brave Web Search documentation](https://api-dashboard.search.brave.com/documentation/services/web-search) and [Himalayas API documentation](https://himalayas.app/api). Results and relevance are candidates for manual review, not verified job matches. Himalayas `pubDate` denotes last update, not posting date, so posting dates remain unknown; Brave search dates are not posting dates either. Complete descriptions mean the source supplied its full-description field, not that an independent completeness check was made. Remote jobs can have country and timezone restrictions. URL deduplication is conservative and may miss duplicate vacancies on different sites or combine tracking-query variants. The report includes snippets and descriptions for subsequent assessment; respect source terms when sharing it.
