"""
Coordinate-based parser for NSUT "Gazette Report" result PDFs (private helper of nsut.py).

Page layout (text PDFs, 2025-26 onwards; OCR'd scans have the same geometry)::

    The Result of the following candidates of B.Tech. - Semester: 3 - <DEPT> - <BRANCH> examination held in - NOV - DEC - 2025 ...
              Name            Sub              Sub          ...
    Sl  Roll No          GR GP CRP        GR GP CRP     ...   TOT CR  TOT CRP  SGPA  CS
          Father's Name   Cr               Cr           ...
    ----------------------------------------------------------------------------------
        PULKIT SINGH    BTBTC301         BTBTC302           <- name line: name + subject codes
    1 2024UBT1002       C  5  20         D  4  16      ...   22  108  4.91  22   <- roll line
        SHRIPAL SINGH      4                4                <- father line: per-subject credits

The number and x-position of subject columns differ from page to page (pages with fewer
subjects are laid out wider), so every page's own header row is located and turned into a
column model.  Every student is anchored on the roll-number token; the student's vertical
band runs half-way to the neighbouring roll numbers.  Inside the band each word is classified
by its line (above / on / below the roll line) and assigned to the nearest header column.

This module only turns geometry into raw strings (`RawStudent`).  Conversion into the shared
models, numeric validation and batch filtering happen in nsut.py.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)

# 2024UBT1002, 2023UEI2836, 2021UMP4331 — 4-digit year, program/branch letters, serial.
ROLL_RE = re.compile(r"^(\d{4})([A-Z]{2,5})(\d{3,5})$")
# Subject codes: BTBTC301, FCFO0301, VANH0301, FCMT007, MPMEC01, EIECC201 ...
CODE_RE = re.compile(r"^[A-Z][A-Z0-9]{2,}\d[A-Z0-9]*$")
NUM_RE = re.compile(r"^\d+(?:\.\d+)?$")
# Printed CRP, optionally with the "*" (essential re-register / failed) marker.
CRP_RE = re.compile(r"^(\d+(?:\.\d+)?)(\*?)$")

HEADER_RE = re.compile(
    r"candidates\s+of\s+(?P<program>.+?)\s*-\s*Semester\s*:\s*(?P<sem>\d+)\s*-\s*(?P<rest>.+?)\s+"
    r"examination\s+held\s+in\s*-?\s*(?P<session>.+?)\s+is\s+shown",
    re.IGNORECASE | re.DOTALL,
)

# Vertical tolerances (PDF points). Lines inside one student record are ~4.1pt apart,
# consecutive students ~21.7pt apart (text PDFs; OCR output is noisier, hence the margins).
ROLL_LINE_TOL = 2.2
# Horizontal tolerances for snapping a word to a header column centre.
MAX_COL_DIST = 14.0
MAX_CODE_DIST = 30.0
MAX_CR_DIST = 16.0


# --------------------------------------------------------------------------------------
# Data structures
# --------------------------------------------------------------------------------------


@dataclass
class ColumnGroup:
    """x-centres of one subject column group (Sub / GR / GP / CRP / Cr)."""

    index: int
    sub_x: float
    gr_x: float
    gp_x: float
    crp_x: float
    cr_x: float


@dataclass
class PageLayout:
    page_no: int  # 1-based
    program: str  # e.g. "B.Tech."
    semester: Optional[int]
    department: str
    branch_name: str
    session: str  # e.g. "NOV-DEC-2025"
    header_top: float
    header_bottom: float
    footer_top: float
    sl_x: float
    roll_x: float
    groups: list[ColumnGroup]
    tot_cr_x: float
    tot_crp_x: float
    sgpa_x: float
    cs_x: float

    @property
    def totals_left(self) -> float:
        """Left edge of the totals area: half-way between the last CRP column and TOT CR."""
        last = self.groups[-1].crp_x if self.groups else self.roll_x
        return (last + self.tot_cr_x) / 2


@dataclass
class RawSubject:
    index: int  # column group index on the page
    code: Optional[str] = None
    grade: Optional[str] = None
    gp: Optional[str] = None
    crp: Optional[str] = None
    cr: Optional[str] = None


@dataclass
class RawStudent:
    page_no: int
    roll_no: str
    sl: Optional[str]
    name: str
    semester: Optional[int]
    program: str
    department: str
    branch_name: str
    session: str
    subjects: list[RawSubject] = field(default_factory=list)
    tot_cr: Optional[str] = None
    tot_crp: Optional[str] = None
    sgpa: Optional[str] = None
    cs: Optional[str] = None
    issues: list[str] = field(default_factory=list)  # geometry problems (unassigned words, duplicates…)


@dataclass
class GazetteParse:
    students: list[RawStudent]
    pages: int
    skipped_pages: list[tuple[int, str]]  # (page_no, reason)
    text_chars: int  # total characters seen; ~0 ⇒ scanned PDF without a text layer


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------

Word = dict[str, Any]


def _cx(w: Word) -> float:
    return (w["x0"] + w["x1"]) / 2


def _lines(words: list[Word], tol: float = 2.5) -> list[list[Word]]:
    """Group words into visual lines by `top` (sorted top→bottom, each line left→right)."""
    out: list[list[Word]] = []
    for w in sorted(words, key=lambda w: (w["top"], w["x0"])):
        if out and abs(w["top"] - out[-1][0]["top"]) <= tol:
            out[-1].append(w)
        else:
            out.append([w])
    for line in out:
        line.sort(key=lambda w: w["x0"])
    return out


def _nearest(x: float, cols: list[tuple[float, Any]]) -> tuple[float, Any]:
    """Return (distance, payload) of the column centre nearest to x."""
    best = min(cols, key=lambda c: abs(c[0] - x))
    return abs(best[0] - x), best[1]


def _norm_session(s: str) -> str:
    return re.sub(r"\s*-\s*", "-", " ".join(s.split())).strip("- ")


# --------------------------------------------------------------------------------------
# Page header → column model
# --------------------------------------------------------------------------------------


def find_layout(words: list[Word], page_no: int, page_height: float) -> tuple[Optional[PageLayout], str]:
    """Locate the column header of one page. Returns (layout, "") or (None, reason)."""
    sgpa = [w for w in words if w["text"].upper() == "SGPA"]
    if not sgpa:
        return None, "no SGPA header"
    hdr = min(sgpa, key=lambda w: w["top"])
    y = hdr["top"]
    line = sorted((w for w in words if abs(w["top"] - y) <= 2.5), key=lambda w: w["x0"])
    texts = [w["text"].upper() for w in line]

    # Totals: "TOT CR", "TOT CRP" phrases (centre of the two-word phrase), SGPA, CS.
    tot_cr_x = tot_crp_x = cs_x = None
    first_tot_x0 = None
    for i, t in enumerate(texts):
        if t == "TOT" and i + 1 < len(texts):
            nxt = texts[i + 1]
            centre = (line[i]["x0"] + line[i + 1]["x1"]) / 2
            if first_tot_x0 is None:
                first_tot_x0 = line[i]["x0"]
            if nxt == "CR":
                tot_cr_x = centre
            elif nxt == "CRP":
                tot_crp_x = centre
        elif t == "CS":
            cs_x = _cx(line[i])
    if None in (tot_cr_x, tot_crp_x, cs_x, first_tot_x0):
        return None, "incomplete totals header"
    sgpa_x = _cx(hdr)

    def cols(name: str) -> list[float]:
        return [_cx(w) for w, t in zip(line, texts) if t == name and w["x1"] <= first_tot_x0]

    gr, gp, crp = cols("GR"), cols("GP"), cols("CRP")
    sl = [w for w, t in zip(line, texts) if t == "SL"]
    roll = [w for w, t in zip(line, texts) if t == "ROLL"]
    sl_x = _cx(sl[0]) if sl else 38.0
    if roll:
        # "Roll No" is two words; use the centre of the phrase.
        nxt = [w for w in line if w["x0"] > roll[0]["x1"] and w["text"].upper() == "NO"]
        roll_x = (roll[0]["x0"] + (nxt[0]["x1"] if nxt else roll[0]["x1"])) / 2
    else:
        roll_x = 74.0

    # "Sub" labels sit on the line just above, "Cr" labels on the line just below.
    sub = sorted(_cx(w) for w in words if w["text"] == "Sub" and -9 < w["top"] - y < -1)
    cr = sorted(_cx(w) for w in words if w["text"] == "Cr" and 1 < w["top"] - y < 9)
    n = len(gr)
    if not (n == len(gp) == len(crp)) or n == 0:
        return None, f"inconsistent GR/GP/CRP header ({len(gr)}/{len(gp)}/{len(crp)})"
    if len(sub) != n or len(cr) != n:
        logger.debug("page %d: %d groups but %d Sub / %d Cr labels", page_no, n, len(sub), len(cr))
        # Fall back to the geometry observed in the text PDFs: Sub/Cr sit ~37pt left of GR.
        if len(sub) != n:
            sub = [g - 37.0 for g in gr]
        if len(cr) != n:
            cr = list(sub)
    groups = [ColumnGroup(i, sub[i], gr[i], gp[i], crp[i], cr[i]) for i in range(n)]

    # Header sentence (may wrap) = all words between the top of the page and the "Name/Sub" line.
    name_line_top = min((w["top"] for w in words if w["text"] in ("Name", "Sub") and w["top"] < y), default=y)
    head_words = [w for w in words if w["top"] < name_line_top - 1]
    head_text = " ".join(w["text"] for ln in _lines(head_words) for w in ln)
    program, semester, department, branch_name, session = "", None, "", "", ""
    m = HEADER_RE.search(head_text)
    if m:
        program = m.group("program").strip()
        semester = int(m.group("sem"))
        rest = " ".join(m.group("rest").split())
        # "<DEPT> - <BRANCH>"; department names never contain " - " but branch names might.
        department, _, branch_name = rest.partition(" - ")
        session = _norm_session(m.group("session"))

    # Footer: legend line ("* - Essential Re-Register ...") / "END OF RESULTS" / "Contd...".
    below = [w for w in words if w["top"] > y + 9]
    footer_top = page_height
    for ln in _lines(below):
        txt = " ".join(w["text"] for w in ln)
        if re.search(r"Essential\s+Re-?Register|END OF RESULTS|^Contd|Controller of Exam", txt, re.I):
            footer_top = min(footer_top, ln[0]["top"])
    header_bottom = max((w["bottom"] for w in words if w["text"] == "Cr" and 1 < w["top"] - y < 9), default=y + 12)

    return (
        PageLayout(
            page_no=page_no,
            program=program,
            semester=semester,
            department=department.strip(),
            branch_name=branch_name.strip(),
            session=session,
            header_top=name_line_top,
            header_bottom=header_bottom,
            footer_top=footer_top,
            sl_x=sl_x,
            roll_x=roll_x,
            groups=groups,
            tot_cr_x=tot_cr_x,
            tot_crp_x=tot_crp_x,
            sgpa_x=sgpa_x,
            cs_x=cs_x,
        ),
        "",
    )


# --------------------------------------------------------------------------------------
# Student records
# --------------------------------------------------------------------------------------


def _parse_band(layout: PageLayout, roll_w: Word, band: list[Word]) -> RawStudent:
    """Turn the words of one student's vertical band into a RawStudent."""
    rt = roll_w["top"]
    st = RawStudent(
        page_no=layout.page_no,
        roll_no=roll_w["text"],
        sl=None,
        name="",
        semester=layout.semester,
        program=layout.program,
        department=layout.department,
        branch_name=layout.branch_name,
        session=layout.session,
    )
    subjects: dict[int, RawSubject] = {}

    def subj(i: int) -> RawSubject:
        return subjects.setdefault(i, RawSubject(index=i))

    def put(obj: Any, attr: str, value: str, what: str) -> None:
        if getattr(obj, attr) is not None:
            st.issues.append(f"duplicate {what}: {getattr(obj, attr)!r} / {value!r}")
            return
        setattr(obj, attr, value)

    # Roll-line columns: per-subject GR/GP/CRP + totals.
    roll_cols: list[tuple[float, tuple[str, int]]] = []
    for g in layout.groups:
        roll_cols += [(g.gr_x, ("gr", g.index)), (g.gp_x, ("gp", g.index)), (g.crp_x, ("crp", g.index))]
    roll_cols += [
        (layout.tot_cr_x, ("tot_cr", -1)),
        (layout.tot_crp_x, ("tot_crp", -1)),
        (layout.sgpa_x, ("sgpa", -1)),
        (layout.cs_x, ("cs", -1)),
    ]
    sub_cols = [(g.sub_x, g.index) for g in layout.groups]
    cr_cols = [(g.cr_x, g.index) for g in layout.groups]
    first_sub_left = layout.groups[0].sub_x - MAX_CODE_DIST if layout.groups else layout.totals_left

    name_words: list[Word] = []
    for w in band:
        if w is roll_w:
            continue
        t, x, dy = w["text"], _cx(w), w["top"] - rt
        if abs(dy) <= ROLL_LINE_TOL:
            # ---- roll line ----
            if x < layout.roll_x and NUM_RE.match(t) and abs(x - layout.sl_x) < 15:
                st.sl = t
                continue
            if x < first_sub_left:
                # Text left of the subject area on the roll line: a wrapped name fragment.
                name_words.append(w)
                continue
            dist, (kind, idx) = _nearest(x, roll_cols)
            if dist > MAX_COL_DIST:
                st.issues.append(f"unassigned roll-line word {t!r} at x={x:.0f}")
                continue
            if kind in ("gr", "gp", "crp"):
                attr = "grade" if kind == "gr" else kind
                put(subj(idx), attr, t, f"{kind} in column {idx}")
            else:
                put(st, kind, t, kind)
        elif dy < 0:
            # ---- name line(s): name + subject codes ----
            if CODE_RE.match(t) and x >= first_sub_left:
                dist, idx = _nearest(x, sub_cols)
                if dist <= MAX_CODE_DIST:
                    put(subj(idx), "code", t, f"code in column {idx}")
                    continue
                st.issues.append(f"unassigned code-like word {t!r} at x={x:.0f}")
                continue
            name_words.append(w)
        else:
            # ---- father line(s): father's name (ignored) + per-subject credits ----
            if NUM_RE.match(t) and x >= first_sub_left:
                dist, idx = _nearest(x, cr_cols)
                if dist <= MAX_CR_DIST:
                    put(subj(idx), "cr", t, f"Cr in column {idx}")
                    continue
                st.issues.append(f"unassigned number {t!r} below roll line at x={x:.0f}")
            # Non-numeric words below the roll line are the father's name — not stored.

    st.name = " ".join(w["text"] for ln in _lines(name_words) for w in ln).strip()
    st.subjects = [subjects[i] for i in sorted(subjects)]
    return st


