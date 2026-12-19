"""
IGDTUW adapter: discover / fetch / parse B.Tech results from https://www.igdtuw.ac.in.

* Listing (discover, list_all) drives a headless Chromium through the public results page; see
  igdtuw_portal.py for why and how (the site's own guest session, requests issued from inside
  the page, no token handling on our side).
* Title classification (which rows are B.Tech, semester, branch, kind) lives in igdtuw_titles.py.
* fetch() resolves the entry's uploaded file(s) (`upload/details/0/<se_id>/examFile`, the call the
  detail page makes) and downloads `https://www.igdtuw.ac.in/IGDTUW/uploads/<n>.pdf` with plain
  HTTP — those URLs are public.
* parse() reads the PDF tables by x-coordinates (igdtuw_pdf.py) and keeps only
  "Programme : B.TECH …" sections. IGDTUW does not print credits, so credits stay None
  (credits.py infers them from SGPAs).

`SourceItem.meta` carries: slug, se_start_date, semesters, branches, lateral, mixed, individual,
batch_range, title_reason and (after fetch) files.
"""

from __future__ import annotations
from ..cohort import cohort_year

import hashlib
import logging
import re
from collections import Counter
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

import requests

from .. import config
from ..grades import NON_RESULT_GRADES, grade_points, normalize_grade
from ..models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult
from . import igdtuw_portal as portal_mod
from .igdtuw_pdf import Section, parse_pdf
from .igdtuw_portal import DETAIL_PAGE, IgdtuwPortal, PortalError, file_url, throttle
from .igdtuw_titles import branch_from_programme, classify_title, is_btech_programme

logger = logging.getLogger(__name__)

COLLEGE = "igdtuw"
IST = timezone(timedelta(hours=5, minutes=30))
DISCOVER_WINDOW_DAYS = 120
# Earliest results we backfill (first semester of the 2022 batch was declared early 2023).
BACKFILL_START = date(2022, 12, 1)

# Branch digits of the enrollment number (positions 5-6 of "08601172022") → DB branch_code.
# Derived from the production students collection (3,985 of 3,987 students agree) and used only
# as a fallback / consistency check — the PDF "Programme" header is authoritative.
ENROLL_BRANCH_CODES: dict[str, str] = {
    "01": "CSE",
    "02": "ECE",
    "03": "IT",
    "04": "MAE",
    "16": "DMAM",
    "17": "CSE-AI",
    "18": "ECE-AI",
    "19": "AIML",
    "22": "MC",
}

_SGPA_RE = re.compile(r"^\d{1,2}(?:\.\d+)?$")
_LE_PROGRAMME_RE = re.compile(r"\(\s*LE\s*\)|\bLE\b|LATERAL", re.I)


# =============================================================================================
# Listing
# =============================================================================================
def _ts(d: date, end_of_day: bool = False) -> int:
    """Epoch seconds of the start (or last second) of a calendar day in IST, as the site uses."""
    t = dtime(23, 59, 59) if end_of_day else dtime(0, 0, 0)
    return int(datetime.combine(d, t, tzinfo=IST).timestamp())


def row_to_item(row: dict) -> Optional[SourceItem]:
    """Turn one `exams/list` row into a SourceItem, or None if it is not a B.Tech result."""
    title = (row.get("se_name") or "").strip()
    info = classify_title(title)
    if not info.is_btech:
        logger.debug("IGDTUW skip se_id=%s %r: %s", row.get("se_id"), title, info.reason)
        return None
    epoch = row.get("se_date") or row.get("se_start_date") or 0
    slug = row.get("se_htaccess") or ""
    return SourceItem(
        college=COLLEGE,
        source_id=str(row["se_id"]),
        title=title,
        url=DETAIL_PAGE + slug if slug else None,
        published_at=datetime.fromtimestamp(epoch, tz=timezone.utc) if epoch else None,
        kind=info.kind,  # type: ignore[arg-type]
        program="btech",
        semester=info.semester,
        branch_hint=info.branch,
        meta={
            "slug": slug,
            "se_start_date": row.get("se_start_date"),
            "semesters": info.semesters,
            "branches": info.branches,
            "lateral": info.lateral,
            "mixed": info.mixed,
            "individual": info.individual,
            "batch_range": list(info.batch_range) if info.batch_range else None,
            "title_reason": info.reason,
        },
    )


