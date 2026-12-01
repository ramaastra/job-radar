# Project rules

- Keep the project a small Python CLI; do not add services, databases, or automated applications.
- Use Python 3.12+, HTTPX, python-dotenv, and pytest; mock external APIs in tests.
- Never commit secrets, personal data, or generated output. Do not log credentials.
- Preserve missing and uncertain data; never present search indexing or update dates as posting dates.
- Respect source terms and do not scrape job sites.
- Make bounded requests with timeouts and no automatic pagination or retries.
- Run relevant tests before each meaningful checkpoint and use Conventional Commits.
