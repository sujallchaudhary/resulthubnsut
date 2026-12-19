"""
Coordinate-based parser for DTU result tables (private helper of colleges/dtu.py).

DTU result PDFs are made of *blocks*. A block is

    <subject legend lines "AM102 : Mathematics-II  AP102a : PHYSICS ...">   (optional on continuation pages)
    <subject-code row>          AM102  AP102a  IT102 ...
    <column header>             Sr.No Roll No. Name of Student  ...  SGPA TC Failed Courses
    <credits row>               4.00   4.00    4.00 ...      (v2023: "Credits 2 4 4 ...")
    <one or more student rows>  1 23/IT/120 PRATHAM VIVEK  B  C  P ...  5.2  20  IT104

Blocks are per subject-set: students with a different elective get their own block, so one
page can hold several blocks with different code columns. The row/column positions vary per
block, so everything is decided by x/y coordinates of pdfplumber words:

1. every word "SGPA" anchors a block header; the code row and the credits row are the
   colon-free lines just above/below it whose tokens look like subject codes / numbers;
2. every roll-number word anchors a student; remaining words are assigned to the nearest
   student anchor vertically (the v2023 layout spreads one student over ~3 baselines);
3. inside a student, words are assigned to the nearest column (subject code / SGPA / TC /
   failed courses / name) horizontally.

Checks per student: Σ(gp·cr)/Σcr ≈ printed SGPA and Σcr(passed) == printed TC.

Summer-semester sheets use the same blocks without SGPA/TC columns
("Sr.No Roll No. Name of Student Failed Courses"): such a header line anchors a block with
``Block.summer`` set, and its rows come out with ``StudentRow.summer`` (no SGPA, no TC).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from .. import grades
from .dtu_classify import (
    FOOTER_MARKERS,
    branch_from_name,
    detect_program,
    find_semesters,
    header_text_of_page,
    is_summer_header_line,
    line_text,
    page_lines,
    parse_roll,
    pre_legend_text,
    programme_text,
)

logger = logging.getLogger(__name__)

# Subject codes: AM102, AP102a, VAC22, AEC1, FEC18, IT202n, CO252, MOOC3 (≥1 digit; optional suffix).
CODE_RE = re.compile(r"^[A-Z]{2,6}-?\d{1,3}[A-Za-z]{0,2}$")
CODE_FIND_RE = re.compile(r"[A-Z]{2,6}-?\d{1,3}[a-z]{0,2}")
NUM_RE = re.compile(r"^\d{1,4}(?:\.\d{1,3})?$")  # Sr.No can have 3–4 digits
GRADE_TOKEN_RE = re.compile(r"^(?:[A-Z]{1,3}\+?|0)$")

# Grades DTU prints that are not in grades.GRADE_POINTS["dtu"].
DETAINED = {"DT"}  # detained (attendance) → counts as a fail with 0 points
SGPA_TOL = 0.051  # SGPA printed with 1–2 decimals (v2024 prints "7.2", v2023 "4.91")


class DtuLayoutError(ValueError):
    """The PDF does not look like any DTU result layout we know. Message tells the owner what to do."""


@dataclass
class Column:
    code: str
    x: float  # centre
    credits: Optional[float] = None


@dataclass
class Block:
    page: int
    header_top: float
    columns: list[Column]
    sgpa_x: Optional[float] = None
    tc_x: Optional[float] = None
    failed_x0: Optional[float] = None
    sr_x: Optional[float] = None
    name_x0: Optional[float] = None
    roll_x: Optional[float] = None
    summer: bool = False  # summer-semester block: no SGPA / TC columns
    consumed: set[int] = field(default_factory=set)  # ids of words used by the header

    @property
    def grade_left(self) -> float:
        if not self.columns:
            return 0.0
        first = self.columns[0].x
        gap = (self.columns[1].x - first) if len(self.columns) > 1 else 40.0
        return first - max(12.0, gap / 2)

    @property
    def grade_right(self) -> float:
        if not self.columns:
            return 0.0
        last = self.columns[-1].x
        gap = (last - self.columns[-2].x) if len(self.columns) > 1 else 40.0
        right = last + max(12.0, gap / 2)
        specials = [x for x in (self.sgpa_x, self.tc_x) if x is not None and x > last]
        if specials:
            right = min(right, (last + min(specials)) / 2)
        return right


@dataclass
class RawStudent:
    page: int
    block: Block
    roll_word: dict
    words: list[dict] = field(default_factory=list)


def _cx(w: dict) -> float:
    return (w["x0"] + w["x1"]) / 2


def _cy(w: dict) -> float:
    return (w["top"] + w["bottom"]) / 2


def _num(s: str) -> Optional[float]:
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return None


# ------------------------------------------------------------------------------------------
# block detection
# ------------------------------------------------------------------------------------------


def _is_legend_line(line: list[dict]) -> bool:
    return any(w["text"] == ":" or w["text"].endswith(":") for w in line)


def find_blocks(page_no: int, lines: list[list[dict]]) -> list[Block]:
    """Locate block headers on a page (one per 'SGPA' header word, or per summer-sheet header line)."""
    blocks: list[Block] = []
    all_words = [w for ln in lines for w in ln]
    sgpa_words = [w for w in all_words if w["text"].upper().strip(".:") == "SGPA"]
    # Summer sheets: "Sr.No Roll No. Name of Student Failed Courses" with no SGPA word nearby
    # (the split v2023 header puts "Failed" one line above "SGPA", so look ±8pt).
    anchors: list[tuple[dict, bool]] = [(w, False) for w in sgpa_words]
    for ln in lines:
        if is_summer_header_line(line_text(ln)) and not any(abs(w["top"] - ln[0]["top"]) <= 8 for w in sgpa_words):
            anchors.append((ln[0], True))
    for sw, summer in sorted(anchors, key=lambda a: a[0]["top"]):
        h = sw["top"]
        header_words = [w for w in all_words if abs(w["top"] - h) <= 6]
        # code row: colon-free lines within 15pt above (v2024: −7pt) or at (v2023: +1pt) the header
        code_words: list[dict] = []
        for ln in lines:
            top = ln[0]["top"]
            if -16 <= top - h <= 4 and not _is_legend_line(ln):
                code_words.extend(w for w in ln if CODE_RE.match(w["text"]))
        code_words.sort(key=lambda w: w["x0"])
        cols = [Column(code=w["text"], x=_cx(w)) for w in code_words]
        blk = Block(page=page_no, header_top=h, columns=cols, summer=summer)
        blk.consumed.update(id(w) for w in header_words)
        blk.consumed.update(id(w) for w in code_words)
        blk.sgpa_x = None if summer else _cx(sw)
        for w in header_words:
            t = w["text"].upper().strip(".:")
            if t == "TC":
                blk.tc_x = _cx(w)
            elif t in ("FAILED", "PAPERS", "COURSES") and (blk.failed_x0 is None or w["x0"] < blk.failed_x0):
                blk.failed_x0 = w["x0"]
            elif t in ("SR.NO", "SR", "S.NO", "SNO", "SR.NO."):
                blk.sr_x = _cx(w)
            elif t == "NAME" and blk.name_x0 is None:
                blk.name_x0 = w["x0"]
            elif t == "ROLL":
                blk.roll_x = w["x0"]
        # credits row: numbers within 30pt below the header that sit under a code column
        if cols:
            for ln in lines:
                top = ln[0]["top"]
                if not (0 < top - h <= 30):
                    continue
                if any(parse_roll(w["text"]) for w in ln):
                    break  # reached the first student row
                nums = [w for w in ln if NUM_RE.match(w["text"])]
                matched = 0
                for w in nums:
                    col = min(cols, key=lambda c: abs(c.x - _cx(w)))
                    if abs(col.x - _cx(w)) <= 14 and col.credits is None:
                        col.credits = _num(w["text"])
                        blk.consumed.add(id(w))
                        matched += 1
                if matched:
                    blk.consumed.update(id(w) for w in ln if w["text"].upper() == "CREDITS")
                    break
        blocks.append(blk)
    return blocks


# ------------------------------------------------------------------------------------------
# student extraction
# ------------------------------------------------------------------------------------------


def extract_page_students(page_no: int, lines: list[list[dict]], carry: Optional[Block]) -> tuple[list[RawStudent], Optional[Block]]:
    """
    Students on one page. `carry` is the last block of the previous page, used when a page
    starts with student rows before any header (continuation without repeated header).
    Returns (students, last block on this page).
    """
    blocks = find_blocks(page_no, lines)
    # Words of legend lines and footer lines never belong to students.
    excluded: set[int] = set()
    footer_top: Optional[float] = None
    for ln in lines:
        t = line_text(ln)
        if _is_legend_line(ln):
            excluded.update(id(w) for w in ln)
        if FOOTER_MARKERS.match(t) and footer_top is None and (not blocks or ln[0]["top"] > blocks[0].header_top):
            footer_top = ln[0]["top"]
    for b in blocks:
        excluded |= b.consumed

    words = [w for ln in lines for w in ln if id(w) not in excluded]
    if footer_top is not None:
        words = [w for w in words if w["top"] < footer_top - 1]

    def block_for(y: float) -> Optional[Block]:
        above = [b for b in blocks if b.header_top < y]
        if above:
            return max(above, key=lambda b: b.header_top)
        return carry

    anchors: list[RawStudent] = []
    for w in words:
        if parse_roll(w["text"]):
            b = block_for(w["top"])
            if b is not None and b.columns:
                anchors.append(RawStudent(page=page_no, block=b, roll_word=w))
    if not anchors:
        return [], (blocks[-1] if blocks else carry)

    # Assign every other word to the nearest anchor (vertical distance between centres), within 14pt,
    # and never across a block header line.
    anchor_ids = {id(a.roll_word) for a in anchors}
    for w in words:
        if id(w) in anchor_ids:
            continue
        y = _cy(w)
        wb = block_for(w["top"] + 0.5)
        cands = [a for a in anchors if a.block is wb] or anchors
        best = min(cands, key=lambda a: abs(_cy(a.roll_word) - y))
        if abs(_cy(best.roll_word) - y) <= 14:
            best.words.append(w)
    return anchors, (blocks[-1] if blocks else carry)


@dataclass
class StudentRow:
    roll_no: str
    year: str
    branch: str
    name: str
    page: int
    sr_no: Optional[int]
    grades: list[tuple[str, str, Optional[float]]]  # (code, printed grade, credits)
    sgpa: Optional[float]
    tc: Optional[float]
    failed_courses: list[str]
    problems: list[str] = field(default_factory=list)
    blank_columns: list[str] = field(default_factory=list)  # block columns with no grade for this student
    summer: bool = False  # row of a summer-semester block (no SGPA / TC printed)
    page_program: Optional[str] = None  # programme of the page's header ("btech", "btech-continuing-education", ...)
    page_branch: Optional[str] = None  # DB branch code from the page's programme line, if recognised


def interpret(raw: RawStudent) -> StudentRow:
    """Turn one student's words into a StudentRow using its block's columns."""
    b = raw.block
    roll = raw.roll_word["text"].strip().upper()
    year, branch, _ = parse_roll(roll) or ("", "", "")
    row = StudentRow(roll_no=roll, year=year, branch=branch, name="", page=raw.page, sr_no=None, grades=[],
                     sgpa=None, tc=None, failed_courses=[], summer=b.summer)
    gl, gr = b.grade_left, b.grade_right
    by_col: dict[int, list[str]] = {}
    name_words: list[dict] = []
    numbers: list[dict] = []
    failed_words: list[dict] = []
    # Failed-course lists are left-aligned and may start left of the "Failed" header word, so the
    # zone begins just right of the right-most of SGPA/TC (both sit left of it in known layouts).
    failed_from: Optional[float] = None
    if b.failed_x0 is not None:
        specials = [x for x in (b.sgpa_x, b.tc_x) if x is not None and x < b.failed_x0]
        failed_from = (max(specials) + 12) if specials else b.failed_x0 - 12
    for w in sorted(raw.words, key=lambda w: (round(w["top"]), w["x0"])):
        t = w["text"].strip()
        cx = _cx(w)
        # Code-shaped tokens right of the grade columns are always failed-course lists (in narrow
        # tables the SGPA/TC values sit left of their header words, so the zone can start early).
        code_like = bool(CODE_FIND_RE.fullmatch(t.replace(",", "").strip()) or
                         (t.endswith(",") and CODE_FIND_RE.search(t)))
        if (failed_from is not None and w["x0"] >= failed_from) or (code_like and cx > gr):
            failed_words.append(w)
            continue
        if gl <= cx <= gr and GRADE_TOKEN_RE.match(t.upper()):
            i = min(range(len(b.columns)), key=lambda k: abs(b.columns[k].x - cx))
            by_col.setdefault(i, []).append(t)
            continue
        if NUM_RE.match(t):
            numbers.append(w)
            continue
        if cx < gl:
            name_words.append(w)
            continue
        row.problems.append(f"unplaced token {t!r} at x={cx:.0f}")

    # Sr.No is the left-most integer left of the roll number (v2024: "Sr Roll Name", v2023:
    # "Sr Name Roll") — independent of header x, which differs on header-less continuation pages.
    roll_x0 = raw.roll_word["x0"]
    sr_cands = [w for w in numbers if w["text"].isdigit() and w["x1"] <= roll_x0 + 1 and _cx(w) < gl]
    if sr_cands:
        w = min(sr_cands, key=lambda w: w["x0"])
        row.sr_no = int(w["text"])
        numbers.remove(w)
    for w in numbers:
        cx = _cx(w)
        d_sgpa = abs(cx - b.sgpa_x) if b.sgpa_x is not None else 1e9
        d_tc = abs(cx - b.tc_x) if b.tc_x is not None else 1e9
        if min(d_sgpa, d_tc) > 30:
            if b.summer and cx > gr:
                continue  # summer blocks print no SGPA/TC; ignore a stray number right of the grades
            if cx < gl:
                continue  # a stray number in the name area (e.g. a second Sr.No) — ignore
            row.problems.append(f"unplaced number {w['text']!r} at x={cx:.0f}")
            continue
        if d_sgpa <= d_tc:
            row.sgpa = _num(w["text"])
        else:
            row.tc = _num(w["text"])

    row.name = " ".join(w["text"] for w in name_words if w["text"].upper() not in {"SR.NO", "NAME"}).strip()
    row.failed_courses = CODE_FIND_RE.findall("".join(w["text"].replace(",", " ") for w in failed_words).replace(" ", ""))

    for i, col in enumerate(b.columns):
        toks = by_col.get(i, [])
        if not toks:
            row.blank_columns.append(col.code)  # not taken / grade not printed
            continue
        if len(toks) > 1:
            row.problems.append(f"{col.code}: several grades {toks}")
        row.grades.append((col.code, toks[0], col.credits))
    return row


def iter_student_rows(pdf: Any, pages: Optional[Iterable[int]] = None) -> Iterable[tuple[StudentRow, int, Optional[int]]]:
    """
    Yield (StudentRow, page_index, page_semester) for every student in the PDF.
    `page_semester` is the semester printed in that page's header (None if absent). Each row also
    carries the page's programme and branch (row.page_program / row.page_branch) from the
    programme line ("Bachelor of Technology(Bio-Technology), II-SEMESTER"), carried over to pages
    without a header like the semester.
    """
    carry: Optional[Block] = None
    last_sem: Optional[int] = None
    last_prog: Optional[str] = None
    last_branch: Optional[str] = None
    idx = list(pages) if pages is not None else range(len(pdf.pages))
    for pi in idx:
        lines = page_lines(pdf.pages[pi])
        hdr = header_text_of_page(lines)
        sems = find_semesters(pre_legend_text(hdr))
        if len(sems) == 1:
            last_sem = sems[0]
        elif len(sems) > 1:
            last_sem = None
        prog_line = programme_text(hdr, fallback=False)  # only a real programme line counts
        prog = detect_program(prog_line) if prog_line.strip() else "unknown"
        if prog != "unknown":
            last_prog, last_branch = prog, (branch_from_name(prog_line) if prog == "btech" else None)
        raws, carry = extract_page_students(pi, lines, carry)
        for raw in raws:
            row = interpret(raw)
            row.page_program, row.page_branch = last_prog, last_branch
            yield row, pi, last_sem


# ------------------------------------------------------------------------------------------
# helpers used by dtu.parse
# ------------------------------------------------------------------------------------------


def grade_info(printed: str) -> tuple[Optional[str], Optional[float], bool, Optional[str]]:
    """
    printed grade → (normalized grade or None if withheld, grade points, failed?, note).
    DT (detained) is stored as F (0 points) with a note, matching the prod vocabulary.
    """
    g = grades.normalize_grade(printed)
    if g in grades.NON_RESULT_GRADES:
        return None, None, False, f"withheld ({g})"
    if g in DETAINED:
        return "F", 0.0, True, "detained (DT) stored as F"
    gp = grades.grade_points("dtu", g)
    if gp is None:
        return g, None, False, f"unknown grade {g!r}"
    return g, gp, g in grades.FAIL_GRADES, None


def sgpa_matches(printed: Optional[float], computed: Optional[float]) -> Optional[bool]:
    if printed is None or computed is None:
        return None
    return abs(printed - computed) <= SGPA_TOL


# ------------------------------------------------------------------------------------------
# inspect (debug aid for new layouts)
# ------------------------------------------------------------------------------------------


def inspect_pdf(path: Path, pages: Optional[list[int]] = None, max_lines: int = 80) -> str:
    """
    Human-readable dump of the first pages: words with x-coordinates per visual line, the
    detected blocks/columns and the first parsed students. Use it when parse() reports an
    unknown layout: `python -m resultpipe.colleges.dtu inspect <file.pdf> --pages 1,2`.
    """
    import pdfplumber

    out: list[str] = []
    with pdfplumber.open(path) as pdf:
        idx = pages if pages else list(range(min(2, len(pdf.pages))))
        out.append(f"{path} — {len(pdf.pages)} pages; showing {[i + 1 for i in idx]}")
        for pi in idx:
            if not 0 <= pi < len(pdf.pages):
                continue
            p = pdf.pages[pi]
            lines = page_lines(p)
            out.append(f"\n=== page {pi + 1} ({p.width:.0f}x{p.height:.0f}pt, {len(p.chars)} chars) ===")
            out.append("header text: " + header_text_of_page(lines).replace("\n", " | ")[:400])
            for ln in lines[:max_lines]:
                out.append(f"{ln[0]['top']:6.1f}  " + "  ".join(f"{w['text']}@{w['x0']:.0f}" for w in ln))
            for b in find_blocks(pi, lines):
                out.append(
                    f"-- block @y={b.header_top:.0f}: columns="
                    + ", ".join(f"{c.code}@{c.x:.0f}(cr={c.credits})" for c in b.columns)
                    + f"; SGPA@{b.sgpa_x}, TC@{b.tc_x}, failed@{b.failed_x0}"
                )
            raws, _ = extract_page_students(pi, lines, None)
            for raw in raws[:5]:
                r = interpret(raw)
                out.append(f"   student {r.roll_no} {r.name!r} grades={r.grades} sgpa={r.sgpa} tc={r.tc} "
                           f"failed={r.failed_courses} problems={r.problems}")
    return "\n".join(out)
