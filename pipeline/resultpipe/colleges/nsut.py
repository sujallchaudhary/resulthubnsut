"""
NSUT adapter: discover / fetch / parse for the Examination Section's B.Tech gazette reports.

discover(seen_ids, include_archive=False)
    Lists the EXAMINATION SECTION notice board (and optionally the ~850-row archive), keeps
    B.Tech result notices, resolves their links and emits one SourceItem per B.Tech PDF.
    Gazette notices usually point to a shared Google Drive folder with one sub-folder per
    programme; only files under "B Tech/" and "B Tech Lateral/" are emitted
    (source_id = Drive file id).  Direct Drive-file links (old-style gazettes, summer /
    make-up results) become one item each.  Non-Drive links (plum_url.php → PDF) become an
    item keyed by the notice and are re-resolved in a fresh session by fetch().

fetch(item, dest_dir)
    Downloads to dest_dir/<source_id>.pdf (idempotent; validated to be a PDF).

parse(path, item)
    Coordinate-based gazette parsing (see nsut_gazette.py) + conversion to the shared models,
    per-student arithmetic checks, batch filtering and back-paper detection.  Scanned PDFs
    are first passed through resultpipe.ocr.ensure_text_layer().
"""

from __future__ import annotations
from ..cohort import cohort_year
from . import nsut_summer as ns

import hashlib
import logging
import re
import shutil
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Optional

from .. import config
from ..grades import FAIL_GRADES, NON_RESULT_GRADES, grade_points, normalize_grade
from ..models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult
from . import nsut_gazette as gz
from . import nsut_notices as nt

logger = logging.getLogger(__name__)

COLLEGE = "nsut"
SGPA_TOL = 0.0101  # printed SGPA is TOT CRP / TOT CR rounded (or truncated) to 2 dp
FolderLister = Callable[[str], list[tuple[str, str]]]


class NsutParseError(RuntimeError):
    """Raised when a gazette cannot be parsed at all (e.g. scanned PDF and OCR unavailable)."""


# ======================================================================================
# discover
# ======================================================================================


def _notice_item_id(notice: nt.Notice) -> str:
    return "notice-" + hashlib.sha1(notice.key.encode()).hexdigest()[:16]


def _pick_notice(
    candidates: list[tuple[nt.Notice, nt.NoticeInfo]], semester: Optional[int], lateral: bool
) -> tuple[nt.Notice, nt.NoticeInfo]:
    """Choose the notice that announced a given folder file: same semester & lateral-ness, earliest."""

    def score(c: tuple[nt.Notice, nt.NoticeInfo]) -> tuple[int, int, Any]:
        n, info = c
        sem_rank = 0 if (semester is not None and semester in info.semesters) else (1 if not info.semesters else 2)
        lat_rank = 0 if info.lateral is lateral else (1 if info.lateral is None else 3)
        return (sem_rank, lat_rank, n.date)

    return min(candidates, key=score)


def _kind_for(notice_info: nt.NoticeInfo, lateral_folder: bool, extra_text: str = "") -> str:
    kind = notice_info.kind
    text_kind = nt.kind_from_text(extra_text) if extra_text else "regular"
    if text_kind in ("revised", "reappear", "supplementary"):
        return text_kind
    if kind in ("revised", "reappear", "supplementary"):
        return kind
    return "lateral" if lateral_folder else "regular"


def _parity(semester: Optional[int], info: nt.NoticeInfo) -> Optional[str]:
    if info.parity:
        return info.parity
    if semester:
        return "odd" if semester % 2 else "even"
    return None


