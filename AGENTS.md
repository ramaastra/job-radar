# Project rules

- Keep the project a small Python CLI; local single-user SQLite persistence is now approved. Do not add database servers, services, or automated applications.
- Use Python 3.12+, HTTPX, python-dotenv, and pytest; mock external APIs in tests.
- Never commit secrets, personal data, or generated output. Do not log credentials.
- Preserve missing and uncertain data; never present search indexing or update dates as posting dates.
- Respect source terms and do not scrape job sites.
- Make bounded requests with timeouts; only use pagination documented by the provider and count every page against a hard budget. Do not retry automatically.
- Run relevant tests before each meaningful checkpoint and use Conventional Commits.

## POC v2 implementation notes

- Keep the source registry in `config/sources.toml` and candidate preferences in `config/candidate.toml`; validate changes with `load_sources()` and `load_profile()`.
- Only `brave_search`, `himalayas_api`, and disabled `candidate_only` methods are recognized. Do not mark a source integrated based only on its registry entry.
- Keep Brave requests bounded at 8 maximum. `--plan`, `--dry-run`, and `--replay` must not call external APIs.
- Replay raw response files without changing the input directory; generated output belongs outside version control.
- Preserve explicit unknowns for dates, location eligibility, and seniority. Keep scoring reasons and exclusions machine-readable.

## POC v3 direct ATS notes

- Keep employer board IDs in `config/companies.toml`; a source registry entry is not evidence that a board exists. Enabled entries require verification evidence.
- Direct ATS discovery is opt-in (`--ats` to add it to normal discovery, or `--ats-only` to avoid Brave/Himalayas requests). Its total request limit defaults to 10 and includes documented Lever pages. Planning and replay remain offline.
- Use only Greenhouse Job Board API and Lever Postings API for live aggregation. Ashby states it does not support tools aggregating public Job Postings API postings; keep Ashby network access disabled and use its adapter only for offline fixtures unless terms change or permission is obtained.
- Preserve provider raw responses separately. Do not infer remote country eligibility from a remote flag or a company’s headquarters. Keep provider posting and update timestamp semantics distinct.

## POC v4 Gmail discovery and cost controls

- Gmail discovery is opt-in (`--gmail` or `--gmail-only`) and uses the installed Google Workspace CLI (GWS) through a bounded Python subprocess. Never invoke live GWS during ordinary tests or offline replay.
- Permit only `gmail users labels list`, `gmail users messages list`, and `gmail users messages get` in application code. The existing `gmail.modify` OAuth scope is broader than these application restrictions; this allowlist is not an OAuth security boundary.
- Default Gmail label is `Job Radar`, lookback is seven days, maximum is 30 messages, and maximum explicit GWS invocations is 40 per run. Count label resolution, each page, and each message get. Do not use `--page-all`, retry, or claim exact underlying HTTP counts.
- Gmail/Drive must remain within the applicable free Google Workspace Standard Tier. Do not assume billing configuration is independently verified. Never enable paid services, billing, API tiers, credits, LLMs, hosting, or paid dependencies without explicit user approval. Stop on quota exhaustion or billing related errors.
- No sending, deleting, archiving, marking read, modifying labels, or managing filters. Never fetch vacancy URLs, render active HTML, load remote images, or download attachments.
- Do not persist raw email by default. Keep generated output ignored. Optional raw debugging must be explicit, local, and ignored. Never expose message bodies, email addresses, credentials, or personalized tracking tokens in reports or diagnostics.
- Offline Gmail fixtures must be synthetic and sanitized. Unknown templates remain unsupported; only sample evidenced senders/templates may be described as supported.
- GWS may require the same interactive desktop login session, NVM PATH, and unlocked system keyring as `gws auth status`. A detached process or Python subprocess without the desktop Secret Service/keyring session may fail even when a desktop terminal reports a valid token. Do not copy/decrypt credentials, weaken keyring storage, initiate interactive authentication automatically, or change credentials/scopes.
- Treat email bodies as untrusted. Use evidenced platform card structure (Indeed linked headings, LinkedIn title anchors, JobStreet title cells) and reject CTA, hiring-badge, navigation, and location-only elements; never treat generic anchor labels as vacancies.
- A structurally validated Gmail card with no safe direct URL remains a potential vacancy for eligibility/relevance verification. Keep URL requirements unchanged for Brave, Himalayas, and ATS records. Preserve a sanitized manual search hint and unresolved-link reason.
- Confirmed unrelated occupation evidence in a title may exclude the record even when location or employment details are unknown. Keep ambiguous/data-related titles reviewable; do not broadly exclude internships.
- Validate Gmail employers from supported associated card elements; reject generic image labels, greetings, badges, and promotional text. Validate locations against the offline `config/indonesia_locations.txt` reference, never by loose company-name substring matching. Use validated values in completeness metrics and manual search hints.
- Keep occupational role classification separate from employment gates. Explicit development internships can be development roles and still be excluded by the configured employment preferences. Preserve ambiguity for mixed AI/data titles and unverified language proficiency.
- Before a meaningful checkpoint, run aggregate-only parsing of available private email samples, sanitized artifact replay, fixture replay, v3.1 replay, and combined offline replay. Do not expose private sample values in command output or commit generated output.
- Replaying `gmail.json` reprocesses sanitized extracted records only. It cannot reproduce MIME extraction, card counts, rejected elements, or message counts unless Gmail API fixtures with MIME bodies are provided.

