# Configuration

## File layers and precedence

Tracked files under `config/` include generic defaults and operational configuration. Review values before sharing: the current `candidate.toml` is candidate preference configuration, not a public sample profile. Never put credentials, private candidate details, real email addresses, Drive IDs, local machine paths, or other personal values in tracked configuration. Keep real candidate values in the ignored `candidate.local.toml` overlay.

| File | Purpose | Local override behavior |
| --- | --- | --- |
| `sources.toml` | Source registry and Brave search allocation | Select another file with `--config PATH`; no implicit `.local` overlay. |
| `candidate.toml` | Candidate preferences used for classification and search planning; current tracked values need privacy review | When the default path is selected, `candidate.local.toml` shallowly replaces only the top-level keys it contains. An explicit `--profile PATH` loads that file without the implicit local overlay. |
| `companies.toml` | Greenhouse/Lever board IDs and verification evidence | Loaded from repository config; edits must be supported by board verification evidence. |
| `gmail.toml` | Gmail label, lookback, message/request caps, safe defaults | CLI values override label and caps for a run. The loader has no Gmail local overlay. |
| `drive.toml` | Disabled-by-default Drive upload settings | `drive.local.toml` is merged over the default. `--drive-root-folder-id` can override only the root for explicit planning/upload. |
| `daily.toml` | Daily source selection and budgets | `daily.local.toml` overlays default values. `--daily-config PATH` selects a config. |
| `scheduler.example.toml` | Generic systemd configuration template | Copy to ignored `scheduler.local.toml`; point to it with `--scheduler-config PATH`. |

`--source`, provider selectors, explicit `--live`, and CLI budget options further constrain or select work. The strictest effective existing limit wins. No selector silently expands a hard limit.

## Source registry

`sources.toml` describes source IDs, domains, category, geography, priority, enabled state, supported discovery method, and query templates. Recognized methods are `brave_search`, `himalayas_api`, and disabled `candidate_only`. A registry entry alone does not prove an external board exists or is integrated. `load_sources()` validates known methods and required fields.

Brave has an eight-request hard maximum. Himalayas has a three-request daily pipeline maximum. `--plan` prints query plans without making requests. Provider page counts are bounded and pagination is used only where the adapter documents it.

## Candidate profile

`candidate.toml` is used by local search planning and heuristic classification. The checked-in file contains configured candidate preferences, which may reveal job-search information. It is not a generic sample profile. The ignored `candidate.local.toml` overlay shallowly replaces only keys it defines; omitted role, technology, employment, or other preference keys continue to come from the tracked file. Copying only experience fields into the override does not remove the tracked preferences from another user's effective profile.

Keep actual candidate settings in the ignored `candidate.local.toml` file. The current tracked profile needs a separate privacy-safe replacement after the scheduled operational acceptance, because the daily pipeline fingerprints the tracked profile file as configuration. Until then, users should inspect and explicitly customize the candidate profile before relying on its results. Do not expose profile values in command output, issues, examples, or other tracked artifacts.

Do not interpret a score as probability of an offer. Unknown qualification, language, location, or eligibility evidence remains unknown and can require manual verification.

## Companies and direct ATS

`companies.toml` maps employer board IDs to Greenhouse or Lever. Enabled boards must carry verification evidence. Only the Greenhouse Job Board API and Lever Postings API are used for live aggregation. Ashby is not a live source under the current policy. The combined direct ATS budget is at most 10 requests and includes documented Lever pages.

Use `--plan-ats`, `--list-companies`, `--ats-provider`, or `--company` to inspect/filter the configured set without live collection. `--ats` adds ATS discovery to other selected sources; `--ats-only` runs direct ATS without Brave/Himalayas. Both live modes require `--live`.

## Gmail

`gmail.toml` requires `enabled_by_default = false`, excludes spam/trash, and disables raw message persistence. Defaults are label `Job Radar`, seven days, at most 30 messages, and at most 40 explicit GWS invocations. Each label resolution, page, and message get counts. Do not use GWS `--page-all`, retry, or infer exact underlying HTTP/token counts.

Use `--gmail` to add Gmail to discovery or `--gmail-only` to avoid other discovery sources. Supported CLI overrides are `--gmail-label`, `--gmail-lookback-days`, `--max-gmail-messages`, and `--max-gmail-requests`. `--plan-gmail` does not invoke GWS; fixtures are offline-only and require replay. The app allowlist is only three read operations, but the configured OAuth grant is broader and is not constrained by that allowlist.

GWS may need the same active desktop session, NVM PATH, and unlocked keyring used by the user's established GWS setup. Job Radar does not initiate login, change scopes, or retrieve credential contents.

## Drive

`drive.toml` keeps uploads disabled by default, has an empty root folder, allows only the owner in the default mode, and caps at 20 explicit GWS invocations. Copy it to ignored `drive.local.toml` to configure a private My Drive root. Optional `trusted_accounts` and `permitted_roles` must name individual trusted accounts and allowed roles. Never commit these values.

The uploader validates effective access on the root, destination folders, and report files. Shared drives, public/domain/group permissions, unknown identities, unsupported roles, and unverifiable access are rejected. It never changes sharing, overwrites files, deletes files, or uploads arbitrary contents. A plan is offline; upload needs `--upload-review --live`. See [Security and privacy](security.md).

## Daily pipeline

`daily.toml` selects Gmail, Himalayas, and enabled Greenhouse/Lever boards by default; Brave is not part of daily orchestration. Maximums are 40 explicit Gmail GWS invocations/30 messages, three Himalayas requests, ten combined ATS requests, and 20 explicit Drive GWS invocations. Drive may be disabled in configuration. Gmail and Drive budgets are separate. Existing stricter provider-specific settings win.

Use `--plan-daily` for offline validation, `--daily --live` to execute, and `--resume-daily RUN_ID --live` only for a supported recovery. `--skip-upload` suppresses the optional upload. Planning creates no database, state directory, or report directory.

## Scheduler

`scheduler.example.toml` is generic. `scheduler.local.toml` needs local absolute paths for the repository, interpreter, CLI, GWS, database, output/state locations, runtime directory, session-bus socket, desktop type, and Wayland socket. Its default calendar is 08:00 Asia/Makassar, persistent, with `WakeSystem=false` and a maximum execution timeout of 900 seconds.

The scheduler config is host-specific and should stay ignored. Scheduler checks do not prove GWS authentication. Installation writes unit files only; reload, enable, start, and stop remain manual systemd operations. See [Operations](operations.md).

## Environment and credentials

Brave credentials may be supplied through the local environment using the name expected by the collector. GWS is resolved from the explicit executable option, `GWS_EXECUTABLE`, or `PATH`. Do not put credentials in command arguments or logs. `.env` is ignored, but its contents still require local protection. No paid tier, billing change, service, or dependency is enabled by configuration.
