# Job Radar

**A local-first Python CLI for discovering, organizing, and reviewing job opportunities.** Job Radar combines public job sources, job-alert email, and manually found vacancies into a searchable local history, then produces a human-reviewable daily shortlist and application tracker.

It is designed for a real job-search workflow where source data is incomplete, repeated listings need careful reconciliation, application details are private, and automated collection must stay bounded and explicit.

## What it does

Job Radar discovers vacancies from selected public search results, the Himalayas API, public Greenhouse and Lever boards, and supported Gmail alert formats. It normalizes records, keeps unknown fields unknown, classifies occupational relevance and eligibility separately, and records source observations in local SQLite. You can add leads found elsewhere, review them, track application progress, and manage follow-up dates locally.

Daily review output is available as Markdown and JSON. An optional Google Drive integration uploads only a validated report pair to a configured private My Drive folder. An offline planner, replay mode, and synthetic tests let contributors inspect most workflows without contacting providers.

ChatGPT-assisted job assessment is an external, human-controlled workflow. Job Radar does not call an LLM API or make application decisions for the user.

## Capabilities

- **Multi-source discovery:** bounded Brave Search, Himalayas, Greenhouse, and Lever collection, plus supported read-only Gmail job-alert ingestion.
- **Source-aware normalization:** vacancy metadata, timestamps, location evidence, source provenance, and uncertainty remain distinguishable.
- **Conservative identity resolution:** scoped provider IDs and safe canonical URLs take precedence; title similarity alone never merges records.
- **Local history:** SQLite stores vacancy facts, source identities, observations, discovery runs, versioned classification snapshots, reviews, applications, and append-only application events.
- **Manual workflow:** add or correct vacancy facts, set a personal review status, track an application, and record follow-ups without submitting anything externally.
- **Daily review:** create sanitized Markdown and JSON views from one read-only database snapshot, including recent opportunities, an optional older backlog, and due follow-ups.
- **Optional Drive synchronization:** validate report files, folder ownership, permissions, content hashes, and remote metadata before reusing or creating report files.
- **Local orchestration:** run bounded discovery, persistence, report generation, and optional upload as a recoverable pipeline. A Linux systemd user timer can invoke that same pipeline.
- **Explicit safety controls:** live collection requires `--live`; provider budgets are capped; planning and replay stay offline; automatic retries are not used.

## Architecture

```mermaid
flowchart LR
  CLI[CLI entry point] --> Plan[Plan and validate]
  CLI --> Collect[Opt-in collectors]
  Collect --> Normalize[Normalize and classify]
  Normalize --> Reconcile[Resolve identity and reconcile]
  Reconcile --> DB[(Local SQLite)]
  DB --> Review[Read-only daily review]
  Review --> Pair[Sanitized Markdown + JSON]
  Pair --> Human[Human review]
  Pair -. explicit opt-in .-> Drive[Google Drive]
  Timer[systemd user timer] --> Pipeline[Daily pipeline]
  Pipeline --> Collect
  Pipeline --> DB
  Pipeline --> Review
```

The adapters isolate provider response shapes from normalization and persistence. Discovery, personal review, and application progress are separate: a new observation does not silently change a user's review or application history. See [Architecture](docs/architecture.md) and [Data model](docs/data-model.md) for details.

## Technology

- Python 3.12 or newer
- HTTPX for bounded HTTP requests
- `python-dotenv` for optional local environment loading
- Standard-library `sqlite3` for local persistence
- `pytest` for mocked, synthetic, offline-focused tests
- Google Workspace CLI (GWS) only for explicitly enabled Gmail and Drive operations
- Linux systemd user units for optional local scheduling

## Quick start

Create an isolated environment and install the package and test extra:

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
job-radar --help
```

The checked-in `config/candidate.toml` is a fictional baseline for examples, not a recommendation for your job search. The default loader shallowly overlays keys from the ignored `config/candidate.local.toml`; unspecified keys retain the generic baseline. Customize the baseline or add your private preferences to the ignored override before relying on results. An explicit `--profile PATH` loads that file directly. A bare command is safe and prints guidance. Planning is offline:

```bash
job-radar --plan
job-radar --plan-ats
job-radar --plan-gmail
job-radar --plan-daily
```

The first real discovery requires an explicit live flag. Initialize local storage separately before persistence or daily orchestration:

```bash
job-radar --db-init
job-radar --live --persist
job-radar --daily-review
```

Live discovery may contact configured providers and requires their credentials or existing GWS desktop session where applicable. The examples above use the default local database; see the isolation and configuration guidance before using production data.

## Example workflow

```bash
# Inspect the sources and configured ATS boards without network calls
job-radar --plan
job-radar --plan-ats