def discover(
    seen_ids: set[str],
    *,
    include_archive: bool = False,
    session: Optional[nt.PoliteSession] = None,
    folder_lister: Optional[FolderLister] = None,
) -> list[SourceItem]:
    """Return new NSUT B.Tech result sources (one per PDF), skipping ids in `seen_ids`."""
    sess = session or nt.PoliteSession()
    lister = folder_lister or nt.list_drive_folder
    items: dict[str, SourceItem] = {}
    try:
        notices = nt.fetch_notices(sess, include_archive=include_archive)
        selected = sorted(
            ((n, info) for n in notices if (info := nt.classify_notice(n.title)) is not None),
            key=lambda c: c[0].date,
        )
        logger.info("NSUT: %d B.Tech result notices out of %d", len(selected), len(notices))

        folders: dict[str, list[tuple[nt.Notice, nt.NoticeInfo]]] = defaultdict(list)
        for notice, info in selected:
            try:
                link = nt.resolve_link(sess, notice)
            except Exception as e:  # network hiccup on one notice must not kill the pass
                logger.warning("NSUT: could not resolve %r: %s", notice.title, e)
                continue
            base_meta = {
                "notice_title": notice.title,
                "notice_date": notice.date.strftime("%d-%m-%Y"),
                "notice_href": notice.href,
                "academic_year": info.academic_year,
                "from_archive": include_archive,
            }
            if link.type == "drive_folder":
                folders[link.id].append((notice, info))  # type: ignore[index]
            elif link.type == "drive_file":
                sem = info.semesters[0] if len(info.semesters) == 1 else nt.semester_from_name(notice.title)
                _add(
                    items,
                    seen_ids,
                    SourceItem(
                        college=COLLEGE,
                        source_id=link.id,  # type: ignore[arg-type]
                        title=notice.title,
                        url=link.url,
                        published_at=notice.date,
                        kind=_kind_for(info, bool(info.lateral)),  # type: ignore[arg-type]
                        semester=sem,
                        meta={**base_meta, "link_type": "drive_file", "parity": _parity(sem, info)},
                    ),
                )
            elif link.type == "pdf":
                sem = info.semesters[0] if len(info.semesters) == 1 else nt.semester_from_name(notice.title)
                _add(
                    items,
                    seen_ids,
                    SourceItem(
                        college=COLLEGE,
                        source_id=_notice_item_id(notice),
                        title=notice.title,
                        url=link.url,
                        published_at=notice.date,
                        kind=_kind_for(info, bool(info.lateral)),  # type: ignore[arg-type]
                        semester=sem,
                        meta={
                            **base_meta,
                            "link_type": "pdf",
                            "session_bound": "plum_url.php" in (link.url or ""),
                            "filename": link.filename,
                            "parity": _parity(sem, info),
                        },
                    ),
                )
            else:
                logger.warning("NSUT: unsupported link for %r: %s", notice.title, notice.href)

        for folder_id, cands in folders.items():
            try:
                with sess.paced():  # keep Drive listings spaced out like portal requests
                    files = lister(folder_id)
            except Exception as e:
                logger.warning("NSUT: listing Drive folder %s failed: %s", folder_id, e)
                continue
            logger.info("NSUT: Drive folder %s lists %d files", folder_id, len(files))
            folder_url = f"https://drive.google.com/drive/folders/{folder_id}"
            for file_id, path in files:
                prog = nt.btech_folder(path)
                if prog is None or not path.lower().endswith(".pdf"):
                    continue
                lateral = prog == "B Tech Lateral"
                fname = path.rsplit("/", 1)[-1]
                sem = nt.semester_from_name(fname)
                notice, info = _pick_notice(cands, sem, lateral)
                _add(
                    items,
                    seen_ids,
                    SourceItem(
                        college=COLLEGE,
                        source_id=file_id,
                        title=f"{notice.title} — {path}",
                        url=f"https://drive.google.com/file/d/{file_id}/view",
                        published_at=notice.date,
                        kind=_kind_for(info, lateral, fname),  # type: ignore[arg-type]
                        semester=sem,
                        meta={
                            "notice_title": notice.title,
                            "notice_date": notice.date.strftime("%d-%m-%Y"),
                            "notice_href": notice.href,
                            "link_type": "drive_folder_file",
                            "folder_url": folder_url,
                            "drive_path": path,
                            "program_folder": prog,
                            "academic_year": nt.normalize_academic_year(fname) or info.academic_year,
                            "parity": ("odd" if sem % 2 else "even") if sem else info.parity,
                            "from_archive": include_archive,
                        },
                    ),
                )
    finally:
        if session is None:
            sess.close()
    out = sorted(items.values(), key=lambda it: (it.published_at or 0, it.semester or 0, it.title))  # type: ignore[arg-type,return-value]
    logger.info("NSUT discover: %d new B.Tech sources", len(out))
    return out


def _add(items: dict[str, SourceItem], seen_ids: set[str], item: SourceItem) -> None:
    if item.source_id in seen_ids or item.source_id in items:
        return
    items[item.source_id] = item


# ======================================================================================
# fetch
# ======================================================================================


def _safe_name(source_id: str) -> str:
    return re.sub(r"[^-\w.]", "_", source_id)


