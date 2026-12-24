# Synthetic offline demonstration

All records and candidate preferences in this directory are fictional. The `.example.invalid` domain is reserved for examples. This demonstration needs no credentials, GWS, provider access, or network requests. It uses an isolated SQLite database and writes generated files only under `/tmp`.

From the repository root, with Job Radar installed:

```bash
demo_root="$(mktemp -d /tmp/job-radar-synthetic.XXXXXX)"
demo_db="$demo_root/demo.sqlite3"
demo_output="$demo_root/discovery"
demo_review="$demo_root/review"

job-radar --db-init --db-path "$demo_db"
job-radar --offline --replay examples/synthetic-replay \
  --profile examples/synthetic-replay/candidate.toml \
  --persist --db-path "$demo_db" --output-dir "$demo_output"
job-radar --vacancies --db-path "$demo_db"
job-radar --daily-review --db-path "$demo_db" --output-dir "$demo_review"
```

The replay exercises two synthetic discovery record shapes and persists them through the normal identity/observation path. To demonstrate local review/application operations, take a vacancy ID printed by `--vacancies` and run:

```bash
job-radar --review VACANCY_ID interested --note "Synthetic review note" --db-path "$demo_db"
job-radar --apply VACANCY_ID --application-status preparing \
  --follow-up-date 2027-01-05 --db-path "$demo_db"
job-radar --applications --db-path "$demo_db"
job-radar --follow-ups --db-path "$demo_db"
```

Use the same `demo_db` value in that shell. The application command records local state only; it does not submit anything. Clean up only these demo paths when finished:

```bash
rm -rf "$demo_root"
```

Do not substitute a production database or acceptance path.
