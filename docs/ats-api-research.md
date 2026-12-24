# Public ATS API research

Research snapshot reviewed 2026-12-19. This note covers documented public job-board interfaces as reviewed on that date; check upstream provider documentation before changing an adapter. It does not establish that a particular employer board exists or is currently public; board identifiers must be verified per company.

## Greenhouse Job Board API

- Official documentation: [Greenhouse Job Board API](https://docs.greenhouse.io/job-board.html).
- Public list endpoint: `GET https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs`; set `content=true` to include description, department, and office data. The board token is the employer's Job Board URL token. The API documentation describes it as a public board interface; no authentication is required for GET. Basic Auth/API key is required only for POST application submission, which Job Radar will not call.
- Fields documented include job post `id`, `internal_job_id`, `title`, `updated_at`, `requisition_id`, `location.name`, `absolute_url`, `language`, and exposed custom `metadata`. With `content=true`, `content`, `departments`, and `offices` are provided. A single-job endpoint is also documented.
- `first_published` is shown on the single-job response, separately from `updated_at`; it is suitable as the posting date when present. The list example exposes `updated_at`, not `first_published`.
- `absolute_url` is the employer job/application destination. The documented POST endpoint is an application submission endpoint and is out of scope.
- No pagination parameters are documented for the list jobs endpoint. Do not invent pagination. The docs warn requests may be rate limited for security and traffic reasons but do not specify a numeric limit. Job board must be live/published; prospect posts can appear in sections and can have null `internal_job_id`.
- Location is represented by an employer-provided location name and office hierarchy. It does not document a remote-work flag or country-eligibility restrictions. Do not infer remote eligibility from location text alone.

## Lever Postings API

- Official documentation: [Lever Postings API](https://github.com/lever/postings-api/blob/master/README.md).
- Public list endpoint: `GET https://api.lever.co/v0/postings/{site}?mode=json`; EU host is documented separately at `https://api.eu.lever.co/v0/postings/{site}`. `{site}` is the company's unique site name, generally reflected in its Lever-hosted jobs URL. Public GET requests require no authentication. API keys apply to application POST, which is out of scope.
- Pagination is documented with `skip` and `limit`. The adapter should page only within its configured total ATS request budget and stop on a short page or provider indication that no more data remains.
- Documented listing fields include `id`, `text` (title), `categories.location`, `categories.allLocations`, `categories.commitment`, `categories.team`, `categories.department`, `country`, `opening`, `description`, `descriptionPlain`, `descriptionBody`, `descriptionBodyPlain`, `lists`, `additional`, `hostedUrl`, `applyUrl`, `workplaceType`, and optional salary fields. `workplaceType` can be `unspecified`, `on-site`, `remote`, or `hybrid`; remote does not establish applicant-country eligibility.
- The documentation describes published postings, not a posting timestamp. Do not synthesize a posting date from other fields. Lever examples may expose `createdAt`, but the current documentation's field table should be consulted before relying on it; it does not state that it is the original posting date. Update timestamps are not documented for this public list response.
- `hostedUrl` is the public job page; `applyUrl` is the hosted application form.
- The list API is paginated. No numeric GET rate limit is specified in the public README. The docs note application POST rate limiting and 429 handling, which does not apply to our read-only adapter. Public published jobs are available; internal/unpublished jobs are not exposed.
- Some data is optional or employer-configured; descriptions may be HTML or plain text and location/country can be absent. Lever documents `country` as an ISO alpha-2 country or null, but it does not publish residency/work-authorization eligibility in this API.

## Ashby Job Postings API

- Official documentation: [Ashby Job Postings API](https://developers.ashbyhq.com/docs/public-job-posting-api).
- Public endpoint: `GET https://api.ashbyhq.com/posting-api/job-board/{JOB_BOARD_NAME}`. `{JOB_BOARD_NAME}` is the employer's Ashby job-board name, visible in its public careers URL. The public guide's cURL example requires no authentication. Do not use the separate `jobPosting.list` API reference for this public integration: that endpoint requires `jobsRead` permission and is not the public job-board API.
- The public guide describes current published postings and shows a `jobs` response array. It does not document pagination; make one bounded request per board. No public numeric rate limit is stated in the guide.
- Documented fields include `title`, `location`, `secondaryLocations` (including optional address components), `department`, `team`, `isListed`, `isRemote`, `workplaceType`, `employmentType`, `descriptionHtml`, `descriptionPlain`, `publishedAt`, `jobUrl`, and `applyUrl`. `isRemote` may be true for Remote or Hybrid; use `workplaceType` to distinguish. Public exports should request listed postings only when that option is available; the guide documents `isListed` in returned objects but the request parameter behavior is not described there. Do not expose unlisted jobs as public vacancies.
- `publishedAt` is described as the ISO datetime when the job was last published. It can be stored as the provider's publication timestamp, while preserving the stated semantics. It is not an update timestamp. The guide does not document a separate update timestamp.
- `jobUrl` points to the job-board posting and `applyUrl` to its application route. `includeCompensation=true` is optional; it is not needed for this integration.
- The official public guide does not specify a numeric rate limit or pagination. Country/address metadata can be absent, and remote status does not disclose countries where applicants may reside. Preserve unknown eligibility.

### Provider use restriction

Ashby’s official [integration partner guidance](https://developers.ashbyhq.com/docs/integration-partners) says it does not support tools aggregating postings from the Job Postings API. Job Radar aggregates vacancies, so it blocks Ashby network requests. The parser remains available only for sanitized fixture replay. The BJAK board candidate is disabled and marked `provider_restriction_review`; do not enable it without written permission or a supported partner feed.

## Integration constraints

- These endpoints expose employer-published boards, but do not provide a universal company directory or verified board IDs. Company identifiers must be confirmed from official employer careers links and/or provider-owned board URLs before enabling.
- Greenhouse documents `first_published` and `updated_at` with different meanings; Lever's public documentation does not define a posting timestamp; Ashby defines `publishedAt` as “last published.” Store timestamps with their provider semantics and never relabel update times as posting dates.
- None of the three public board interfaces provides complete, structured Indonesia work-authorization eligibility for every posting. Remote flags and city/country labels are insufficient to prove eligibility.
- Numeric read-request limits are not stated in the official guides reviewed. Job Radar therefore enforces its own configurable total ATS request ceiling, bounded timeout, no automatic retries, and per-board failure isolation.
- Initial company references: Xendit’s official careers page and its public Greenhouse board; Nium’s official careers page links to Lever-hosted openings. These verify board identity only, not vacancy location or Indonesia eligibility.
- Sources: Greenhouse [Job Board API](https://docs.greenhouse.io/job-board.html), Lever [Postings API](https://github.com/lever/postings-api/blob/master/README.md), Ashby [Job Postings API](https://developers.ashbyhq.com/docs/public-job-posting-api). The additional Ashby [jobPosting.list reference](https://developers.ashbyhq.com/reference/jobpostinglist) is a permissioned API requiring `jobsRead`, not the public board endpoint.