def _rows_to_items(rows: Iterable[dict], seen_ids: set[str] | None = None) -> list[SourceItem]:
    seen_ids = seen_ids or set()
    items: list[SourceItem] = []
    done: set[str] = set()
    for row in rows:
        sid = str(row.get("se_id"))
        if sid in seen_ids or sid in done:
            continue
        done.add(sid)
        item = row_to_item(row)
        if item is not None:
            items.append(item)
    return items


def _month_windows(start: date, end: date) -> list[tuple[int, int]]:
    """[start, end] split into calendar-month windows (what the site's archive search queries)."""
    windows: list[tuple[int, int]] = []
    cur = start
    while cur <= end:
        nxt = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
        last = min(end, nxt - timedelta(days=1))
        windows.append((_ts(cur), _ts(last, end_of_day=True)))
        cur = nxt
    return windows


def list_all(start: date, end: date, *, portal: Optional[IgdtuwPortal] = None) -> list[SourceItem]:
    """
    Every B.Tech result entry whose listing date (se_start_date) is in [start, end], for backfill.
    Walks month by month like the site's Archives → Results search. Newest first.
    """
    own = portal is None
    p = portal or IgdtuwPortal()
    try:
        p.open()
        rows: list[dict] = []
        for s, e in _month_windows(start, end):
            rows.extend(p.list_results(s, e))
    finally:
        if own:
            p.close()
    items = _rows_to_items(rows)
    items.sort(key=lambda i: (i.meta.get("se_start_date") or 0, int(i.source_id)), reverse=True)
    logger.info("IGDTUW list_all %s..%s: %d rows, %d B.Tech items", start, end, len(rows), len(items))
    return items


def discover(
    seen_ids: set[str],
    *,
    portal: Optional[IgdtuwPortal] = None,
    window_days: int = DISCOVER_WINDOW_DAYS,
    today: Optional[date] = None,
) -> list[SourceItem]:
    """B.Tech result entries listed in the last `window_days` days that are not in `seen_ids`."""
    today = today or datetime.now(IST).date()
    start = today - timedelta(days=window_days)
    own = portal is None
    p = portal or IgdtuwPortal()
    try:
        p.open()
        # +1 day: entries are sometimes scheduled with a start date slightly in the future.
        rows = p.list_results(_ts(start), _ts(today + timedelta(days=1), end_of_day=True))
    finally:
        if own:
            p.close()
    items = _rows_to_items(rows, seen_ids)
    logger.info("IGDTUW discover: %d listed, %d new B.Tech items", len(rows), len(items))
    return items


# =============================================================================================
# Fetch
# =============================================================================================
def _download(url: str, dest: Path) -> None:
    throttle()
    logger.info("IGDTUW: downloading %s -> %s", url, dest.name)
    r = requests.get(url, headers={"User-Agent": config.USER_AGENT}, timeout=120)
    r.raise_for_status()
    if not r.content.startswith(b"%PDF"):
        raise PortalError(f"{url} is not a PDF (content-type {r.headers.get('content-type')})")
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_bytes(r.content)
    tmp.replace(dest)


def extra_parts(path: Path) -> list[Path]:
    """Additional files of a multi-file entry, stored next to it as <se_id>__2.pdf, __3, ..."""
    return sorted(path.parent.glob(f"{path.stem}__*.pdf"), key=lambda p: int(p.stem.rsplit("__", 1)[1]))


