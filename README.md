# Job Radar POC v2.2

A small Python CLI that finds job leads through bounded Brave Search requests and Himalayas' documented public search API. It does not scrape recruitment websites or claim candidate registry entries are integrated. Search results are leads requiring verification.

## Setup

Python 3.12+ is required. With Miniconda:

```sh
conda env create -f environment.yml
conda activate job-radar
python -m pip install -e '.[dev]'
```

Create `.env` with `BRAVE_API_KEY=your_key` for live search. Do not share or commit it. Himalayas needs no key. The editable installation provides the `job-radar` command.

## Commands

```sh
job-radar --plan                              # print plan; no requests
job-radar --plan --source kalibrr             # plan one enabled source
job-radar --dry-run                           # write empty outputs; no requests
job-radar --max-brave-requests 8              # live discovery (requires Brave key)
job-radar --source kalibrr                   # live source-specific Brave search
job-radar --replay output --output-dir replay # offline reprocess raw Brave/Himalayas JSON
pytest
```

`--plan` and `--dry-run` use zero API requests. Live runs use at most 8 Brave requests and 3 Himalayas requests by default. One Brave query is sent per request, with a 15-second timeout and no retries or pagination. A Brave request is estimated as one API credit; actual billing must be confirmed in the provider dashboard. Himalayas uses the working POC v1 parameter shape: `q`, `country=ID`, `sort=recent`, and `page=1`. Seniority and employment filters are applied locally; this avoids unsupported/invalid filter combinations. Its docs list `Entry-level` and `Mid-level` values, not `Junior`, and `country` takes one value per request. Himalayas `pubDate` is last updated, not posting date. See the [official API reference](https://himalayas.app/docs/remote-jobs-api).

Each run writes `brave.json`, `himalayas.json`, `jobs.json`, and `report.md` to `--output-dir` (default `output/`). Raw files are preserved during replay; replay requires `brave.json` and `himalayas.json` in its input directory and does not make requests. Choose an output directory separate from the input to keep the original dataset untouched. Do not commit generated or personal output files.

## Configuration

- The editable source registry is at `<repository>/config/sources.toml` (from the project root: `cat config/sources.toml`). The candidate preferences are at `<repository>/config/candidate.toml` (from the project root: `cat config/candidate.toml`). `--plan` prints both resolved paths.
- `config/sources.toml` includes source records and `[search_allocation]` values for general, priority, and secondary slots. Verified sources enabled through Brave use search operators and query templates; this is search-engine discovery, not a direct platform integration. Himalayas remains the only direct job source API. TopKarir is registered but disabled because current public job-listing discoverability could not be verified.
- `config/candidate.toml` contains location, roles, technologies, seniority, employment, and work preferences. Salary is not a filter. Technologies add ranking points rather than being mandatory.
- `--config` and `--profile` select alternate TOML files. Source IDs are validated; malformed TOML, duplicate IDs, unsupported discovery methods, invalid request limits, and unknown sources are rejected.

## Search planning and recommendation accuracy

The default eight-query allocation is 2 general role queries, 5 priority platform queries, and 1 rotating secondary platform query to favor Indonesian platforms and company career pages while retaining secondary-source coverage. Priority sources rotate by four positions each simulated UTC date; secondary sources rotate by three. This provides all enabled priority sources dedicated coverage within seven dates and cycles enabled secondary platforms across dates. Role terms rotate in general and platform queries. If a tier has too few enabled sources, its unused slots are redistributed. Budgets above 8 are capped at 8; smaller budgets take general slots first, then priority, then secondary. `--source ID` selects one enabled Brave source independently of tier allocation.

Brave documents the `site:` query operator; all configured platform templates use an explicit domain restriction except the generic company-career query. The `site:jobs.*` wildcard form is not used. Individual-vacancy URL patterns are configured only for observed paths (LinkedIn, JobStreet, Glints, Kalibrr, Dealls, Indeed); unrecognized paths stay unknown rather than being guessed as vacancies. Result source attribution uses the returned URL host, not the search query target. Reports distinguish registered/enabled sources, attempted query count, result URLs, and relevant individual vacancies.

Results are classified as an individual vacancy, generic job search page, company career listing, recruitment content, or unknown. Potential career/search pages remain visible as leads. Role categories distinguish backend, full stack, frontend, general software, web, AI application, native mobile, infrastructure/DevOps, security, specialized machine learning, AI training/evaluation, internships, non-development, and unknown roles. AI training and model evaluation work is separated from conventional engineering employment.

Location checks combine structured country/timezone restrictions and vacancy descriptions. Explicit residency conflicts override broad worldwide metadata; timezone overlap requests are flagged for review, while a hard residence window can exclude. Unknown candidate work availability is never assumed. Senior, lead, principal/architect, and management roles are outside current preferred seniority. Required and preferred technology mentions are extracted from nearby text; contextual mentions are not alignment evidence. Empty `professional_technologies` and `personal_project_technologies` arrays mean qualifications are unconfirmed, not absent. Set those only from candidate-provided evidence. Experience years and working-hour availability remain `unknown` until configured.

Every record has a recommendation category: Recommended, Stretch opportunity, Requires verification, Secondary opportunity, or Excluded. Confirmed incompatibilities gate recommendations before scoring. Role relevance, qualification alignment, geography, and information completeness are separate fields in `jobs.json`; scoring reasons, qualification evidence, gaps, and exclusions are also machine-readable. No minimum recommendation count is imposed. Scores are deterministic relevance indicators, not hiring probabilities or CV match percentages. No LLM is used.

URL normalization removes known tracking parameters but retains job-identifying query parameters. Exact URLs and vacancy IDs are merged; cross-platform records are merged only when normalized company/title/location align and descriptions are strongly similar. Similar records without sufficient evidence remain separate and receive a potential-duplicate group. Alternative URLs and source provenance are retained. No cross-run database is used.

## POC v2.2 offline replay

Reprocess the saved POC v2.1 responses without network access:

```sh
job-radar --replay output/poc-v2.1-live --output-dir output/poc-v2.2-replay
```

The replay reads only `brave.json` and `himalayas.json`, writes refreshed raw copies plus `jobs.json` and `report.md` to the output directory, and leaves the inputs unchanged. POC v2.2 reclassified the saved 67 unique records to 0 Recommended, 2 Stretch opportunities, 27 requiring verification, and 38 Excluded. In v2.1, the same evaluation had 36 recommendations, 25 records requiring verification, and 6 exclusions. This change reflects stricter compatibility gates: explicit seniority/role mismatches, task-based AI training, and unknown mandatory qualifications no longer gain a recommendation solely from matching keywords. It does not mean no suitable jobs exist; candidate-confirmed qualification data and source detail are limited.

## Source coverage

Enabled discovery currently consists of Brave web search over prioritized Indonesian job platforms and company career pages plus Himalayas' API. Registered candidates include JobStreet, LinkedIn Jobs, Glints, Kalibrr, Dealls, Indeed, Karirhub, other Indonesian/international boards, named ATS providers, community sources, and university portals. The registry deliberately does not imply access, permission, current domain verification, or integration for disabled candidates. Domain names are search hints only; review source terms and each platform's current public URL before enabling new entries. No direct integrations or restricted-site scraping are implemented.

## Limitations

- Brave snippets often lack company, location, restrictions, and posting date. Search freshness and indexing dates are never represented as posting dates.
- Himalayas' country restrictions and timezones must be checked against the listing; its `pubDate` is an update timestamp.
- Rule-based parsing cannot fully interpret nuanced work authorization or every alternative requirement. Ambiguous evidence stays flagged for manual review.
- Search result quality and source index coverage are external. No minimum number of recommendations is forced.
- Costs and request counts are estimates; inspect provider usage dashboards.
