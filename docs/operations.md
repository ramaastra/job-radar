# Operations and recovery

## Live and offline modes

The bare CLI is safe. Only an invocation with `--live` may enter a live collector. `--live` conflicts with planning, replay, fixtures, local-only commands, and explicit offline mode. Replay validates required input files first and never falls through to collection. Fixture arguments require replay. Planning does not invoke source APIs or GWS.

## Daily pipeline stages

1. Load/validate local configuration and select effective limits.
2. Resolve paths and take nonblocking locks on the database and pipeline state directory.
3. Collect configured sources in order within their existing budgets.
4. Persist discovery run, vacancy facts, source identity, observations, and snapshots transactionally.
5. Build Markdown and JSON from the same read-only database snapshot.
6. If configured and not skipped, upload only the validated report pair.
7. Finalize the manifest and exit status.

An all-source failure stops before report publication. A partial source success is retained and labeled. A successful empty response is not a failure. Persistence failure stops report generation. Upload failure leaves the local report pair intact.

## Budgets and accounting

| Work | Maximum |
| --- | ---: |
| Brave standalone | 8 requests |
| Himalayas daily | 3 requests |
| Greenhouse + Lever daily | 10 requests combined; documented Lever pages count |
| Gmail daily | 40 explicit GWS invocations and 30 messages |
| Drive upload | 20 explicit GWS invocations |

Gmail counts label resolution, every page, and each message get. Drive counts file listing/creation and every permission page. Budgets cap explicit GWS subprocess invocations, not underlying HTTP requests, token refreshes, or internal GWS operations. There are no automatic retries. Existing stricter limits win; quota/billing-related errors stop the operation.

## Manifests, statuses, and resume

Pipeline manifests are atomic private JSON files under ignored output state, written with restrictive permissions. A UUID, one Asia/Makassar report date, config fingerprint, stage states, durable discovery/database identity, report hashes, receipts, and conservative call reservations support recovery. Credentials, candidate snapshots, raw email, and personalized tracking parameters do not belong in manifests.

Exit codes: 0 complete (including successful empty discovery), 1 failed, 2 invalid/preflight/recovery request, 3 partial, 130 interrupted. An interrupted source/upload invocation whose completion is uncertain remains reserved against the budget.

`--pipeline-status [RUN_ID]` is read-only. `--resume-daily RUN_ID --live` is limited to known durable discovery/persistence completion and report/upload recovery. It never repeats discovery or persistence. It reuses the original report date, checks database run identity, config fingerprint, report hashes and Drive receipt, and charges cumulative Drive calls against the original budget. Report generation uses current database state; if the DB latest run moved on, recovery stops.

## Scheduler lifecycle

The timer is a persistent **user** timer at 08:00 Asia/Makassar by default. `WakeSystem=false`; it does not wake a sleeping machine and does not replay every missed event. A missed event can fire once when the user manager returns. A job-radar unit invokes `--scheduled --live` and reuses daily budgets and orchestration.

Recommended manual lifecycle:

1. Copy `config/scheduler.example.toml` to ignored `config/scheduler.local.toml` and fill host-specific paths.
2. Run `--plan-scheduler` and `--scheduler-diagnose`; inspect the plan and local prerequisites.
3. Render units with `--render-scheduler --scheduler-unit-dir PATH`, then validate that directory with `--validate-scheduler-units --scheduler-unit-dir PATH`.
4. Install unit files with `--install-scheduler`. This writes files only and does not reload/enable/start them.
5. Inspect the generated unit files, then use the user's systemd manager manually to reload and enable/start the timer. A persistent timer may fire immediately after activation.
6. Check unit/timer status and the pipeline manifest after execution.
7. To deactivate, use systemd to stop/disable the timer; remove files separately with `--uninstall-scheduler` only after deactivation.

Scheduler preflight checks the configured runtime directory, bus socket, Wayland socket/session, executables, compatible existing schema-v3 DB, daily plan, Secret Service registration, default collection alias, and its read-only `Locked` property. It does not retrieve secret contents or infer GWS authentication from an unlocked collection. Authentication remains unknown until a separately authorized bounded run.

A private local guard is scoped to date and database. It records `authorized` before pipeline work. Any possible live attempt blocks another scheduled attempt for the same local date, including partial, failed, or interrupted runs. Only a proven preflight skip can be retried. Ambiguous state and unresolved same-day manifests block. There is no force bypass, automatic resume, or retry. Scheduler and pipeline locks cover their own orchestration only; standalone commands do not share them.

## Failure and safe shutdown

Do not run standalone persistence/tracking commands concurrently against the same database as daily/resume work. Stop/disable the timer manually before maintenance that mutates the same DB. Do not copy credentials or unlock/alter keyrings to troubleshoot. If interrupted, inspect pipeline status, source summaries, DB status, and local systemd journal output without exposing private report contents. Resume only when evidence is consistent; otherwise preserve artifacts and start a new authorized run after resolving the issue.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Bare command shows guidance | Add an explicit offline mode or authorized operation; this is expected. |
| `--live` conflicts with mode | Remove `--live` for plan/replay/local commands; fixtures are not live authorization. |
| Database missing/incompatible | Use explicit `--db-init` after confirming the intended path. Never initialize production storage during offline validation. |
| GWS unavailable or keyring error | Check the established desktop session, executable PATH, NVM, Secret Service/keyring state. Do not reauthenticate or change scopes automatically. |
| Quota/billing response | Stop; do not retry or alter paid tiers/billing. |
| ATS plan omits a board | Verify the board and evidence in `companies.toml`; registry presence alone is insufficient. |
| Report pair rejected by Drive | Inspect the sanitized report and private destination configuration/permissions. Do not weaken permission validation or change sharing. |
| Resume rejected | Compare status, manifest, DB latest run, configuration fingerprint, report hashes, receipt, and reserved calls. Do not rerun completed collection through resume. |
| Scheduler marked not ready | Check local runtime/bus/Wayland paths, unit status, executable paths, Secret Service alias/Locked property, schema v3, and offline daily plan. These checks do not validate GWS auth. |

No operation here establishes a guarantee of job availability, provider accuracy, zero cost, or successful unattended authentication.
