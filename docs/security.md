# Security and privacy

This document describes implemented controls and remaining trust boundaries. It is not a formal security audit or a guarantee against disclosure or provider behavior.

## Network authorization and budgets

The safe default performs no source collection. `--live` is required to enter live discovery and conflicts with offline selectors. Plans and replay do not call provider APIs. HTTP requests are bounded and use timeouts; only provider-documented pagination is used; automatic retries are disabled. Brave, Himalayas, ATS, Gmail, and Drive budgets are hard capped as described in [Operations](operations.md).

The test suite's socket and GWS subprocess tripwires are application-level checks. They are not OS-level network isolation. Live collector functions and transports must remain mocked during tests.

## Credentials and local files

Credentials are not stored in SQLite or reports and must not be logged. Brave keys are read from local environment setup. `.env` is ignored, but the local file still needs restrictive access. GWS credentials stay under GWS/system keyring handling; Job Radar does not copy/decrypt credentials, initiate interactive auth, unlock a keyring, change scopes, or change authentication state.

Keep private candidate overrides, Drive IDs/accounts, scheduler host paths, database files, SQLite sidecars/backups, manifests, reports, receipts, private notes, document references, and raw local inputs out of Git. The repository `.gitignore` covers the known local data/output/config paths. Ignore rules do not untrack files already committed and are not an access-control mechanism.

## Gmail boundary

Gmail is opt-in. Application code permits only `gmail users labels list`, `gmail users messages list`, and `gmail users messages get`, uses explicit bounded subprocess calls, and does not send, delete, archive, mark read, alter labels, manage filters, fetch vacancy URLs, load remote images, or download attachments. Raw message persistence is disabled by default. Offline fixtures must be synthetic and sanitized.

The existing OAuth `gmail.modify` scope is broader than the application command allowlist. The allowlist is not an OAuth security boundary. Email bodies are untrusted. Only evidenced structural templates are supported; unknown formats are not guessed as job cards.

## Reports and artifacts

Report export sanitizes ordinary text and validates vacancy URLs structurally. It removes tracking parameters, rejects unsafe/opaque token-like paths, and uses a manual search hint where needed. It does not disclose candidate-match preferences, private application notes, references, absolute paths, credentials, raw Gmail, or personalized tracking parameters. Pattern-based sanitization is not exhaustive; inspect a report before sharing or uploading.

Discovery outputs and reports can contain sensitive vacancy history, so generated output is ignored and local/private. Raw debug output requires explicit local intent and should remain ignored. Never commit acceptance artifacts, real Gmail samples, databases, receipts, reports, personal candidate profiles, CVs, or application history.

## Google Drive boundary

Drive is opt-in and disabled by default. Only an existing report pair is eligible. The uploader resolves only a parent-scoped folder hierarchy, rejects shared drives and unverifiable access, validates authenticated ownership and every effective permission, and permits only the owner or configured individual trusted accounts with allowed roles. It does not change sharing or replace/delete files. A receipt is private and ignored.

GWS can perform internal HTTP/token work beyond the application-visible invocation count. Drive and Gmail have separate explicit subprocess budgets and remain subject to the applicable Google Workspace Standard Tier policy. Do not link billing, enable paid tiers, request quota, or buy storage.

## Persistent data and access

SQLite is local single-user state. Foreign keys are enabled; migration is explicit and transactional; unknown schemas are rejected. Database paths, sidecars, backups, notes, document references, and generated output require local protection. There is no encryption layer added by Job Radar; rely on OS/user-account and storage protections appropriate to the machine. References are stored as strings and are never opened.

Daily/resume use nonblocking database and state locks. They do not coordinate with all standalone commands, so concurrent standalone mutations against the same DB remain unsafe.

## Limits and trust boundaries

Source providers may return inaccurate or malicious content. GWS and the user session are external dependencies. SQLite, filesystem permissions, the OS account, Python environment, systemd manager, and Secret Service remain trusted. Application-level redaction and permissions validation can contain bugs. No security audit, penetration test, formal privacy assessment, or guarantee of complete sanitization has been established.

## Public repository hygiene

Before sharing changes, inspect the working tree and commit history for secrets, personal data, machine paths, private configuration, generated reports, and application history. `.gitignore` does not fix historical exposure. If a committed secret or private record is found, stop remote publication and follow the relevant credential or data-remediation process; do not rewrite history or rotate credentials without authorization.
