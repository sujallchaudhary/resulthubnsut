# Result pipeline — design contract

This is the single source of truth for how the pipeline's modules fit together. Code in
`resultpipe/models.py`, `grades.py`, `config.py`, `colleges/__init__.py` is already written and
is part of this contract — read it first. If you need to change a shared contract, don't:
work around it and report the need in your final summary.

## Goal

Detect new B.Tech results on the three college portals as soon as they're published, parse
them (including **per-subject credits**), validate, **stage** them in MongoDB, and promote
them to production only when a human runs `approve`. Batches (admission years) in scope:
`config.BATCH_YEARS` = 2022–2026.

Decisions already made with the owner (do not revisit):
- **DTU**: `exam.dtu.ac.in` is behind a Cloudflare bot challenge. We do NOT bypass it (no
  stealth plugins, no CAPTCHA solving, no cookie/token replay, no alternative browser modes
  to get past it). DTU PDFs are downloaded by a human into `config.DTU_INBOX_DIR`; the DTU
  adapter ingests from there.
- **DB writes**: always staged; `python -m resultpipe approve <batch_id>` promotes.
- **Runtime**: local cron/launchd on the owner's machine. Modal only for heavy OCR.
- **Alerts**: none — logs (`data/logs/`) + a `pipeline_runs` collection.

## Sources (verified 2026-12-18)

### NSUT
- Notices: `POST https://www.imsnsit.org/imsnsit/notifications.php` with form
  `branch=EXAMINATION SECTION` (current) and additionally
  `olddata=Archive: Click to View Old Notices / Circulars` (archive, ~850 rows). Rows are
  `<tr>` with a `dd-mm-yyyy` date, title text, and an `href`. Plain HTTP works.
- B.Tech result notices look like: "Gazette Report(s) for Result(s) of 2025-26 ODD Sem: B Tech
  (1st, 3rd, 5th, and 7th Sem)", "…EVEN Sem: B Tech 8th…", "…B Tech - Lateral (1st, and 3rd
  Sem)", "…EVEN Sem: All Degree - All Semester". Also "Rectified Result…", "Result (Phase - N)
  of Summer Semester…", "Make-up Examination" (→ kind reappear/supplementary).
- The href is usually a **public Google Drive folder** (sometimes a `plum_url.php?...` redirect —
  follow it). The folder has per-program subfolders; we want `B Tech/` and `B Tech Lateral/`
  only, files like `Gazette Report B Tech Sem 3 2025-26.pdf`. `gdown.download_folder(url,
  skip_download=True)` lists files (id + path); `gdown.download(id=...)` downloads.
  `SourceItem.source_id` = the Drive **file id**.
- Gazette PDF layout (text PDFs from 2025-26 on; most 2023-24/2024-25 PDFs are **scanned
  images** → need `ocr.ensure_text_layer`). Header per page: "The Result of the following
  candidates of B.Tech. - Semester: 4 - <DEPT> - <BRANCH> examination held in - APR - MAY - 2026".
  Column headers: `Sl | Roll No | Name/Father's Name | (Sub: GR GP CRP / Cr) × N | TOT CR | TOT CRP
  | SGPA | CS`. Each student = 3 visual lines: (1) name + subject codes, (2) Sl, roll no, then
  per subject GR GP CRP, then TOT CR, TOT CRP, SGPA, CS, (3) father's name + per-subject **Cr**
  (credits). Failing rows sometimes wrap so a subject's Cr sits on its own line above
  `GR GP CRP`. Parse by **x-coordinates** (pdfplumber words): the header gives x of every
  `GR/GP/CRP/Cr` and the totals; assign each token to the nearest header column within the
  student's y-band. A `*` after CRP marks a failed subject. `0`-credit subjects (e.g. VAPD0101
  value-added courses) exist — keep them with credits 0.
  Check: Σ GP×Cr == TOT CRP and TOT CRP / TOT CR ≈ SGPA (2 dp).
