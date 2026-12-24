# Architecture

Job Radar is a local command-line application. It has no hosted service, worker queue, web application, or remote database. Provider access is confined to explicit source adapters and is entered only through commands authorized for live execution.

## System context

```mermaid
flowchart LR
  User[User] --> CLI[Job Radar CLI]
  CLI --> Config[Tracked templates + ignored local overrides]
  CLI --> Sources[Source adapters]
  Sources --> Brave[Brave Search API]
  Sources --> Himalayas[Himalayas Jobs API]
  Sources --> ATS[Greenhouse / Lever public APIs]
  Sources --> GWS[GWS: Gmail read or Drive files]
  Sources --> Normalize[Normalization and classification]
  Normalize --> SQLite[(Local SQLite database)]
  User --> Manual[Manual vacancy and application commands]
  Manual --> SQLite
  SQLite --> Review[Read-only report model]
  Review --> Files[Local review.md + review.json]
  Files --> User
  Files -. explicit upload .-> GWS
  Timer[systemd user timer] --> Pipeline[Daily pipeline]
  Pipeline --> CLI
```

External boundaries are the public provider APIs and GWS. The local configuration, database, manifests, reports, scheduler guard, and upload receipts are private state. The CLI never fetches vacancy URLs, renders active email HTML, loads remote images, downloads attachments, or submits an application.

## Discovery and normalization

The CLI validates selectors and configuration before entering collection. Brave, Himalayas, Greenhouse, and Lever each have provider-aware request and response handling. Gmail is invoked through a bounded GWS subprocess and supports only structurally evidenced alert templates. Ashby is kept out of live aggregation; its adapter is limited to offline fixtures under the current terms constraint.

Adapters produce provider records that the shared normalization and classification functions consume. The pipeline retains provenance, source-specific IDs and timestamps, available qualification facts, and explicit unknowns. An update timestamp is never substituted for a posting date. Remote work is not treated as proof of country eligibility.

```mermaid
flowchart TD
  Start[Offline plan or explicit live invocation] --> Gate[Validate mode, config, and budgets]
  Gate --> Adapters[Selected source adapters]
  Adapters --> Raw[Provider response objects]
  Raw --> Normalize[Normalize fields and provenance]
  Normalize --> Classify[Role, seniority, eligibility, vacancy evidence]
  Classify --> Score[Heuristic relevance and confidence]
  Score --> Identity[Scoped ID, safe URL, then strong fingerprint]
  Identity --> Persist{--persist or daily pipeline?}
  Persist -- yes --> Observe[(SQLite vacancy + source + observation)]
  Persist -- no --> Artifacts[Sanitized discovery artifacts]
  Observe --> Report[Read-only daily review model]
  Artifacts --> Report
  Report --> Pair[Markdown and JSON]
```

Classification and eligibility are separate decisions. For example, an internship can be a development role while still failing an employment preference. Ambiguous records remain reviewable and may carry verification requirements rather than a forced yes/no result.

## Identity and reconciliation

Cross-run matching prefers a source-scoped stable external ID, then a safe canonical vacancy URL, then an exact title/employer/location/description fingerprint in a compatible source context. Title similarity alone is not sufficient. Conflicting or ambiguous identity evidence is retained and surfaced instead of silently merged.

Gmail source-observation identity is a local digest over message identity, platform, and stable vacancy/card evidence. Raw message IDs and MIME bodies are not persisted. Replay identities use a separate namespace and cannot establish historical live Gmail identity.

## Local persistence and personal workflow

SQLite schema version 3 stores sanitized vacancy facts, source identities, discovery runs, observations, nullable versioned classification snapshots, review events, applications, and application events. `--db-init` explicitly creates or migrates. Other commands do not silently initialize or migrate.

Automated disposition, personal review state, and application progress remain independent. Review and application histories are append-only. An application status and its matching event are committed together. Terminal states require explicit correction/reopen semantics, and a new attempt after a terminal application requires `--reapply`.

```mermaid
erDiagram
  VACANCIES ||--o{ VACANCY_SOURCES : has
  VACANCIES ||--o{ OBSERVATIONS : receives
  DISCOVERY_RUNS ||--o{ OBSERVATIONS : contains
  VACANCIES ||--o{ VACANCY_REVIEWS : reviewed_as
  VACANCIES ||--o{ APPLICATIONS : tracked_by
  APPLICATIONS ||--o{ APPLICATION_EVENTS : records
```

See [Data model](data-model.md) for table semantics and migration rules.

## Reporting and Drive

Daily review reads SQLite only and uses one explicit read-only transaction so sections share a consistent database snapshot. A single sanitized summary model feeds both Markdown and JSON. Reports omit candidate preference snapshots, private notes, document references, personal paths, contact details, and unsafe tracking URLs. Older actionable vacancies are reported separately and are never declared closed because of age.

