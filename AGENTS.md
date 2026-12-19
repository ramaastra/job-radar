# Project rules

- Keep the project a small Python CLI; do not add services, databases, or automated applications.
- Use Python 3.12+, HTTPX, python-dotenv, and pytest; mock external APIs in tests.
- Never commit secrets, personal data, or generated output. Do not log credentials.
- Preserve missing and uncertain data; never present search indexing or update dates as posting dates.
- Respect source terms and do not scrape job sites.
- Make bounded requests with timeouts and no automatic pagination or retries.
- Run relevant tests before each meaningful checkpoint and use Conventional Commits.

## POC v2 implementation notes

- Keep the source registry in `config/sources.toml` and candidate preferences in `config/candidate.toml`; validate changes with `load_sources()` and `load_profile()`.
- Only `brave_search`, `himalayas_api`, and disabled `candidate_only` methods are recognized. Do not mark a source integrated based only on its registry entry.
- Keep Brave requests bounded at 8 maximum. `--plan`, `--dry-run`, and `--replay` must not call external APIs.
- Replay raw response files without changing the input directory; generated output belongs outside version control.
- Preserve explicit unknowns for dates, location eligibility, and seniority. Keep scoring reasons and exclusions machine-readable.