- Roll numbers like `2024UBT1002`; batch = first 4 chars; branch_code = letters after the year
  (`UBT`) — matches the DB.

### IGDTUW
- React site; data API `https://www.igdtuw.ac.in/igdtuw-api-1/api/v1/` is gated by an
  invisible reCAPTCHA v3 → `POST auth/public-token` guest session. Using a normal Playwright
  headless Chromium that loads `https://www.igdtuw.ac.in/examinations/exam-results` works:
  capture the JSON of `exams/list/2/<search|none>/<startEpoch>/<endEpoch>/<offset>` responses
  (30 per page; type 2 = Result). Calling the list endpoint *from inside the page* (e.g.
  `page.evaluate(fetch(...))` after the page has obtained its own guest session) is fine — that
  is the site's own client flow. Do not try to mint tokens outside the browser.
- List row fields: `se_id` (→ source_id), `se_name` (title), `se_htaccess` (slug → detail page
  `https://www.igdtuw.ac.in/exam/details/<slug>`), `se_date` (epoch seconds → published_at).
- Detail page links the PDF at `https://www.igdtuw.ac.in/IGDTUW/uploads/<n>.pdf` — that URL is
  **directly downloadable** with plain HTTP (no token).
- Titles: "B.Tech CSE 5th Semester Result December 2025", "B.Tech_CSE_6th sem_may 2026.pdf",
  "B. Tech - CSE_AI 2nd Sem 2026", "LE_B.Tech_DMAM_4th_RE_May 2026" (LE = lateral entry, RE =
  reappear), "…Supplementary Exam Result…", "REVISED…". Skip M.Tech/Ph.D/MBA/MCA/B.Arch/BBA/B.Sc/M.Plan.
- PDF (text): "Consolidated Statement of Result / Programme : B.TECH CSE* Examination : December
  2025 / Semester : 5 Date of Declaration : 29-01-2026", table `Sr.No. | Enrollment No | Name |
  SGPA | <subject codes…>` with one grade per subject cell. **No credits printed** → credits.py
  infers them.
- Enrollment numbers are 11-digit strings with leading zeros (`00101012023`); batch = last 4
  digits. DB branch codes: AIML, CSE, CSE-AI, DMAM, ECE, ECE-AI, IT, MAE, MC (verify the
  mapping from "Programme" against the prod DB by matching enrollment numbers).
- Grade scale: A+ 10, A 9, B+ 8, B 7, C+ 6, C 5, D 4, F 0.

### DTU
- Drop-folder only (see decisions). Roll numbers in DB: `2K22/IT/114` (2022 batch), `23/ME/323`,
  `24/CS/108`, `25/CE/015`. Subject codes in DB look like `MA101`, `IT201`, some with a
  lowercase suffix (`AC101a`). Grade scale: O 10, A+ 9, A 8, B+ 7, B 6, C 5, P 4, F 0.

## Module ownership & interfaces

| Module | Responsibility |
|---|---|
| `colleges/nsut.py` (+ private helpers `colleges/nsut_*.py`) | discover / fetch / parse for NSUT |
| `colleges/igdtuw.py` (+ `colleges/igdtuw_*.py`) | discover / fetch / parse for IGDTUW, plus `list_all(start, end)` for backfill |
| `colleges/dtu.py` | inbox discover / fetch (copy) / parse |
| `credits.py` | credit inference + catalog application |
| `validate.py` | validation checks → `ValidationReport` |
| `store.py` | all MongoDB I/O: sources, runs, staging, approve/promote, subject catalog |
| `derive.py` | recompute CGPA / credits_completed / ranks / percentiles / departments; cache invalidation |
| `runner.py` | orchestration of one polling pass |
| `cli.py` + `__main__.py` | command line |
| `ocr.py` | `ensure_text_layer(path) -> Path` (Modal ocrmypdf, local fallback) |

Adapter functions: see `colleges/__init__.py` docstring (discover / fetch / parse).

```python
# credits.py
def apply_catalog(doc: ParsedDocument, catalog: dict[str, float]) -> int
    # fill missing SubjectResult.credits from the subject catalog (credits_source="catalog"); returns #filled
