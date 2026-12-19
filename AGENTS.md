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