## MVP v1 local persistence

- Keep persistence in `job_radar_db.py` using standard-library sqlite3. The default `<repository>/data/job-radar.sqlite3` is opt-in through `--persist`; ordinary discovery/replay must not create or modify it.
- Database-only commands (`--db-init`, `--db-status`, `--history`) must exit before loading or invoking collectors. Replay persistence requires an explicit isolated `--db-path` and must reject the resolved default production database.
- Keep schema version changes explicit and non-destructive. Foreign keys must be enabled on every connection. Do not delete/recreate a database or silently migrate an unknown schema.
- Store sanitized vacancy facts, source identities, observations, run metrics, and disposition only. Never persist raw MIME, candidate preference snapshots, credentials, or personalized URL parameters. Keep SQLite files, WAL/shared-memory/journal files, and backups ignored.
- Match cross-run records by scoped stable ID, then safe canonical vacancy URL, then exact title/employer/location/description fingerprint within compatible source context. Do not merge on title similarity alone; retain ambiguous records and report identity conflicts.
- Exclude scoring, candidate evidence, role/eligibility classification changes, runtime metadata, and output paths from vacancy content hashes. Preserve earlier reliable employer/location/URL fields when later observations are missing or contradictory; report conflicts.
- Insert run history as `running` before collection. Finalize only after the vacancy/source/observation transaction commits. Failed writes must roll back and preserve generated JSON/Markdown; unfinished runs remain visibly interrupted.
- Back up only the local database, while Job Radar is stopped, using a local protected destination. Do not sync database files to cloud or commit them.
- All persistence acceptance tests and replay runs must use temporary or explicitly isolated database paths. Do not populate the default database or run collectors during offline validation.

## MVP v1.1 execution and observation identity

- Live discovery requires `--live`. A bare invocation is safe and prints guidance. `--live` conflicts with `--offline`, replay, fixtures, planning, listing, and dry-run. Only `--live` may enter source collectors.
- Replay is offline and must never fall through into collection. Validate the replay directory and required input files before source loading or collector setup. Gmail/ATS fixture arguments require `--replay`; never interpret fixture paths as live authorization.
- Use `--offline` for replay/fixture validation. Offline selectors must not invoke Brave, Himalayas, ATS, Gmail, or GWS. Database-only commands run before collectors.
- Run Python/tests with `<local-path>/miniconda3/envs/job-radar/bin/python` and the CLI with `<local-path>/miniconda3/envs/job-radar/bin/job-radar`; leave the stale `<local-path>/.local/bin/job-radar` installation untouched. If reinstalling is required, use only `python -m pip install -e . --no-deps --no-index --no-build-isolation`.
- Pytest has application-level socket and GWS subprocess tripwires. They are not OS network isolation; keep test transports and collector functions mocked.
- A Gmail source-observation identity may be persisted only as a local SHA-256 digest over the Gmail message identity, platform, and a stable vacancy/card identity. Never persist the raw Gmail message ID or MIME body. Card position alone is forbidden; when no stable card evidence exists, leave source observation identity unknown.
- Replay-only deterministic identities must use an explicit replay namespace and never masquerade as vacancy IDs or live Gmail identities. Sanitized artifacts without original message IDs cannot establish historical Gmail source-observation identity. Do not claim repeated live Gmail identity behavior from replay-only evidence.
- Keep vacancy identity matching conservative. A repeated message/card is the same source observation; a different email/source is a separate observation. Do not merge different emails on title similarity alone. Identical sanitized replay records may use replay-scoped identity to avoid duplicate replay accumulation without proving live-source identity.
- The existing SQLite schema remains version 1 if changes fit existing `vacancy_sources` identity columns. Any future schema changes require a non-destructive migration and preservation of existing IDs, observations, and provenance.
- No paid service, dependency, billing, API tier, credit, LLM, hosting, or cloud database may be introduced without explicit approval. Offline acceptance must not access the production database.

