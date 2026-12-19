"""
DTU adapter — drop-folder ("inbox") based.

exam.dtu.ac.in is behind a Cloudflare bot check, which we do not bypass. Instead the owner
opens the results page in his own browser (`python -m resultpipe dtu open`), downloads whatever
result files are there — messy names, duplicates, .zip archives and non-B.Tech programmes are
all fine — and drops them into config.DTU_INBOX_DIR. Everything after that is automatic:

    discover(seen)  unzip archives → hash every file (source_id = sha256) → classify each new
                    file from its PDF *content* (programme, semester, branch, kind, session).
                    Non-B.Tech / broken / notice files come back with kind="unknown" and
                    meta["ignored_reason"]; their parse() returns no students, so the runner
                    records them as "skipped" (not failed). Byte-identical copies collapse.
    fetch(item)     copy into data/raw/dtu/<sha256>.pdf (idempotent)
    parse(path)     coordinate-based table parser (colleges/dtu_layout.py) → ParsedDocument
    move_processed  after staging, move the original to inbox/processed/<yyyy-mm>/
    inbox_status()  table for `python -m resultpipe dtu status`

This module never contacts exam.dtu.ac.in (open_portal() only asks the *user's* browser to
open the page) and never touches MongoDB.

Debug: `python -m resultpipe.colleges.dtu inspect <file.pdf> [--pages 1,2]`
       `python -m resultpipe.colleges.dtu status`
"""

from __future__ import annotations

import dataclasses
import logging
import os
import shutil
import subprocess
import sys
import webbrowser
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Union

from .. import config
from ..models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult
from . import dtu_inbox
from .dtu_classify import CLASSIFIER_VERSION, DtuDocInfo, branch_from_name, classify_pdf, sniff_file_type
from .dtu_layout import DtuLayoutError, grade_info, inspect_pdf, iter_student_rows, sgpa_matches

logger = logging.getLogger(__name__)

COLLEGE = "dtu"
# The page the owner opens in his own browser. We never request it ourselves.
RESULTS_URL = os.getenv("DTU_RESULTS_URL", "https://exam.dtu.ac.in/result.htm")

__all__ = [
    "discover", "fetch", "parse", "move_processed", "inbox_status", "open_portal", "inspect",
    "classify_file", "resolve_section_rolls", "refresh_student_index", "DtuLayoutError", "RESULTS_URL",
]

# Header branch names → DB branch codes live in dtu_classify.BRANCH_NAMES (branch_from_name).
_HONORIFICS = {"MR", "MS", "MRS", "MISS", "DR", "SHRI", "SMT"}
STUDENT_INDEX_MAX_AGE_S = 12 * 3600


# ------------------------------------------------------------------------------------------
# classification (cached by sha256)
# ------------------------------------------------------------------------------------------


def classify_file(path: Path, sha: Optional[str] = None, index: Optional[dict[str, Any]] = None,
                  *, allow_ocr: bool = True) -> DtuDocInfo:
    """
    Classify one inbox file, using/updating the sha-keyed cache `index` when given. Scanned PDFs
    are OCR'd (cached in data/ocr/) when `allow_ocr`; if OCR is unavailable the result has
    `transient_error` set and is not cached, so it is retried on the next pass.
    """
    path = Path(path)
    sha = sha or dtu_inbox.sha256_file(path)
    if index is not None:
        cached = index.get(sha)
        if cached and cached.get("version") == CLASSIFIER_VERSION:
            info = DtuDocInfo.from_dict(cached)
            if not info.transient_error:
                return info
    info = classify_pdf(path, filename=path.name)
    if info.is_pdf and info.readable and not info.has_text and info.looks_scanned:
        if not allow_ocr:
            info.transient_error = "scanned PDF — needs OCR (runs during `watch`)"
        else:
            from .. import ocr

            try:
                text_pdf = ocr.ensure_text_layer(path)
                info = classify_pdf(text_pdf, filename=path.name)
            except ocr.OcrUnavailable as e:
                info.transient_error = f"scanned PDF and OCR unavailable: {e}"
            except Exception as e:  # noqa: BLE001 — OCR failures must not break discovery
                info.transient_error = f"OCR failed: {type(e).__name__}: {e}"
    if index is not None and not info.transient_error:
        entry = info.to_dict()
        names = set((index.get(sha) or {}).get("names", [])) | {path.name}
        entry["names"] = sorted(names)
        index[sha] = entry
    return info


def _title(info: DtuDocInfo, filename: str) -> str:
    if not info.is_btech_result:
        return f"{filename} (ignored)"
    branches = info.branch_hint or ",".join(b for b in info.branches if b.isalpha()) or "?"
    sem = f"Sem {info.semester}" if info.semester else "Sem " + "/".join(map(str, info.semesters or ["?"]))
    parts = ["DTU B.Tech", sem, f"[{branches}]", info.kind]
    if info.exam_session:
        parts.append(info.exam_session)
    if info.notification_no:
        parts.append(f"notif {info.notification_no}")
    return " ".join(parts) + f" — {filename}"


def _published_at(info: DtuDocInfo, path: Path) -> datetime:
    if info.declaration_date:
        try:
            return datetime.fromisoformat(info.declaration_date).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)


def _make_item(path: Path, sha: str, info: DtuDocInfo) -> SourceItem:
    btech = info.is_btech_result
    return SourceItem(
        college=COLLEGE,
        source_id=sha,
        title=_title(info, path.name),
        url=path.resolve().as_uri(),
        published_at=_published_at(info, path),
        kind=info.kind if btech else "unknown",  # type: ignore[arg-type]
        program="btech" if btech else (info.program if info.program != "btech" else "unknown"),
        semester=info.semester if btech else None,
        branch_hint=info.branch_hint if btech else None,
        meta={
            "path": str(path.resolve()),
            "filename": path.name,
            "size": path.stat().st_size,
            "sha256": sha,
            "pages": info.pages,
            "exam_session": info.exam_session,
            "notification_no": info.notification_no,
            "declaration_date": info.declaration_date,
            "branches": info.branches,
            "batches": info.batches,
            "semesters": info.semesters,
            "layout": info.layout,
            "kind_from": info.kind_from,
            "header_branch": info.header_branch,
            "filename_branch": info.filename_branch,
            "branch_note": info.branch_note,
            "ignored_reason": info.ignored_reason,
            "duplicates": [],
        },
    )


# ------------------------------------------------------------------------------------------
# adapter API
# ------------------------------------------------------------------------------------------


