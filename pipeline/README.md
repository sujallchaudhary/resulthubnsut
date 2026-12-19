# ResultHub result pipeline

Detects new B.Tech results for **NSUT, DTU and IGDTUW**, parses the PDFs (including per-subject
**credits**), validates them, **stages** them in MongoDB and only promotes them to the live site
when you run `approve`. After promotion it recomputes CGPA / ranks / percentiles / department
stats and clears the backend caches.

```
 NSUT notices ─┐                                   ┌─ validate ─┐
 IGDTUW site ──┼─ discover → fetch → parse → credits┤            ├→ stage ──(you: approve)──→ production
 DTU inbox ────┘   (data/raw/<college>/)            └────────────┘           + derive + cache clear
```

* Nothing touches the live collections until `approve`. Staged data lives in a **local MongoDB on
  this machine** (`resultpipe_<college>` databases on `127.0.0.1:27918`, data in `data/mongo/`),
  which the pipeline starts by itself. It never goes to the production Atlas cluster: that is a
  shared 512 MB free tier, and staging there once pushed it over quota and blocked writes for every
  app on it (2026-12-18).
* Everything is logged to `data/logs/` and to the local `pipeline_runs` collection. There are no alerts.
* Sources: NSUT (imsnsit notices → Google Drive gazettes), IGDTUW (exam-results page → PDFs),
  DTU (PDFs **you** download, see below). The design contract is in `CONTRACTS.md`.

All commands below are run from this folder (`pipeline/`):

```bash
cd ~/Documents/codes/resulthubnsut/pipeline
.venv/bin/python -m resultpipe --help
```

---

## DTU: download, drop, done

DTU's result site (`exam.dtu.ac.in`) sits behind a Cloudflare bot check. The pipeline **never**
contacts it. You download the files in your own browser and the pipeline does the rest.

### 1. Open the result page and the inbox

```bash
.venv/bin/python -m resultpipe dtu open
```

This opens `https://exam.dtu.ac.in/result.htm` in your normal browser and the inbox folder
(`pipeline/data/inbox/dtu/`) in Finder. If Cloudflare shows a check, complete it in the browser.

### 2. Download, then drop everything into the inbox

You don't need to be careful here. Download whatever is new, or simply everything, and drag the
files into the inbox folder:

| You can drop… | The pipeline… |
|---|---|
| B.Tech result PDFs with any file name (`E26_BTECH_II_CS_1970.pdf`, `Result (3).pdf`, …) | reads the **content** to find programme, semester, branch, kind (regular / revised / re-appear / summer), exam session and declaration date |
| M.Tech, MBA, BBA, B.Des, M.Sc, Ph.D, B.Tech (Cont. Education), notices, consolidated or convocation lists | recognises them and skips them, then files them under `inbox/ignored/` |
| the same file twice, or a re-download with a different name | collapses byte-identical copies (and identical content) into one |
| `.zip` archives, sub-folders | unpacks / scans them recursively |
| a half-finished download (`.crdownload`) or a file still being written | waits for the next pass |
| a "PDF" that is really the Cloudflare page / an HTML error | skips it with the message "not a PDF — it is a web page… save the PDF again" |
| a truncated / corrupt PDF | skips it with the message "PDF is damaged or incomplete. Download it again." |

### 3. Check what was recognised (optional)

```bash
.venv/bin/python -m resultpipe dtu status
```

```
file                          program  semester  branch  kind      exam_session  batches         state
E26_BTECH_II_CS_1970.pdf      btech    2         CS      regular   MAY 2026      2023,2024,2025  new — will be ingested
E26_RE_BTECH_BT_4_1966.pdf    btech    4         BT      reappear  MAY 2026      2022            new — will be ingested
Result_Notice_1969.pdf        unknown                                                             new — will be skipped   no result table (notice / circular?)
```

### 4. Ingest, review, approve

```bash
.venv/bin/python -m resultpipe watch --college dtu     # or: dtu ingest (same thing). Stages, never goes live
.venv/bin/python -m resultpipe batches --status staged
.venv/bin/python -m resultpipe show <batch_id>         # validation, credits, diff against production
.venv/bin/python -m resultpipe approve <batch_id>      # promote + recompute CGPA/ranks + clear caches
```