## MVP v2 local application tracking

- SQLite schema is version 3. `--db-init` is the only command that creates a missing database or migrates schema v1/v2; read-only and tracking commands must not silently create or migrate. Migrations are transactional, non-destructive, and preserve all existing discovery identities, IDs, observations, run history, reviews, applications, and events.
- Keep automated vacancy classification, personal review (`unreviewed`, `interested`, `shortlisted`, `skipped`, `archived`), and application progress (preparing through terminal outcomes) independent. Discovery never overwrites review events, application state, notes, dates, references, or history.
- Manual vacancy entry and all review/application/list/detail/follow-up commands are local-only. Route them before discovery collectors and reject incompatible `--live`, replay, fixture, and persistence combinations. `--apply` records locally and must never submit externally.
- Review and application histories are append-only. Application state and matching history events must change in one transaction. Do not infer application progress, closure, rejection, submission date, or follow-up from discovery or elapsed time.
- Terminal application states are accepted, rejected, and withdrawn. Require explicit `--reopen` or `--correct-status` for a terminal transition. Prevent duplicate active applications; require `--reapply` to create another attempt after a terminal application.
- Use the candidate timezone for current local dates and follow-up comparisons. Store unknown submission dates as NULL; setting a status to applied now may record today's configured local date. Document references are strings only and must never be opened, fetched, uploaded, or checked online.
- Manual vacancy identity remains conservative: reuse exact verified canonical URLs or an existing strong identity; never merge title-only matches. Preserve provenance and application relationships during metadata corrections.
- Keep database files, sidecars, backups, private notes, document references, and generated outputs ignored by Git. Tests use synthetic data and temporary/ignored databases only; never populate the production database during validation.
- Keep the no-additional-cost policy. Do not add a service, dependency, external integration, scheduler, or automated application action.

## MVP v3 local daily review

- `--daily-review` is local-only. Read the SQLite database using a read-only connection; do not create, migrate, or modify it. Missing databases require an explicit prior `--db-init`.
- Derive consolidated disposition totals using the shared latest-observation-per-vacancy semantics in `job_radar_db.status()`. Count each vacancy once and retain an explicit unclassified category for manual vacancies.
- Persist a nullable classification snapshot on every automated observation, with a format version, relevance or explicit unknown, disposition consistency, safe reasons, verification requirements, score/confidence, and source provenance. Snapshot metadata must not affect vacancy content hashes. Do not store raw Gmail content, personalized tracking tokens, or private candidate configuration.
- Daily review uses snapshots from SQLite only; do not read historical discovery artifacts at runtime. Missing, unsupported, or disposition-conflicting snapshots stay unknown and are not actionable. Backfill is explicit, offline, transactional, and requires exact run/database/observation/identity/content/disposition evidence from retained outputs. Never recalculate historical classifications or overwrite existing snapshots.
- Prioritize Recommended, then Stretch opportunity, then relevant verification leads. Preserve stable score/confidence/ID tie-breakers within categories. Keep other and unknown-relevance verification records out of actionable sections.
- Keep a separate older actionable backlog. Summary is always present; details require `--include-backlog` and use an independent default limit of 15. Recent entries default to 30. Backlog precedence matches recent priority; exclude skipped/archived, active applications, unknown/unrelated classification, and terminal applications unless the review state is interested/shortlisted. Never infer vacancy closure from age; label availability as needing verification.
- Keep baseline category totals separate from report-window, personal review, terminal application, and detail-limit filtering. Do not alter recommendation scoring based on personal review or application state. Include active due follow-ups separately; exclude terminal applications and use the configured candidate timezone.
- Reports are local and private. Never expose email bodies, credentials, personal candidate configuration, tracking tokens, absolute local paths, private application notes, or document references. Sanitize contact details in vacancy fields. Markdown and JSON must derive from the same sanitized summary object.
- Export vacancy URLs with structured URL parsing and platform-aware validation. Never run generic phone redaction over a URL; preserve supported public numeric IDs, slugs, and ATS UUIDs. Strip tracking query parameters, reject credentials/unsafe or opaque token-like paths, and use a search hint when no safe URL remains. Keep ordinary-text email/phone/path redaction.
- Report only qualification evidence already present in sanitized vacancy facts or versioned snapshots: bounded descriptions, vacancy requirements, experience, seniority, employment, arrangement, posting date, salary, classification reasons, verification requirements, score/confidence. Do not expose candidate matches/preferences or infer missing evidence. Do not add a schema migration for report presentation.
- Correct Gmail display metadata only from validated source structure. Reject actively-recruiting badges and geographic values as employers; split a combined employer/location string only when both parts independently validate. Do not rewrite stored historical records or identities for presentation.
- Put follow-ups and preparing applications near the report start, then a compact stable-ID overview. Show first seen, last seen, and actual posting date separately in candidate-local time. Keep omission details compact and preserve independent backlog behavior. Summarize long geographic lists without inferring eligibility from country membership alone.
- Schema v3 stores nullable versioned classification snapshots per observation. Historical snapshots may be backfilled only by the explicit offline command from exact run-associated database and report evidence; missing or conflicting evidence remains unknown. Daily review is database-only after migration/backfill. Read-only report generation never migrates.
- Discovery defaults to a unique dated output directory. Any explicit discovery or report output directory that already contains Job Radar artifacts must fail without overwriting. User-selected output paths remain supported when collision-free.
- Offline report validation uses the isolated live database read-only and synthetic/temporary mutation tests. No source collector, GWS command, network request, or production database write is part of report generation.