# Run bounded public discovery explicitly; persist only when requested
job-radar --live --ats --persist

# Review and track a vacancy locally
job-radar --vacancies --limit 20
job-radar --review 12 interested --note Recheck the location requirement
job-radar --apply 12 --application-status preparing --follow-up-date 2027-01-05
job-radar --applications --active
job-radar --follow-ups --due

# Generate a report from local database state
job-radar --daily-review --include-backlog
```

Commands that change local state or contact external services are marked in the [CLI reference](docs/cli-reference.md). Application commands never submit forms or contact employers.

## Automated daily workflow

The daily pipeline runs local preflight and lock acquisition, bounded discovery, persistence, read-only report generation, and optional Drive upload in that order. It records an atomic private manifest and distinguishes complete, partial, failed, and interrupted runs. Resume can recover only supported report or upload work; it never repeats discovery or persistence.

The systemd user timer is opt-in, persistent, and does not wake a sleeping computer. A scheduled run needs the configured desktop session, session bus, Secret Service and GWS authentication context. Local diagnostics cannot prove that Google authentication will succeed. See [Operations](docs/operations.md).

## Engineering approach

- Keep provider-specific parsing at adapter boundaries and use shared normalization afterward.
- Preserve missing values and distinguish actual posting dates from first-seen and provider update timestamps.
- Use stable source identity where available and avoid merging on title-only similarity.
- Keep classification snapshots tied to observations while keeping review and application events independent.
- Require explicit live authorization, documented provider pagination, per-run hard request budgets, timeouts, and no automatic retries.
- Treat email and provider content as untrusted; parse supported Gmail card structures and do not fetch links or attachments.
- Generate reports through a sanitizer and validate Drive destination permissions and remote file identity.
- Test source clients with mocked transports and use temporary databases for persistence tests.

## Testing and reliability

The test suite uses synthetic Gmail/API fixtures, mocked HTTP and GWS subprocesses, SQLite temporary paths, and application-level network/subprocess tripwires. Coverage includes normalization, source parsing, conservative identity matching, schema migrations, reports, Drive permission checks, pipeline recovery, and scheduler guards. These controls improve repeatability but are not OS-level network isolation or a formal security audit.

Run the suite offline with:

```bash
python -m pytest
```

See [Testing](docs/testing.md) for the exact verification scope and fixtures.

## Current status

The implemented CLI, persistence, tracking, daily pipeline, and systemd scheduling are in the repository. As of December 24, 2026, operational acceptance is still in progress: phases A–E and timer activation have passed; the first timer-triggered execution is scheduled for December 25, 2026; production initialization and final release acceptance remain pending. This is not a released or production-certified product.

## Documentation

- [Getting started](docs/getting-started.md)
- [Configuration](docs/configuration.md)
- [CLI reference](docs/cli-reference.md)
- [Architecture](docs/architecture.md)
- [Data model](docs/data-model.md)
- [Operations and recovery](docs/operations.md)
- [Security and privacy](docs/security.md)
- [Testing](docs/testing.md)
- [Roadmap and limitations](docs/roadmap.md)
- [Public ATS adapter research](docs/ats-api-research.md)
- [Changelog](CHANGELOG.md)
- [Synthetic offline demonstration](examples/synthetic-replay/README.md)

## Limitations

Job Radar depends on source availability and provider terms; its discovery is not comprehensive. Search results can be stale or ambiguous, and classification scores are heuristics rather than hiring predictions. Gmail parsing supports only evidenced templates and can leave a card unresolved. A remote label does not prove that a candidate can work from a particular country. Drive and GWS rely on the installed CLI and interactive desktop credentials. Scheduling is Linux/systemd-specific. SQLite is a single-user local store, not a shared service. No formal security audit has been performed, and no license file is currently included.

See [Roadmap and limitations](docs/roadmap.md) for verified, pending, and deferred work.
