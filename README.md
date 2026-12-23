# Job Radar POC v3

A small Python CLI that discovers vacancies through bounded Brave Search requests, Himalayas' public search API, and opt-in employer board APIs. It does not scrape recruitment websites or claim candidate registry entries are integrated. Unknown eligibility and requirements remain explicit.

POC v4 adds opt-in read-only Gmail alert discovery through the locally installed Google Workspace CLI (GWS). It keeps the current normalization, deduplication, eligibility, scoring, and reporting flow.

## Setup

Python 3.12+ is required. With Miniconda:

```sh
conda env create -f environment.yml
conda activate job-radar
python -m pip install -e '.[dev]'
(cd /tmp && python -c 'import job_radar_gmail; print("Gmail adapter import OK")')
```

Create `.env` with `BRAVE_API_KEY=your_key` for live search. Do not share or commit it. Himalayas needs no key. The editable installation provides the `job-radar` command.

## Commands

```sh
job-radar --plan                              # print plan; no requests
job-radar --plan --source kalibrr             # plan one enabled source
job-radar --dry-run                           # write empty outputs; no requests
job-radar --live --max-brave-requests 8       # live discovery (requires Brave key)
job-radar --live --source kalibrr             # live source-specific Brave search
job-radar --offline --replay output --output-dir replay # offline reprocess saved JSON
job-radar --plan-gmail                       # describe Gmail operations; no GWS invocation
job-radar --live --gmail-only --max-gmail-messages 5 # authorize bounded Gmail-only collection
job-radar --live --gmail                     # add Gmail to live discovery
job-radar --offline --replay output/poc-v3.1-live --gmail-fixtures tests/fixtures/gmail --output-dir output/v4-offline
pytest
```

### Gmail discovery (POC v4)

Gmail is disabled by default. It uses an existing GWS installation and credential/keyring configuration; Job Radar does not implement OAuth, change scopes, or start interactive authentication. Set `GWS_EXECUTABLE` or use `--gws-executable` when GWS is not on PATH. `config/gmail.toml` records defaults; command options can override them.

The application allows only `gmail users labels list`, `gmail users messages list`, and `gmail users messages get`. This is an application-level read-only allowlist, not an OAuth security boundary: the existing `gmail.modify` scope is broader. Gmail collection resolves the exact `Job Radar` label at runtime and stops if it is missing. Message listing uses that label ID and excludes spam/trash; each retrieved message is checked for label membership again. It uses explicit page tokens, does not retry, and does not fetch vacancy links.

Defaults are seven days, 30 messages, and 40 explicit GWS invocations. Label resolution, every list page, and every message retrieval count. GWS may internally retry or perform token operations, so this count is not an exact underlying HTTP request count. Gmail has a separate budget from Brave, Himalayas, and ATS.

Four local representative structures inform the parsers: Indeed digest uses linked headings and `/rc/clk/dl` links with a `jk` identifier; Indeed individual recommendation uses opaque `cts.indeed.com` tracking links; LinkedIn alerts use bold title anchors inside card tables and `/comm/jobs/view/<id>/` links; JobStreet LiNa uses repeated `td.title-with-logo` card cells followed by separate content rows. These structural selectors prevent CTA buttons, hiring badges, navigation, and location labels from becoming vacancy titles. Multipart plain-text and HTML copies are not counted twice. JobStreet's observed SendGrid `/ss/c/` destinations and Indeed `cts` destinations remain unresolved unless a direct vacancy URL can be decoded locally. No redirects are followed. Structurally validated Gmail cards with unresolved URLs remain verification leads with a manual search hint; this exception does not apply to other discovery channels. Unsupported templates and ambiguous card boundaries remain diagnostics. Fields such as employer, posting date, work arrangement, employment type, salary, and descriptions stay unknown when the card does not associate them reliably. Candidate-strength marketing labels are not qualifications.

Reports separate candidate cards detected, genuine records extracted, rejected non-vacancy elements, duplicates, stable and unresolved links, field completeness, and relevant unresolved-link verification leads. Replaying the saved sanitized `gmail.json` re-runs normalization, scoring, deduplication, and reporting, but cannot reconstruct the original MIME card-detection or rejected-element counts. Use the sanitized MIME fixtures to replay extraction behavior.

Employer completeness requires a value accepted by the conservative employer validator; generic image labels and greeting-like text stay unknown. Location completeness requires an exact component match against `config/indonesia_locations.txt`, an offline list of Indonesian provinces and common cities. This deliberately favors an unknown location when the evidence is ambiguous and permits geographic wording in a company name without treating it as a place. Location eligibility uses the same deterministic list and does not use geocoding. Occupational classification remains separate from employment, seniority, location eligibility, and qualification gates: explicit software development internships can be occupationally relevant while failing the configured employment preference. Mixed AI/data titles remain ambiguous without duty evidence. Explicit language requirements appear as verification considerations, with no assumption about candidate proficiency.

The saved v4 live directory can be replayed offline for downstream analysis:

```sh
job-radar --offline --replay output/v4-live-5-final --output-dir output/v4-live-5-refined-replay
```

This input contains sanitized extracted Gmail records, not the original five message bodies. Its replay reports MIME card counts as unavailable and does not claim to reproduce the live extraction stage.

Offline validation uses the original local samples only for aggregate parser metrics, the sanitized live artifact for downstream reclassification, synthetic MIME fixtures for extraction regressions, and existing v3.1 replay inputs for non-Gmail regression. None of these commands makes network requests:

```sh
pytest -q
cd /tmp && python -c 'import job_radar_gmail; print("Gmail adapter import OK")'
job-radar --offline --replay output/v4.1-live-5-review --output-dir /tmp/job-radar-v42-live-artifact
python -c 'from pathlib import Path; p=Path("/tmp/job-radar-empty"); p.mkdir(exist_ok=True); (p/"brave.json").write_text("[]\n"); (p/"himalayas.json").write_text("[]\n")'
job-radar --offline --replay /tmp/job-radar-empty --gmail-fixtures tests/fixtures/gmail --output-dir /tmp/job-radar-v42-fixtures
job-radar --offline --replay output/poc-v3.1-v2.1-regression --output-dir /tmp/job-radar-v42-v31
job-radar --offline --replay output/poc-v3.1-v2.1-regression --gmail-fixtures tests/fixtures/gmail --output-dir /tmp/job-radar-v42-combined
```

