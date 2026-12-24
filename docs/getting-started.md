# Getting started

## Requirements

- Linux, macOS, or another environment with Python 3.12 or newer for core CLI use.
- HTTPX and `python-dotenv`; `pytest` is needed only for development.
- SQLite from Python's standard library.
- Optional: GWS CLI and an existing desktop/keyring authentication context for Gmail or Drive.
- Optional: Linux systemd user manager and `systemd-analyze` for scheduling.

Only the core Python CLI and SQLite workflow is intended to be portable. Scheduler units are Linux/systemd-specific. Gmail and Drive availability depends on the installed GWS version and user session.

## Install

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
job-radar --help
```

This installs project dependencies from the configured package index. For a constrained/offline environment, provision the declared dependencies separately. `environment.yml` is an optional Conda environment definition.

## Configuration files

The tracked `config/candidate.toml` is a clearly fictional baseline. Customize it or put private preferences in the ignored `config/candidate.local.toml` override. With the default profile path, the override shallowly replaces only top-level keys it defines; all omitted keys keep the generic tracked values. An explicit `--profile PATH` loads that file directly without the implicit local override. Review the resulting profile before relying on classifications. Keep credentials, personal candidate details, Drive IDs, and machine-specific paths out of tracked files.

At minimum, review `config/candidate.toml`, `config/sources.toml`, and `config/companies.toml`. The candidate profile supports a same-named ignored local override. Optional integrations have their own config files. See [Configuration](configuration.md) for precedence and individual fields.

Validate basic configuration and inspect plans without network access:

```bash
job-radar --plan
job-radar --plan-ats
job-radar --list-companies
job-radar --plan-gmail
job-radar --plan-daily
job-radar --plan-scheduler
```

`--plan-scheduler` requires a local scheduler config before it can fully validate that configuration. It does not enable or start units.

## Safe replay and synthetic demonstration

Replay requires both `brave.json` and `himalayas.json` in an input directory. It does not call provider APIs. A safe local replay can use temporary output:

```bash
job-radar --offline --replay /path/to/replay --output-dir /tmp/job-radar-replay
```

The repository provides a clearly synthetic replay under `examples/synthetic-replay/`. See its README for the complete command sequence. Do not replay private or raw provider artifacts into a shared or tracked directory.

## Initialize local database

Database initialization is explicit and can create or migrate schema v1/v2 to v3 transactionally:

```bash
job-radar --db-init
job-radar --db-status
```

The default database path is `<repository>/data/job-radar.sqlite3`, which is ignored by Git. For a first walkthrough or test, use a temporary path:

```bash
job-radar --db-init --db-path /tmp/job-radar-demo.sqlite3
```

Read-only tracking and report commands do not create or migrate a missing or incompatible database.

## First explicit live discovery

Only `--live` enters a live source collector. The request limits, configured sources, and integration prerequisites are documented in [Configuration](configuration.md) and [Operations](operations.md). For public-source discovery:

```bash
job-radar --live --persist
```

This may make requests to Brave and Himalayas depending on enabled source settings. Add direct ATS collection only when desired:

```bash
job-radar --live --ats --persist
```

Gmail and ATS fixtures do not authorize live collection. Gmail requires `--live --gmail` (or `--live --gmail-only`) and GWS. Drive upload is separate and never happens automatically after a standalone report.

## Reports and local tracking

Create a report from the initialized database:

```bash
job-radar --daily-review
```

Reports are written under ignored `output/` by default. Add `--include-backlog` to include older actionable records with an independent limit. Use `--vacancies`, `--review`, `--apply`, `--applications`, and `--follow-ups` for local workflow management. None of those commands calls a job site or submits an application.

## Optional integrations

- **Direct ATS:** verify a board and its evidence in `config/companies.toml`; plan with `--plan-ats`; live collection is opt-in with `--ats` or `--ats-only` plus `--live`.
- **Gmail:** `config/gmail.toml` holds non-secret defaults. Use `--gmail-label`, `--gmail-lookback-days`, `--max-gmail-messages`, and `--max-gmail-requests` for invocation-specific overrides. GWS authentication remains external.
- **Drive:** copy `config/drive.toml` to ignored `config/drive.local.toml`; plan an existing report pair with `--plan-drive-upload --report-dir PATH`; upload requires both `--upload-review` and `--live`.
- **Daily pipeline:** `config/daily.toml` has an ignored `config/daily.local.toml` override. Planning is offline; live execution uses `--daily --live`.
- **Scheduler:** use `config/scheduler.example.toml` to create ignored `config/scheduler.local.toml`. Planning, rendering, validation, and installation are separate. Installation writes unit files only; it does not activate them. Follow [Operations](operations.md) and the manual systemd steps.

## Uninstall

Remove the Python environment using your environment manager. Local database files, reports, manifests, receipts, and local configuration are intentionally not automatically removed. Review and dispose of them securely according to your own retention needs. Scheduler unit removal is explicit through `--uninstall-scheduler`; activation/deactivation is managed separately with systemd.