After a file is staged it is moved to `inbox/processed/<yyyy-mm>/`, and skipped files go to
`inbox/ignored/<yyyy-mm>/`. The inbox therefore only ever shows what still needs attention. The
30-minute job (see "Running it automatically") also picks up dropped files on its own.

### What the DTU parser handles

* Both DTU layouts seen so far: 2024+ (`Sr.No Roll No. Name … SGPA TC Failed Courses` + a
  `4.00` credits row) and 2023 (`Sr.No Name Roll No. … TC SGPA Papers Failed` + `Credits 2 4 4`).
  Every student block carries its own subject columns, and columns are located by x/y coordinates.
* Credits are printed, so they are stored per subject (`credits_source: "printed"`).
  `credits_registered` = Σ credits, `credits_secured` = the printed **TC** (credits earned).
* **Re-appear / re-register rows** list only the re-taken subjects, while the printed SGPA/TC
  cover the whole semester. Such rows are flagged `extra.partial` + `extra.sgpa_scope="semester"`
  and keep the printed SGPA/TC; `credits_registered` is left empty (the stored value is kept on
  promotion). A sheet made mostly of such rows is merged as `reappear`. Validation skips these
  rows in the SGPA/totals checks (they can't be recomputed from the listed subjects).
* **First-year section roll numbers** (`25/A01/020`) are printed for the 2025 batch's first year
  instead of the branch roll (`25/CS/123`). They are mapped through a read-only snapshot of
  `students` (`data/raw/dtu/student_index.json`), matched by name + branch + batch. Only unique
  matches are used; same-name students in one branch are dropped and listed in the batch warnings.
  The snapshot refreshes itself (read-only) when such a file arrives. To refresh by hand:
  `.venv/bin/python -m resultpipe.colleges.dtu refresh-index`.
* **Summer-semester sheets** (`SUM26_*`: `Sr.No Roll No. Name of Student Failed Courses`, no
  SGPA/TC) are merged as `supplementary`: each row is partial with `row_type="summer"`, so promotion
  keeps the better of the stored and the summer grade and recomputes that semester's SGPA. Promote
  the regular result of a semester *before* its summer sheet (a regular upsert would overwrite an
  improved grade). Programme, kind and semester are read from the programme line only (open
  electives like `MBA-104` in the legend don't matter); see `docs/dtu_pdf_format.md`.
* `DT` (detained) is stored as `F` with a note. `RL`/`RW` (result later / withdrawn) are never
  staged as grades. Students outside `BATCH_YEARS` (e.g. 2K21) are dropped with a warning.

If DTU changes its layout, `parse` fails with a message pointing at:

```bash
.venv/bin/python -m resultpipe.colleges.dtu inspect <file.pdf> --pages 1,2   # words + x positions, detected columns
.venv/bin/python -m resultpipe.colleges.dtu parse <file.pdf>                 # parse summary, no database
```

---

## Setup (once)

```bash
cd ~/Documents/codes/resulthubnsut/pipeline
python3.14 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium          # IGDTUW is read with a normal headless browser
```

* **MongoDB**: the URIs come from the backend's `../.env` (`MONGODB_URI_NSUT`, `MONGODB_URI_DTU`,
  `MONGODB_URI_IGDTUW`). An optional `pipeline/.env` overrides them.
* **Modal** (OCR of scanned PDFs): `.venv/bin/modal token new` (already done on this Mac). No deploy
  is needed: the first OCR run builds the image (about 2 minutes, once). Optionally deploy it with
  `.venv/bin/modal deploy -m resultpipe.modal_ocr` so later runs start faster.
* Optional local OCR fallback: `brew install ocrmypdf`.

Tests use a throwaway local `mongod` and never touch production:

```bash
.venv/bin/python -m pytest -q                     # whole suite
.venv/bin/python -m pytest -q tests/test_dtu.py   # one module
```

---

## Daily operation

```bash
.venv/bin/python -m resultpipe watch                 # one pass over all colleges (what the scheduler runs)
.venv/bin/python -m resultpipe watch --dry-run       # parse + validate + diff, write nothing
.venv/bin/python -m resultpipe batches               # what is waiting for you
.venv/bin/python -m resultpipe show <batch_id>       # validation checks, credit sources, diff vs production
.venv/bin/python -m resultpipe approve <batch_id>    # promote (asks for confirmation; -y to skip)
.venv/bin/python -m resultpipe reject <batch_id> --reason "duplicate of …"
.venv/bin/python -m resultpipe sources --status failed   # anything the pipeline could not handle
.venv/bin/python -m resultpipe runs                  # recent passes
```

### Staging and approval

1. `watch` stages each source document as one **batch** (`pipeline_batches` + one
   `pipeline_staged` row per student-semester). It runs validation checks (SGPA recompute, roll
   formats, cohort size against the DB, credits, …) and a diff against production.
2. `approve` refuses batches whose validation failed unless you pass `--force`. It also
   recomputes the diff against production *as it is now* (the stored diff is a snapshot from
   staging time) and refuses, unless you pass `--allow-regression`, when the batch would turn
   pass grades into fail grades or when a newer promoted batch (later publication date) covers
   student-semesters this batch would change. That is the case of approving a regular sheet
   after its re-appear sheet. `show` and `approve` print this live diff. Promotion never
   deletes production rows:
   * `regular` / `lateral`: upserts `sgpas` + `scores`, inserts unknown students, fills empty names;
   * `revised` / `reappear` / `supplementary`: upserts only the staged rows. A re-appear grade
     replaces the earlier grade for that (roll, subject, semester).
   * **Partial rows** (a row listing only some of the semester's stored subjects):
     - re-appear sheets of DTU and IGDTUW print the student's *updated whole-semester* SGPA
       (`extra.sgpa_scope="semester"`): grades are merged and the printed SGPA replaces the
       stored one; stored credit totals are only overwritten by non-empty printed values;
     - NSUT back-paper rows inside regular gazettes print an SGPA of the re-taken subjects only:
       grades are merged and the semester SGPA is recomputed from the merged scores when every
       subject's credits are known (otherwise the stored SGPA is kept). A back-paper row whose
       semester has no stored SGPA row never writes an SGPA, even when approved again.
     - DTU marks a row partial only when its subjects don't reproduce the printed SGPA *and* it
       looks like a re-appear row: the header or file name says re-appear, the student is from an
       older batch, the row lists fewer subjects than the regular rows, it has blank subject
       columns, or its TC exceeds the listed credits. Other mismatches stay SGPA mismatches.
       Validation (`partial_rows`) fails when more than 25% of a regular document's rows were
       flagged this way, because that can be a layout mis-parse. Check the PDF and use `--force`.
3. `derive` (run automatically on approve) recomputes CGPA, `credits_completed`, ranks,
   `branch_rank`, percentiles and `departments` for the affected batches, then clears the backend
   caches (`yearWiseStatsV2`, `battle:*`, `subjectAnalyticsV4:*`, `subjectAveragesV2`, `wrapped:*`).

### Backfill

```bash
.venv/bin/python -m resultpipe backfill igdtuw --since 2023-01-01 [--until 2026-12-31] [--max-items 20] [--dry-run]
.venv/bin/python -m resultpipe backfill nsut --archive [--max-items 20] [--dry-run]
.venv/bin/python -m resultpipe ingest <file.pdf> --college nsut [--semester 5] [--kind revised] [--dry-run]
```

DTU has no portal backfill. For old results, drop the old PDFs into the inbox the same way.
Already-seen files are recognised by their sha256 and skipped.

---

## Admin dashboard (local Pipeline API)

The web dashboard (`/admin` on the site) manages staging through a small HTTP API that runs **on
this machine** next to the local staging MongoDB. Start it when you want to use the pipeline panels:

```bash
.venv/bin/python -m resultpipe serve                 # http://127.0.0.1:8787/api  (--port N to change)
```

* **Token**: on first start it generates one, stores it in `data/admin_token` (mode 600, not in git)
  and prints it. Paste it into the dashboard's login screen ("pipeline token"). To use your own,
  set `PIPELINE_ADMIN_TOKEN` (in the environment or `pipeline/.env`); delete `data/admin_token` to
  rotate the generated one.
* It listens on 127.0.0.1 only (`--host` accepts only loopback addresses) and answers CORS for the
  origins in `PIPELINE_ADMIN_ORIGINS` (default: `https://www.resulthubnsut.com`,
  `https://resulthubnsut.com`, `http://localhost:3000`), including Chrome's private-network
  preflight. From the deployed dashboard use Chrome and allow its "local network access" prompt.
* What it does is exactly what the CLI does: list/show batches (+ live diff vs production), reject,
  approve / approve-all / restage / watch / backfill as **jobs** (one at a time, each holding the
  same `data/pipeline.lock` as the 30-minute job, so they never overlap; a busy lock fails the job
  with a message), DTU inbox status and uploads (PDF/ZIP, ≤ 50 MB each, saved into
  `data/inbox/dtu/`), and the DTU "todo" list.
* **DTU todo**: B.Tech PDFs listed on the last saved results page (`data/raw/dtu/result_page_*.html`)
  of the current academic year (`?all=true`: every year) that are neither recorded in
  `pipeline_sources` nor already in the inbox (pending, `processed/`, `ignored/`). To refresh it,
  save `https://exam.dtu.ac.in/result.htm` from your browser and upload it in the dashboard
  (`POST /api/dtu/results-page`). The server never requests exam.dtu.ac.in.
* Job logs: `GET /api/jobs/<id>?since=<n>`; the last 50 jobs are in memory and a summary of each
  (with the last 500 log lines) is kept in the local `resultpipe_admin.pipeline_jobs` collection.
  Jobs still queued/running when the server stops are marked failed on the next start.

API reference: `../docs/ADMIN_API.md` ("Pipeline API"). Code: `resultpipe/server.py`.

---

## NSUT summer semester (grade improvements)

NSUT's "Result (Phase N) of Summer Semester" sheets list one row per re-attempted course (roll,
course code, grade) with no semester and no SGPA. The pipeline:

1. keeps only the B.Tech / B.Tech (Lateral) sections (`colleges/nsut_summer.py`);
2. places each course in the semester where the student already has it in production (read-only
   lookup; rows it can't place are dropped and listed in the batch warnings);
3. on approval **keeps the better grade**: a summer grade replaces the stored one only if it has more
   grade points (`store.BEST_GRADE_ROW_TYPES`), then recomputes that semester's SGPA from the merged
   grades and per-subject credits (only for semesters that actually improved) → CGPA/ranks via derive.

Approve summer batches *after* the regular gazettes of the same year (`approve-all` orders them by
notice date). Rows dropped because the course wasn't in production yet can be picked up after the
gazettes are promoted with `restage --college nsut <summer batch ids>`.

Make-up examination sheets list marks for a missed exam, not grades, so they are skipped.

## Running it automatically (every 30 minutes)

**On a server / VPS:** run it with Docker instead. `docker compose up -d` in the repo root starts the
backend and the Pipeline API (built-in 30-minute watch; staging in Atlas via PIPELINE_STAGING_URI). See [deploy/DOCKER.md](deploy/DOCKER.md).
The launchd/cron setup below is for running on your own Mac.

`deploy/run_watch.sh` runs one `watch` pass from the venv and appends its output to
`data/logs/watch-YYYY-MM.log`. Overlapping runs are safe because the runner holds a lock.

**launchd (recommended on macOS)**

```bash
cp deploy/com.resulthub.pipeline.watch.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.resulthub.pipeline.watch.plist
launchctl kickstart -k gui/$(id -u)/com.resulthub.pipeline.watch     # run now
launchctl print gui/$(id -u)/com.resulthub.pipeline.watch | head -30  # status
launchctl bootout gui/$(id -u)/com.resulthub.pipeline.watch           # stop / uninstall
```

**cron (alternative)**: `crontab -e`, then paste the line from `deploy/crontab.example`.

The plist and crontab contain absolute paths to this repository; edit them if you move it.

---

## Data model additions

| Collection | What's new |
|---|---|
| `scores` | `credits` (Number) and `credits_source` (`printed` / `inferred` / `catalog`) per subject row |
| `subjects` (new) | `{subject_code, credits, credits_source, semesters[], branches[], updated_at}`, upserted on promotion; used to fill credits for colleges that don't print them |
| `pipeline_sources` *(local staging DB)* | every discovered source and its status (`discovered → fetched → parsed → staged / skipped / failed`) |
| `pipeline_runs` *(local staging DB)* | one document per `watch` / `backfill` / `ingest` pass with its summary |
| `pipeline_batches`, `pipeline_staged` *(local staging DB)* | staged batches and their rows, awaiting `approve` / `reject` |

Only `scores.credits*` and the `subjects` catalog are added to production. Keep an eye on the
Atlas quota (512 MB shared): after the 2026-12-18 cleanup (request logs + three unused `scores`
indexes dropped) the cluster sits around 313 MB; promoting credits adds roughly 20 MB.

Existing collections keep their exact shapes (`students`, `sgpas`, `scores`, `departments`,
`cachedstats`); semesters are strings (`"3"`).

Credits per college: NSUT and DTU print them; IGDTUW doesn't, so `credits.py` infers integer
credits from the SGPAs of students who share a subject set, then reuses the `subjects` catalog.

---

## OCR (scanned PDFs)

Most NSUT gazettes for 2023-24 and 2024-25 have no text layer: the pages are vector outlines or
scans. `resultpipe.ocr.ensure_text_layer()` returns a cached OCR'd copy at `data/ocr/<sha256>.pdf`:

1. **Modal** (default, `PIPELINE_OCR=modal`): ocrmypdf + Tesseract in a Debian container. Large
   PDFs (60–80 MB, ~130 pages) are split into 8-page chunks that run in parallel and are merged
   with pypdf. Finished chunks are cached, so an interrupted run never pays twice.
2. local `ocrmypdf` if it is on `PATH` (`PIPELINE_OCR=local` forces it);
3. otherwise `OcrUnavailable` is raised and the item is recorded as failed (`PIPELINE_OCR=off` disables OCR).

```bash
.venv/bin/python -m resultpipe.ocr "<gazette.pdf>" --pages 2-3   # cheap 2-page test
```

Tesseract runs with `--psm 6` by default. On NSUT gazette pages this read 36/36 roll numbers and
34/36 SGPAs correctly; the default mode got 2/36 SGPAs. Subject-code / credit cells and names
(two lines inside one cell) come out garbled, so for scanned gazettes rely on the numeric columns
(GR, GP, CRP, TOT CR, SGPA) and on the subject catalog.

---

## Configuration (environment, or `pipeline/.env`)

| Variable | Default | Meaning |
|---|---|---|
| `PIPELINE_BATCH_YEARS` | `2022,2023,2024,2025,2026` | admission batches to ingest |
| `DTU_INBOX_DIR` | `data/inbox/dtu` | where you drop DTU files |
| `DTU_RESULTS_URL` | `https://exam.dtu.ac.in/result.htm` | page opened by `dtu open` (in your browser) |
| `PIPELINE_DTU_STUDENT_INDEX` | `on` | `off` = never auto-refresh the read-only student snapshot |
| `PIPELINE_OCR` | `modal` | `modal` / `local` / `off` |
| `PIPELINE_OCR_CHUNK_PAGES` | `8` | pages per Modal OCR job |
| `PIPELINE_OCR_PSM` | `6` | Tesseract page-segmentation mode (`default` = Tesseract's own) |
| `PIPELINE_OCR_RASTER_DPI` | unset | Modal only: pre-rasterise at this DPI before OCR |
| `PIPELINE_REQUEST_DELAY_S` | `2` | minimum delay between requests to a portal |
| `PIPELINE_DATA_DIR` | `data` | raw files, OCR cache, logs, inbox, local staging DB |
| `PIPELINE_STAGING_URI` | `mongodb://127.0.0.1:27918` (auto-started) | where staging lives (`resultpipe_*` DBs). The Docker/VPS setup uses the Atlas cluster — fine at ~20 MB because promoted batches are compacted |
| `PIPELINE_ADMIN_TOKEN` | generated into `data/admin_token` | bearer token of the local admin API (`serve`) |
| `PIPELINE_ADMIN_ORIGINS` | `https://www.resulthubnsut.com,https://resulthubnsut.com,http://localhost:3000` | browser origins allowed to call the admin API |

---

## Troubleshooting

| Symptom | What to do |
|---|---|
| `dtu status` says "not a PDF — it is a web page" | The browser saved the Cloudflare/HTML page. Open the link, let the PDF load, then save it again. |
| "PDF is damaged or incomplete" | The download was cut off. Download it again. The broken copy is filed under `inbox/ignored/`. |
| A DTU file is "waiting": scanned PDF and OCR unavailable | Check `.venv/bin/modal token current`, or `brew install ocrmypdf`. It is retried on the next pass. |
| A DTU batch warns "dropped N ambiguous section rolls" | Two first-year students in that branch share a name. Their rows are in the PDF; enter them by hand or ignore them. |
| `parse` raises "no student rows could be read" | DTU changed its layout: run `python -m resultpipe.colleges.dtu inspect <file>` and extend `colleges/dtu_layout.py`. |
| `watch` prints `locked` | Another pass is still running (or crashed and left `data/pipeline.lock` while running). Wait, or check `ps`. |
| launchd job never runs / "Operation not permitted" in `data/logs/launchd.log` | macOS privacy: give `/bin/bash` (and for cron, `/usr/sbin/cron`) **Full Disk Access** in System Settings → Privacy & Security, because the repo lives under `~/Documents`. |
| Modal warns "config file … can be accessed by other users" | `chmod 600 ~/.modal.toml` |
| A batch failed validation but you checked the data and it's right | `approve <batch_id> --force` |
| A small sheet (lateral/reappear, a few students) fails `sgpa_recompute` | Its credits can't be pinned down from 2–4 SGPAs. Stage/approve the regular sheet of that semester first, then `restage --failed`: credits then come from the catalog. |
| You fixed a parser or the catalog grew | `restage [--college X] [--failed] [batch_id …]` re-parses staged batches from their cached files. |
| Writes fail with "over your space quota" | The Atlas cluster is full. Free space there; run `python -m resultpipe compact` (staging shares the cluster on the VPS). |
| `approve` refuses: "would undo newer production data" | You are approving an older result after a newer one (e.g. the regular sheet after its re-appear sheet). Usually `reject` it. Use `--allow-regression` only if this batch really is the latest. |
| A promoted batch was wrong | Promotion never deletes rows. Re-ingest the corrected PDF (as `--kind revised`) and approve it; it overrides the affected rows. |

Logs: `data/logs/pipeline.log` (detailed, rotating) and `data/logs/watch-YYYY-MM.log` (one block
per scheduled pass).

---

## Module map

| File | Role |
|---|---|
| `resultpipe/colleges/nsut*.py`, `igdtuw*.py` | portal discovery, download, PDF parsing |
| `resultpipe/colleges/dtu.py` | DTU inbox adapter: discover / fetch / parse / move_processed / inbox_status / open_portal |
| `resultpipe/colleges/dtu_classify.py` | content-based classification (programme, semester, kind, session) |
| `resultpipe/colleges/dtu_layout.py` | coordinate-based DTU table parser + `inspect` |
| `resultpipe/colleges/dtu_inbox.py` | inbox scanning, unzip, sha256, classification cache, moving files |
| `resultpipe/ocr.py`, `resultpipe/modal_ocr.py` | text-layer detection, Modal / local OCR |
| `resultpipe/credits.py`, `validate.py` | credit inference / catalog, validation checks |
| `resultpipe/store.py`, `derive.py`, `runner.py`, `cli.py` | MongoDB staging + promotion, CGPA/ranks, orchestration, CLI |
| `resultpipe/server.py` | local Pipeline API for the admin dashboard (`serve`) |
| `deploy/` | launchd plist, crontab example, `run_watch.sh` |