def parse_page(words: list[Word], page_no: int, page_height: float) -> tuple[list[RawStudent], str]:
    """Parse one page. Returns (students, skip_reason) — skip_reason is "" when the page parsed."""
    layout, reason = find_layout(words, page_no, page_height)
    if layout is None:
        return [], reason
    body = [w for w in words if layout.header_bottom < w["top"] < layout.footer_top - 0.5]
    rolls = sorted(
        (w for w in body if ROLL_RE.match(w["text"]) and abs(_cx(w) - layout.roll_x) < 40),
        key=lambda w: w["top"],
    )
    if not rolls:
        return [], "no roll numbers"
    students: list[RawStudent] = []
    for k, rw in enumerate(rolls):
        lo = layout.header_bottom if k == 0 else (rolls[k - 1]["top"] + rw["top"]) / 2
        hi = layout.footer_top if k == len(rolls) - 1 else (rw["top"] + rolls[k + 1]["top"]) / 2
        band = [w for w in body if lo <= w["top"] < hi]
        students.append(_parse_band(layout, rw, band))
    return students, ""


def iter_page_words(path: Path) -> Iterator[tuple[int, list[Word], float]]:
    """Yield (page_no, words, page_height) for every page using pdfplumber."""
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            words = page.extract_words(keep_blank_chars=False, use_text_flow=False, x_tolerance=2.5)
            yield i, words, float(page.height)
            page.flush_cache()


def parse_gazette(path: Path) -> GazetteParse:
    """Parse every page of a gazette PDF into RawStudent rows (geometry only, no validation)."""
    students: list[RawStudent] = []
    skipped: list[tuple[int, str]] = []
    chars = 0
    pages = 0
    for page_no, words, height in iter_page_words(path):
        pages += 1
        chars += sum(len(w["text"]) for w in words)
        rows, reason = parse_page(words, page_no, height)
        if reason:
            skipped.append((page_no, reason))
        students.extend(rows)
    logger.info("%s: %d pages, %d student rows, %d pages skipped", Path(path).name, pages, len(students), len(skipped))
    return GazetteParse(students=students, pages=pages, skipped_pages=skipped, text_chars=chars)