def discover(seen_ids: set[str], *, inbox: Optional[Path] = None) -> list[SourceItem]:
    """
    Scan the inbox and return a SourceItem for every file whose sha256 is not in `seen_ids`.
    B.Tech results get their detected kind/semester/branch; everything else comes back with
    kind="unknown" + meta["ignored_reason"] so the runner records it as skipped. Files that
    could not be classified *right now* (scanned + OCR unavailable) are left out and retried.
    """
    inbox = Path(inbox) if inbox else dtu_inbox.inbox_dir()
    dtu_inbox.extract_archives(inbox)
    index = dtu_inbox.load_index()
    # content fingerprints of files we already know, to catch re-downloads with different bytes
    fp_owner: dict[str, str] = {
        e["fingerprint"]: sha for sha, e in index.items() if sha in seen_ids and e.get("fingerprint")
    }
    items: dict[str, SourceItem] = {}
    skipped_seen = 0
    for path in dtu_inbox.iter_inbox_files(inbox):
        try:
            sha = dtu_inbox.sha256_file(path)
        except OSError as e:
            logger.warning("DTU inbox: cannot read %s: %s", path, e)
            continue
        if sha in items:  # byte-identical duplicate in this pass
            items[sha].meta["duplicates"].append(str(path.resolve()))
            continue
        if sha in seen_ids:
            skipped_seen += 1
            continue
        info = classify_file(path, sha, index)
        if info.transient_error:
            logger.warning("DTU inbox: %s — %s (will retry next pass)", path.name, info.transient_error)
            continue
        item = _make_item(path, sha, info)
        owner = fp_owner.get(info.fingerprint) if info.fingerprint else None
        if owner and owner != sha and info.is_btech_result:
            item.kind = "unknown"
            item.meta["ignored_reason"] = f"same content as an already-ingested file (sha {owner[:12]})"
            item.title = f"{path.name} (duplicate content)"
        elif info.fingerprint:
            fp_owner.setdefault(info.fingerprint, sha)
        items[sha] = item
    dtu_inbox.save_index(index)
    out = list(items.values())
    needs_index = any(not b.isalpha() for i in out if not i.meta.get("ignored_reason") for b in i.meta.get("branches", {}))
    if needs_index and _student_index_stale() and os.getenv("PIPELINE_DTU_STUDENT_INDEX", "on") != "off":
        try:  # read-only snapshot so parse() can map first-year section rolls (25/A01/020)
            refresh_student_index()
        except Exception as e:  # noqa: BLE001 — parse() then drops those rows with a clear warning
            logger.warning("DTU student index refresh failed: %s", e)
    n_btech = sum(1 for i in out if not i.meta.get("ignored_reason"))
    logger.info("DTU inbox %s: %d new file(s) (%d B.Tech results, %d to skip), %d already seen",
                inbox, len(out), n_btech, len(out) - n_btech, skipped_seen)
    # B.Tech results first (oldest declaration first), then the ignored ones.
    out.sort(key=lambda i: (bool(i.meta.get("ignored_reason")), i.published_at or datetime.min.replace(tzinfo=timezone.utc)))
    return out


def _locate_source(item: SourceItem) -> Optional[Path]:
    """The original file of an item: meta path, a duplicate, or anything in the inbox with that sha."""
    cands = [item.meta.get("path"), *item.meta.get("duplicates", []), item.meta.get("original_path")]
    for c in cands:
        if c and Path(c).is_file():
            return Path(c)
    inbox = dtu_inbox.inbox_dir()
    name = item.meta.get("filename")
    for p in inbox.rglob(name or "*"):
        if p.is_file() and dtu_inbox.sha256_file(p) == item.source_id:
            return p
    return None


