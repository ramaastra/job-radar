# Data model

The default local SQLite schema version is **3**. Database files and sidecars belong under ignored local storage. See [Architecture](architecture.md) for the entity diagram.

## Tables

| Table | Stored facts |
| --- | --- |
| `vacancies` | Canonical vacancy facts, first/last seen/change times, content hash, and current sanitized record JSON. |
| `vacancy_sources` | Source name, identity namespace, optional stable external ID/source URL, and first/last observation. A partial unique index protects stable namespaced IDs. |
| `discovery_runs` | Start/completion timestamps, mode, status, sanitized run metrics/errors, and output directory. A run begins as `running`. |
| `observations` | One vacancy/run observation, observation time, content hash, record JSON, automated disposition, change type, and nullable classification snapshot fields. |
| `vacancy_reviews` | Append-only personal review status and optional private note. |
| `applications` | Application attempt, current state, dates, channel, references, and next follow-up date. |
| `application_events` | Append-only application status and note history. Application status/event changes share one transaction. |

Foreign keys are enabled on every connection. Read-only commands request a read-only SQLite connection and do not create a missing database. Application/review metadata is not included in vacancy content hashes.

## Schema versions and migration

Version changes are explicit. `--db-init` is the only command that creates a database or migrates supported schema v1/v2 to v3. Migration is transactional and non-destructive, preserving existing IDs, source identities, observations, runs, reviews, applications, and events. Unknown/newer schemas are rejected rather than rewritten. Read-only and tracking commands do not silently migrate.

## Identity

Identity matching is deliberately conservative:

1. Stable external ID within its source namespace.
2. Safe canonical vacancy URL.
3. Exact title/employer/location/description fingerprint in a compatible source context.

Title similarity alone does not merge records. Ambiguous matches remain separate and identity conflicts are reported. Missing or contradictory later employer, location, or URL observations do not casually erase earlier reliable facts. A source observation can differ from a vacancy identity: separate messages/sources remain separate observations even where vacancy facts reconcile.

Gmail source-observation identity is stored only as a SHA-256 digest scoped by Gmail message identity, platform, and stable vacancy/card identity. Raw message IDs and MIME are not stored. Replay identities are namespaced as replay evidence and cannot prove live-source identity. Sanitized artifacts without original Gmail IDs cannot establish historical Gmail observation IDs.

## Classification snapshots

Each automated observation may have a nullable, versioned classification snapshot. It records only safe versioned output: relevance/disposition or explicit unknown, disposition consistency, reasons, verification needs, score/confidence, and source provenance. Snapshot changes do not affect vacancy content hashes. Daily review reads snapshots from SQLite and does not recalculate older classifications.

Explicit backfill is offline and transactional. It requires exact agreement between retained output evidence, database/run/observation identity, content hash, and disposition. Missing or conflicting evidence remains unknown; existing snapshots are not overwritten.

## Review and applications

Personal review values are `unreviewed`, `interested`, `shortlisted`, `skipped`, and `archived`. Review history is append-only. Automated disposition remains separate from that review choice.

Application states are `preparing`, `applied`, `screening`, `assessment`, `interview`, `offer`, `accepted`, `rejected`, and `withdrawn`. Accepted, rejected, and withdrawn are terminal. A terminal transition requires explicit `--reopen` or `--correct-status`; a new attempt after a terminal attempt requires `--reapply`. Submission dates are NULL until actually known/set. Follow-up uses the configured candidate timezone. Document references are strings only; the application does not open, fetch, upload, or validate the referenced files.

## Transactions and reconciliation limits

Discovery inserts run history before collection and finalizes only after vacancy/source/observation writes commit. Failed persistence rolls back that write transaction; unfinished runs remain visible. Generated artifacts are preserved. Application state and corresponding event update atomically.

Provider data can be incomplete, stale, duplicated, or inconsistent. Stable IDs may change across a provider's systems, URL canonicalization cannot establish identical semantics for every source, and exact fingerprints can miss records with changed descriptions. Conservative rules reduce harmful false merges but do not guarantee perfect deduplication.