def infer_credits(doc: ParsedDocument, catalog: dict[str, float] | None = None) -> dict
    # for subjects still missing credits: solve integer credits per subject group from
    # SGPA = Σ(gp·cr)/Σcr across the students sharing that subject set (credits_source="inferred").
    # Then fill StudentSemesterResult.credits_registered (Σcr) and credits_secured (Σcr of non-fail)
    # when missing. Returns a report: {groups:[{subjects, credits, students, match_rate, scale_note}], unresolved:[...]}

# validate.py
def validate(doc: ParsedDocument, context: dict | None = None) -> ValidationReport
    # context (from Store.validation_context) may include:
    #   {"existing_students": {roll: {"name":..., "branch_code":..., "year_of_study":...}},
    #    "existing_semester_counts": {(year, semester): n}, "catalog": {code: credits}}

# store.py
class Store:
    def __init__(self, college: str, db=None)            # db: pymongo Database (tests inject in-memory)
    def seen_source_ids(self) -> set[str]
    def record_source(self, item: SourceItem, status: str, **fields) -> None
        # status: discovered | fetched | parsed | staged | skipped | failed
    def start_run(self, kind: str) -> str / finish_run(run_id, summary: dict) -> None
    def validation_context(self, doc: ParsedDocument) -> dict
    def subject_catalog(self) -> dict[str, float]
    def stage(self, doc: ParsedDocument, report: ValidationReport, credit_report: dict) -> str   # batch_id
    def list_batches(self, status: str | None = None) -> list[dict]
    def get_batch(self, batch_id: str) -> dict
    def approve(self, batch_id: str, *, allow_failed_validation=False) -> dict   # promotes + derive.recompute
    def reject(self, batch_id: str, reason: str) -> None

# derive.py
def recompute(db, years: list[str] | None = None, roll_nos: list[str] | None = None) -> dict

# runner.py
def run_once(colleges: list[str] | None = None, *, dry_run: bool = False) -> dict

