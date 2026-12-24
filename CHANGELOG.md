# Changelog

This changelog summarizes meaningful repository milestones from Git history. It is not a release log; no formal release is recorded here.

## Development milestones

### Discovery foundation — December 1, 2026

- Established bounded job discovery and global remote-job search experiments.

### Provider integrations and normalization — December 19–21, 2026

- Added public Greenhouse and Lever board discovery with provider-specific normalization and request accounting.
- Kept Ashby live aggregation disabled under provider guidance; retained offline adapter support.
- Added opt-in Gmail alert discovery with supported-template parsing and constrained GWS reads.
- Improved vacancy classification, eligibility evidence, source metadata, and uncertainty handling.

### Local history and application workflow — December 21, 2026

- Added transactional SQLite discovery history and explicit live/replay separation.
- Added local manual vacancy entry, personal review history, application attempts, events, and follow-up dates.
- Added versioned classification snapshots and read-only daily review reports.

### Reports and controlled synchronization — December 22–23, 2026

- Improved review prioritization, backlog reporting, and safe export handling.
- Added explicit Google Drive upload for validated report pairs with ownership, effective permission, hash, and budget checks.
- Added daily pipeline orchestration with manifests and constrained report/upload recovery.

### Local scheduling — December 23, 2026

- Added opt-in systemd user scheduling, local diagnostics, generated units, and same-day execution guard behavior.

See [Roadmap and limitations](docs/roadmap.md) for current acceptance status and feature maturity.