## MVP v3.1 explicit Drive report upload

- Drive uploads are opt-in through `--upload-review --report-dir PATH --live`; planning uses `--plan-drive-upload --report-dir PATH` and performs no subprocess or network operation. Never upload automatically after report generation. Reject combinations with discovery, replay, persistence, database mutation, or vacancy-tracking commands.
- Upload only a validated `review.md`/`review.json` pair rendered from the same schema-v2 sanitized report model. Require regular non-symlink files and directories, valid date/timezone provenance, at most 2 MiB per file, strict recognized JSON keys, and sanitizer-idempotent JSON. Do not upload other directory contents.
- Keep the root folder ID and optional `trusted_accounts` / `permitted_roles` in ignored `config/drive.local.toml` or pass an explicit root-ID CLI override. With no trusted accounts, allow only the authenticated owner. In allowlist mode, the owner must still match Drive `owners[].me`; every returned permission on the root, all destination folders and report files must be an individual explicitly trusted account with a configured permitted role. Request and validate `type`, `role`, `emailAddress`, and inherited-permission details across all pages. Reject public, domain, group, unknown, missing-identity, unsupported-role, shared-drive, or unverifiable access. `shared: true` is allowed only in allowlist mode after all permission checks pass. Never log or receipt email addresses and never change sharing.
- Google's Permission resource documents `permissionDetails[].inheritedFrom` as populated only for shared-drive items. On an item verified as ordinary My Drive, `inherited: true` may therefore appear without `inheritedFrom`; accept that shape only after validating every effective permission and authenticated ownership. Continue rejecting malformed details, contradictory values, and a populated inheritance source on a verified My Drive item. Shared drives remain rejected.
- Validate each top-level permission's effective role against configured permitted roles, and validate each present `permissionDetails[].role` independently against the same role allowlist. Do not require detail roles to equal the top-level effective role: a trusted account may have multiple legitimate permission details with different roles. Detail roles never establish ownership; use authenticated `owners[].me` metadata and the matching top-level owner permission.
- When `permissionDetails` is supplied, require each detail to contain a Boolean `inherited`, a nonempty `permissionType` string, and an allowed role. Do not invent an enum or precedence rule for detail roles without authoritative evidence.
- Generic local configuration syntax (use placeholder values only in docs/tests):

  ```toml
  [drive]
  enabled_by_default = false
  root_folder_id = "<local-private-folder-id>"
  trusted_accounts = ["owner@example.invalid", "delegate@example.invalid"]
  permitted_roles = ["owner", "writer"]
  ```

  `writer` is Drive's editor role. The owner address must be the authenticated GWS user's address; every configured account is explicitly trusted for only the listed roles.
