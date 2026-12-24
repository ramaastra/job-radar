# Status, limitations, and possible next steps

## Implemented in the repository

- Bounded search-provider and Himalayas discovery, plus direct Greenhouse and Lever adapters.
- Opt-in read-only Gmail alert parsing for evidenced formats.
- Normalization, heuristic classification, explicit uncertainty, and conservative cross-run identity reconciliation.
- Version 3 local SQLite history, observations, classification snapshots, append-only review/application events, and manual vacancy workflow.
- Sanitized daily Markdown/JSON review, actionable backlog, and follow-up summaries.
- Explicit validated Google Drive report-pair upload.
- Daily pipeline orchestration, durable manifests, constrained recovery, and opt-in systemd user scheduling.
- Offline planning/replay, synthetic fixtures, mocked collectors, and migration/recovery regression tests.

## Operationally verified status

The software features above are implemented; implementation presence alone is not operational verification. The current project context reports MVP v4.2 acceptance phases A–E passed and timer activation passed. As of December 24, 2026, timer-triggered execution is pending December 25, 2026. Production initialization and final release acceptance remain pending. This page should be updated after those checks complete. The current task did not access or modify acceptance state.

## Known limitations

- Discovery is not comprehensive and depends on providers, public board configuration, search indexing, and terms.
- Brave search results are leads, not a complete vacancy feed. Search indexing age is not a posting date.
- Some source records lack reliable dates, locations, employer names, or country-eligibility evidence.
- Gmail support is template-specific; unsupported alerts and ambiguous cards need manual inspection.
- Heuristic classification and scores are not predictive models or hiring guarantees.
- Conservative identity rules can leave duplicates separate; provider identity changes can also complicate reconciliation.
- Drive/Gmail depend on GWS behavior, session/keyring access, and existing authentication. A local scheduler diagnostic cannot prove unattended auth readiness.
- systemd scheduling is Linux user-session-specific and does not wake a sleeping machine.
- SQLite is a local single-user database. There is no hosted synchronization for the database.
- The project has no formal release and no license file. No formal security audit has been performed.

## Deferred or exploratory work

No speculative item below is a committed plan. Possible future improvements, subject to user priorities and policy, include better operator diagnostics, additional offline adversarial fixtures, clearer duplicate-review workflows, and post-acceptance maintenance/releases. No additional provider, paid service, LLM integration, hosting, or automated application action is implied.

## Acceptance and release

Do not create a release or version tag while MVP operational acceptance remains pending. A passing code test suite is not a substitute for scheduled operational acceptance, database initialization, final release acceptance, or a separately authorized live provider/GWS check.
