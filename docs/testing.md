# Testing

The suite uses pytest, synthetic fixtures, mocked HTTPX transports, mocked GWS subprocess runners, and temporary database paths. Tests are intended to make offline behavior repeatable; they do not establish OS-level network isolation or production-provider reliability.

## Coverage areas

- Source configuration, bounded planning, normalization, scoring, and uncertainty preservation.
- Greenhouse, Lever, and offline Ashby fixture parsing.
- Gmail MIME decoding and supported card-template parsing, including structural false positives and unresolved links.
- Conservative vacancy/source identity matching and repeated observation behavior.
- SQLite schema initialization, v1/v2 migration, transactions, foreign keys, and application/review event invariants.
- Classification snapshot persistence/backfill and read-only daily review behavior.
- Report sanitization, stable prioritization, backlog behavior, and timezone-aware follow-ups.
- Drive report-pair validation, ownership/permission checks, hashes, budgets, and partial recovery paths.
- Daily pipeline stage order, manifests, lock behavior, failure handling, and safe resume constraints.
- Scheduler config/unit rendering, local diagnostics, guard semantics, and subprocess behavior.

## Offline verification

From the repository root:

```bash
python -m pytest
```

The environment's pytest fixtures include socket and GWS subprocess tripwires. Those are app-level protections, so the code still mocks external clients and does not run live collectors. Never run GWS in routine test/replay commands.

For persistence or CLI walkthroughs, use a new path under a temporary directory or `/tmp`, for example:

```bash
tmp_dir="$(mktemp -d)"
job-radar --db-init --db-path "$tmp_dir/demo.sqlite3"
```

Keep output and temporary database state out of tracked files; remove temporary data when no longer needed. Do not use the default production database for offline acceptance.

## Verification scope and counts

The current suite count should be reported only after running the checked-out revision. Test results are environment-specific and do not establish actual GWS authentication, provider API availability, OS-level isolation, Google billing state, or unattended timer execution.
