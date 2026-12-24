# CLI reference

Run `job-radar --help` for parser output. A bare invocation does not collect. Live collectors require `--live`; `--live` is rejected with offline, planning, replay, listing, fixture, and local-only modes. Command groups below describe all options exposed by the current parser.

## Discovery and planning

| Option | Effect |
| --- | --- |
| `--live` | Authorize source collection for this invocation. Can make external requests. |
| `--offline` | Explicitly prohibit live collection; use replay, fixtures, planning, or dry run. |
| `--dry-run` | Write empty discovery outputs without network requests. |
| `--plan` | Print Brave query plan offline. |
| `--replay INPUT_DIR` | Offline replay; requires `brave.json` and `himalayas.json`. Does not call collectors. |
| `--output-dir PATH` | Choose a collision-free discovery/report output location. Existing Job Radar artifacts are not overwritten. |
| `--config PATH` | Select source registry/search configuration. |
| `--profile PATH` | Select candidate profile. Default profile also overlays ignored `candidate.local.toml`. |
| `--source ID` | Restrict supported search collection to one configured source. |
| `--max-brave-requests N` | Set a Brave budget; hard cap is 8. |

## ATS options

| Option | Effect |
| --- | --- |
| `--ats` | Add public Greenhouse/Lever ATS collection to normal live discovery. Requires `--live`. |
| `--ats-only` | Run selected direct ATS boards without Brave/Himalayas. Requires `--live`. |
| `--max-ats-requests N` | Combined ATS cap, maximum 10, including documented Lever pages. |
| `--ats-provider {greenhouse,lever,ashby}` | Filter a plan or collection to one provider. Ashby remains offline-fixture-only. |
| `--company ID` | Select one configured company/board. |
| `--plan-ats` | Print configured ATS board plan without requests. |
| `--list-companies` | List configured board registry entries without requests. |
| `--ats-fixtures DIR` | Add local provider fixtures to replay; requires `--replay` and `--offline`. |

## Gmail options

| Option | Effect |
| --- | --- |
| `--gmail` | Add opt-in read-only Gmail alert collection; requires `--live`. |
| `--gmail-only` | Collect Gmail without other discovery sources; requires `--live`. |
| `--plan-gmail` | Print the Gmail plan without invoking GWS. |
| `--gmail-fixtures DIR` | Parse local Gmail API fixtures in offline replay. |
| `--max-gmail-messages N` | Bound listed/retrieved messages; never above 30. |
| `--max-gmail-requests N` | Bound explicit GWS invocations; never above 40. |
| `--gmail-lookback-days N` | Set the non-negative Gmail search lookback. |
| `--gmail-label LABEL` | Select the Gmail label. |
| `--gws-executable PATH` | Select the existing GWS executable. No authentication is initiated. |

## Database and historical review

| Option | Effect |
| --- | --- |
| `--db-path PATH` | Select SQLite database. Default is `<repository>/data/job-radar.sqlite3`. |
| `--db-init` | Create missing schema or transactionally migrate v1/v2 to v3. Local write. |
| `--db-status` | Show database status, read-only. |
| `--history` | List persisted discovery runs, read-only. |
| `--history-limit N` | Bound history rows, 1–1000. |
| `--persist` | Persist this discovery run; replay persistence requires explicit isolated `--db-path`. Local write. |
| `--backfill-classification` | Offline transactional backfill from exact verified retained report/database evidence. Requires an explicit isolated `--db-path`; local write. |
| `--evidence-db-path PATH` | Original database path recorded in backfill evidence; only with backfill. |
| `--daily-review` | Build local read-only daily review from SQLite. Writes report files to output unless selected otherwise. |
| `--review-window-days N` | Daily report window, 1–365 days. |
| `--review-limit N` | Recent actionable detail limit, 1–1000. |
| `--include-backlog` | Include a separate older actionable backlog. |
| `--backlog-limit N` | Independent backlog detail limit, 1–1000. |
| `--include-reviewed` | Include skipped/archived vacancies in review output. |

## Local vacancy and review commands

| Option | Effect |
| --- | --- |
| `--add-vacancy` | Add a manual vacancy. Requires title; URL is stored after safe normalization and never fetched. Local write. |
| `--edit-vacancy ID` | Correct/enrich metadata on a local vacancy. Local write. |
| `--vacancies` | List local vacancies. |
| `--vacancy ID` | Show one vacancy and its history. |
| `--title TEXT`, `--employer TEXT`, `--location TEXT` | Fields for manual add/edit. |
| `--url URL` | Vacancy URL for manual add/edit; never fetched. |
| `--description TEXT` | Description field for manual add/edit. Treat stored personal notes carefully. |
| `--manual-source LABEL` | Provenance for a manually entered vacancy. |
| `--review VACANCY_ID STATUS` | Append review status/note event. Local write. |
| `--note TEXT...` | Note with review or vacancy creation; for application notes see `--application-note`. |
| `--review-status STATUS` | Filter by `unreviewed`, `interested`, `shortlisted`, `skipped`, or `archived`. |
| `--classification VALUE` | Filter by latest automated disposition. |
| `--search TEXT` | Search title/employer. |
| `--vacancy-source SOURCE` | Filter by provenance. |
| `--application-filter {yes,no}` | Filter vacancies by application presence. |
| `--limit N` | Bound local list output, 1–1000. |