def _is_pdf(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(5) == b"%PDF-"
    except OSError:
        return False


def fetch(item: SourceItem, dest_dir: Path) -> Path:
    """Download the PDF for `item` into dest_dir/<source_id>.pdf (reused if already there)."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{_safe_name(item.source_id)}.pdf"
    if dest.exists() and dest.stat().st_size > 0 and _is_pdf(dest):
        logger.info("NSUT fetch: cached %s", dest)
        return dest

    link_type = item.meta.get("link_type", "drive_file")
    with tempfile.NamedTemporaryFile(dir=dest_dir, suffix=".part", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        if link_type in ("drive_file", "drive_folder_file"):
            import gdown

            out = gdown.download(id=item.source_id, output=str(tmp_path), quiet=True, use_cookies=False)
            if not out:
                raise RuntimeError(f"gdown could not download Drive file {item.source_id}")
        elif link_type == "pdf":
            _fetch_notice_pdf(item, tmp_path)
        else:
            raise RuntimeError(f"Unsupported NSUT link type {link_type!r} for {item.source_id}")
        if not _is_pdf(tmp_path):
            raise RuntimeError(f"Downloaded file for {item.source_id} is not a PDF")
        shutil.move(str(tmp_path), dest)
    finally:
        tmp_path.unlink(missing_ok=True)
    logger.info("NSUT fetch: downloaded %s (%d bytes)", dest, dest.stat().st_size)
    return dest


def _fetch_notice_pdf(item: SourceItem, out_path: Path) -> None:
    """Download a non-Drive notice PDF. plum_url.php links only work in the listing session,
    so the notice list is re-fetched and the matching row's fresh link is followed."""
    sess = nt.PoliteSession()
    try:
        url = item.url or ""
        if item.meta.get("session_bound") or "plum_url.php" in url:
            key = f"{item.meta.get('notice_date')}|{item.meta.get('notice_title')}"
            notices = nt.fetch_notices(sess, include_archive=False)
            match = [n for n in notices if n.key == key]
            if not match:
                notices = nt.fetch_notices(sess, include_archive=True)
                match = [n for n in notices if n.key == key]
            if not match:
                raise RuntimeError(f"Notice {key!r} no longer listed; cannot refresh its link")
            url = match[0].href
        resp = sess.request("GET", url, stream=True, headers={"Referer": nt.NOTICES_URL})
        try:
            resp.raise_for_status()
            with open(out_path, "wb") as f:
                for chunk in resp.iter_content(1 << 16):
                    f.write(chunk)
        finally:
            resp.close()
    finally:
        sess.close()


# ======================================================================================
# parse
# ======================================================================================


def _num(s: Optional[str]) -> Optional[float]:
    if s is None:
        return None
    m = re.match(r"^(\d+(?:\.\d+)?)\*?$", s.strip())
    return float(m.group(1)) if m else None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _text_chars(path: Path, sample_pages: int = 3) -> int:
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        return sum(len(p.extract_text() or "") for p in pdf.pages[:sample_pages])


def _ensure_text(path: Path) -> Path:
    """Return a PDF with a text layer: `path` itself or the OCR'd copy from resultpipe.ocr."""
    if _text_chars(path) >= 200:
        return path
    logger.info("NSUT parse: %s has no text layer; running OCR", path.name)
    try:
        from .. import ocr  # lazy: optional dependency, written by another module
    except ImportError as e:
        raise NsutParseError(f"{path.name} is a scanned PDF and resultpipe.ocr is not available: {e}") from e
    try:
        out = Path(ocr.ensure_text_layer(Path(path)))
    except Exception as e:
        raise NsutParseError(f"OCR failed for scanned PDF {path.name}: {e}") from e
    if _text_chars(out) < 200:
        raise NsutParseError(f"OCR output for {path.name} still has no usable text layer")
    return out


def _academic_year_start(item: SourceItem, session: str, semester: int) -> Optional[int]:
    ay = item.meta.get("academic_year")
    if ay and re.match(r"^\d{4}", str(ay)):
        return int(str(ay)[:4])
    m = re.search(r"(20\d\d)", session or "")
    if not m:
        return None
    year = int(m.group(1))
    # Odd semesters are examined Nov-Dec of the starting year, even ones Apr-Jun of the next.
    return year if semester % 2 else year - 1


def _is_btech_program(program: str) -> bool:
    return bool(re.search(r"B\.?\s*Tech", program, re.I)) or not program


def _convert_student(raw: gz.RawStudent, semester: int) -> tuple[StudentSemesterResult, list[str], bool]:
    """RawStudent → StudentSemesterResult + list of failed-check descriptions + 'is result-later' flag."""
    m = gz.ROLL_RE.match(raw.roll_no)
    assert m  # rows are anchored on ROLL_RE matches
    year, branch = m.group(1), m.group(2)
    subjects: list[SubjectResult] = []
    non_result: list[str] = []
    subject_problems: list[str] = []  # per-subject GP/credit inconsistencies

    for rs in raw.subjects:
        code = (rs.code or "").strip()
        crp_raw = rs.crp or ""
        failed_marker = crp_raw.endswith("*")
        grade = normalize_grade(rs.grade)
        credits = _num(rs.cr)
        if not code:
            subject_problems.append(f"column {rs.index}: values without subject code ({rs.grade} {rs.gp} {rs.crp})")
            continue
        if grade in NON_RESULT_GRADES or grade == "RL":
            if grade == "" and failed_marker and _num(rs.gp) is None:
                # Seen on 0-credit value-added courses: only "0*" printed, no GR/GP → not passed.
                grade = "F"
            else:
                non_result.append(code)
                continue
        printed_gp = _num(rs.gp)
        scale_gp = grade_points(COLLEGE, grade)
        if scale_gp is None:
            subject_problems.append(f"{code}: unknown grade {grade!r}")
        gp = printed_gp if printed_gp is not None else scale_gp
        if printed_gp is not None and scale_gp is not None and abs(printed_gp - scale_gp) > 1e-6:
            subject_problems.append(f"{code}: printed GP {printed_gp:g} != scale {scale_gp:g} for {grade}")
        crp = _num(crp_raw)
        if credits is None:
            subject_problems.append(f"{code}: missing credits")
        if gp is not None and credits is not None and crp is not None and abs(gp * credits - crp) > 0.01:
            subject_problems.append(f"{code}: GP×Cr={gp * credits:g} != CRP {crp:g}")
        extra: dict[str, Any] = {"crp": crp, "failed": failed_marker or grade in FAIL_GRADES, "column": rs.index}
        if rs.grade is None:
            extra["grade_inferred"] = True
        subjects.append(
            SubjectResult(
                subject_code=code,
                grade=grade,
                grade_points=gp,
                credits=credits,
                credits_source="printed" if credits is not None else None,
                extra=extra,
            )
        )

    tot_cr, tot_crp, sgpa, cs = _num(raw.tot_cr), _num(raw.tot_crp), _num(raw.sgpa), _num(raw.cs)
    # "Result later": the whole row is withheld (SGPA printed as RL/WH…, or every subject RL).
    sgpa_withheld = normalize_grade(raw.sgpa) in NON_RESULT_GRADES | {"RL"} and raw.sgpa is not None
    result_later = bool(non_result) and (not subjects or sgpa_withheld)
    problems: list[str] = list(raw.issues) + subject_problems
    checks: dict[str, bool] = {}
    if not result_later:
        graded = [s for s in subjects if s.grade_points is not None and s.credits is not None]
        sum_crp = sum(s.grade_points * s.credits for s in graded)  # type: ignore[operator]
        sum_cr = sum(s.credits for s in subjects if s.credits is not None)
        sum_cs = sum(s.credits for s in subjects if s.credits is not None and not s.extra["failed"])
        if non_result:
            # Partially withheld rows: the printed totals cover only the declared subjects.
            problems.append(f"result later for {', '.join(non_result)}")
        checks["crp_sum"] = tot_crp is not None and abs(sum_crp - tot_crp) < 0.01
        if not checks["crp_sum"]:
            problems.append(f"Σ GP×Cr = {sum_crp:g} but TOT CRP = {raw.tot_crp}")
        checks["tot_cr"] = tot_cr is not None and abs(sum_cr - tot_cr) < 0.01
        if not checks["tot_cr"]:
            problems.append(f"Σ Cr = {sum_cr:g} but TOT CR = {raw.tot_cr}")
        if tot_cr and tot_crp is not None and sgpa is not None:
            checks["sgpa"] = abs(tot_crp / tot_cr - sgpa) <= SGPA_TOL
        else:
            checks["sgpa"] = sgpa is not None and tot_cr == 0 and sgpa == 0
        if not checks["sgpa"]:
            problems.append(f"TOT CRP/TOT CR = {raw.tot_crp}/{raw.tot_cr} but SGPA = {raw.sgpa}")
        checks["cs"] = cs is not None and abs(sum_cs - cs) < 0.01
        if not checks["cs"]:
            problems.append(f"Σ Cr(passed) = {sum_cs:g} but CS = {raw.cs}")
        checks["subjects"] = not subject_problems
        checks["layout"] = not raw.issues

    st = StudentSemesterResult(
        roll_no=raw.roll_no,
        name=raw.name,
        branch_code=branch,
        year_of_study=year,
        semester=semester,
        sgpa=sgpa,
        credits_registered=tot_cr,
        credits_secured=cs,
        total_credit_points=tot_crp,
        subjects=subjects,
        extra={
            "page": raw.page_no,
            "sl": raw.sl,
            "department": raw.department,
            "branch_name": raw.branch_name,
            "checks": checks,
            **({"problems": problems} if problems else {}),
            **({"result_later_subjects": non_result} if non_result else {}),
        },
    )
    return st, problems, result_later


def _is_lateral_program(program: str) -> bool:
    return "lateral" in program.lower()


_SEM_CODE_RE = re.compile(r"^[A-Z]{4,6}(\d)\d{2}$")  # CECWC501 → 5 (course semester digit)


def _lateral_semester_offsets(rows: list[gz.RawStudent], warnings: list[str]) -> dict[int, int]:
    """For lateral pages: printed semester → offset to the programme semester (normally +2).

    Derived from the course codes (CECWC501 is a 5th-semester course) so a change in NSUT's
    numbering is detected instead of silently mis-filing results.
    """
    digits: dict[int, Counter[int]] = defaultdict(Counter)
    for r in rows:
        if r.semester and _is_lateral_program(r.program):
            for sub in r.subjects:
                if sub.code and (m := _SEM_CODE_RE.match(sub.code)):
                    digits[r.semester][int(m.group(1))] += 1
    offsets: dict[int, int] = {}
    for printed, counter in digits.items():
        course_sem = counter.most_common(1)[0][0] if counter else printed + 2
        offset = course_sem - printed
        if offset not in (0, 2):
            warnings.append(
                f"lateral semester {printed}: course codes suggest semester {course_sem}; assuming +2"
            )
            offset = 2
        offsets[printed] = offset
    return offsets


def _result_signature(st: StudentSemesterResult) -> tuple:
    return (
        st.sgpa,
        st.credits_registered,
        st.credits_secured,
        tuple(sorted((s.subject_code, s.grade, s.credits) for s in st.subjects)),
    )


def _first_text_lines(path: Path) -> list[str]:
    import pdfplumber

    try:
        with pdfplumber.open(path) as pdf:
            return (pdf.pages[0].extract_text() or "").splitlines() if pdf.pages else []
    except Exception:  # noqa: BLE001 — not a readable PDF: let the gazette path raise properly
        return []


def _all_text_lines(path: Path) -> list[str]:
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        return [ln for pg in pdf.pages for ln in (pg.extract_text() or "").splitlines()]


def resolve_semesters(doc: ParsedDocument, lookup) -> dict:
    """Runner hook: place summer-sheet rows in their semesters via a read-only prod lookup."""
    return ns.resolve_semesters(doc, lookup)


def parse(path: Path, item: SourceItem) -> ParsedDocument:
    """Parse an NSUT gazette PDF into a ParsedDocument (no network / DB access)."""
    path = Path(path)
    sha = _sha256(path)
    # Summer-semester / make-up sheets are flat course lists, not gazettes (nsut_summer.py).
    lines = _first_text_lines(path)
    fmt = ns.is_summer_or_makeup("\n".join(lines[:40])) if lines else None
    if fmt == "summer":
        item.kind = "supplementary"
        return ns.parse_summer(path, item, _all_text_lines(path), sha)
    if fmt == "makeup":
        return ns.makeup_document(path, item, sha)
    doc = ParsedDocument(source=item, file_path=str(path), file_sha256=sha)
    text_path = _ensure_text(path)
    if text_path != path:
        doc.warnings.append(f"parsed OCR text layer from {text_path.name}")
    raw = gz.parse_gazette(text_path)
    if not raw.students:
        raise NsutParseError(f"No student rows found in {path.name} ({raw.pages} pages)")
    for page_no, reason in raw.skipped_pages:
        logger.debug("%s page %d skipped: %s", path.name, page_no, reason)
    if raw.skipped_pages:
        doc.warnings.append(
            f"{len(raw.skipped_pages)} page(s) without a result table skipped: "
            + ", ".join(str(p) for p, _ in raw.skipped_pages[:20])
        )

    sessions = Counter(r.session for r in raw.students if r.session)
    doc.exam_session = sessions.most_common(1)[0][0] if sessions else None
    is_lateral_doc = item.kind == "lateral" or "lateral" in str(item.meta.get("program_folder", "")).lower()

    dropped_batch: Counter[str] = Counter()
    dropped_program: Counter[str] = Counter()
    result_later: list[str] = []
    backlog = 0
    failed_checks = 0
    seen: dict[tuple[str, int], StudentSemesterResult] = {}

    lateral_offsets = _lateral_semester_offsets(raw.students, doc.warnings)

    for r in raw.students:
        if not _is_btech_program(r.program):
            dropped_program[r.program] += 1
            continue
        printed_sem = r.semester or item.semester
        if printed_sem is None:
            doc.warnings.append(f"{r.roll_no}: semester unknown (page {r.page_no}); row skipped")
            continue
        if item.semester and r.semester and item.semester != r.semester:
            doc.warnings.append(f"{r.roll_no}: page says semester {r.semester}, source says {item.semester}")
        row_lateral = is_lateral_doc or _is_lateral_program(r.program)
        # Lateral gazettes number semesters from the lateral entry ("B.Tech.(Lateral) - Semester: 3"
        # carries 5th-semester courses); store the programme semester so it lines up with the
        # regular cohort's subjects and semesters.
        semester = printed_sem + (lateral_offsets.get(printed_sem, 0) if row_lateral else 0)
        year = cohort_year(r.roll_no[:4], row_lateral)  # lateral entrants join the previous batch
        if year not in config.BATCH_YEARS:
            dropped_batch[year] += 1
            continue

        st, problems, rl = _convert_student(r, semester)
        if rl:
            result_later.append(r.roll_no)
            continue
        st.is_lateral = row_lateral
        st.year_of_study = year  # cohort year (lateral entrants: roll year − 1)
        if row_lateral:
            st.extra["printed_semester"] = printed_sem
            st.extra["roll_year"] = r.roll_no[:4]

        # Back-paper rows: older batches re-appearing in this semester's gazette carry only the
        # re-attempted subjects and totals for those subjects (e.g. TOT CR 4, SGPA 0.00), so they
        # must not overwrite the student's original semester SGPA.
        ay = _academic_year_start(item, r.session, semester)
        if ay is not None:
            expected = ay - (semester - 1) // 2
            # `year` is already the cohort year (lateral entrants mapped to roll year − 1).
            st.extra["expected_batch"] = str(expected)
            if int(year) == expected:
                st.extra["row_type"] = "regular"
            elif int(year) < expected:
                st.extra["row_type"] = "backlog"
                backlog += 1
            else:
                st.extra["row_type"] = "ahead"

        key = (st.roll_no, st.semester)
        if key in seen:
            # The gazette occasionally prints the same roll number twice (seen with a different
            # father's name). Keep the first row; flag it if the results differ.
            first = seen[key]
            same = _result_signature(first) == _result_signature(st)
            doc.warnings.append(
                f"{st.roll_no}: duplicate row for semester {semester} (pages {first.extra['page']} and {r.page_no}); "
                + ("identical results, second row dropped" if same else "CONFLICTING results, kept the first row")
            )
            if not same:
                first.extra["duplicate_conflict"] = True
            continue
        seen[key] = st

        if problems:
            failed_checks += 1
            doc.warnings.append(f"{st.roll_no} (p{r.page_no}): " + "; ".join(problems))
        doc.students.append(st)

    if dropped_batch:
        doc.warnings.append(
            f"dropped {sum(dropped_batch.values())} student rows outside BATCH_YEARS: "
            + ", ".join(f"{y}×{n}" for y, n in sorted(dropped_batch.items()))
        )
    if dropped_program:
        doc.warnings.append(f"skipped non-B.Tech pages: {dict(dropped_program)}")
    if result_later:
        doc.warnings.append(f"skipped {len(result_later)} fully result-later (RL) rows: {', '.join(result_later)}")
    if backlog:
        doc.warnings.append(f"{backlog} back-paper rows from older batches (extra.row_type='backlog')")
    for w in doc.warnings[:5]:
        logger.debug("%s: %s", path.name, w)
    logger.info(
        "NSUT parse %s: %d students (%d with failed checks, %d backlog, %d RL skipped, %d out-of-batch)",
        path.name,
        len(doc.students),
        failed_checks,
        backlog,
        len(result_later),
        sum(dropped_batch.values()),
    )
    return doc