Drive upload is a separate explicit operation. The uploader accepts only the validated `review.md`/`review.json` pair, validates the parent-scoped destination hierarchy and effective permissions, verifies identity/hash/size/MD5 metadata, and never replaces or deletes existing files. It has a maximum of 20 explicit GWS invocations per upload; this is not a count of underlying HTTP/token work performed inside GWS.

## Daily pipeline and scheduler

The daily pipeline performs preflight and lock acquisition, discovery, persistence, report generation, and optional upload. It stores an atomic private manifest, run UUID, reference date, configuration fingerprint, stage state, hashes, and bounded call accounting. Resume supports only durable discovery/persistence completion and report/upload recovery. It does not re-run collection or persistence and requires that the database's latest run still matches the pipeline run.

The optional systemd user service invokes the same pipeline under `--scheduled --live`. A private local date/database guard records authorization before pipeline work and blocks a second possible live attempt for that date. Proven preflight skips may be retried. There is no force bypass, automatic resume, or automatic retry. The timer is persistent but does not wake a sleeping computer. A desktop session, user bus, Wayland target, Secret Service, and existing GWS authentication context are operational dependencies.

```mermaid
sequenceDiagram
  participant Timer as systemd timer
  participant Guard as Scheduler guard
  participant Pipe as Daily pipeline
  participant Sources as Source adapters
  participant DB as SQLite
  participant Report as Review generator
  participant Drive as Optional Drive upload
  Timer->>Guard: invoke scheduled service
  Guard->>Guard: local session, DB, plan, Secret Service preflight
  alt proven preflight skip
    Guard-->>Timer: safe skip; retry may remain possible
  else preflight passes
    Guard->>Guard: record authorized date/database guard
    Guard->>Pipe: run_daily with live authorization
    Pipe->>Sources: bounded discovery
    Sources-->>Pipe: results, metrics, source errors
    Pipe->>DB: persist run and observations transactionally
    Pipe->>Report: read current DB snapshot
    Report-->>Pipe: sanitized Markdown/JSON pair
    opt upload configured and enabled
      Pipe->>Drive: upload validated pair within budget
    end
    Pipe-->>Timer: complete, partial, failed, or interrupted status
  end
```

## Failure handling and recovery

Collectors use bounded requests, timeouts, documented pagination, and no automatic retries. Successful empty responses differ from failed sources. Partial source success is preserved and labeled; all-source failure stops before publication. Persistence failure stops report generation but does not erase generated discovery artifacts. An interrupted run remains visible.

Upload failure preserves the local report pair. A resume request validates manifest state, database run identity, configuration fingerprint, original date, report hashes, receipt, and cumulative Drive budget. If evidence is incomplete or the database has moved on, recovery stops for manual inspection.

```mermaid
flowchart TD
  Failure[Stage fails or process is interrupted] --> Manifest[Keep atomic manifest and completed durable stage state]
  Manifest --> Discovery{Discovery/persistence durably complete?}
  Discovery -- no --> Stop[Do not resume automatically; inspect status and start a new run if appropriate]
  Discovery -- yes --> Check[Resume validates run ID, DB latest run, config hash, date, report pair, receipt, budget]
  Check --> Valid{All evidence consistent?}
  Valid -- no --> Stop
  Valid -- yes --> Recovery[Regenerate report from current DB or recover upload only]
  Recovery --> Final[Finalize manifest; discovery and persistence are not repeated]
```

## Engineering trade-offs

| Decision | Reason |
| --- | --- |
| Local CLI rather than hosted web app | Job-search history and notes are personal; a CLI keeps the first deployment small, inspectable, and under the user's control. |
| SQLite rather than a remote database | Single-user persistence needs transactions and history without operating another service or introducing cloud storage. |
| Source-specific adapters | Providers use different IDs, timestamps, pagination, and eligibility fields; adapters preserve those semantics before shared processing. |
| Conservative identity rules | False merges can corrupt history and application relationships; uncertain duplicates are preferable to invented certainty. |
| Separate discovery, review, and application state | New source evidence should not overwrite personal decisions or application progress. |
| Explicit `--live` and bounded budgets | A plan or replay is safe by default, while actual external work has a visible, enforceable per-run bound. |
| Human review | Classification uses incomplete provider data and heuristics. The user remains responsible for verifying fit, availability, and application details. |
| systemd user scheduling | It reuses native Linux user-session scheduling and the existing pipeline without adding a service or daemon. It depends on the user's active desktop/keyring context. |

## Trust boundaries and dependencies

Provider content and email are untrusted. GWS is an external executable with its own authentication/token behavior; application command allowlists do not narrow the OAuth grant. The local account, filesystem permissions, Python environment, kernel, SQLite file, desktop keyring, and systemd user manager remain trusted dependencies. The test tripwires are application-level checks, not OS sandboxing. There has been no formal security audit.