## Application tracking and follow-ups

| Option | Effect |
| --- | --- |
| `--apply VACANCY_ID` | Record a local application, never submit it. Local write. |
| `--application-status STATUS` | Initial application status or application-list filter: preparing, applied, screening, assessment, interview, offer, accepted, rejected, withdrawn. |
| `--reapply` | Start another attempt after previous applications are terminal. |
| `--applications` | List local applications. |
| `--active` | Filter list to non-terminal applications. |
| `--application ID` | Show application and event history. |
| `--update-application ID [STATUS]` | Update status/metadata locally; terminal changes require explicit flags. |
| `--application-note ID TEXT` | Append a private application note. |
| `--channel TEXT` | Application channel metadata. |
| `--application-url URL` | Store reference URL; never fetched. |
| `--submitted-at YYYY-MM-DD` | Set actual submission date; unknown remains NULL. |
| `--cv-reference TEXT` | Store a string reference only; file is not opened. |
| `--cover-letter-reference TEXT` | Store a string reference only; file is not opened. |
| `--follow-up-date YYYY-MM-DD` | Set a follow-up date; `none` clears on update. |
| `--reopen` | Explicitly reopen a terminal application to an active state. |
| `--correct-status` | Record an explicit terminal status correction. |
| `--follow-ups` | List local follow-ups. |
| `--due` | Show due/overdue follow-ups using candidate timezone. |
| `--include-terminal` | Include terminal applications in follow-up lists. |

## Drive upload

| Option | Effect |
| --- | --- |
| `--report-dir PATH` | Select an existing validated `review.md`/`review.json` pair. |
| `--plan-drive-upload` | Validate/plan offline; no GWS process. |
| `--upload-review` | Upload the pair; requires explicit `--live`. External operation. |
| `--max-drive-requests N` | Maximum 1–20 explicit GWS invocations. |
| `--drive-root-folder-id ID` | Override configured private My Drive root for this upload/plan. Sensitive. |

Standalone upload/planning rejects combinations with discovery, replay, persistence, database mutation, tracking, and report generation. Upload is never automatic after report generation.

## Pipeline and scheduler

| Option | Effect |
| --- | --- |
| `--plan-daily` | Validate the daily plan offline without creating state/output/database. |
| `--daily` | Run discovery, persistence, report, and optional upload; requires `--live`. External and local writes. |
| `--skip-upload` | Omit upload for `--daily`. |
| `--resume-daily RUN_ID` | Recover supported durable report/upload work; requires `--live`. Does not repeat discovery/persistence. |
| `--pipeline-status [RUN_ID]` | Inspect one/latest private manifest, read-only. |
| `--daily-config PATH` | Select daily pipeline config. |
| `--pipeline-state-dir PATH` | Select local private manifest directory. |
| `--plan-scheduler` | Validate/describe local scheduler setup. No activation. |
| `--scheduler-diagnose` | Check local session, Secret Service property, DB, executables, and readiness; read-only. Does not retrieve secrets or prove GWS authentication. |
| `--render-scheduler` | Render user units locally. Local write. |
| `--validate-scheduler-units` | Run `systemd-analyze verify` on rendered units; local subprocess, no activation. |
| `--install-scheduler` | Install units only; does not reload/enable/start. Local write. |
| `--uninstall-scheduler` | Remove only unmodified managed unit copies. Local write. |
| `--scheduled` | Run guarded scheduled pipeline; requires `--live` and scheduler config. External/local writes. |
| `--scheduler-config PATH` | Select local scheduler configuration. |
| `--scheduler-unit-dir PATH` | Select local render/validate/install directory. |

## Exit and safety notes

Daily orchestration returns 0 for complete (including successful empty discovery), 1 for failure, 2 for invalid/preflight/recovery request, 3 for partial success, and 130 for interruption. The scheduler's proven preflight skip is separately treated as a successful systemd outcome. Scheduler and pipeline commands must not be run concurrently with standalone commands against the same database unless their documented lock applies; only daily/resume orchestration participates in pipeline locks.

For semantic constraints and option incompatibilities, read [Operations](operations.md). `--help` is the source of truth for spelling and parser choices; this page mirrors the parser and should be updated with it.