URLs are only decoded locally. Only HTTP(S) URLs on the matching recruitment platform are accepted, common tracking parameters are removed, and no redirect is followed. Personalized parameters are not stored in reports. Raw messages are not persisted: `gmail.json` contains only sanitized vacancy records. The optional offline fixtures are synthetic. Keep any raw debugging local, explicit, and ignored by Git.

Gmail and Drive use must remain within the applicable free Google Workspace Standard Tier. Billing configuration has not been independently verified. This project does not enable paid services, billing, usage tiers, extra credits, LLM APIs, hosting, or paid dependencies. Quota or billing-related errors stop collection. No cost-incurring capability may be added without explicit user approval.

GWS can depend on the interactive desktop login session, NVM PATH initialization, and an unlocked system keyring. Run Job Radar from the same desktop session in which `gws auth status` reports valid credentials. A detached CLI, agent, or Python subprocess environment may not have access to the desktop Secret Service/keyring even when a terminal status check succeeds. Do not copy decrypted credentials, export credential contents, or weaken keyring encryption to work around this. Job Radar does not change authentication or silently initiate login.

`--plan` and `--dry-run` use zero API requests. Live runs use at most 8 Brave requests and 3 Himalayas requests by default. One Brave query is sent per request, with a 15-second timeout and no retries or pagination. A Brave request is estimated as one API credit; actual billing must be confirmed in the provider dashboard. Himalayas uses the working POC v1 parameter shape: `q`, `country=ID`, `sort=recent`, and `page=1`. Seniority and employment filters are applied locally; this avoids unsupported/invalid filter combinations. Its docs list `Entry-level` and `Mid-level` values, not `Junior`, and `country` takes one value per request. Himalayas `pubDate` is last updated, not posting date. See the [official API reference](https://himalayas.app/docs/remote-jobs-api).

Each run writes `brave.json`, `himalayas.json`, `jobs.json`, and `report.md` to `--output-dir` (default `output/`). Raw files are preserved during replay; replay requires `brave.json` and `himalayas.json` in its input directory and does not make requests. Choose an output directory separate from the input to keep the original dataset untouched. Do not commit generated or personal output files.

POC v3 also writes `greenhouse.json`, `lever.json`, and `ashby.json`. Direct ATS raw responses are grouped by provider and retain the board ID and company identifier for replay. The Markdown report separates actual request counts from historical query batches, and reports planned/queried board statuses, raw and unique vacancies, relevance, errors, and date availability. In normalized JSON, employer-board fields win conflicts with search snippets; bounded `data_conflicts` evidence records differing values, while source provenance and alternate URLs remain available.

## Configuration

- The editable source registry is at `<repository>/config/sources.toml` (from the project root: `cat config/sources.toml`). The candidate preferences are at `<repository>/config/candidate.toml` (from the project root: `cat config/candidate.toml`). `--plan` prints both resolved paths.
- `config/sources.toml` includes source records and `[search_allocation]` values for general, priority, and secondary slots. Verified sources enabled through Brave use search operators and query templates; this is search-engine discovery, not a direct platform integration. Himalayas remains the only direct job source API. TopKarir is registered but disabled because current public job-listing discoverability could not be verified.
- `config/candidate.toml` contains non-private preferences. Private CV evidence belongs in the ignored `config/candidate.local.toml`, which is merged automatically when present. The local file stores professional technologies, personal-project technologies, and separate experience months; missing items remain unconfirmed and are not inferred gaps. Experience categories are never summed into one full-time figure, and working-hour availability remains unknown. Salary is not a filter.
- `--config` and `--profile` select alternate TOML files. Source IDs are validated; malformed TOML, duplicate IDs, unsupported discovery methods, invalid request limits, and unknown sources are rejected.

## Search planning and recommendation accuracy

The default eight-query allocation is 2 general role queries, 5 priority platform queries, and 1 rotating secondary platform query to favor Indonesian platforms and company career pages while retaining secondary-source coverage. Priority sources rotate by four positions each simulated UTC date; secondary sources rotate by three. This provides all enabled priority sources dedicated coverage within seven dates and cycles enabled secondary platforms across dates. Role terms rotate in general and platform queries. If a tier has too few enabled sources, its unused slots are redistributed. Budgets above 8 are capped at 8; smaller budgets take general slots first, then priority, then secondary. `--source ID` selects one enabled Brave source independently of tier allocation.

Brave documents the `site:` query operator; all configured platform templates use an explicit domain restriction except the generic company-career query. The `site:jobs.*` wildcard form is not used. Individual-vacancy URL patterns are configured only for observed paths (LinkedIn, JobStreet, Glints, Kalibrr, Dealls, Indeed); unrecognized paths stay unknown rather than being guessed as vacancies. Result source attribution uses the returned URL host, not the search query target. Reports distinguish registered/enabled sources, attempted query count, result URLs, and relevant individual vacancies.

Vacancy detection runs before relevance scoring. Results are classified as individual vacancies, potential vacancies requiring verification, generic search/category pages, company career pages, company profiles, recruitment announcements, non-vacancy content, or unknown. Only individual and potential vacancies enter the opportunity shortlist; discovery and recruitment leads are reported separately, and non-vacancy content stays in JSON for diagnostics. Role categories distinguish backend, full stack, frontend, general software, web, AI application, native mobile, infrastructure/DevOps, security, specialized machine learning, AI training/evaluation, internships, non-development, and unknown roles. AI training and model evaluation work is separated from conventional engineering employment.

Location checks combine structured country/timezone restrictions and vacancy descriptions. Explicit residency conflicts override broad worldwide metadata; timezone overlap requests are flagged for review, while a hard residence window can exclude. Unknown candidate work availability is never assumed. Senior, lead, principal/architect, and management roles remain outside current seniority gates. Required and preferred technology mentions are extracted from nearby text; contextual mentions are not alignment evidence. Technology aliases are normalized without conflating separate frameworks. Candidate evidence distinguishes professional matches, project matches, unconfirmed requirements, and only explicitly configured qualification gaps. Evidence does not establish expert proficiency or years of experience.

Every record has a recommendation category: Recommended, Stretch opportunity, Requires verification, Secondary opportunity, or Excluded. Confirmed incompatibilities gate recommendations before scoring. Role relevance, qualification alignment, geography, and information completeness are separate fields in `jobs.json`; scoring reasons, qualification evidence, gaps, and exclusions are also machine-readable. No minimum recommendation count is imposed. Scores are deterministic relevance indicators, not hiring probabilities or CV match percentages. No LLM is used.

URL normalization removes known tracking parameters but retains job-identifying query parameters. Within a discovery run, exact URLs and vacancy IDs are merged; cross-platform records are merged only when normalized company/title/location align and descriptions are strongly similar. Similar records without sufficient evidence remain separate and receive a potential-duplicate group. Alternative URLs and source provenance are retained. Cross-run identity and history are handled by the opt-in SQLite persistence described below.

## Offline replay evaluation

Reprocess the saved POC v2.1 responses without network access:

```sh
job-radar --offline --replay output/poc-v2.1-live --output-dir output/poc-v2.3-replay
```

The replay reads only `brave.json` and `himalayas.json`, writes refreshed raw copies plus `jobs.json` and `report.md` to the output directory, and leaves the inputs unchanged. POC v2.3 produced 65 unique records, including 44 individual vacancies, 2 potential vacancies, 7 relevant vacancies, 32 excluded vacancies, 6 discovery/profile leads, and 13 non-vacancy results. It made zero requests; the source table separately reports the 8 Brave and 3 Himalayas query batches represented in the historical inputs. v2.2 classified 65 unique records as 36 Excluded, 27 requiring verification, and 2 Stretch; v2.1 reported 67 unique records, 36 recommendations, 25 requiring verification, and 6 exclusions. v2.3 retains five named regression opportunities for assessment without hardcoding employer names or forcing a recommendation category. These counts describe the saved dataset only and are not a target.

## Direct ATS APIs (POC v3)

The existing Brave and Himalayas collection remains available. Three public ATS response adapters are included:

- **Greenhouse:** public Job Board API, one list request per board with `content=true`; the API does not document list pagination.
- **Lever:** public Postings API, `mode=json` and documented `skip`/`limit` pagination. Every page consumes one request from the ATS budget.
- **Ashby:** response normalization and offline fixture replay only. Ashby’s [integration partner guidance](https://developers.ashbyhq.com/docs/integration-partners) says it does not support tools aggregating postings from the Job Postings API, so Job Radar blocks network requests to Ashby.

Official provider documentation reviewed: [Greenhouse Job Board API](https://docs.greenhouse.io/job-board.html), [Lever Postings API](https://github.com/lever/postings-api/blob/master/README.md), and [Ashby Public Job Posting API](https://developers.ashbyhq.com/docs/public-job-posting-api). Field details, date meanings, restrictions, and limitations are recorded in [the API research note](docs/ats-api-research.md). The public GET endpoints do not require credentials. Employer-authenticated APIs and application submission endpoints are not used.

The separate `config/companies.toml` registry contains independently verified public Greenhouse and Lever boards for Xendit, Nium, StraitsX, DKatalis, DoiT, Amar Bank, GoTo Group, Agoda, and GitLab, plus a disabled BJAK/Ashby record and a disabled NinjaOne/Greenhouse candidate. NinjaOne's current official careers page identifies Jobvite, so its older supplied Greenhouse vacancy is retained as evidence but not enabled. Each entry records a verification date, official careers URL, provider board identifier, geography focus, priority, status, and evidence. Registry count and current status are available with `job-radar --list-companies`. Verification shows that a public board exists; it does not establish vacancy location or candidate work authorization. Do not guess identifiers.

The registry is intentionally evidence-led and currently has fewer than 30 supported employer boards. Research candidates such as Traveloka, tiket.com, Blibli, DANA, OVO, Ajaib, Bibit, Flip, Kredivo, Mekari, Majoo, HashMicro, Jatis, Grab, Sea/Shopee, Carousell, MoneySmart, AccelByte, SoftwareSeni, Sagara Technology, Bookandlink, Remote, Deel, Automattic, and Canonical are not added as verified supported boards without public evidence for a Greenhouse, Lever, or permitted Ashby board. Some may use other ATS products or custom career sites.

Direct ATS requests are opt-in with `--ats`; ordinary live execution remains Brave/Himalayas only. `--ats` adds direct sources to the ordinary collection, while `--ats-only` selects direct ATS boards without Brave or Himalayas requests. ATS has a separate default total cap of 10 HTTP requests, including Lever pages, no automatic retries, a 15 second timeout, an 8 MiB response cap, and per-board failure isolation. Company selection and UTC-date rotation are deterministic. The registry supports multiple boards for one `company_id`. Numeric provider GET rate limits are not published in the reviewed docs. The collector stops on 429 and reports `Retry-After` without retrying.

Direct board normalization uses structured workplace labels and Lever country codes when supplied. `Hybrid` remains distinct from `Remote`; on-site and hybrid jobs whose structured country is outside Indonesia are marked ineligible for the candidate's geography. A country code describes vacancy location only and does not prove work authorization. Full-time and contract label variants are normalized before preference checks. Lever's plain description, role body, opening, structured lists, and additional information are retained in the normalized description when present; provider raw JSON remains in the separate provider output. Posting dates remain unknown where the provider does not supply a genuine posting timestamp.

The report's vacancy disposition counts are mutually exclusive. It shows relevant and other vacancies that need verification separately, and the disposition total should reconcile to individual plus potential vacancies. `Relevant vacancies` is an overlapping diagnostic metric; `Recommended`, `Stretch`, `Requires verification`, `Secondary`, and `Excluded` are the mutually exclusive dispositions.

```sh
job-radar --list-companies
job-radar --plan-ats
job-radar --plan-ats --ats-provider greenhouse
job-radar --plan-ats --company xendit
job-radar --live --ats --max-ats-requests 10
job-radar --live --ats-only --ats-provider lever --company nium-lever --max-ats-requests 1
job-radar --offline --replay output/poc-v2.1-live --ats-fixtures tests/fixtures/ats --output-dir output/poc-v3-combined-replay
```

`--plan-ats`, `--list-companies`, `--plan`, `--dry-run`, and `--replay` make zero API requests. Offline fixtures are synthetic and do not verify live connectivity. `--plan-ats --ats-provider ashby` explains the restriction; actual Ashby discovery selection is rejected before requests.

## Source coverage

Enabled discovery consists of Brave web search over prioritized Indonesian job platforms and company career pages, Himalayas' API, and opt-in verified Greenhouse/Lever boards. Registered candidates include other Indonesian/international boards, named ATS providers, community sources, and university portals. The registry does not imply access, permission, current verification, or integration for disabled candidates. Direct ATS adapters query verified employer board IDs and do not scrape public job websites.

## Limitations

- Brave snippets often lack company, location, restrictions, and posting date. Search freshness and indexing dates are never represented as posting dates.
- Himalayas' country restrictions and timezones must be checked against the listing; its `pubDate` is an update timestamp.
- Rule-based parsing cannot fully interpret nuanced work authorization or every alternative requirement. Ambiguous evidence stays flagged for manual review.
- Search result quality and source index coverage are external. No minimum number of recommendations is forced.
- Greenhouse and Lever omit some location restrictions and dates. Ashby aggregation is blocked by its published integration guidance.
- Costs and request counts are estimates; inspect provider usage dashboards.

## MVP v1.1 execution safety

Live discovery now requires explicit `--live` authorization. A bare invocation prints usage and makes no requests. `--offline` prohibits live collection; `--live` and `--offline` conflict, as do `--live` and `--replay`. Planning, listing, help, and dry-run remain request-free. Fixture directories are accepted only with a valid `--replay INPUT_DIR`; fixture arguments alone are rejected before any collector can run. Replay paths and required input files are validated before configuration loading or collection. Database-only commands never invoke collectors.

```sh
job-radar --offline --replay output/poc-v3.1-v2.1-regression --output-dir output/replay
job-radar --offline --replay output/poc-v3.1-v2.1-regression \
  --gmail-fixtures tests/fixtures/gmail --output-dir output/gmail-fixture-replay
job-radar --live --gmail-only --persist
job-radar --live --ats-only --persist
job-radar --live
```

Use the active Conda environment executable to avoid stale user-level launchers. In this installation, the validated paths are `<local-path>/miniconda3/envs/job-radar/bin/python` and `<local-path>/miniconda3/envs/job-radar/bin/job-radar`. If packaging changes require an editable reinstall, use `python -m pip install -e . --no-deps --no-index --no-build-isolation` from that environment.

The pytest suite installs application-level tripwires that reject socket connection attempts and GWS subprocess execution unless transports or subprocess runners are mocked. These guards catch common accidental calls inside the test process, but they are not operating-system network isolation and cannot prevent every native extension, child process, or external tool from using a network stack. HTTP client tests continue to use `httpx.MockTransport`.

## MVP v1 local vacancy history

The accepted discovery POC supports bounded Brave Search, Himalayas, opt-in Greenhouse/Lever board requests, and opt-in read-only Gmail alerts through GWS. It normalizes, deduplicates, classifies, scores, and reports locally. Known limits include incomplete snippets and alert fields, finite deterministic language/location parsing, opaque Gmail tracking links that cannot be safely decoded, and no way to replay MIME extraction from the sanitized v4.1 live artifact. Ashby network aggregation remains disabled by provider guidance. These limits are preserved; MVP v1 adds local history only.

SQLite persistence uses the Python standard library. The schema is version 1 and lives in `job_radar_db.py`, separate from source collectors and scoring. The default file is `<repository>/data/job-radar.sqlite3` (resolved from the module path rather than the shell's current directory). Storage is opt-in. Commands without `--persist`, including replay, do not create or update the database. `--db-path` overrides the location. Database-only commands do not run discovery.

```sh
job-radar --db-init
job-radar --db-status
job-radar --history --history-limit 10
job-radar --live --gmail-only --persist
job-radar --live --ats-only --persist
```

Each persisted run is first recorded as running, then its vacancy/source/observation changes and final run metrics commit in one transaction. An unfinished run is displayed as interrupted; partial collection errors persist successful observations and mark the run partial. A failed persistence transaction is rolled back, the run is marked failed when possible, generated JSON/Markdown remain available, and the command returns nonzero.

Identity matching prefers an exact external ID scoped to the source platform, ATS provider, and board; then an exact sanitized canonical vacancy URL; then an exact fingerprint requiring title, employer, location, a description of at least 80 characters, and compatible source context. The fallback is intentionally strict: opaque-link records without enough stable evidence may remain separate across live runs. This can retain duplicates, but avoids merging unrelated vacancies because their titles or employers look alike. Conflicting strong identities are retained separately and reported.

Gmail source-observation identity is separate from vacancy identity. When a live message has a stable Gmail message ID and a card key (stable vacancy ID, verified URL, or sufficiently supported card fields), Job Radar stores a SHA-256 digest scoped to platform and message; it does not store the raw message ID. Card position alone is never used. Different emails remain distinct source observations and are not merged by title alone. A sanitized `gmail.json` artifact lacks the original message ID, so it cannot prove live Gmail observation identity. Identical offline replay records receive a replay-only namespaced digest, which makes repeated replay idempotent without representing a production or live Gmail identity. Records with indistinguishable evidence remain conservatively separate.

Content hashes include vacancy facts such as title, validated employer/location, canonical URL, posting date, description, salary, employment type, arrangement, seniority, department, and team. Discovery timestamps, run IDs, source/provenance changes, source-observation hashes, scores, candidate evidence, and eligibility/classification logic are excluded. Missing values never erase known values. Conflicting employer, location, or canonical URL values preserve the prior value and produce a conflict; other nonempty content fields can update. A shorter replacement description is ignored. Missing vacancies are never marked closed. MVP v1.1 reused the existing schema version 1 identity columns and required no migration.

The database stores sanitized vacancy facts, source identities, per-run observations/disposition, request metrics, and collection errors. It does not store raw Gmail MIME, email receipt metadata, candidate preference snapshots, matched candidate evidence, or credentials. Tracking parameters and unrecognized URL query parameters are removed before storage; only known vacancy ID query keys are retained. Local database files and SQLite sidecars/backups are ignored by Git. Keep backups local and protected, and make them while Job Radar is stopped. Do not place the database in a cloud-synced folder.

Historical replay is nonpersistent by default. To test persistence, specify an isolated non-production path:

```sh
job-radar --offline --replay output/v4.1-live-5-review --persist \
  --db-path /tmp/job-radar-mvp-validation/history.sqlite3 \
  --output-dir /tmp/job-radar-mvp-validation/replay-a
job-radar --db-status --db-path /tmp/job-radar-mvp-validation/history.sqlite3
job-radar --history --db-path /tmp/job-radar-mvp-validation/history.sqlite3
```

Replay is labeled as replay in run history; its execution timestamps describe the replay run and are not represented as original live discovery timestamps. No existing output directory is automatically imported. No cloud service, paid service, added runtime dependency, scheduler, or application tracking is involved.

## MVP v2 local application tracking

MVP v2 and v3 use SQLite schema version 3. `--db-init` explicitly creates a database or migrates schema v1/v2 non-destructively. Version 3 adds a nullable versioned classification snapshot to observations; it preserves existing vacancy, observation, source, run, review, application, and event IDs. Daily review and other read-only commands never create or migrate databases. A schema v2 database requires `--db-init` before review. The migration does not backfill classification evidence automatically.

Job Radar keeps three state dimensions separate:

- **Automated classification** is derived by discovery and is not changed by personal choices.
- **Personal review** is `unreviewed` (the default), `interested`, `shortlisted`, `skipped`, or `archived`. Archived is a personal decision and does not mean an employer closed a vacancy.
- **Application progress** is `preparing`, `applied`, `screening`, `assessment`, `interview`, `offer`, `accepted`, `rejected`, or `withdrawn`. It is never inferred from discovery or classification. Progress may be non-linear. Accepted, rejected, and withdrawn are terminal; return to an active status requires `--reopen` or `--correct-status`.

Review and application events are append-only. Note-only review events leave status intact. Application metadata and status changes are recorded transactionally. Repeated identical status updates do not add duplicate status events. An `applied` status entered as happening now gets today's date in the configured candidate timezone; imported advanced applications retain an unknown submission date unless supplied. Follow-ups use local dates, and terminal applications are omitted from actionable follow-ups by default.

Manual vacancies do not fabricate discovery runs, automated classification, posting dates, or request counts. An exact safe canonical URL can reuse a vacancy; ambiguous titles remain separate. `--edit-vacancy` enriches a record without merging or unlinking provenance or applications. Vacancy URLs and document references are stored as references only: Job Radar never opens, fetches, uploads, or submits anything. `--apply` records a local application and never applies to an employer.

```sh
job-radar --db-init
job-radar --add-vacancy --title "Backend Developer" --employer "Example Company" \
  --location "Jakarta, Indonesia" --url "https://example.com/careers/backend" \
  --manual-source threads
job-radar --vacancies --review-status unreviewed
job-radar --review 42 shortlisted --note "Good match to review"
job-radar --apply 42 --application-status preparing
job-radar --update-application 7 applied --channel email --submitted-at 2026-12-21 \
  --cv-reference "documents/backend-cv.pdf"
job-radar --update-application 7 screening --note "Recruiter requested availability"
job-radar --update-application 7 --follow-up-date 2026-12-28
job-radar --applications --active
job-radar --follow-ups --due
job-radar --application 7
```

Use `--application-note ID TEXT` for a standalone application note. Use `--follow-up-date none` to clear a date. `--reapply` starts a separate attempt after a terminal application and preserves earlier history. `--correct-status` records an explicit correction.

Offline persistence tests must use a non-production database:

```sh
job-radar --db-init --db-path output/mvp-v2-check/history.sqlite3
job-radar --offline --replay output/v4.1-live-5-review --persist \
  --db-path output/mvp-v2-check/history.sqlite3 --output-dir output/mvp-v2-check/replay-a
job-radar --db-status --db-path output/mvp-v2-check/history.sqlite3
job-radar --history --db-path output/mvp-v2-check/history.sqlite3
```

Persisted discovery reports can annotate vacancies with internal ID, personal review status, and existing application status. These fields do not change discovery scoring or suppress records. Application data, references, notes, generated reports, databases, sidecars, and backups are private local data ignored by Git. Keep backups protected and out of cloud-synced folders. Local tracking adds no paid service, runtime dependency, or network behavior.

## MVP v2.1 operational readiness

Before a live run, validate configuration locally with `--plan`, `--plan-ats`, and `--plan-gmail`. Brave requires `BRAVE_API_KEY`; do not print or paste the key. Himalayas and the enabled Greenhouse/Lever public boards use unauthenticated GET endpoints. Gmail requires the installed GWS executable, existing OAuth credentials, and an unlocked keyring. `gws auth status` checks local credential readiness; it does not retrieve Gmail messages. Job Radar does not start login or change credentials.

The default live source budget is at most 8 Brave requests and 3 Himalayas requests. The project estimates one Brave API credit per request, so 8 requests may consume 8 credits. Monetary cost and remaining account allowance must be checked in the Brave account before approval. Adding `--ats` allows up to 10 ATS requests including Lever pages. Adding `--gmail` allows up to 40 explicit GWS invocations; that count can include one label lookup, message-list pages, and message gets, and is not an exact underlying HTTP count. The applicable Google Workspace billing configuration is not independently verified. Do not assume a live combined run is cost-free without checking the relevant account settings.

Discovery runs now choose a unique dated directory under `output/discovery/` when `--output-dir` is omitted. Explicit `--output-dir` remains supported, but if that directory already contains Job Radar artifacts the command stops without overwriting them. Use a new directory for each run. Generated outputs remain ignored by Git.

Generate the local daily review without discovery or database mutation:

```sh
job-radar --offline --daily-review --db-path output/mvp-v2.1-live-test/history.sqlite3 \
  --review-window-days 7 --review-limit 30 \
  --output-dir output/mvp-v3-review/2026-12-22
```

The report reads SQLite in read-only mode and writes `review.md` and `review.json`. If `--output-dir` is omitted, it chooses a unique dated directory below `output/daily-review/`. Explicit report directories containing either review artifact are rejected. Baseline classification totals are shown separately from the report window, personal-state filters, and detail limit. The detail priority is Recommended, Stretch opportunity, then relevant verification leads. Other verification records and records with unknown relevance are counted but not presented as actionable leads. Active application follow-ups are listed separately with overdue/today/upcoming buckets using the configured candidate timezone; terminal applications are omitted. Application notes and CV/cover-letter references are not exported. Reports do not include the database path or other local absolute paths.

Each observation stores a format-versioned, sanitized classification snapshot: relevance or explicit unknown, disposition, role category, safe classification/verification reasons, existing score/confidence fields, and source provenance. Snapshot metadata is excluded from vacancy content hashes, so classification-only changes do not mark vacancy content as updated. Unavailable classification rules versions remain absent. Raw Gmail data, credentials, personal profile lists, and candidate-specific technology match strings are not included.

For schema v2 databases, use `--db-init` followed by explicit backfill. Backfill requires the target database and (for a copied database) the original evidence database path. Dry-run is read-only. Evidence must come from that run's recorded output directory, name the same database and run in `report.md`, and match the exact observation ID, content hash, disposition, and change type in `jobs.json`. Missing evidence stays unknown; ambiguous or conflicting evidence is skipped and counted. Existing snapshots are never overwritten. Example on an isolated copy:

```sh
job-radar --db-init --db-path output/isolated/history.sqlite3
job-radar --offline --backfill-classification --dry-run \
  --db-path output/isolated/history.sqlite3 \
  --evidence-db-path output/original/history.sqlite3
job-radar --offline --backfill-classification \
  --db-path output/isolated/history.sqlite3 \
  --evidence-db-path output/original/history.sqlite3
```

After backfill, daily review reads classification only from SQLite and no longer opens historical report files. A database-only backup is sufficient for report reproduction once required snapshots are populated. Retain historical reports until backfill is complete; unavailable or unverifiable historical evidence remains unknown.

The report window uses last-seen timestamps. Older actionable records appear in a separate backlog summary and do not consume the recent detail limit. Detailed backlog entries are opt-in and limited independently:

```sh
job-radar --offline --daily-review --db-path output/isolated/history.sqlite3
job-radar --offline --daily-review --include-backlog --backlog-limit 15 \
  --db-path output/isolated/history.sqlite3
```

The recent limit defaults to 30; backlog detail defaults to 15. Backlog order is Recommended, Stretch opportunity, then relevant verification, with the existing score, confidence, and vacancy-ID tie-breakers. Skipped/archived vacancies, active applications, unrelated or unknown-relevance records, and terminal applications without an interested/shortlisted review are excluded. Older postings are not assumed open: each backlog entry asks the user to verify current availability. The always-present summary reports eligible counts, categories, detail omissions, and first-seen range. Shortlisted/interested vacancies remain visible when older. Follow-ups are independent of both limits.

The JSON report adds `backlog_summary`, `backlog_entries`, `follow_ups`, and `report_format_version: 2`; these additions are additive. Markdown and JSON derive from the same sanitized report model. Pattern-based contact/path redaction is not exhaustive; known tracking query parameters are removed by URL canonicalization, but opaque personalized tokens embedded in unusual URL paths may not be detectable.

The report now uses URL-aware export validation: public LinkedIn and Himalayas vacancy IDs/slugs, Indeed `jk` identifiers, and supported ATS identifiers are retained after tracking parameters are stripped. URLs with credentials, unsupported structures, or token-like paths are unavailable and receive a manual search hint; phone-number redaction applies to ordinary text, never to a validated URL. New optional classification snapshot properties retain vacancy-derived technology and experience requirements, seniority, and geographic classification when present in the source artifact. Older snapshots without those properties display unknown evidence. Descriptions are excerpted to a bounded length and visibly marked when truncated. No candidate technology matches are exported.

### Explicit Google Drive report upload

Drive uploads are separate, opt-in operations. Report generation never uploads automatically. Planning validates the selected `review.md`/`review.json` pair locally and makes no subprocess or network calls:

```sh
job-radar --plan-drive-upload --report-dir output/daily-review/2026-12-23
job-radar --upload-review --report-dir output/daily-review/2026-12-23 --live
job-radar --upload-review --report-dir output/daily-review/2026-12-23 --live --max-drive-requests 20
```

The default `config/drive.toml` keeps upload disabled and has no root folder configured. Put the private My Drive `Job Radar` folder ID in ignored `config/drive.local.toml`, or pass `--drive-root-folder-id`. Do not commit local folder identifiers or personal account addresses. Without a trusted-account list, the existing owner-only policy remains in force. To allow a second personal account, use a local-only policy like:

```toml
[drive]
enabled_by_default = false
root_folder_id = "<your-private-Job-Radar-folder-id>"
max_requests = 20
trusted_accounts = ["owner@example.invalid", "delegate@example.invalid"]
permitted_roles = ["owner", "writer"]
```

Replace the example addresses and folder ID locally; do not commit them. Drive role `writer` corresponds to editor access. The permission owner must match the authenticated GWS user, confirmed from Drive's `owners[].me` metadata. Every non-deleted permission on the root, each destination folder, and both report files must be an individual user in `trusted_accounts` with an allowed role. Public, domain, group, missing grantee email, unknown accounts, unsupported roles and unverifiable permission metadata stop the upload. Inherited permissions are checked on every page and accepted only when the grantee and effective role pass the same policy. A `shared: true` flag is accepted only with a non-empty explicit allowlist and a complete passing permission set. Account addresses are not placed in receipts or diagnostics. Job Radar never changes sharing.

Upload rejects symlinked paths/files, malformed or inconsistent report pairs, unsupported JSON formats, and files over 2 MiB each. It uploads only those two files; it never selects arbitrary files from the directory. Review reports before upload because pattern-based sanitization cannot guarantee detection of all private content.

The destination is resolved under the configured root as `Daily Reports/YYYY/MM/YYYY-MM-DD`, using the report's `as_of` date converted through its declared local timezone. Folder lookup is scoped to the expected parent. Duplicate folder names, shared drives, public/shared permissions, or unexpected access stop the upload; Job Radar never changes sharing. For ordinary My Drive items, Google documents `permissionDetails[].inheritedFrom` as populated only for shared-drive items. Therefore `inherited: true` without `inheritedFrom` is accepted only after the item is verified as My Drive and every effective permission still passes the configured account, type, role, and owner checks. Malformed details or a supplied `inheritedFrom` on a verified My Drive item remain rejected. See Google's [Permission resource](https://developers.google.com/workspace/drive/api/reference/rest/v3/permissions) and [sharing guide](https://developers.google.com/workspace/drive/api/guides/manage-sharing).

Drive permission validation checks the top-level permission role as the effective role, then independently checks every supplied `permissionDetails[].role` against the configured permitted roles. Each detail must include a Boolean `inherited` value, a nonempty `permissionType` string, and a permitted role. A trusted account may have multiple detail roles, including an inherited role and a direct role; a role difference alone is not treated as contradictory, and Job Radar applies no role-precedence rule. Detail roles do not establish ownership: ownership is verified from the file's authenticated owner metadata and the matching top-level owner permission. The GWS application allowlist permits only `drive files get`, `drive files list`, `drive files create`, and read-only `drive permissions list`. File creation uses GWS `--json` metadata and `--upload`; commands use argument arrays and bounded subprocess timeouts.

### MVP v4.0 daily pipeline orchestration

The daily pipeline composes the existing collectors, persistence, local review renderer, and Drive uploader. MVP v4.1 adds optional local systemd scheduling around this existing pipeline. Live collection and upload require explicit authorization; planning and status inspection are offline:

```sh
job-radar --plan-daily
job-radar --daily --live
job-radar --daily --live --skip-upload
job-radar --resume-daily 12345678-1234-1234-1234-123456789abc --live
job-radar --pipeline-status
job-radar --pipeline-status 12345678-1234-1234-1234-123456789abc
```

Default source selection is Gmail, Himalayas, and enabled Greenhouse/Lever boards. The upper bounds are 40 explicit Gmail GWS invocations and 30 messages, 3 Himalayas requests, 10 combined ATS requests, and 20 explicit Drive GWS invocations. Brave and LLM APIs are disabled. Effective budgets are the minimum of these daily bounds and existing source/Drive/Gmail limits. Gmail and Drive have separate invocation counters. These are explicit GWS process calls, not exact underlying HTTP requests; GWS may perform token or internal work. No automatic retry is introduced.

`config/daily.toml` contains non-private defaults. Optional local overrides belong in ignored `config/daily.local.toml`, using the same `[daily]` keys. Do not add Brave or raise any hard maximum. The daily run uses configured source rotation, enabled ATS boards, Gmail label/sender restrictions, the trusted Drive policy, and the existing request accounting. `--plan-daily` validates local configuration, executable availability and paths without creating a database or state directory and without network/subprocess calls. A local preflight cannot prove remote authentication, keyring availability, API quota, service availability, or Drive permissions.

Before the first daily run, initialize the intended database explicitly and migrate it explicitly when needed:

```sh
job-radar --db-init --db-path data/job-radar.sqlite3
job-radar --plan-daily
job-radar --daily --live
```

Daily execution refuses a missing database and never creates or migrates it. Use `--db-path` and `--output-dir` for an isolated test. The output directory must not already contain `review.md` or `review.json`; prior artifacts are never overwritten. Markdown and JSON are built from a single explicit read-only SQLite transaction. State manifests are atomically written with owner-only permissions beneath ignored `output/daily-pipeline-runs/` (override with `--pipeline-state-dir`). They contain stage state, bounded request counts, run IDs, local artifact paths/hashes, and sanitized upload receipts, never credentials or raw messages.

Pipeline runs acquire nonblocking Linux advisory locks for the resolved database and state directory. This prevents overlapping orchestration runs sharing either target and is released by the OS after process termination. Standalone discovery/application commands do not participate in these locks, so avoid running them concurrently against the same database.

Exit codes: `0` complete (including successful zero-vacancy collection), `1` failed, `2` invalid/preflight/recovery request, `3` partial source or upload outcome, and `130` interrupted. Partial source success is persisted and reported with warnings; if every source fails, no fresh review report is published. Persistence failure stops before reporting. Report failure preserves committed discovery and can be resumed. Upload failure preserves local reports and state. `--resume-daily` only resumes after discovery and persistence are durably complete; it never repeats collection or persistence. It verifies the same database, run, configuration fingerprint, report date, and artifact hashes. If request use was uncertain at interruption, the affected budget remains reserved and resume refuses to retry. The daily report is regenerated from the current database using the original reference date; historical database snapshots are not reconstructed. If another discovery run has since become the latest database run, report recovery stops as ambiguous.

`--skip-upload` still performs discovery, persistence, and review generation. The existing desktop session, NVM PATH, and unlocked keyring may be required for Gmail/Drive GWS calls. No authentication is initiated or changed. Standard Tier and zero-additional-cost restrictions remain in force; Drive and Gmail budgets are separate. The pipeline remains an orchestration layer and adds no automatic applications or new sources.

Each upload is capped at 20 explicit GWS invocations (configurable only from 1 to 20); every attempted invocation, file-list page, and permission page counts, and no application retry occurs. A first upload can use the full budget when creating all four folders and both files with permission checks; pagination can exhaust the cap earlier and stops safely. This is not an exact HTTP/token-refresh count because GWS may perform internal work. Existing files are never overwritten or deleted. Identical report pairs are skipped after metadata, ownership, complete permissions, SHA-256 app properties, size, and remote MD5 checks match. Changed same-day pairs use `review-r<full-pair-sha256>.md/json` revision names; partial pairs can resume using the same pair identity. Newly created folders and report files are checked before completion. A private receipt is written under ignored `output/drive-upload-receipts/` with hashes, IDs, file outcomes, invocation count, and sanitized errors.

Drive use is limited to the existing Google Workspace Standard Tier. The user reported confirming in Google Cloud Console that no billing account is linked; Job Radar does not inspect billing configuration. Do not link billing, activate trials, use Scaled Tier, request quota increases, or purchase storage. Quota, storage, authentication, permission, malformed-response, or timeout errors stop without retries. GWS requires the existing desktop/keyring session and NVM PATH. No credentials or OAuth settings are changed.

The installed GWS 0.22.5 package's local README documents `drive files list --params` and `drive files create --json ... --upload`. The local schema for `files.get` and `permissions.list` was not available without GWS discovery; live support for those read-only commands remains unverified and must be checked before the first authorized upload. An attempted `gws drive --help` during implementation hit a DNS-blocked discovery lookup before an API request completed; no Drive operation was made.

### MVP v4.1 local systemd scheduling

Scheduling is implemented as a user-level systemd oneshot service and persistent timer. It is deliberately not installed or activated by Job Radar. The default timer expression is `*-*-* 08:00:00 Asia/Makassar`; `Persistent=true` permits one missed event to fire when the user manager becomes available, and `WakeSystem=false` does not wake a sleeping laptop. It does not replay every missed date. Activating a persistent timer can cause an immediate run, so inspect the configuration and diagnostics before enabling it.

Copy `config/scheduler.example.toml` to ignored `config/scheduler.local.toml`, replace each placeholder with a verified absolute local path, then restrict it to the user:

```sh
cp config/scheduler.example.toml config/scheduler.local.toml
chmod 600 config/scheduler.local.toml
```

The config selects the checkout, Conda `bin`, NVM `bin`, `job-radar`, GWS, existing database, pipeline output/state and scheduler state directories, local session runtime/bus/Wayland socket, calendar expression and timeout. It points at the existing `config/daily.toml`; the scheduler does not define a second budget set. Keep any intentionally reduced budgets in ignored `config/daily.local.toml`. The effective local configuration verified for this implementation has Gmail 5 messages/7 explicit GWS invocations, Himalayas 3 requests, ATS 2 requests, Drive 20 explicit GWS invocations, and Brave disabled. Job Radar reads those settings without modifying them or raising their limits.

Offline planning does not create the database or state directories and makes no external requests:

```sh
job-radar --plan-scheduler --scheduler-config config/scheduler.local.toml
job-radar --scheduler-diagnose --scheduler-config config/scheduler.local.toml
job-radar --render-scheduler --scheduler-config config/scheduler.local.toml \
  --scheduler-unit-dir output/scheduler-units
job-radar --validate-scheduler-units --scheduler-unit-dir output/scheduler-units
```

The diagnostic checks executable paths, configured runtime/bus/Wayland sockets, the active graphical-session target, existing compatible schema-v3 database and daily plan. It queries the standard `org.freedesktop.secrets` D-Bus service with bounded read-only calls: resolve the `default` alias and read the collection `Locked` property. It does not depend on a specific provider, read secret contents, or unlock a collection. An unlocked collection is only a local readiness signal; GWS credential access/authentication is not proven until a separately authorized bounded live run. Lingering can leave the user manager running after logout, when these session checks should prevent discovery from starting.

Render and validate first, then install to the user unit directory. Installation refuses to overwrite files and does not reload, enable, or start anything:

```sh
job-radar --install-scheduler --scheduler-config config/scheduler.local.toml
systemctl --user daemon-reload
systemctl --user enable --now job-radar-daily.timer
```

These are separate, deliberate activation commands; do not run them until ready for a persistent timer. To disable it and inspect operation:

```sh
systemctl --user disable --now job-radar-daily.timer
systemctl --user status job-radar-daily.timer job-radar-daily.service
systemctl --user list-timers job-radar-daily.timer
journalctl --user -u job-radar-daily.service -n 100 --no-pager
job-radar --pipeline-status
job-radar --scheduler-diagnose --scheduler-config config/scheduler.local.toml
```

After stopping/disabling, remove only unchanged Job Radar-managed unit files and reload the manager:

```sh
job-radar --uninstall-scheduler --scheduler-unit-dir "$HOME/.config/systemd/user"
systemctl --user daemon-reload
```

The scheduled service runs `--scheduled --live` with explicit Python/CLI/GWS paths, repository working directory, configured PATH, user bus/runtime environment, 15-minute maximum, SIGINT termination, no restart, no automatic network retry and no automatic resume. Exit 0 is complete, 1 failed, 2 invalid/unsafe setup, 3 partial, 4 intentional preflight/same-day skip (accepted by systemd as a successful skip), and 130 interrupted. Stage details remain in the existing pipeline manifests and journal.

Before possible external work, a private atomic scheduler guard is written for the actual Asia/Makassar date and resolved database. It prevents another scheduled attempt for that date after complete, partial, failed or interrupted execution. A known preflight skip that consumed no external requests can be retried. Ambiguous state or an unresolved same-day pipeline stops conservatively. The guard does not block future dates and offers no force bypass. Manual daily/resume commands retain their existing behavior; the scheduled lock does not coordinate independently invoked standalone commands, which should not run concurrently against the database.

Systemd may defer execution while the laptop sleeps or is off; it does not wake the device. A missed event can run once after the user manager becomes available, but session, network, keyring, remote authentication, quota and service availability can still prevent success. No credentials are changed and no interactive authentication is started. No scheduler installation or activation was performed during implementation validation.

Daily Markdown begins with latest run/source health, application follow-ups, preparing applications, and a compact overview of stable vacancy IDs. Detailed entries distinguish actual posting date from first/last discovery timestamps and include available role evidence. Long geographic lists are summarized for display while the sanitized source location remains in JSON; a country appearing in a broad list does not itself establish eligibility. Omitted entries include compact title/employer/location and a safe link or manual search hint. Gmail display correction only splits a combined employer/location value when the employer token and Indonesian location both match existing offline validation; recruitment badges are not employers, and unsupported employer names remain unknown. These are display/parser corrections only and do not rewrite historical observations or identities.

For first integration checks, use a fresh ignored database and small source limits:

```sh
job-radar --db-init --db-path output/mvp-v2.1-live-test/history.sqlite3
job-radar --live --gmail-only --max-gmail-messages 5 --max-gmail-requests 7 \
  --persist --db-path output/mvp-v2.1-live-test/history.sqlite3 \
  --output-dir output/mvp-v2.1-live-test/gmail-run-a
job-radar --live --gmail-only --max-gmail-messages 5 --max-gmail-requests 7 \
  --persist --db-path output/mvp-v2.1-live-test/history.sqlite3 \
  --output-dir output/mvp-v2.1-live-test/gmail-run-b
job-radar --db-status --db-path output/mvp-v2.1-live-test/history.sqlite3
job-radar --history --db-path output/mvp-v2.1-live-test/history.sqlite3
```

These commands are examples only; live execution requires explicit user approval. Review the first report before the second run. If collection is partial or the process is interrupted, inspect run status and errors before repeating. A live Gmail attempt can fail immediately if the system keyring is locked.
