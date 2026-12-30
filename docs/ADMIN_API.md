# ResultHub admin API (v1)

The admin dashboard (frontend route `/admin`) talks to **two** APIs:

| API | Runs where | Base URL | Manages |
|---|---|---|---|
| **Backend admin API** | deployed Node backend (this repo) | server path `/api/admin` = `${NEXT_PUBLIC_API_BASE_URL}/admin` (that env var already ends in `/api`) | production data: overview, DB storage, caches, stats, students, subject credits |
| **Pipeline API** | the owner's Mac (`python -m resultpipe serve`) | `http://127.0.0.1:8787/api` (configurable in the dashboard) | result scraping: staged batches, approve/reject, runs, sources, DTU inbox + uploads |

The pipeline API is local-only because staging lives in a local MongoDB (the production Atlas
cluster is a 512 MB shared tier). When it isn't reachable the dashboard shows the pipeline panels
as "offline — run `python -m resultpipe serve` on the pipeline machine" and keeps the backend
panels working.

## Conventions (both APIs)

- Auth: `Authorization: Bearer <token>` on every request (except `GET /health` on the pipeline).
  - Backend token = env `ADMIN_TOKEN` (min 24 chars; if unset every admin route returns 503).
  - Pipeline token = env `PIPELINE_ADMIN_TOKEN`, else generated once into
    `pipeline/data/admin_token` and printed by `serve`.
  - Wrong/missing token → `401 {"success": false, "data": null, "message": "Unauthorized"}`.
  - Backend with `ADMIN_TOKEN` unset/too short → `503` with the stable message
    `"Admin API disabled: set ADMIN_TOKEN (at least 24 characters)"`.
  - The dashboard asks for both tokens on a login screen and keeps them in `sessionStorage`.
- Envelope: `{ "success": boolean, "data": any, "message": string }` (same as the public API).
- Errors: 4xx/5xx with the envelope, `success: false`, human-readable `message`.
- Timestamps: ISO-8601 strings (UTC). Colleges: `"nsut" | "dtu" | "igdtuw"`.
- Long operations on the pipeline return a **job** (see Jobs) instead of blocking.

---

## Backend admin API — `/api/admin`

Rate limited (60 req/min per IP; 10/min for mutating routes → `429`). CORS for `/api/admin` allows
the origins in `ADMIN_ORIGINS` (default `https://www.resulthubnsut.com,https://resulthubnsut.com,http://localhost:3000`),
headers `Authorization, Content-Type`, methods `GET, POST, PATCH, OPTIONS`.

### `GET /api/admin/session`
Token check. → `{ colleges: ["nsut","dtu","igdtuw"] }`

### `GET /api/admin/overview`
```jsonc
{
  "storage": {                       // whole Atlas cluster (all databases on it)
    "used_mb": 313.2, "quota_mb": 512, "pct": 61.2,
    "level": "ok" | "warn" | "critical",   // warn ≥ 80%, critical ≥ 92%
    "databases": [{ "name": "resulthubnsut", "data_mb": 81.3, "index_mb": 96.1, "total_mb": 177.4, "is_result_db": true }]
  },
  "colleges": [{
    "college": "nsut",
    "students": 8649, "sgpas": 40808, "scores": 243637,
    "scores_with_credits": 0,        // rows that have scores.credits
    "subjects": 0,                   // subjects catalog size
    "cachedstats": 1190,
    "profile_views_total": 123456,
    "batches": [{                    // per admission batch
      "year": "2024", "students": 2596,
      "semesters": { "1": 2584, "2": 2571, "3": 1988 }   // students with an sgpa row per semester
    }],
    "last_result_update": "2026-12-18T15:39:00Z"   // newest sgpas/scores updatedAt (null if unknown)
  }]
}
```

### `GET /api/admin/traffic?days=7|30`
Requests and bytes per UTC day from Cloudflare analytics (nothing is logged by the API). Cached 10 minutes.
`origin_*` counts what Cloudflare couldn't answer itself; figures are Cloudflare's sampled estimates.
→ `{ configured, generated_at, daily: [{ date, site: { requests, bytes, origin_requests, origin_bytes }, api: {…} }], routes, errors }`
`routes` (busiest at the servers) and `errors` (5xx: `{ site, api }`) cover the last 24 hours and are `null` when
Cloudflare refuses that query. `{ configured: false }` when `CLOUDFLARE_ZONE_ID` / `CLOUDFLARE_API_TOKEN` are unset;
502 with Cloudflare's message when the token lacks Zone > Analytics > Read.

### `POST /api/admin/:college/cache/clear`
Body `{ "scope": "all" | "stats" | "subjects" | "wrapped" | "battle" }` → `{ deleted: 42, edge: "purged" }`.
Key patterns: stats → `yearWiseStats*`; subjects → `subjectAnalytics*`, `subjectAverages*`;
wrapped → `wrapped:*`; battle → `battle:*`.

Also purges Cloudflare for the API and the website, whatever the scope. `edge` is `purged`, `failed` (see the
server log) or `not configured` (`CLOUDFLARE_ZONE_ID` / `CLOUDFLARE_API_TOKEN` unset). Recompute, student edits
and subject credit edits purge too, and so does the pipeline after promoting a batch.

### `POST /api/admin/:college/stats/recompute`
Recomputes and caches year-wise stats (same as the old `POST /stats/reset`).
→ `{ cachedAt, years: ["2022", …], edge }`

### `GET /api/admin/:college/students?q=&year=&branch=&page=1`
Search by roll/name (case-insensitive, partial), 25 per page.
→ `{ items: [{ rollNo, name, branch_code, year_of_study, cgpa, rank, branch_rank, percentile, credits_completed, profile_views, semesters: ["1","2"] }], page, totalPages, total }`