# ocr.py
class OcrUnavailable(RuntimeError)
def has_text_layer(path: Path, sample_pages: int = 3) -> bool
def ensure_text_layer(path: Path) -> Path
```

## MongoDB

Production collections (one database per college; see `config.mongo_uri`), as the Node
backend reads them — **keep these shapes exactly**:
- `students`: `{rollNo, name, branch_code, cgpa, rank, credits_completed, percentile,
  year_of_study (str), branch_rank, profile_views}`
- `sgpas`: `{roll_no, semester (STRING, e.g. "3"), sgpa, credits_registered, credits_secured}`
  unique on (roll_no, semester)
- `scores`: `{roll_no, subject_code, branch_code, grade, marks (= grade points), semester
  (STRING)}` unique on (roll_no, subject_code, semester). **New fields:** `credits` (Number),
  `credits_source` (String).
- `departments`: `{year, departmentCode, Name, AverageCGPA, highestCGPA, lowestCGPA,
  medianCGPA, modeCGPA, branchSize}`
- `cachedstats`: `{key, data}` — after promotion delete keys `yearWiseStatsV2`, `battle:*`,
  `subjectAnalyticsV4:*`, `subjectAveragesV2`, and `wrapped:*:<roll>:*` for affected rolls.
- **New** `subjects`: `{subject_code, credits, credits_source, semesters: [str], branches:
  [str], updated_at}` — upserted on promotion; feeds `credits.apply_catalog`.

Pipeline-owned collections live in the **staging databases** `resultpipe_<college>` (`localdb.py`):
a local mongod on 127.0.0.1:27918 on the Mac, the Atlas cluster on the VPS (2026-12-20 decision below;
promoted rows are compacted so it fits the free tier): `pipeline_sources`, `pipeline_runs`,
`pipeline_batches`, `pipeline_staged` (one doc per staged student-semester, keyed by batch_id).
`Store(college)` uses `self.db` (production) and `self.sdb` (staging).

Promotion merge policy (never deletes prod rows):
- `regular` / `lateral`: upsert sgpas + scores for every staged row; insert unknown students
  (rank/cgpa filled by derive); update empty names.
- `revised` / `reappear` / `supplementary`: upsert only the staged rows; a reappear row
  replaces the prior grade for that (roll, subject, sem); sgpa replaced only if printed.
- Then `derive.recompute(years=affected years)`.
- CGPA rule: match how the existing DB values were produced (check empirically, read-only)
  — default is credit-weighted SGPA using `credits_registered`, equal weights when any
  semester lacks credits. Ranks: competition ranking (1,2,2,4) by CGPA desc within
  `year_of_study`; `branch_rank` same within (year, branch); `percentile =
  round((N - rank) / N * 100, 2)`. Departments as in the old `generate_department_stats.py`.

## Hard rules for everyone building this

1. **Production MongoDB is READ-ONLY during development.** Only `find`, `aggregate`,
   `count_documents`, `distinct` against the real URIs. Never insert/update/delete/drop/
   create_index there. Every write in tests goes to an in-memory MongoDB
   (`pymongo_inmemory`) or a `mongomock`-style fake injected via `Store(college, db=...)`.
2. Be polite to portals: sequential requests, ≥ `config.REQUEST_DELAY_S` apart, cache downloads
   under `data/raw/<college>/` and reuse them. Download only the handful of PDFs you need.
3. No bot-protection circumvention of any kind (see DTU decision).
4. Python 3.14 venv at `pipeline/.venv`; run tests with `cd pipeline && .venv/bin/python -m pytest`.
   Put tests in `pipeline/tests/test_<module>.py`; real-PDF tests should skip cleanly when the
   PDF isn't available.
5. Don't edit files owned by another module; note needed changes in your report instead.
6. Don't commit.

## Local reference material
- NSUT gazette PDFs (text, 2025-26): `/Volumes/DDrive/codes/resulthubnsutpipeline/original-data/2025-2026/{odd,even}/*.pdf`
- NSUT scanned PDFs: `…/original-data/2024-2025/odd/*.pdf`, `…/2023-2024/*/*.pdf`
- Previously-parsed JSON next to them (`scores.json`, `sgpa.json`, `students.json`) — useful as
  a cross-check but they carry the old parser's bugs (credits hard-coded to 4).
- Old scripts: `/Volumes/DDrive/codes/resulthubnsutpipeline/*.py` (scrape_results.py,
  calculate_ranks.py, calculate_department_ranks.py, generate_department_stats.py).

## Decisions recorded 2026-12-18 (owner)
- **Lateral entry is ingested.** Lateral students' `year_of_study` is the batch they join = roll
  year − 1 (`resultpipe/cohort.py`); verified on NSUT `2024L…` and IGDTUW `…2024` LE rows sitting
  5th-semester courses with the 2023 batch.
- **DTU sgpas credits keep prod's convention**: `credits_registered` = printed TC (credits earned),
  applied at promotion by `store.prod_credit_fields`. Parsed docs/validation keep the true
  registered total; per-subject `scores.credits` are unaffected.
- **DTU first-year section rolls** resolve via the packaged exact map
  `resultpipe/data/dtu_first_year_rolls.json` (7,865 entries) before name matching.

## Decision recorded 2026-12-20 (owner)

- **Server deployment is Atlas-only** (no MongoDB on the VPS): `PIPELINE_STAGING_URI` points at the
  shared Atlas cluster, staging lives in `resultpipe_*` databases there. To keep that within the
  512 MB free tier, a promoted batch's `pipeline_staged` rows are replaced by key stubs
  `{batch_id, roll_no, semester, compacted: true}` right after promotion (`Store.compact_promoted`,
  CLI `compact`). The stubs keep approval_check's newer-promoted-batch guard working; grades,
  SGPAs and credits are already in production and the `subjects` catalog. Staging ≈ 20 MB.
- The local mongod (127.0.0.1:27918) remains the default for development on the Mac.

