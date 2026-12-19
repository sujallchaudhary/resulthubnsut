"""
NSUT summer-semester and make-up result sheets.

Summer semester ("Result (Phase - N) of Summer Semester Year 2025-26", folder-less Drive files):
one row per (student, course) — no semester, no SGPA:

    S. No. Roll No  Name of Student        Subj Code  Subj Name                   Grade
    3      2022UBT1038 ASHRITA             BTBTC20    DOWNSTREAM PROCESSING       D

The sheet is split into programme sections ("The Result of the following candidates of
BACHELOR OF TECHNOLOGY - Summer Semester …" … "END OF RESULTS …"); only the B.Tech and B.Tech
(Lateral) sections are kept. Long names wrap onto their own line.

Each row is staged as a partial StudentSemesterResult with semester 0 and
extra["needs_semester"]; the runner then places it in the semester where the student already
has that course in production (resolve_semesters) and drops what it can't place. Promotion keeps
the higher grade (store.py, BEST_GRADE_KINDS) and recomputes that semester's SGPA.

Make-up examination sheets list marks for a missed mid/end exam, not grades — they can't update a
result, so parse() returns no students and an "ignored:" warning.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from pathlib import Path
from typing import Callable, Iterable, Optional

from .. import config, grades
from ..cohort import cohort_year
from ..models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult

logger = logging.getLogger(__name__)

_ROW = re.compile(r"^(\d+)\s+(\d{4}[A-Z]{1,3}\d{3,5})\s+(.*)$")
_CODE = re.compile(r"^[A-Z]{2,}[A-Z]*\d+[A-Z0-9]*$")
_SECTION = re.compile(r"The Result of the following candidates? of (.+?) [-–] (Summer Semester|MAKE-UP)", re.I)
_END = re.compile(r"^END OF RESULTS", re.I)
_HELD = re.compile(r"held in\s+([A-Z]{3})\s*-\s*(\d{4})", re.I)


def is_summer_or_makeup(first_page_text: str) -> Optional[str]:
    """'summer' / 'makeup' when the sheet is one of these list formats, else None."""
    t = first_page_text.upper()
    if "MAKE-UP EXAMINATION" in t and "SUBJ CODE" in t:
        return "makeup"
    if "SUMMER SEMESTER" in t and "SUBJ CODE" in t:
        return "summer"
    return None


def _btech_section(title: str) -> tuple[bool, bool]:
    t = title.upper()
    return ("BACHELOR OF TECHNOLOGY" in t, "LATERAL" in t)


def parse_summer(path: Path, item: SourceItem, lines: Iterable[str], sha: str) -> ParsedDocument:
    doc = ParsedDocument(source=item, file_path=str(path), file_sha256=sha)
    in_btech = lateral = False
    rows: list[StudentSemesterResult] = []
    dropped_batch: Counter = Counter()
    unknown_grades: Counter = Counter()
    last: Optional[StudentSemesterResult] = None

    for raw in lines:
        line = " ".join(raw.split())
        if not line:
            continue
        m = _SECTION.search(line)
        if m:
            in_btech, lateral = _btech_section(m.group(1))
            held = _HELD.search(line)
            if held and not doc.exam_session:
                doc.exam_session = f"SUMMER {held.group(1).upper()}-{held.group(2)}"
            last = None
            continue
        if _END.match(line):
            in_btech, last = False, None
            continue
        rm = _ROW.match(line)
        if not rm:
            # wrapped name continuation (letters only) belongs to the previous row
            if in_btech and last is not None and re.fullmatch(r"[A-Z .'\-]+", line) and "S. NO" not in line.upper():
                last.name = f"{last.name} {line}".strip()
            continue
        if not in_btech:
            last = None
            continue
        roll, rest = rm.group(2), rm.group(3).split()
        if len(rest) < 3:
            doc.warnings.append(f"summer row {rm.group(1)} unreadable: {line[:80]}")
            continue
        idx = next((i for i, tok in enumerate(rest[:-1]) if _CODE.match(tok)), None)
        if idx is None:
            doc.warnings.append(f"summer row {rm.group(1)}: no course code in {line[:80]}")
            continue
        name, code, grade_raw = " ".join(rest[:idx]), rest[idx], rest[-1]
        grade = grades.normalize_grade(grade_raw)
        gp = grades.grade_points("nsut", grade)
        if gp is None:
            unknown_grades[grade] += 1
            continue
        row_lateral = lateral or (len(roll) > 4 and roll[4] == "L")
        year = cohort_year(roll[:4], row_lateral)
        if year not in config.BATCH_YEARS:
            dropped_batch[year] += 1
            last = None
            continue
        branch = re.match(r"\d{4}([A-Z]+)", roll).group(1)
        st = StudentSemesterResult(
            roll_no=roll, name=name, branch_code=branch, year_of_study=year, semester=0,
            subjects=[SubjectResult(subject_code=code, grade=grade, grade_points=gp,
                                    extra={"subject_name": " ".join(rest[idx + 1:-1])})],
            is_lateral=row_lateral,
            # partial: lists only the re-attempted course; no SGPA is printed, so promotion
            # recomputes the semester SGPA from the merged scores (no "sgpa_scope" here).
            extra={"needs_semester": True, "partial": True, "row_type": "summer", "sr_no": int(rm.group(1))},
        )
        rows.append(st)
        last = st

    doc.students = rows
    if dropped_batch:
        doc.warnings.append(f"dropped summer rows outside BATCH_YEARS: {dict(dropped_batch)}")
    if unknown_grades:
        doc.warnings.append(f"summer rows with unknown grades skipped: {dict(unknown_grades)}")
    logger.info("NSUT summer sheet %s: %d B.Tech course rows (dropped %s)", path.name, len(rows), dict(dropped_batch))
    return doc


def makeup_document(path: Path, item: SourceItem, sha: str) -> ParsedDocument:
    doc = ParsedDocument(source=item, file_path=str(path), file_sha256=sha)
    doc.warnings.append("ignored: make-up examination sheet — it lists marks for a missed mid/end exam, "
                        "not grades, so it cannot update results")
    return doc


def resolve_semesters(doc: ParsedDocument,
                      lookup: Callable[[list[tuple[str, str]]], dict[tuple[str, str], str]]) -> dict:
    """
    Place summer rows (extra.needs_semester) in the semester where the student already has that
    course in production — `lookup([(roll, code)]) -> {(roll, code): semester}` (read-only) —
    and merge rows of the same (roll, semester). Rows that can't be placed are dropped: a summer
    grade with no original course row can't be attributed to a semester or an SGPA.
    """
    pending = [s for s in doc.students if s.extra.get("needs_semester")]
    if not pending:
        return {"placed": 0, "unplaced": 0}
    found = lookup([(s.roll_no, s.subjects[0].subject_code) for s in pending])
    merged: dict[tuple[str, int], StudentSemesterResult] = {}
    unplaced: list[str] = []
    for s in pending:
        code = s.subjects[0].subject_code
        sem = found.get((s.roll_no, code))
        if not sem or not str(sem).isdigit():
            unplaced.append(f"{s.roll_no} {code}")
            continue
        key = (s.roll_no, int(sem))
        if key in merged:
            have = {x.subject_code for x in merged[key].subjects}
            merged[key].subjects.extend(x for x in s.subjects if x.subject_code not in have)
            continue
        s.semester = int(sem)
        s.extra.pop("needs_semester", None)
        merged[key] = s
    doc.students = [s for s in doc.students if not s.extra.get("needs_semester")]
    doc.students = [s for s in doc.students if s.extra.get("row_type") != "summer"] + list(merged.values())
    if unplaced:
        doc.warnings.append(f"summer rows dropped — course not found in the student's stored results "
                            f"({len(unplaced)}): {unplaced[:10]}")
    return {"placed": len(pending) - len(unplaced), "unplaced": len(unplaced)}