### `GET /api/admin/:college/students/:rollNo`
Rolls may contain `/` (DTU) — use the path as-is, like the public API. → student fields +
`semesters: [{ semester, sgpa, credits_registered, credits_secured, subjects: [{subject_code, grade, marks, credits, credits_source}] }]`

### `PATCH /api/admin/:college/students/:rollNo`
Body any of `{ name, branch_code, year_of_study }` (strings, trimmed, non-empty).
Clears that student's `wrapped:*` cache keys. → updated student.

### `POST /api/admin/:college/students/:rollNo/reset-views`
→ `{ rollNo, profile_views: 0 }`

### `GET /api/admin/:college/subjects?q=&source=&page=1`
Subject credit catalog (filled by the pipeline). `source` filter: `printed|inferred|catalog|manual`.
→ `{ items: [{ subject_code, credits, credits_source, semesters, branches, updated_at, score_rows }], page, totalPages, total }`

### `PATCH /api/admin/:college/subjects/:code`
Body `{ credits: number (0–12) }`. Sets the catalog entry (`credits_source: "manual"`) and
updates `scores.credits` for that code where `credits_source !== "printed"`. Printed credits are
never overwritten. → `{ subject_code, credits, scores_updated }`

---

## Pipeline API — `http://127.0.0.1:8787/api`

Binds to 127.0.0.1 only. CORS allows the origins in `PIPELINE_ADMIN_ORIGINS` (default
`https://www.resulthubnsut.com,https://resulthubnsut.com,http://localhost:3000`), headers
`Authorization, Content-Type`, methods `GET, POST, OPTIONS`, and answers Private-Network-Access
preflights (`Access-Control-Allow-Private-Network: true`). From the deployed dashboard only Chrome
can reach it (it shows a "Local Network Access" permission prompt — allow it); Safari blocks
https → http://127.0.0.1. `http://localhost:3000` (frontend dev) works in every browser.

### `GET /health` (no auth)
→ `{ ok: true, version, staging_uri, colleges, busy: false, current_job: null | "job-id" }`

### Batches
- `GET /batches?college=&status=staged|approved|promoted|rejected&valid=true|false&q=`
  → `[{ batch_id, college, status, kind, title, semesters: [2], years: ["2025"], students, valid,
       failed_checks: ["sgpa_recompute"], diff: { new_students, new_student_semesters, changed_grades,
       pass_to_fail_grades, changed_sgpas }, published_at, created_at, promoted_at }]`
- `GET /batches/:id` → the list fields plus
  `validation: { ok, checks: [{ name, ok, severity, detail }] }`,
  `credits: { groups: [...], unresolved: [...], weak_subjects: [...] }`,
  `live_diff` (vs current production, from `approval_check`) incl. `blocking_reasons: [string]`,
  `warnings: [string]`, `source: { title, url, published_at, kind, meta }`, `file_path`.
- `GET /batches/:id/rows?limit=50&offset=0&q=` → `{ total, rows: [{ roll_no, name, branch_code,
  year_of_study, semester, sgpa, credits_registered, credits_secured, is_lateral, partial,
  subjects: [{ subject_code, grade, marks, credits, credits_source }], diff }] }`
- `POST /batches/:id/approve` body `{ force?: bool, allow_regression?: bool }` → **job**
- `POST /batches/:id/reject` body `{ reason: string }` → `{ batch_id, status: "rejected" }`
- `GET /approve-all/plan?college=` → `{ batches: [...list fields], failed_validation: n }` (safe order)
- `POST /approve-all` body `{ college }` → **job** (stops at the first refusal)
- `POST /restage` body `{ college, batch_ids?: [], failed_only?: bool }` → **job**

### Runs & sources
- `POST /watch` body `{ college?: string, dry_run?: bool }` → **job**
- `POST /backfill` body `{ college: "igdtuw", since: "YYYY-MM-DD" } | { college: "nsut", archive: true }` → **job**
- `GET /runs?college=&limit=20` → `[{ run_id, college, kind, started_at, finished_at, summary }]`
- `GET /sources?college=&status=&limit=100` → `[{ source_id, college, title, kind, semester, status, attempts, last_error, published_at, updated_at }]`

### DTU drop folder
- `GET /dtu/inbox` → `[{ file, sha, program, semester, branch, kind, exam_session, batches, state, ignored_reason }]`
- `POST /dtu/upload` multipart `files[]` (PDF or ZIP, ≤ 50 MB each) → saved into the inbox →
  `{ saved: ["E26_BTECH_IV_CS_1963.pdf"], inbox: [...same as GET /dtu/inbox] }`
- `GET /dtu/todo` → B.Tech result PDFs listed on the last saved DTU results page that aren't
  ingested yet: `{ page_saved_at, items: [{ filename, url, session, kind, semester, branch, group }] }`
  (the dashboard shows them as links the owner opens in their own browser; the pipeline never
  downloads from exam.dtu.ac.in).
- `POST /dtu/results-page` multipart `file` (the saved `result.htm`) → refreshes `/dtu/todo`.

### Jobs
- `GET /jobs?limit=20` → `[{ id, type, params, status: "queued"|"running"|"done"|"failed", started_at, finished_at, result, error }]`
- `GET /jobs/:id?since=<line>` → job fields + `log: [string]` (lines after `since`) +
  `log_next: number` (pass as the next `since`) + `progress: { done, total } | null`.
- Approve refusals (approve, approve-all): job `status: "failed"`, `error` = human message, and
  `result: { refused: true, reason_type: "validation"|"order"|"state", blocking_reasons: [string], batch_id }`
  so the UI can offer "Approve (force)" / "Approve (allow regression)".
- One job runs at a time (they share the pipeline lock). POSTing while another runs returns `200`
  with the new job in `status: "queued"` — never `409`.
