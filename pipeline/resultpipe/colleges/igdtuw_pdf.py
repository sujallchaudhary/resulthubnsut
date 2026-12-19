"""
Layout parser for IGDTUW "Consolidated Statement of Result" PDFs (private helper of the adapter).

Every page carries a header block followed by one table::

    Consolidated Statement of Result
    Programme : B.TECH CSE*                      Examination : December 2025
    Semester : 5                                 Date of Declaration : 29-01-2026
    Sr.No. Enrollment No  Name              SGPA  BIT 301  BAS 301  BCS 303 ...
    1      00101012023    AABHA BHANDARI    7.59    B+       B        B+    ...

Regular results fill every cell; reappear / supplementary documents only fill the subjects a
student re-sat, leaving other cells blank, and bundle several (programme, semester) sections in
one file (each section starts on a new page with its own header). Grades therefore cannot be
read positionally from the text — every grade token is assigned to the subject column whose
header is horizontally closest (pdfplumber word x-coordinates), inside the vertical band of the
student's row (anchored on the 11-digit enrollment number). Names may be multi-word, mixed case,
or wrap to a second line; they are collected from the Name column inside the same band.

This module knows nothing about B.Tech filtering, batches or the DB — see igdtuw.parse().
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import pdfplumber

logger = logging.getLogger(__name__)

ENROLL_RE = re.compile(r"^\d{11}$")
_LINE_TOL = 3.0  # words whose `top` differ by less than this are on the same text line
_CODE_JOIN_GAP = 6.0  # "BAS" + "109" are ~2pt apart; neighbouring columns are ≥10pt apart
_FOOTER_RE = re.compile(r"^Page$", re.I)


@dataclass
class Column:
    code: str  # whitespace-collapsed subject code exactly as printed ("BAS 109", "BAS102")
    x0: float
    x1: float

    @property
    def center(self) -> float:
        return (self.x0 + self.x1) / 2


@dataclass
class Row:
    sr_no: Optional[str]
    roll_no: str
    name: str
    sgpa_raw: Optional[str]
    grades: dict[str, str]  # subject code -> raw grade text (only non-blank cells)
    page: int  # 1-based
    unassigned: list[str] = field(default_factory=list)  # tokens no column could claim


@dataclass
class Section:
    """One (programme, semester) table; may span several pages."""

    programme: str
    examination: Optional[str]
    semester: Optional[int]
    declared: Optional[str]
    columns: list[Column]
    rows: list[Row] = field(default_factory=list)
    pages: list[int] = field(default_factory=list)

    @property
    def subject_codes(self) -> list[str]:
        return [c.code for c in self.columns]


def _lines(words: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group words into text lines by `top`, each line sorted left→right."""
    out: list[list[dict[str, Any]]] = []
    for w in sorted(words, key=lambda w: (w["top"], w["x0"])):
        if out and abs(out[-1][0]["top"] - w["top"]) < _LINE_TOL:
            out[-1].append(w)
        else:
            out.append([w])
    return [sorted(line, key=lambda w: w["x0"]) for line in out]


def _text(words: list[dict[str, Any]]) -> str:
    return " ".join(w["text"] for w in words).strip()


def _after_colon(line: list[dict[str, Any]], label: str, stop: Optional[str] = None) -> Optional[str]:
    """Value following '<label> :' on a line, up to the word `stop` (exclusive)."""
    txt = _text(line)
    pat = rf"{label}\s*:\s*(.*?)" + (rf"\s+{stop}\b" if stop else r"\s*$")
    m = re.search(pat, txt, re.I)
    return m.group(1).strip() if m else None


def _subject_columns(header: list[dict[str, Any]], sgpa_word: dict[str, Any]) -> list[Column]:
    """Join header words right of SGPA into subject codes ("BAS" "109" → "BAS 109")."""
    cols: list[Column] = []
    for w in header:
        if w["x0"] <= sgpa_word["x1"]:
            continue
        if cols and w["x0"] - cols[-1].x1 < _CODE_JOIN_GAP:
            cols[-1].code = f"{cols[-1].code} {w['text']}"
            cols[-1].x1 = w["x1"]
        else:
            cols.append(Column(code=w["text"], x0=w["x0"], x1=w["x1"]))
    for c in cols:
        c.code = re.sub(r"\s+", " ", c.code).strip()
    return cols


@dataclass
class _PageLayout:
    programme: Optional[str]
    examination: Optional[str]
    semester: Optional[int]
    declared: Optional[str]
    header_bottom: float
    enroll_x0: float
    name_x0: float
    sgpa_word: dict[str, Any]
    columns: list[Column]