def fetch(item: SourceItem, dest_dir: Path, *, portal: Optional[IgdtuwPortal] = None) -> Path:
    """
    Download the entry's PDF(s) to dest_dir/<se_id>.pdf (extra files as <se_id>__N.pdf).
    Idempotent: returns the cached file without any network access when it exists.
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    main = dest_dir / f"{item.source_id}.pdf"
    if main.exists() and main.stat().st_size > 0:
        return main

    files = item.meta.get("files")
    if not files:
        p = portal or portal_mod.shared_portal()
        files = [f for f in p.exam_files(item.source_id) if (f.get("up_ext") or "").lower() == ".pdf"]
        item.meta["files"] = files
    if not files:
        raise PortalError(f"IGDTUW se_id={item.source_id} ({item.title!r}) has no PDF attached")
    if len(files) > 1:
        logger.info("IGDTUW se_id=%s has %d files", item.source_id, len(files))
    # Extra parts first, main file last: main's existence marks a complete download.
    for k, f in list(enumerate(files))[1:]:
        part = dest_dir / f"{item.source_id}__{k + 1}.pdf"
        if not part.exists():
            _download(file_url(f), part)
    _download(file_url(files[0]), main)
    return main


# =============================================================================================
# Parse
# =============================================================================================
def _sha256(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for p in paths:
        h.update(p.read_bytes())
    return h.hexdigest()


def _is_lateral_programme(programme: str) -> bool:
    """'B.Tech (LE) CSE*' → True."""
    return bool(_LE_PROGRAMME_RE.search(programme))


def _mark_partial_rows(doc: ParsedDocument, item: SourceItem) -> None:
    """
    Re-appear / supplementary sheets list only re-taken subjects (columns = the subjects anyone in
    the section re-took; other cells blank) but print each student's UPDATED whole-semester SGPA
    (verified against prod: 133/195 rows equal the SGPA over the merged semester, 1/195 the
    listed subjects alone). Every row of such a sheet is flagged `extra["partial"]` +
    `extra["sgpa_scope"]="semester"`: credits.py / validate.py then skip it as SGPA evidence and
    store.py promotes the printed SGPA while merging only the listed grades. A sheet counts as
    re-appear when the title says so or when most rows have blank cells (regular sheets: none).
    """
    if not doc.students:
        return
    blank = sum(1 for st in doc.students if st.extra.get("blank_cells"))
    if item.kind in ("reappear", "supplementary") or blank / len(doc.students) >= 0.5:
        for st in doc.students:
            st.extra["partial"] = True
            st.extra["sgpa_scope"] = "semester"
        doc.warnings.append(
            f"re-appear sheet: {len(doc.students)} rows flagged partial ({blank} with blank cells); printed SGPAs "
            "are whole-semester values, listed subjects are only the re-taken ones"
        )
    elif blank:
        doc.warnings.append(f"{blank} row(s) with blank grade cells in a regular sheet")


def parse(path: Path, item: SourceItem) -> ParsedDocument:
    """Parse a downloaded IGDTUW result PDF (plus any extra parts) into B.Tech student rows."""
    path = Path(path)
    files = [path, *extra_parts(path)]
    doc = ParsedDocument(source=item, file_path=str(path), file_sha256=_sha256(files))

    sections: list[Section] = []
    for f in files:
        secs, warns = parse_pdf(f)
        sections.extend(secs)
        doc.warnings.extend(f"{f.name}: {w}" for w in warns)

    by_key: dict[tuple[str, int], StudentSemesterResult] = {}
    dropped_batches: Counter[str] = Counter()
    skipped_programmes: Counter[str] = Counter()
    sessions: list[str] = []
    title_lateral = bool(item.meta.get("lateral")) and not item.meta.get("mixed")

    for sec in sections:
        if not is_btech_programme(sec.programme):
            skipped_programmes[sec.programme] += len(sec.rows)
            continue
        semester = sec.semester or item.semester
        if semester is None:
            doc.warnings.append(f"section {sec.programme!r} pages {sec.pages}: no semester, skipped")
            continue
        if sec.examination and sec.examination not in sessions:
            sessions.append(sec.examination)
        prog_branch = branch_from_programme(sec.programme)
        lateral = _is_lateral_programme(sec.programme) or title_lateral

        for row in sec.rows:
            year = cohort_year(row.roll_no[-4:], lateral)  # LE students join the previous batch
            if year not in config.BATCH_YEARS:
                dropped_batches[year] += 1
                continue
            enroll_branch = ENROLL_BRANCH_CODES.get(row.roll_no[5:7])
            branch = prog_branch or enroll_branch or item.branch_hint
            if branch is None:
                doc.warnings.append(f"{row.roll_no}: unknown branch for programme {sec.programme!r}, skipped")
                continue
            if enroll_branch and prog_branch and enroll_branch != prog_branch:
                doc.warnings.append(
                    f"{row.roll_no}: programme says {prog_branch}, enrollment digits say {enroll_branch}"
                )

            subjects: list[SubjectResult] = []
            pending: dict[str, str] = {}
            for code in sec.subject_codes:  # keep the PDF's column order
                raw = row.grades.get(code)
                if raw is None:
                    continue
                g = normalize_grade(raw)
                gp = grade_points(COLLEGE, g)
                if gp is None:
                    # RL / WH / UFM / unknown token: not a result yet; keep it visible but never stage it.
                    pending[code] = raw
                    if g not in NON_RESULT_GRADES:
                        doc.warnings.append(f"{row.roll_no} sem {semester}: unknown grade {raw!r} in {code}")
                    continue
                subjects.append(SubjectResult(subject_code=code, grade=g, grade_points=gp))
            if not subjects:
                doc.warnings.append(
                    f"{row.roll_no} sem {semester}: no gradable subjects (SGPA {row.sgpa_raw!r}), skipped"
                )
                continue

            sgpa: Optional[float] = None
            if row.sgpa_raw and _SGPA_RE.match(row.sgpa_raw):
                sgpa = float(row.sgpa_raw)
                if not 0 <= sgpa <= 10:
                    doc.warnings.append(f"{row.roll_no}: SGPA {row.sgpa_raw} out of range, ignored")
                    sgpa = None
            elif row.sgpa_raw:
                doc.warnings.append(f"{row.roll_no} sem {semester}: SGPA {row.sgpa_raw!r} not numeric")

            extra = {"programme": sec.programme, "sr_no": row.sr_no, "page": row.page}
            if len(row.grades) < len(sec.subject_codes):
                extra["blank_cells"] = len(sec.subject_codes) - len(row.grades)
            if lateral:
                # LE students are enrolled a year after the regular cohort they study with
                # (LE "…2024" rolls sit the 2023 batch's semester 3+), so year_of_study is already
                # the cohort year (see cohort.py); keep the enrollment year for reference.
                extra["enrollment_year"] = row.roll_no[-4:]
            if sec.examination:
                extra["examination"] = sec.examination
            if sec.declared:
                extra["declared"] = sec.declared
            if pending:
                extra["pending_grades"] = pending
            if row.sgpa_raw and sgpa is None:
                extra["sgpa_raw"] = row.sgpa_raw

            key = (row.roll_no, semester)
            existing = by_key.get(key)
            if existing is not None:
                # Same student/semester twice in one document (e.g. split sections): merge subjects.
                have = {s.subject_code for s in existing.subjects}
                existing.subjects.extend(s for s in subjects if s.subject_code not in have)
                if sgpa is not None:
                    existing.sgpa = sgpa
                doc.warnings.append(f"{row.roll_no} sem {semester}: listed twice, merged")
                continue
            by_key[key] = StudentSemesterResult(
                roll_no=row.roll_no,
                name=row.name,
                branch_code=branch,
                year_of_study=year,
                semester=semester,
                sgpa=sgpa,
                subjects=subjects,
                is_lateral=lateral,
                extra=extra,
            )

    doc.students = list(by_key.values())
    doc.exam_session = " / ".join(sessions) or None
    _mark_partial_rows(doc, item)
    if dropped_batches:
        doc.warnings.append(
            "dropped students outside BATCH_YEARS: "
            + ", ".join(f"{y}: {n}" for y, n in sorted(dropped_batches.items()))
        )
    if skipped_programmes:
        doc.warnings.append(
            "skipped non-B.Tech sections: " + ", ".join(f"{p!r} ({n} rows)" for p, n in skipped_programmes.items())
        )
    if not sections:
        doc.warnings.append("no result tables found in PDF")
    logger.info(
        "IGDTUW parse se_id=%s: %d sections, %d B.Tech student-semesters, %d warnings",
        item.source_id,
        len(sections),
        len(doc.students),
        len(doc.warnings),
    )
    return doc