- Resolve only the parent-scoped `Job Radar/Daily Reports/YYYY/MM/YYYY-MM-DD` hierarchy. Reject duplicate folder names and conflicting remote metadata.
- Drive GWS allowlist is limited to `drive files get`, `drive files list`, `drive files create`, and read-only `drive permissions list`. Use argument arrays with `shell=False`, bounded timeout/output, explicit pagination, no `--page-all`, no retries, and a maximum 20 explicit invocations per upload. GWS may do internal HTTP/token work, so do not claim exact underlying request counts.
- Use SHA-256 report-pair/file identity plus remote metadata, size, and MD5 verification. Identical pairs are reused; changed same-day pairs get deterministic `review-r<full-pair-sha256>` names; partial pairs resume without overwriting. Never delete or replace Drive files. Keep a restrictive local receipt only under ignored `output/drive-upload-receipts/`.
- Never upload databases, raw discovery/Gmail inputs, configs, CVs, cover letters, private notes, or arbitrary files. Inspect reports before upload; pattern-based sanitization is not exhaustive. Stop on authentication, keyring, quota, storage, permission, timeout, or malformed-response failures. Do not initiate auth, change scopes, alter sharing, or add services.
- Drive remains within Google Workspace Standard Tier. The user reported a Google Cloud Console check showing no linked billing account; do not infer or change billing state. Never link billing, start a trial, enable Scaled Tier, request quota increases, or purchase storage. Permission pages share the 20-call budget; validation can consume the full budget when all four folders and both files are newly created, and pagination may exhaust it.
- For GWS 0.22.5, the installed package README locally documents `drive files list --params` and `drive files create --json ... --upload`. Local schemas for `files.get` and `permissions.list` were unavailable without a discovery lookup, so their live syntax remains unverified until a separately authorized check. `gws drive --help` can attempt network discovery and must not be run as an assumed-offline check.

## MVP v4.0 daily orchestration

- `--plan-daily` is offline; `--daily` and `--resume-daily RUN_ID` require `--live`. Keep bare invocation safe. `--pipeline-status [RUN_ID]` is read-only. Reject combinations with standalone collection, replay, persistence, tracking, report, or upload modes before collectors.
- The default `config/daily.toml` selects Gmail, Himalayas, and enabled Greenhouse/Lever boards. Brave and LLM APIs are disabled. Upper bounds are Gmail 40 explicit GWS invocations / 30 messages, Himalayas 3 requests, ATS 10 combined requests, Drive 20 explicit GWS invocations. Existing stricter limits win; never silently expand these limits. Gmail and Drive budgets are separate and do not represent underlying HTTP/token requests.
- Daily execution requires an already initialized schema-v3 database. It does not create or migrate a missing/incompatible database; use explicit `--db-init` first. Planning must not create a database, state directory, or output directory.
- Execute stages in order: local preflight/locks, bounded discovery, persistence, daily review from SQLite, then optional Drive upload. All-source failure stops before publication; partial success is preserved and labeled; persistence failure stops report creation; upload failure preserves the local pair. Successful zero-vacancy responses are distinct from failures.
- Build Markdown/JSON from the existing review model inside one explicit read-only SQLite transaction so the report sections share a consistent database snapshot.
- Use a stable UUID pipeline run ID, one Asia/Makassar report reference date, and an atomic mode-0600 manifest under ignored output state. Never store credentials, raw email, candidate configuration, or personalized tracking parameters. Treat uncertain interrupted source/upload invocation counts as reserved, not zero.
- Resume is limited to known durable discovery/persistence completion and report/upload recovery. Never rerun discovery or persistence during resume. Reuse the original report date, verify DB run identity, configuration fingerprint, report hashes, and Drive receipt. Report generation uses current DB state, not a reconstructed historical snapshot; stop if the DB's latest run no longer matches the pipeline run. Cumulative Drive calls count against the original budget.
- Acquire nonblocking OS-managed locks for both the resolved DB and pipeline state directory. These protect daily/resume orchestration only; standalone commands do not share the lock and must not be run concurrently against the same database.
- Exit codes: 0 complete (including successful empty discovery), 1 failed, 2 invalid/preflight/recovery request, 3 partial, 130 interrupted. GWS requires the existing desktop/keyring session; never reauthorize or change scopes.
- Daily orchestration adds no source, cost, service, or scheduler. Do not invoke live validation without user authorization.