def _page_layout(lines: list[list[dict[str, Any]]]) -> Optional[_PageLayout]:
    programme = examination = declared = None
    semester: Optional[int] = None
    for line in lines:
        first = line[0]["text"]
        if first.startswith("Programme"):
            programme = _after_colon(line, "Programme", "Examination")
            examination = _after_colon(line, "Examination")
        elif first.startswith("Semester"):
            sem = _after_colon(line, "Semester", "Date")
            if sem and sem.isdigit():
                semester = int(sem)
            declared = _after_colon(line, "Declaration")
        elif first.startswith("Sr"):
            sgpa = next((w for w in line if w["text"].upper() == "SGPA"), None)
            enroll = next((w for w in line if w["text"].lower().startswith("enrol")), None)
            name = next((w for w in line if w["text"].lower() == "name"), None)
            if sgpa is None or enroll is None or name is None:
                continue
            return _PageLayout(
                programme=programme,
                examination=examination,
                semester=semester,
                declared=declared,
                header_bottom=max(w["bottom"] for w in line),
                enroll_x0=enroll["x0"],
                name_x0=name["x0"],
                sgpa_word=sgpa,
                columns=_subject_columns(line, sgpa),
            )
    return None


def _parse_rows(
    words: list[dict[str, Any]], layout: _PageLayout, page_no: int, warnings: list[str]
) -> list[Row]:
    body = [w for w in words if w["top"] > layout.header_bottom + 1]
    # Footer ("Page 3 of 20") ends the table.
    footer_top = min((w["top"] for w in body if _FOOTER_RE.match(w["text"])), default=float("inf"))
    body = [w for w in body if w["top"] < footer_top - 1]

    anchors = sorted(
        (w for w in body if ENROLL_RE.match(w["text"]) and abs(w["x0"] - layout.enroll_x0) < 25),
        key=lambda w: w["top"],
    )
    if not anchors:
        return []

    cols = layout.columns
    sgpa_center = (layout.sgpa_word["x0"] + layout.sgpa_word["x1"]) / 2
    # Anything right of this x belongs to the subject area.
    grade_area_x = (sgpa_center + cols[0].center) / 2 if cols else float("inf")
    spacing = min((b.center - a.center for a, b in zip(cols, cols[1:])), default=60.0)
    max_dist = max(spacing * 0.6, 12.0)

    rows: list[Row] = []
    for i, anchor in enumerate(anchors):
        top = anchor["top"] - 6
        bottom = anchors[i + 1]["top"] - 6 if i + 1 < len(anchors) else footer_top
        band = [w for w in body if top <= w["top"] < bottom and w is not anchor]
        sr = [w for w in band if w["x1"] <= layout.enroll_x0 + 1]
        name_words = [w for w in band if w["x0"] >= layout.name_x0 - 3 and w["x1"] <= layout.sgpa_word["x0"] - 1]
        sgpa_words = [
            w for w in band if w["x1"] > layout.sgpa_word["x0"] - 1 and (w["x0"] + w["x1"]) / 2 < grade_area_x
        ]
        grade_words = [w for w in band if (w["x0"] + w["x1"]) / 2 >= grade_area_x]

        grades: dict[str, list[str]] = {}
        unassigned: list[str] = []
        for w in sorted(grade_words, key=lambda w: (w["top"], w["x0"])):
            cx = (w["x0"] + w["x1"]) / 2
            col = min(cols, key=lambda c: abs(c.center - cx))
            if abs(col.center - cx) > max_dist:
                unassigned.append(w["text"])
                continue
            grades.setdefault(col.code, []).append(w["text"])
        if unassigned:
            warnings.append(f"page {page_no}: {anchor['text']}: tokens outside any subject column: {unassigned}")

        name_lines = _lines(name_words)
        rows.append(
            Row(
                sr_no=_text(sr) or None,
                roll_no=anchor["text"],
                name=" ".join(_text(line) for line in name_lines),
                sgpa_raw=_text(sgpa_words) or None,
                grades={code: " ".join(toks) for code, toks in grades.items()},
                page=page_no,
                unassigned=unassigned,
            )
        )
    return rows


def parse_pdf(path: Path | str) -> tuple[list[Section], list[str]]:
    """
    Parse every table in the PDF. Returns (sections, warnings). Consecutive pages with the same
    (programme, examination, semester, subject columns) are merged into one Section.
    """
    sections: list[Section] = []
    warnings: list[str] = []
    with pdfplumber.open(str(path)) as pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            words = page.extract_words(keep_blank_chars=False, use_text_flow=False)
            if not words:
                warnings.append(f"page {page_no}: no text layer (scanned page?)")
                continue
            layout = _page_layout(_lines(words))
            if layout is None:
                warnings.append(f"page {page_no}: no result table header found")
                continue
            if not layout.columns:
                warnings.append(f"page {page_no}: table header has no subject columns")
                continue
            rows = _parse_rows(words, layout, page_no, warnings)
            key = (layout.programme, layout.examination, layout.semester, tuple(c.code for c in layout.columns))
            last = sections[-1] if sections else None
            if last and (last.programme, last.examination, last.semester, tuple(last.subject_codes)) == key:
                last.rows.extend(rows)
                last.pages.append(page_no)
            else:
                sections.append(
                    Section(
                        programme=layout.programme or "",
                        examination=layout.examination,
                        semester=layout.semester,
                        declared=layout.declared,
                        columns=layout.columns,
                        rows=rows,
                        pages=[page_no],
                    )
                )
    logger.debug("parsed %s: %d sections, %d rows", path, len(sections), sum(len(s.rows) for s in sections))
    return sections, warnings
