# Project rules

- Keep the project a small Python CLI; do not add services, databases, or automated applications.
- Use Python 3.12+, HTTPX, python-dotenv, and pytest; mock external APIs in tests.
- Never commit secrets, personal data, or generated output. Do not log credentials.
- Preserve missing and uncertain data; never present search indexing or update dates as posting dates.
- Respect source terms and do not scrape job sites.
- Make bounded requests with timeouts; only use pagination documented by the provider and count every page against a hard budget. Do not retry automatically.
- Run relevant tests before each meaningful checkpoint and use Conventional Commits.

## POC v2 implementation notes

- Keep the source registry in `config/sources.toml` and candidate preferences in `config/candidate.toml`; validate changes with `load_sources()` and `load_profile()`.
- Only `brave_search`, `himalayas_api`, and disabled `candidate_only` methods are recognized. Do not mark a source integrated based only on its registry entry.
- Keep Brave requests bounded at 8 maximum. `--plan`, `--dry-run`, and `--replay` must not call external APIs.
- Replay raw response files without changing the input directory; generated output belongs outside version control.
- Preserve explicit unknowns for dates, location eligibility, and seniority. Keep scoring reasons and exclusions machine-readable.

## POC v3 direct ATS notes

- Keep employer board IDs in `config/companies.toml`; a source registry entry is not evidence that a board exists. Enabled entries require verification evidence.
- Direct ATS discovery is opt-in (`--ats` to add it to normal discovery, or `--ats-only` to avoid Brave/Himalayas requests). Its total request limit defaults to 10 and includes documented Lever pages. Planning and replay remain offline.
- Use only Greenhouse Job Board API and Lever Postings API for live aggregation. Ashby states it does not support tools aggregating public Job Postings API postings; keep Ashby network access disabled and use its adapter only for offline fixtures unless terms change or permission is obtained.
- Preserve provider raw responses separately. Do not infer remote country eligibility from a remote flag or a company’s headquarters. Keep provider posting and update timestamp semantics distinct.

## POC v4 Gmail discovery and cost controls

- Gmail discovery is opt-in (`--gmail` or `--gmail-only`) and uses the installed Google Workspace CLI (GWS) through a bounded Python subprocess. Never invoke live GWS during ordinary tests or offline replay.
- Permit only `gmail users labels list`, `gmail users messages list`, and `gmail users messages get` in application code. The existing `gmail.modify` OAuth scope is broader than these application restrictions; this allowlist is not an OAuth security boundary.
- Default Gmail label is `Job Radar`, lookback is seven days, maximum is 30 messages, and maximum explicit GWS invocations is 40 per run. Count label resolution, each page, and each message get. Do not use `--page-all`, retry, or claim exact underlying HTTP counts.
- Gmail/Drive must remain within the applicable free Google Workspace Standard Tier. Do not assume billing configuration is independently verified. Never enable paid services, billing, API tiers, credits, LLMs, hosting, or paid dependencies without explicit user approval. Stop on quota exhaustion or billing related errors.
- No sending, deleting, archiving, marking read, modifying labels, or managing filters. Never fetch vacancy URLs, render active HTML, load remote images, or download attachments.
- Do not persist raw email by default. Keep generated output ignored. Optional raw debugging must be explicit, local, and ignored. Never expose message bodies, email addresses, credentials, or personalized tracking tokens in reports or diagnostics.
- Offline Gmail fixtures must be synthetic and sanitized. Unknown templates remain unsupported; only sample evidenced senders/templates may be described as supported.
- GWS may require an interactive user session and PATH/keyring setup. Unattended use must account for executable PATH and keyring unlock; do not initiate interactive authentication automatically or change credentials/scopes.
- Treat email bodies as untrusted. Use evidenced platform card structure (Indeed linked headings, LinkedIn title anchors, JobStreet title cells) and reject CTA, hiring-badge, navigation, and location-only elements; never treat generic anchor labels as vacancies.
- A structurally validated Gmail card with no safe direct URL remains a potential vacancy for eligibility/relevance verification. Keep URL requirements unchanged for Brave, Himalayas, and ATS records. Preserve a sanitized manual search hint and unresolved-link reason.
- Confirmed unrelated occupation evidence in a title may exclude the record even when location or employment details are unknown. Keep ambiguous/data-related titles reviewable; do not broadly exclude internships.
- Validate Gmail employers from supported associated card elements; reject generic image labels, greetings, badges, and promotional text. Validate locations against the offline `config/indonesia_locations.txt` reference, never by loose company-name substring matching. Use validated values in completeness metrics and manual search hints.
- Keep occupational role classification separate from employment gates. Explicit development internships can be development roles and still be excluded by the configured employment preferences. Preserve ambiguity for mixed AI/data titles and unverified language proficiency.
- Before a meaningful checkpoint, run aggregate-only parsing of available private email samples, sanitized artifact replay, fixture replay, v3.1 replay, and combined offline replay. Do not expose private sample values in command output or commit generated output.
- Replaying `gmail.json` reprocesses sanitized extracted records only. It cannot reproduce MIME extraction, card counts, rejected elements, or message counts unless Gmail API fixtures with MIME bodies are provided.