def fetch(item: SourceItem, dest_dir: Path) -> Path:
    """Copy the inbox file to dest_dir/<sha256>.pdf (idempotent; no network)."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    src = _locate_source(item)
    suffix = ".pdf"
    if src is not None and sniff_file_type(src) != "pdf":
        suffix = src.suffix.lower() or ".bin"
    dest = dest_dir / f"{item.source_id}{suffix}"
    if dest.exists() and (src is None or dest.stat().st_size == src.stat().st_size):
        return dest
    if src is None:
        raise FileNotFoundError(
            f"DTU inbox file for {item.title!r} (sha {item.source_id[:12]}) is gone — was it moved or deleted?"
        )
    tmp = dest.with_suffix(dest.suffix + ".part")
    shutil.copy2(src, tmp)
    os.replace(tmp, dest)
    return dest


def _empty_doc(path: Path, item: SourceItem, sha: str, reason: str) -> ParsedDocument:
    return ParsedDocument(source=item, file_path=str(path), file_sha256=sha,
                          exam_session=item.meta.get("exam_session"), students=[],
                          warnings=[f"ignored: {reason}"])


def _infer_semester_from_codes(codes: Iterable[str]) -> Optional[int]:
    """DTU course numbers: 1xx → year 1; odd last digit → odd semester (IT104 → 2, CO252 → 4)."""
    import re

    votes: Counter[int] = Counter()
    for c in codes:
        m = re.match(r"^[A-Z]{2,3}(\d)(\d)(\d)[a-z]?$", c)
        if not m:
            continue
        year, last = int(m.group(1)), int(m.group(3))
        if 1 <= year <= 4:
            votes[2 * year - (1 if last % 2 else 0)] += 1
    if not votes:
        return None
    sem, n = votes.most_common(1)[0]
    return sem if n >= max(2, sum(votes.values()) * 0.6) else None


@dataclasses.dataclass
class _Mismatch:
    """A row whose listed subjects do not reproduce its printed SGPA (decided after all rows are read)."""

    st: StudentSemesterResult
    tc: Optional[float]  # printed TC (credits earned in the whole semester)
    secured: Optional[float]  # Σ credits of the listed, passed subjects
    n_listed: int  # subjects listed on the row (graded + withheld)


# Document kinds (from the header / file name) whose rows list only re-taken subjects.
_REAPPEAR_KINDS = ("reappear", "supplementary")


def _reappear_evidence(m: _Mismatch, doc_kind: str, majority_year: Optional[str],
                       modal_listed: Optional[int]) -> list[str]:
    """
    Why a mismatching row looks like a re-appear row (only the re-taken subjects listed under a
    whole-semester SGPA/TC) rather than a mis-parse. Empty list = no evidence → genuine mismatch.
    """
    st = m.st
    reg = st.credits_registered
    evidence: list[str] = []
    if doc_kind in _REAPPEAR_KINDS:
        evidence.append(f"document kind {doc_kind}")
    if majority_year and st.year_of_study.isdigit() and majority_year.isdigit() \
            and int(st.year_of_study) < int(majority_year):
        evidence.append(f"older batch {st.year_of_study} in a {majority_year} sheet")
    if modal_listed is not None and m.n_listed < modal_listed:
        evidence.append(f"lists {m.n_listed} subjects vs {modal_listed} on regular rows")
    if st.extra.get("blank_columns"):
        evidence.append("blank subject columns")
    if m.tc is not None and reg is not None and m.tc > reg + 0.01:
        evidence.append(f"TC {m.tc} exceeds the listed subjects' {reg} credits")
    implied = _implied_semester_credits(st.sgpa, st.total_credit_points, reg)
    if implied is not None:
        # e.g. 25/A10/025: Σgp·cr = 182 over the 20 listed credits, printed SGPA 7.58 = 182/24 → a
        # 4-credit course of that semester is not printed on the row (DTU does this for courses
        # without a result), so the printed SGPA is a whole-semester value.
        evidence.append(f"printed SGPA = listed credit points / {implied:g} credits (only {reg:g} listed)")
    return evidence


def _implied_semester_credits(sgpa: Optional[float], crp: Optional[float], reg: Optional[float]) -> Optional[float]:
    """The whole number of credits C > reg (up to reg + 12) with round(crp / C, 2) == printed SGPA."""
    if sgpa is None or crp is None or reg is None or sgpa <= 0 or crp <= 0:
        return None
    for c in range(int(reg) + 1, int(reg) + 13):
        if abs(round(crp / c, 2) - sgpa) < 0.0051:
            return float(c)
    return None


def _classify_mismatches(mismatched: list[_Mismatch], all_rows: list[StudentSemesterResult],
                         doc_kind: str) -> tuple[int, list[_Mismatch]]:
    """
    Mark SGPA-mismatching rows that carry concrete re-appear evidence as partial
    (extra partial / sgpa_scope=semester / partial_inferred / partial_evidence; their whole-semester
    registered credits and credit points are unknown, so those are cleared). Rows without evidence
    stay as plain SGPA mismatches so validate.py's sgpa_recompute can catch layout mis-parses.
    Returns (#marked partial, unexplained mismatches).
    """
    if not mismatched:
        return 0, []
    years = Counter(s.year_of_study for s in all_rows)
    majority_year = years.most_common(1)[0][0] if years else None
    # Modal number of listed subjects per (semester, branch), falling back to per semester.
    listed: dict[tuple, Counter] = {}
    for s in all_rows:
        n = len(s.subjects) + len(s.extra.get("withheld") or [])
        listed.setdefault((s.semester, s.branch_code), Counter())[n] += 1
        listed.setdefault((s.semester,), Counter())[n] += 1

    def modal(st: StudentSemesterResult) -> Optional[int]:
        for key in ((st.semester, st.branch_code), (st.semester,)):
            c = listed.get(key)
            if c and sum(c.values()) >= 3:
                return c.most_common(1)[0][0]
        return None

    marked = 0
    unexplained: list[_Mismatch] = []
    for m in mismatched:
        evidence = _reappear_evidence(m, doc_kind, majority_year, modal(m.st))
        if not evidence:
            unexplained.append(m)
            continue
        # Keep the printed SGPA/TC; the semester's registered credits / credit points are unknown.
        m.st.credits_registered = None
        m.st.total_credit_points = None
        # sgpa_scope=semester tells store.py the printed SGPA/TC are whole-semester values to
        # promote even though only the re-taken subjects are listed; partial_inferred tells
        # validate.py the flag rests on this inference (see its `partial_rows` check).
        m.st.extra.update(partial=True, sgpa_scope="semester", partial_inferred=True, partial_evidence=evidence)
        marked += 1
    return marked, unexplained


# A course DTU's own SGPA/TC treat as "0 grade points, not earned" while printing a passing grade:
# at least this many mismatching rows must be explained by it, and they must be at least this share
# of all the sheet's rows that pass the course (so a common course cannot explain stray mismatches).
ZEROED_COURSE_MIN_ROWS = 3
ZEROED_COURSE_MIN_SHARE = 0.8


def _zeroed_course(m: _Mismatch) -> list[str]:
    """
    Passed courses of a mismatching row whose removal from the numerator (0 grade points) and from
    the earned credits reproduces BOTH the printed SGPA (over all listed credits) and the printed TC.
    """
    st = m.st
    reg, crp = st.credits_registered, st.total_credit_points
    if not reg or crp is None or m.tc is None or m.secured is None or st.sgpa is None:
        return []
    out = []
    for s in st.subjects:
        if s.extra.get("failed") or not s.grade_points or not s.credits:
            continue
        if sgpa_matches(st.sgpa, round((crp - s.credits * s.grade_points) / reg, 2)) \
                and abs((m.secured - s.credits) - m.tc) < 0.01:
            out.append(s.subject_code)
    return out


def _split_zeroed_course_rows(mismatched: list[_Mismatch], all_rows: list[StudentSemesterResult],
                              doc: ParsedDocument) -> list[_Mismatch]:
    """
    DTU contradiction seen in the May 2026 sem-6 sheets: for students outside the AE branch who took
    the elective AE324m, the printed SGPA and TC count AE324m as 0 grade points and 0 earned credits
    (its credits stay in the SGPA denominator) although a passing grade is printed and the course is
    not under "Failed Courses" — e.g. 23/CS/019: O,O,A+,O,A+,O,O on 4,4,4,4,4,3,4 = 262/27 = 9.70, but
    printed SGPA 8.22 = (262 − 40)/27 and TC 23 = 27 − 4. The grades are read correctly; DTU's
    totals contradict them.

    Such rows must not be mistaken for re-appear rows (a spurious "/ 32 credits" fit or a 6-subject
    row would otherwise mark them partial and promote the contradictory SGPA). A course is taken to be
    zeroed when it explains ≥ ZEROED_COURSE_MIN_ROWS mismatching rows and those are
    ≥ ZEROED_COURSE_MIN_SHARE of the sheet's rows that pass it. Explained rows get
    extra["dtu_inconsistent"] and stay plain SGPA mismatches (validate.inconsistent_rows leaves them
    out of a merge — superseded: they are now accepted with DTU's printed totals, see
    validate.official_totals_accepted). Returns the other mismatches.
    """
    explains = {id(m): _zeroed_course(m) for m in mismatched}
    hits: Counter[str] = Counter(c for codes in explains.values() for c in codes)
    if not hits:
        return mismatched
    passed: Counter[str] = Counter()
    for st in all_rows:
        if st.extra.get("row_type") == "summer":
            continue
        for s in st.subjects:
            if not s.extra.get("failed") and s.grade_points:
                passed[s.subject_code] += 1
    zeroed = {c for c, n in hits.items()
              if n >= ZEROED_COURSE_MIN_ROWS and n >= ZEROED_COURSE_MIN_SHARE * passed[c]}
    if not zeroed:
        return mismatched
    rest: list[_Mismatch] = []
    explained: Counter[str] = Counter()
    for m in mismatched:
        codes = [c for c in explains[id(m)] if c in zeroed]
        if not codes:
            rest.append(m)
            continue
        code = codes[0]
        sub = next(s for s in m.st.subjects if s.subject_code == code)
        # Owner's decision (2026-12-19): store DTU's official printed SGPA/TC for these rows; validate
        # accepts them (validate.official_totals_accepted) and lists them as a warning.
        m.st.extra["dtu_inconsistent"] = {
            "zeroed_course": code,
            "reason": f"printed SGPA {m.st.sgpa:g} and TC {m.tc:g} count {code} ({sub.grade}, {sub.credits:g} credits) "
                      f"as 0 grade points and not earned, although a passing grade is printed",
        }
        explained[code] += 1
    for code, n in sorted(explained.items()):
        doc.warnings.append(
            f"{n}/{passed[code]} row(s) passing {code} reproduce their printed SGPA and TC only if {code} counts 0 grade "
            f"points and 0 earned credits — DTU's totals contradict the printed grade (kept as SGPA mismatches, "
            f"extra.dtu_inconsistent)")
    return rest


def _summer_row(row: Any, sem: int, subjects: list[SubjectResult], withheld: list[str], page_idx: int,
                is_section: bool) -> StudentSemesterResult:
    """
    A summer-semester row ("Sr.No Roll No. Name of Student Failed Courses", no SGPA/TC): only the
    re-taken courses with their printed credits. Partial, row_type "summer", no SGPA and no credit
    totals; deliberately no extra["sgpa_scope"], so store.py keeps the better of the stored and the
    summer grade (BEST_GRADE_ROW_TYPES) and recomputes the semester SGPA from the merged scores.
    """
    return StudentSemesterResult(
        roll_no=row.roll_no, name=row.name, branch_code=row.branch, year_of_study=row.year, semester=sem,
        sgpa=None, credits_registered=None, credits_secured=None, total_credit_points=None, subjects=subjects,
        extra={"page": page_idx + 1, "sr_no": row.sr_no, "partial": True, "row_type": "summer",
               "failed_courses": row.failed_courses, **({"withheld": withheld} if withheld else {}),
               **({"section_roll": row.roll_no} if is_section else {}),
               **({"page_branch": row.page_branch} if is_section and row.page_branch else {})},
    )


def _add_summer_row(by_key: dict[tuple[str, int], StudentSemesterResult], st: StudentSemesterResult,
                    doc: ParsedDocument) -> None:
    """Summer rows of one student and semester (several subject blocks) are merged into one row."""
    key = (st.roll_no, st.semester)
    prev = by_key.get(key)
    if prev is None:
        by_key[key] = st
        return
    have = {x.subject_code: x for x in prev.subjects}
    for x in st.subjects:
        if x.subject_code not in have:
            prev.subjects.append(x)
        elif (have[x.subject_code].grade, have[x.subject_code].credits) != (x.grade, x.credits):
            doc.warnings.append(f"{st.roll_no} sem {st.semester} {x.subject_code}: two different summer grades "
                                f"({have[x.subject_code].grade} p{prev.extra.get('page')}, {x.grade} p{st.extra.get('page')}); "
                                f"keeping the first")
    prev.extra["failed_courses"] = sorted(set(prev.extra.get("failed_courses") or []) | set(st.extra.get("failed_courses") or []))
    if st.extra.get("withheld"):
        prev.extra["withheld"] = (prev.extra.get("withheld") or []) + st.extra["withheld"]


def parse(path: Path, item: SourceItem) -> ParsedDocument:
    """
    Parse a DTU result PDF. Ignored items (non-B.Tech, notices, broken files) return a document
    without students whose warning starts with "ignored:". Raises DtuLayoutError when the file
    looks like a B.Tech result but no rows could be read (layout changed → run `inspect`).
    """
    import pdfplumber

    path = Path(path)
    sha = item.meta.get("sha256") or dtu_inbox.sha256_file(path)
    if item.meta.get("ignored_reason"):
        return _empty_doc(path, item, sha, item.meta["ignored_reason"])

    text_path = path
    if sniff_file_type(path) == "pdf":
        from .. import ocr

        try:
            if not ocr.has_text_layer(path):
                text_path = ocr.ensure_text_layer(path)  # raises OcrUnavailable → runner marks failed
        except ocr.OcrUnavailable:
            raise
        except Exception as e:  # noqa: BLE001 — unreadable PDF
            return _empty_doc(path, item, sha, f"PDF is damaged or incomplete ({type(e).__name__}: {e})")

    info = classify_pdf(text_path, filename=item.meta.get("filename") or path.name)
    if info.ignored_reason and not item.meta.get("force"):
        return _empty_doc(path, item, sha, info.ignored_reason)

    # Fill what discovery could not know (manual `ingest` passes kind="unknown").
    source = item
    if item.kind == "unknown" or item.semester is None or not item.meta.get("exam_session"):
        source = dataclasses.replace(
            item,
            kind=item.kind if item.kind != "unknown" else info.kind,  # type: ignore[arg-type]
            semester=item.semester or info.semester,
            branch_hint=item.branch_hint or info.branch_hint,
            program="btech",
            meta={**item.meta, "exam_session": item.meta.get("exam_session") or info.exam_session,
                  "kind_from": item.meta.get("kind_from") or (info.kind_from if item.kind == "unknown" else "caller"),
                  "notification_no": item.meta.get("notification_no") or info.notification_no},
        )

    batch_years = set(config.BATCH_YEARS)
    doc = ParsedDocument(source=source, file_path=str(path), file_sha256=sha,
                         exam_session=source.meta.get("exam_session") or info.exam_session)
    dropped: Counter[str] = Counter()
    problems: list[str] = []
    n_rows = n_sgpa_checked = n_sgpa_ok = n_tc_checked = n_tc_ok = 0
    sgpa_bad: list[str] = []
    tc_bad: list[str] = []
    by_key: dict[tuple[str, int], StudentSemesterResult] = {}
    no_sem_rolls: list[str] = []
    section_rolls: list[StudentSemesterResult] = []
    mismatched: list[_Mismatch] = []
    other_programme: Counter[str] = Counter()
    n_summer = 0
    summer_sections: dict[tuple[str, int], StudentSemesterResult] = {}  # keyed by section roll

    with pdfplumber.open(text_path) as pdf:
        for row, page_idx, page_sem in iter_student_rows(pdf):
            n_rows += 1
            if row.problems:
                problems.extend(f"p{page_idx + 1} {row.roll_no}: {p}" for p in row.problems)
            if row.page_program not in (None, "btech"):
                # e.g. a "Bachelor of Technology (Continuing Education)" page inside a summer sheet
                other_programme[row.page_program] += 1
                continue
            if row.year not in batch_years:
                dropped[row.year or "?"] += 1
                continue
            is_section = not row.branch.isalpha()  # first-year section roll, e.g. 25/A12/024
            sem = page_sem or source.semester or info.semester or _infer_semester_from_codes(c for c, _, _ in row.grades)
            if sem is None:
                no_sem_rolls.append(row.roll_no)
                continue

            subjects: list[SubjectResult] = []
            withheld: list[str] = []
            failed_codes = set(row.failed_courses)
            for code, printed, credits in row.grades:
                g, gp, failed, note = grade_info(printed)
                if g is None:
                    withheld.append(f"{code}:{printed}")
                    continue
                sr = SubjectResult(subject_code=code, grade=g, grade_points=gp, credits=credits,
                                   credits_source="printed" if credits is not None else None)
                if note:
                    sr.extra["note"] = note
                if g != printed.strip().upper():
                    sr.extra["printed_grade"] = printed
                if failed or code in failed_codes:
                    sr.extra["failed"] = True
                subjects.append(sr)
            if not subjects and not withheld:
                problems.append(f"p{page_idx + 1} {row.roll_no}: no grades read")
                continue

            if row.summer:
                if not subjects:  # only withheld (RL/RW) grades: nothing a summer row could improve
                    problems.append(f"p{page_idx + 1} {row.roll_no}: summer row with only withheld grades {withheld}")
                    continue
                n_summer += 1
                st = _summer_row(row, int(sem), subjects, withheld, page_idx, is_section)
                # one student's summer courses of a semester can sit in several subject blocks
                _add_summer_row(summer_sections if is_section else by_key, st, doc)
                continue

            have_all_credits = subjects and all(s.credits is not None and s.grade_points is not None for s in subjects)
            reg = sec = crp = None
            mismatch = False
            if have_all_credits:
                reg = sum(s.credits for s in subjects)  # type: ignore[misc]
                sec = sum(s.credits for s in subjects if not s.extra.get("failed"))  # type: ignore[misc]
                crp = sum(s.credits * s.grade_points for s in subjects)  # type: ignore[operator]
                computed = round(crp / reg, 2) if reg else 0.0
                ok = sgpa_matches(row.sgpa, computed)
                if ok is not None:
                    n_sgpa_checked += 1
                    n_sgpa_ok += ok
                    if not ok:
                        sgpa_bad.append(f"{row.roll_no} printed {row.sgpa} computed {computed}")
                        # Either a re-appear row (only the re-taken subjects listed under a
                        # whole-semester SGPA/TC) or a genuine mismatch / mis-parse. Decided after all
                        # rows are read, from concrete re-appear evidence (_classify_mismatches).
                        mismatch = True
                if row.tc is not None and not mismatch:
                    n_tc_checked += 1
                    if abs(row.tc - sec) < 0.01:
                        n_tc_ok += 1
                    else:
                        tc_bad.append(f"{row.roll_no} TC {row.tc} vs passed credits {sec}")
            st = StudentSemesterResult(
                roll_no=row.roll_no,
                name=row.name,
                branch_code=row.branch,
                year_of_study=row.year,
                semester=int(sem),
                sgpa=row.sgpa,
                credits_registered=reg,
                # TC printed by DTU = credits earned in the semester; fall back to Σ passed credits.
                credits_secured=row.tc if row.tc is not None else sec,
                total_credit_points=crp,
                subjects=subjects,
                extra={"page": page_idx + 1, "sr_no": row.sr_no, "printed_tc": row.tc,
                       "failed_courses": row.failed_courses, **({"withheld": withheld} if withheld else {}),
                       **({"blank_columns": row.blank_columns} if row.blank_columns else {}),
                       **({"section_roll": row.roll_no} if is_section else {}),
                       **({"page_branch": row.page_branch} if is_section and row.page_branch else {})},
            )
            if mismatch:
                mismatched.append(_Mismatch(st, row.tc, sec, len(subjects) + len(withheld)))
            if is_section:
                section_rolls.append(st)
                continue
            key = (st.roll_no, st.semester)
            if key in by_key:
                prev = by_key[key]
                doc.warnings.append(f"{st.roll_no} sem {st.semester} appears twice (pages {prev.extra['page']} and "
                                    f"{st.extra['page']}); keeping the later row")
            by_key[key] = st

    if n_rows == 0:
        raise DtuLayoutError(
            f"{path.name}: looks like a DTU B.Tech result (layout {info.layout}, {info.rolls_sampled} roll numbers on "
            f"sampled pages) but no student rows could be read — DTU may have changed the PDF layout. Run\n"
            f"    .venv/bin/python -m resultpipe.colleges.dtu inspect '{path}'\n"
            f"and send the output (or this PDF) to whoever maintains the pipeline so the parser can be extended."
        )

    doc.students = list(by_key.values())
    section_rolls.extend(summer_sections.values())
    rest = _split_zeroed_course_rows(mismatched, doc.students + section_rolls, doc)
    _, unexplained = _classify_mismatches(rest, doc.students + section_rolls, source.kind)
    rest_ids = {id(m) for m in rest}
    unexplained += [m for m in mismatched if id(m) not in rest_ids]  # DTU-contradiction rows: plain mismatches
    for m in unexplained:  # genuine mismatches keep their computed totals → TC is checkable too
        if m.tc is not None and m.secured is not None:
            n_tc_checked += 1
            if abs(m.tc - m.secured) < 0.01:
                n_tc_ok += 1
            else:
                tc_bad.append(f"{m.st.roll_no} TC {m.tc} vs passed credits {m.secured}")
    if unexplained:
        doc.warnings.append(
            f"{len(unexplained)} row(s) do not reproduce their printed SGPA and show no re-appear evidence "
            f"(kept as SGPA mismatches for validation): {[m.st.roll_no for m in unexplained[:10]]}")
    if section_rolls:
        _attach_section_rows(doc, section_rolls, info)
        if n_summer:  # a mapped section row can meet the same student's branch-roll row
            merged: dict[tuple[str, int], StudentSemesterResult] = {}
            others: list[StudentSemesterResult] = []
            for st in doc.students:
                if st.extra.get("row_type") == "summer":
                    _add_summer_row(merged, st, doc)
                else:
                    others.append(st)
            doc.students = others + list(merged.values())
    if n_summer:
        if source.kind in ("regular", "unknown"):
            doc.source = dataclasses.replace(doc.source, kind="supplementary",  # type: ignore[arg-type]
                                             meta={**doc.source.meta, "kind_from": "layout", "kind_detected": source.kind})
        doc.warnings.append(f"{n_summer} summer-semester row(s): partial, no SGPA printed — promotion keeps the "
                            f"better grade and recomputes the semester SGPA")
    n_partial = sum(1 for s in doc.students if s.extra.get("partial") and s.extra.get("row_type") != "summer")
    # A document made mostly of partial rows is a re-appear / re-register sheet even when its
    # header does not say so (DTU's "B.Tech II Sem Regular and Re-register" files): merge it as such.
    # validate.py's `partial_rows` check still fails such a relabelled document (header kind regular),
    # so a human confirms it with `approve --force` — a layout mis-parse can look the same.
    if doc.students and n_partial / len(doc.students) >= 0.5 and source.meta.get("kind_from") != "content" \
            and source.kind in ("regular", "unknown"):
        doc.source = dataclasses.replace(source, kind="reappear",  # type: ignore[arg-type]
                                         meta={**source.meta, "kind_from": "rows", "kind_detected": source.kind})
        doc.warnings.append(f"kind set to reappear: {n_partial}/{len(doc.students)} rows list only re-taken subjects")
    if n_partial:
        doc.warnings.append(f"{n_partial} row(s) marked extra.partial: listed subjects do not reproduce the printed "
                            f"SGPA (re-appear rows; SGPA/TC printed for the whole semester) — credits_registered left empty")
    if other_programme:
        doc.warnings.append("skipped rows on non-B.Tech pages: " +
                            ", ".join(f"{p}: {n}" for p, n in sorted(other_programme.items())))
    if dropped:
        doc.warnings.append("dropped students outside BATCH_YEARS: " +
                            ", ".join(f"{y}: {n}" for y, n in sorted(dropped.items())))
    if no_sem_rolls:
        doc.warnings.append(f"semester not found for {len(no_sem_rolls)} student(s), skipped: {no_sem_rolls[:10]}")
    if n_sgpa_checked:
        doc.warnings.append(f"SGPA recompute matched {n_sgpa_ok}/{n_sgpa_checked}"
                            + (f"; mismatches: {sgpa_bad[:10]}" if sgpa_bad else ""))
    if n_tc_checked and tc_bad:
        doc.warnings.append(f"TC (credits earned) matched {n_tc_ok}/{n_tc_checked}; mismatches: {tc_bad[:10]}")
    if problems:
        doc.warnings.append(f"{len(problems)} layout problem(s): {problems[:20]}")
    if text_path != path:
        doc.warnings.append(f"parsed from OCR text layer {text_path.name}")
    logger.info("DTU parse %s: %d rows, %d staged-able students (sem %s), SGPA ok %d/%d, dropped %s",
                path.name, n_rows, len(doc.students), sorted(doc.semesters), n_sgpa_ok, n_sgpa_checked, dict(dropped))
    return doc


# ------------------------------------------------------------------------------------------
# first-year section roll numbers (25/A01/020) → DB roll numbers (25/CS/123)
# ------------------------------------------------------------------------------------------


def _name_key(name: str) -> str:
    import re

    toks = re.sub(r"[^A-Z ]", " ", (name or "").upper()).split()
    while toks and toks[0] in _HONORIFICS:
        toks = toks[1:]
    return " ".join(toks)


def _doc_branch(doc: ParsedDocument, info: DtuDocInfo) -> Optional[str]:
    """
    The document's branch: the programme line ("Bachelor of Technology(Bio-Technology), …"), then
    the file name's branch code (E26_BTECH_II_CY_1970.pdf), then the majority branch of regular
    roll numbers. Sheets of first-year students can consist of section rolls only (CY/DA/VL).
    """
    if info.header_branch:
        return info.header_branch
    if info.filename_branch:
        return info.filename_branch
    votes = Counter(s.branch_code for s in doc.students if s.branch_code.isalpha())
    if votes:
        return votes.most_common(1)[0][0]
    return branch_from_name(info.header)


_FIRST_YEAR_MAP: Optional[dict[str, str]] = None


def first_year_roll_map() -> dict[str, str]:
    """
    Exact first-year section roll → branch roll mapping (e.g. 25/A03/007 → 25/CS/163), shipped in
    resultpipe/data/dtu_first_year_rolls.json (built from the earlier DTU export's
    First_Year_Roll_No field; covers the 2022, 2024 and 2025 batches). Name matching alone can't
    separate namesakes in one branch (three "HIMANSHU"s in 2025 CS), so this is tried first.
    """
    global _FIRST_YEAR_MAP
    if _FIRST_YEAR_MAP is None:
        import json

        p = Path(__file__).resolve().parent.parent / "data" / "dtu_first_year_rolls.json"
        try:
            _FIRST_YEAR_MAP = {k.upper(): v for k, v in json.loads(p.read_text())["map"].items()}
        except (OSError, ValueError, KeyError):
            logger.warning("DTU first-year roll map not found at %s — falling back to name matching only", p)
            _FIRST_YEAR_MAP = {}
    return _FIRST_YEAR_MAP


def _branch_of_roll(roll: str) -> str:
    parts = roll.split("/")
    return parts[1] if len(parts) == 3 else ""


def resolve_section_rolls(
    doc: ParsedDocument,
    known_students: Iterable[Mapping[str, Any]],
    roll_map: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """
    Rewrite rows still carrying a first-year section roll (extra["needs_roll_mapping"]) to the DB
    roll number:
      1. exact lookup in `roll_map` (default: first_year_roll_map()) — accepted only when the
         mapped roll's branch equals the row's (document) branch;
      2. otherwise a *unique* match on (admission year, branch, normalised name) among
         `known_students` (dicts with rollNo, name, branch_code, year_of_study — e.g. a read-only
         projection of the students collection).
    Unmatched / ambiguous rows are removed from the document (never staged under a roll the DB
    does not know) and listed in doc.warnings. No I/O beyond the packaged map.
    Returns {"mapped", "mapped_exact", "ambiguous", "unmatched"}.
    """
    roll_map = first_year_roll_map() if roll_map is None else roll_map
    index: dict[tuple[str, str, str], list[str]] = {}
    for k in known_students:
        key = (str(k.get("year_of_study")), str(k.get("branch_code")), _name_key(str(k.get("name", ""))))
        index.setdefault(key, []).append(str(k["rollNo"]))
    # A student appears once per semester; summer sheets hold several semesters, so a roll is
    # "taken" per (roll, semester).
    taken = {(s.roll_no, s.semester) for s in doc.students if not s.extra.get("needs_roll_mapping")}

    exact = 0
    for s in doc.students:
        if not s.extra.get("needs_roll_mapping"):
            continue
        sec = str(s.extra.get("section_roll") or s.roll_no).upper()
        target = roll_map.get(sec)
        if target and _branch_of_roll(target) == s.branch_code and (target, s.semester) not in taken:
            s.roll_no = target
            s.extra.pop("needs_roll_mapping", None)
            s.extra["roll_mapped_by"] = "first_year_map"
            taken.add((target, s.semester))
            exact += 1

    pending = [s for s in doc.students if s.extra.get("needs_roll_mapping")]
    proposals: dict[int, str] = {}
    ambiguous: list[str] = []
    unmatched: list[str] = []
    claims: Counter[tuple[str, int]] = Counter()
    for i, s in enumerate(pending):
        cands = index.get((s.year_of_study, s.branch_code, _name_key(s.name)), [])
        if len(cands) == 1 and (cands[0], s.semester) not in taken:
            proposals[i] = cands[0]
            claims[(cands[0], s.semester)] += 1
        elif len(cands) > 1:
            ambiguous.append(f"{s.extra.get('section_roll')} {s.name} → {cands[:4]}")
        else:
            unmatched.append(f"{s.extra.get('section_roll')} {s.name}")
    keep_ids = set()
    for i, s in enumerate(pending):
        roll = proposals.get(i)
        if roll is None:
            continue
        if claims[(roll, s.semester)] > 1:  # two section rows resolve to the same student → ambiguous
            ambiguous.append(f"{s.extra.get('section_roll')} {s.name} → {roll} (claimed twice)")
            continue
        s.roll_no = roll
        s.extra.pop("needs_roll_mapping", None)
        s.extra["roll_mapped_by"] = "name+branch+year"
        keep_ids.add(id(s))
    doc.students = [s for s in doc.students if not s.extra.get("needs_roll_mapping") or id(s) in keep_ids]
    if exact or pending:
        doc.warnings.append(
            f"section rolls: mapped {exact + len(keep_ids)}/{exact + len(pending)} to DB roll numbers "
            f"({exact} via first-year roll map, {len(keep_ids)} by name)"
            + (f"; dropped {len(ambiguous)} ambiguous: {ambiguous[:8]}" if ambiguous else "")
            + (f"; dropped {len(unmatched)} unmatched: {unmatched[:8]}" if unmatched else "")
        )
    return {"mapped": exact + len(keep_ids), "mapped_exact": exact, "ambiguous": ambiguous, "unmatched": unmatched}


def student_index_path() -> Path:
    return config.RAW_DIR / "dtu" / "student_index.json"


def load_student_index() -> Optional[list[dict[str, Any]]]:
    import json

    p = student_index_path()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text()).get("students")
    except (OSError, ValueError):
        return None


def refresh_student_index(db: Any = None) -> Path:
    """
    READ-ONLY snapshot of the DTU students collection (rollNo, name, branch_code, year_of_study for
    config.BATCH_YEARS) → data/raw/dtu/student_index.json, used by parse() to map section rolls.
    Only `find` is used. `db` = pymongo Database (default: the configured DTU database).
    """
    import json
    import tempfile

    if db is None:
        from pymongo import MongoClient

        client = MongoClient(config.mongo_uri(COLLEGE), serverSelectionTimeoutMS=20000)
        db = client.get_default_database()
    cur = db.students.find({"year_of_study": {"$in": list(config.BATCH_YEARS)}},
                           {"_id": 0, "rollNo": 1, "name": 1, "branch_code": 1, "year_of_study": 1})
    students = [{k: d.get(k) for k in ("rollNo", "name", "branch_code", "year_of_study")} for d in cur]
    p = student_index_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".student_index.", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump({"refreshed_at": datetime.now(timezone.utc).isoformat(), "students": students}, f)
    os.replace(tmp, p)
    logger.info("DTU student index refreshed: %d students → %s", len(students), p)
    return p


def _student_index_stale() -> bool:
    import time

    p = student_index_path()
    return not p.exists() or time.time() - p.stat().st_mtime > STUDENT_INDEX_MAX_AGE_S


def _attach_section_rows(doc: ParsedDocument, rows: list[StudentSemesterResult], info: DtuDocInfo) -> None:
    """Give section-roll rows the document's branch and map them with the local student index."""
    branch = _doc_branch(doc, info)
    for st in rows:
        st.extra["needs_roll_mapping"] = True
        # the page's own programme line wins (multi-branch files); else the document's branch
        st_branch = st.extra.get("page_branch") or branch
        if st_branch:
            st.branch_code = st_branch
    doc.students.extend(rows)
    known = load_student_index()
    result = resolve_section_rolls(doc, known or [])  # exact map works without the index
    if known is None and (result["ambiguous"] or result["unmatched"]):
        doc.warnings.append(
            "some section-roll rows could not be mapped and there is no student index for name matching — "
            "run `python -m resultpipe.colleges.dtu refresh-index` and re-ingest"
        )


# ------------------------------------------------------------------------------------------
# inbox housekeeping & status
# ------------------------------------------------------------------------------------------


def move_processed(target: Union[Path, str, SourceItem], *, category: str = dtu_inbox.PROCESSED_DIR) -> Optional[Path]:
    """
    Move an inbox file (or a SourceItem's file and its byte-identical duplicates) to
    inbox/processed/<yyyy-mm>/ — call after successful staging. category="ignored" files
    non-B.Tech items under inbox/ignored/<yyyy-mm>/ instead. Returns the new path of the main file
    (None if it was already gone). Files outside the inbox are never touched.
    """
    inbox = dtu_inbox.inbox_dir().resolve()

    def inside(p: Path) -> bool:
        try:
            p.resolve().relative_to(inbox)
            return True
        except ValueError:
            return False

    if isinstance(target, SourceItem):
        main = target.meta.get("path")
        dups = target.meta.get("duplicates", [])
        moved = None
        for i, p in enumerate([main, *dups]):
            if p and Path(p).exists() and inside(Path(p)):
                r = dtu_inbox.move_processed(Path(p), category=category)
                moved = r if i == 0 else moved
        return moved
    p = Path(target)
    if not inside(p):
        logger.warning("move_processed: %s is not inside the DTU inbox — left alone", p)
        return None
    return dtu_inbox.move_processed(p, category=category)


def inbox_status(known: Optional[Union[Mapping[str, Any], set[str]]] = None, *,
                 inbox: Optional[Path] = None) -> list[dict[str, Any]]:
    """
    One row per file currently in the inbox (zip archives are unpacked first). `known` is either
    the set of source_ids the store has seen or a mapping sha → status (e.g. "staged",
    "skipped", "failed"). Scanned PDFs are not OCR'd here (that happens during `watch`).
    """
    inbox = Path(inbox) if inbox else dtu_inbox.inbox_dir()
    dtu_inbox.extract_archives(inbox)
    index = dtu_inbox.load_index()
    rows: list[dict[str, Any]] = []
    first_by_sha: dict[str, str] = {}
    for p in sorted(inbox.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(inbox)
        if rel.parts[0] in (dtu_inbox.PROCESSED_DIR, dtu_inbox.IGNORED_DIR) or p.name.startswith("."):
            continue
        row: dict[str, Any] = {"file": str(rel), "size_kb": round(p.stat().st_size / 1024, 1)}
        if p.suffix.lower() in {".crdownload", ".part", ".download", ".partial"}:
            row.update(state="still downloading", sha=None)
            rows.append(row)
            continue
        sha = dtu_inbox.sha256_file(p)
        row["sha"] = sha[:12]
        if sha in first_by_sha:
            row.update(state=f"duplicate of {first_by_sha[sha]}", ignored_reason="byte-identical copy")
            rows.append(row)
            continue
        first_by_sha[sha] = str(rel)
        info = classify_file(p, sha, index, allow_ocr=False)
        if isinstance(known, Mapping):
            state = known.get(sha)
            state = state.get("status") if isinstance(state, Mapping) else state
        elif known is not None:
            state = "seen" if sha in known else None
        else:
            state = None
        branches = list(info.branches)
        row.update(
            program=info.program,
            semester=info.semester or ("/".join(map(str, info.semesters)) or None),
            branch=info.branch_hint or (",".join(branches) if branches else None),
            kind=info.kind if info.is_btech_result else None,
            exam_session=info.exam_session,
            batches=",".join(info.batches) or None,
            notification=info.notification_no,
            state=state or ("new — will be ingested" if info.is_btech_result
                            else "new — will be skipped" if info.ignored_reason
                            else "waiting" if info.transient_error else "new"),
            ignored_reason=info.ignored_reason or info.transient_error,
        )
        rows.append(row)
    dtu_inbox.save_index(index)
    return rows


def format_status(rows: list[dict[str, Any]]) -> str:
    """Plain-text table for the CLI."""
    if not rows:
        return f"DTU inbox {dtu_inbox.inbox_dir()} is empty — run `python -m resultpipe dtu open`, download the results and drop them there."
    cols = ["file", "program", "semester", "branch", "kind", "exam_session", "batches", "state", "ignored_reason"]
    table = [[str(r.get(c) if r.get(c) is not None else "") for c in cols] for r in rows]
    widths = [min(48, max(len(c), *(len(t[i]) for t in table))) for i, c in enumerate(cols)]
    fmt = "  ".join(f"{{:{w}.{w}}}" for w in widths)
    lines = [fmt.format(*cols), fmt.format(*("-" * w for w in widths))]
    lines += [fmt.format(*t) for t in table]
    n_in = sum(1 for r in rows if str(r.get("state", "")).startswith("new — will be ingested"))
    lines.append(f"\n{len(rows)} file(s); {n_in} new B.Tech result(s) will be ingested by `python -m resultpipe watch --college dtu`.")
    return "\n".join(lines)


def open_portal(*, open_browser: bool = True, open_folder: bool = True) -> dict[str, str]:
    """
    For `python -m resultpipe dtu open`: open the DTU results page in the user's own browser and
    the inbox folder in Finder. Makes no network request itself.
    """
    inbox = dtu_inbox.inbox_dir()
    if open_browser:
        webbrowser.open(RESULTS_URL)
    if open_folder and sys.platform == "darwin":
        subprocess.run(["open", str(inbox)], check=False)
    instructions = (
        f"1. In the browser window ({RESULTS_URL}) download the new B.Tech result PDFs — or simply everything;\n"
        f"   other programmes, notices, duplicates and .zip files are sorted out automatically.\n"
        f"2. Drop the files into: {inbox}\n"
        f"3. Check what was recognised:   python -m resultpipe dtu status\n"
        f"4. Ingest + stage:              python -m resultpipe watch --college dtu\n"
        f"5. Review and promote:          python -m resultpipe batches / show <id> / approve <id>"
    )
    return {"url": RESULTS_URL, "inbox": str(inbox), "instructions": instructions}


def inspect(path: Path, pages: Optional[list[int]] = None) -> str:
    """Debug dump of a PDF's words/columns/blocks (0-based pages) — see dtu_layout.inspect_pdf."""
    return inspect_pdf(Path(path), pages)


# ------------------------------------------------------------------------------------------
# python -m resultpipe.colleges.dtu ...
# ------------------------------------------------------------------------------------------


def _main(argv: Optional[list[str]] = None) -> int:  # pragma: no cover — thin CLI wrapper
    import argparse
    import json

    ap = argparse.ArgumentParser(prog="python -m resultpipe.colleges.dtu")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("inspect", help="dump words/columns of a PDF (for new layouts)")
    pi.add_argument("pdf", type=Path)
    pi.add_argument("--pages", help="1-based page list, e.g. 1,2")
    sub.add_parser("status", help="classify the files in the inbox")
    sub.add_parser("refresh-index", help="read-only snapshot of DTU students (maps section roll numbers)")
    pp = sub.add_parser("parse", help="parse a PDF and print a summary (no DB)")
    pp.add_argument("pdf", type=Path)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if a.cmd == "inspect":
        pages = [int(x) - 1 for x in a.pages.split(",")] if a.pages else None
        print(inspect(a.pdf, pages))
    elif a.cmd == "status":
        print(format_status(inbox_status()))
    elif a.cmd == "refresh-index":
        print(refresh_student_index())
    elif a.cmd == "parse":
        info = classify_file(a.pdf)
        item = _make_item(a.pdf, dtu_inbox.sha256_file(a.pdf), info)
        doc = parse(a.pdf, item)
        print(json.dumps({"title": item.title, "kind": doc.source.kind, "students": len(doc.students),
                          "semesters": sorted(doc.semesters), "warnings": doc.warnings}, indent=1, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
