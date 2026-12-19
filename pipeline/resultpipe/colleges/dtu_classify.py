"""
Content-based classification of DTU result PDFs (private helper of colleges/dtu.py).

The owner downloads *everything* from the DTU results page into the inbox, so most files are
not B.Tech semester results: M.Tech / MBA / BBA / B.Des / IMS / Ph.D. results, B.Tech
(Continuing Education / part-time / evening), consolidated lists, convocation lists, result
notices, "result withdrawn" notices... File names are unreliable (browser renames, "(1)"
suffixes), so everything here is decided from the PDF text:

* the **header region** of the first page (text above the first table header) — DTU prints
  "Program : Bachelor of Technology", "Bachelor of Technology(Information Technology),
  II-SEMESTER", "Regular Result Notification Revised", "EXAMINATION HELD IN MAY 2024", ...
  Only the header is used for program detection because the page footer of regular B.Tech
  PDFs mentions "OIC B.tech(Eve.)".
* the **roll numbers** found on a few sample pages (B.Tech rolls have a 2-letter branch:
  ``2K22/IT/114``, ``23/ME/323``; other programmes use 3+ letters: ``24/BBA/04``, ``25/ITY/025``).

Two real layouts are known (samples from the Internet Archive, see tests/test_dtu.py):
``v2024``  "Sr.No Roll No. Name of Student SGPA TC Failed Courses" + a row of "4.00" credits
``v2023``  "Sr.No Name Roll No. <codes> TC SGPA Papers Failed" + a "Credits 2 4 4" row
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Bump when classification logic changes so cached results in the inbox index are recomputed.
CLASSIFIER_VERSION = 6

# B.Tech roll numbers: 2K22/IT/114 (≤2022 batches), 23/ME/323 (2023+). Other programmes share the
# shape with a longer branch part (24/BBA/04, 25/ITY/025, 2K22/MBA/..); we match them all and
# decide by branch length.
# 2026 PDFs also print first-year *section* rolls such as 25/A12/024 (same student is 25/EC/102 in
# the DB) — matched here so their row is anchored, but parse() cannot map them and skips them.
ROLL_RE = re.compile(r"^(?P<yr>2K\d{2}|\d{2})/(?P<br>[A-Z][A-Z0-9]{1,5})/(?P<num>[A-Z]?\d{1,4}[A-Z]?)$")
# DTU branch codes for B.Tech (prod DB vocabulary + older ones that still appear in archives).
BTECH_BRANCHES = {
    "AE", "BT", "CE", "CH", "CO", "CS", "CY", "DA", "EC", "EE", "EL", "EN", "EP", "IT", "MC", "ME",
    "PE", "PS", "SE", "VL",
}
# Branch codes the production DTU `students` collection actually uses (distinct branch_code,
# checked read-only 2026-12-19). Header names and file-name hints only ever map to these.
PROD_BRANCHES = {
    "AE", "BT", "CE", "CH", "CO", "CS", "CY", "DA", "EC", "EE", "EN", "EP", "IT", "MC", "ME", "PE", "SE", "VL",
}
# First-year *section* part of a roll (25/A12/024, 25/B19/007): one letter + two digits. Only B.Tech
# first years carry these (dtu.py maps them to branch rolls), so they count as B.Tech rolls.
SECTION_BRANCH_RE = re.compile(r"^[A-Z]\d{2}$")

# Header branch names → DB branch codes. Matched against the branch part of the programme line
# ("Bachelor of Technology(Bio-Technology), II-SEMESTER") after normalisation (upper case, "&" → AND,
# hyphens → spaces). Order matters: most specific first ("Information Technology (Cyber Security)"
# is CY, "Mechanical Engineering With Specialization in Automotive Engineering" is AE, ...).
BRANCH_NAMES: list[tuple[str, str]] = [
    ("AUTOMOTIVE", "AE"), ("VLSI", "VL"), ("CYBER", "CY"), ("DATA SCIENCE", "DA"), ("DATA ANALYTICS", "DA"),
    ("SOFTWARE", "SE"), ("MATHEMATICS AND COMPUTING", "MC"), ("INFORMATION TECHNOLOGY", "IT"),
    ("COMPUTER SCIENCE", "CS"), ("COMPUTER ENGINEERING", "CO"), ("ELECTRONICS AND COMMUNICATION", "EC"),
    ("ELECTRICAL", "EE"), ("ENVIRONMENTAL", "EN"), ("ENGINEERING PHYSICS", "EP"), ("PRODUCTION", "PE"),
    ("CHEMICAL", "CH"), ("CIVIL", "CE"), ("BIO TECHNOLOGY", "BT"), ("BIOTECHNOLOGY", "BT"), ("BIO", "BT"),
    ("MECHANICAL", "ME"),
]

ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10}
_ROMAN_ALT = "VIII|VII|VI|IV|IX|III|II|I|V|X"

# Semester patterns, most specific first. Applied to upper-cased, whitespace-collapsed header text.
_SEM_PATTERNS = [
    re.compile(rf"\b({_ROMAN_ALT})\s*-\s*SEM(?:ESTER)?\b"),  # "II-SEMESTER"
    re.compile(rf"\bSEM(?:ESTER)?\s*[:.\-]?\s*({_ROMAN_ALT}|\d{{1,2}})\b(?!\s*/)"),  # "Sem : IV", "SEMESTER 3"
    re.compile(r"\b(\d{1,2})\s*(?:ST|ND|RD|TH)\s+SEM(?:ESTER)?\b"),  # "5th Sem"
    re.compile(rf"\b({_ROMAN_ALT})\s+SEM(?:ESTER)?\b"),  # "VI SEMESTER"
]

# Program detection (header text, upper-cased). Exclusions are checked before the B.Tech match.
_NON_BTECH_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("btech-continuing-education", re.compile(r"CONT(?:INUING|\.)?\s*\.?\s*EDU|PART\s*-?\s*TIME|EVENING|\(EVE\b|\bBTPT\b")),
    ("mtech", re.compile(r"MASTER\s+OF\s+TECHNOLOGY|\bM\.?\s?TECH\b")),
    ("mba", re.compile(r"MASTER\s+OF\s+BUSINESS|\bE?MBA\b|\bDMBA\b|\bUEMBA\b")),
    ("bba", re.compile(r"BACHELOR\s+OF\s+BUSINESS|\bBBA\b")),
    ("mdes", re.compile(r"MASTER\s+OF\s+DESIGN|\bM\.?\s?DES\b")),
    ("bdes", re.compile(r"BACHELOR\s+OF\s+DESIGN|\bB\.?\s?DES\b")),
    ("msc", re.compile(r"MASTER\s+OF\s+SCIENCE|\bM\.?\s?SC\b|INTEGRATED")),
    ("ma", re.compile(r"MASTER\s+OF\s+ARTS|\bM\.?A\.?\s*\(ECO")),
    ("ba", re.compile(r"BACHELOR\s+OF\s+ARTS|\bB\.?A\.?\s*\(HON")),
    ("phd", re.compile(r"\bPH\.?\s?D\b|DOCTOR\s+OF\s+PHILOSOPHY")),
]
_BTECH_RE = re.compile(r"BACHELOR\s+OF\s+TECHNOLOGY|\bB\.?\s?TECH\b")
# A subject-legend line ("AM102 : Mathematics-II  MBA-104 : BUSINESS RESEARCH METHODS ..."). Programme,
# kind and semester are read only from the page header *above* the first legend line: course titles
# say things like "LINEAR INTEGRATED CIRCUITS", "Summer Training" and open electives carry codes
# such as MBA-104, none of which describe the document.
_COURSE_LEGEND_RE = re.compile(r"(?:^|\s)[A-Z]{2,7}-?\d{1,3}[A-Za-z]{0,2}\s*:(?:\s|$)")
_COURSE_CODE_TOKEN_RE = re.compile(r"\b[A-Z]{2,8}-?\d{2,3}[A-Za-z]{0,2}\b")
# The programme line itself: "Bachelor of Technology(…), V-SEMESTER", "Program : Bachelor of Technology",
# "Master of Business Administration, II-SEMESTER", "B.Tech.(Cont. Education) CE IV Sem".
_PROGRAMME_LINE_RE = re.compile(
    r"BACHELOR\s+OF|MASTER\s+OF|DOCTOR\s+OF|\bPROGRAM(?:ME)?\s*:|\bB\.?\s?TECH|\bM\.?\s?TECH|\bE?MBA\b|\bBBA\b"
    r"|\bPH\.?\s?D\b|\bB\.?\s?DES\b|\bM\.?\s?DES\b|\bM\.?\s?SC\b|INTEGRATED"
)

# Documents that are not per-semester result tables even when they are about B.Tech.
_NOT_RESULT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("consolidated result (CGPA statement), not a semester result", re.compile(r"CONSOLIDATED")),
    ("convocation / provisional degree list", re.compile(r"CONVOCATION|PROVISIONAL\s+(?:DEGREE|LIST)")),
    ("result-withdrawn notice — check it manually", re.compile(r"RESULT\s+(?:IS\s+|ARE\s+|HAS\s+BEEN\s+)?WITHDRAWN")),
]
# Grade-legend fragments printed in the header of every page ("RW : Result Withdrawn", ...).
_LEGEND_RE = re.compile(r"\b[A-Z]{1,3}\s*:\s*(?:RESULT\s+(?:LATER|WITHDRAWN)|DETAINED|ABSENT|TOTAL\s+CREDITS)")

# Kind keywords (header text). Order matters: "Revised" re-issues of re-appear results are revised.
_KIND_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("revised", re.compile(r"\bREVISED\b|\bRECTIFIED\b|CORRIGENDUM|\bAMENDED\b|\bERRATUM\b")),
    ("supplementary", re.compile(r"SUPPLEMENTARY|\bSUMMER\b")),
    ("reappear", re.compile(r"RE-?\s?APPEAR|RE-?\s?REGIST|\bBACK\s+PAPER|MAKE\s*-?\s*UP|RE-?\s?EXAM|SPECIAL\s+EXAM")),
    ("lateral", re.compile(r"LATERAL")),
]
# File-name fallback for kind (only used when the content has no kind keyword; recorded in meta).
_FILENAME_KIND = [
    ("revised", re.compile(r"(?:^|[_\-\s])REVI?(?:SED)?(?:[_\-\s]|$)", re.I)),
    ("supplementary", re.compile(r"(?:^|[_\-\s])(?:SUM\d*|SUMMER\w*|SUP\w*)(?:[_\-\s]|$)", re.I)),
    ("reappear", re.compile(r"(?:^|[_\-\s])(?:RE|REREG|MAKE_?UP|BACK)(?:[_\-\s]|$)", re.I)),
]

_SESSION_RE = re.compile(
    r"HELD\s+IN\s*(?:THE\s+MONTH\s+OF\s*)?"
    r"(?P<mon>(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?(?:\s*[-/&,]\s*(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?)*)"
    r"\s*[,\-]?\s*(?P<yr>20\d{2})"
)
_DATE = r"(\d{1,2}[-/. ](?:\d{1,2}|[A-Z]{3,9})[-/. ]\d{4})"  # 23-09-2024, 09/08/2023, 17-Aug-2026
_DECL_DATE_RE = re.compile(r"DECLARATION\s+DATE\s*:?\s*" + _DATE)
_FOOTER_DATE_RE = re.compile(r"\bDATE\s*:\s*" + _DATE)
_NOTIF_RE = re.compile(r"NOTIFICATION\s+NO\.?\s*:?\s*(\d{2,6})")

# Lines below this marker are page footer (signatures, disclaimers) on DTU result pages.
FOOTER_MARKERS = re.compile(
    r"^(?:OIC|ANY\s+DISCREPANCY|NOTE\s*:|DIGITALLY\s+SIGNED|VALID\s+ONLY|CONTROLLER\s+OF|THE\s+PRESCRIBED)", re.I
)


@dataclass
class DtuDocInfo:
    """What we could tell about a file from its content. JSON-serialisable via to_dict()."""

    is_pdf: bool = True
    readable: bool = True
    has_text: bool = True
    looks_scanned: bool = False  # no text but images / heavy vector outlines → worth OCR
    pages: int = 0
    program: str = "unknown"  # "btech" | "mtech" | "mba" | ... | "unknown"
    kind: str = "unknown"  # regular | revised | reappear | supplementary | lateral | unknown
    kind_from: str = ""  # "content" | "filename" | "default"
    semester: Optional[int] = None
    semesters: list[int] = field(default_factory=list)
    branches: dict[str, int] = field(default_factory=dict)  # roll branch part → count (sampled pages)
    batches: dict[str, int] = field(default_factory=dict)  # admission year → count (sampled pages)
    rolls_sampled: int = 0
    layout: Optional[str] = None  # "v2024" | "v2023" | "generic" | "summer" | None
    header_branch: Optional[str] = None  # from the programme line(s) of the sampled pages (one branch only)
    filename_branch: Optional[str] = None  # the single branch code in the file name, if any
    branch_note: Optional[str] = None  # header / file name / roll branch disagreement, for humans
    exam_session: Optional[str] = None
    declaration_date: Optional[str] = None  # ISO date
    notification_no: Optional[str] = None
    header: str = ""  # first-page header text (trimmed), for humans
    fingerprint: str = ""  # hash of sampled page text — detects re-downloads with different bytes
    ignored_reason: Optional[str] = None  # set → not a B.Tech semester result we ingest
    transient_error: Optional[str] = None  # set → could not classify now (e.g. OCR unavailable); retry later
    version: int = CLASSIFIER_VERSION

    @property
    def is_btech_result(self) -> bool:
        return self.ignored_reason is None and self.transient_error is None and self.program == "btech"

    @property
    def branch_hint(self) -> Optional[str]:
        """The document's branch: programme line, then file name, then a single B.Tech roll branch."""
        if self.header_branch:
            return self.header_branch
        if self.filename_branch:
            return self.filename_branch
        btech = {b: n for b, n in self.branches.items() if b in BTECH_BRANCHES}
        return next(iter(btech)) if len(btech) == 1 else None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "DtuDocInfo":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


# ------------------------------------------------------------------------------------------
# small text helpers (shared with dtu_layout)
# ------------------------------------------------------------------------------------------


def norm_text(s: str) -> str:
    """Upper-case and collapse whitespace."""
    return re.sub(r"\s+", " ", s or "").strip().upper()


def roman_or_int(tok: str) -> Optional[int]:
    tok = tok.strip().upper()
    if tok.isdigit():
        n = int(tok)
        return n if 1 <= n <= 10 else None
    return ROMAN.get(tok)


def find_semesters(text: str) -> list[int]:
    """All semester numbers mentioned in a header text, in order of first appearance."""
    t = norm_text(text)
    found: list[int] = []
    for pat in _SEM_PATTERNS:
        for m in pat.finditer(t):
            n = roman_or_int(m.group(1))
            if n and n not in found:
                found.append(n)
        if found:  # stop at the most specific pattern that matched
            break
    return found


def parse_roll(tok: str) -> Optional[tuple[str, str, str]]:
    """'2K22/IT/114' → ('2022', 'IT', '114'); '23/ME/323' → ('2023', 'ME', '323'); else None."""
    m = ROLL_RE.match(tok.strip().upper())
    if not m:
        return None
    yr = m.group("yr")
    year = "20" + (yr[2:] if yr.startswith("2K") else yr)
    return year, m.group("br"), m.group("num")


def pre_legend_text(header: str) -> str:
    """Header lines above the first subject-legend line (the page title block)."""
    out: list[str] = []
    for ln in (header or "").splitlines():
        if _COURSE_LEGEND_RE.search(ln.upper()):
            break
        out.append(ln)
    return "\n".join(out)


def programme_text(header: str, fallback: bool = True) -> str:
    """The programme line(s) of a header ("Bachelor of Technology(…), II-SEMESTER"); falls back to
    the title block above the subject legend when no line names a programme (or "" without
    `fallback`)."""
    top = pre_legend_text(header)
    # a subject-code row ("HU302a MBA-104 MBASC220 … Failed") is never the programme line
    lines = [ln for ln in top.splitlines()
             if _PROGRAMME_LINE_RE.search(norm_text(ln)) and not _COURSE_CODE_TOKEN_RE.search(ln)]
    return "\n".join(lines) if lines else (top if fallback else "")


def branch_from_name(text: str) -> Optional[str]:
    """
    DB branch code from a programme line / branch name: "Bachelor of Technology(Bio-Technology),
    II-SEMESTER" → BT, "…(Information Technology (Cyber Security))…" → CY. None if unknown.
    """
    t = norm_text(text).replace("&", " AND ")
    t = re.sub(r"BACHELOR\s+OF\s+TECHNOLOGY|\bB\.?\s?TECH\b\.?", " ", t)
    t = re.sub(r"[^A-Z0-9 ]", " ", t)  # hyphens, brackets, commas
    t = " " + re.sub(r"\s+", " ", t).strip() + " "
    for needle, code in BRANCH_NAMES:
        if f" {needle}" in t:
            return code
    return None


def branch_from_filename(filename: str) -> Optional[str]:
    """The single B.Tech branch code in a DTU file name (E26_BTECH_II_CY_1970.pdf → CY), else None
    (no code, or several as in E24_BTECH_AE_BT_CH_…_IV_1734.pdf)."""
    stem = Path(filename).stem.upper() if filename else ""
    codes = {t for t in re.split(r"[^A-Z0-9]+", stem) if t in PROD_BRANCHES}
    return next(iter(codes)) if len(codes) == 1 else None


def is_btech_roll_branch(branch: str) -> bool:
    return branch in BTECH_BRANCHES or bool(SECTION_BRANCH_RE.match(branch))


def detect_program(header: str) -> str:
    h = norm_text(header)
    for name, pat in _NON_BTECH_PATTERNS:
        if pat.search(h):
            return name
    return "btech" if _BTECH_RE.search(h) else "unknown"


def detect_kind(header: str, filename: str = "") -> tuple[str, str]:
    """(kind, source) — source is "content", "filename" or "default"."""
    h = norm_text(header)
    for kind, pat in _KIND_PATTERNS:
        if pat.search(h):
            return kind, "content"
    stem = Path(filename).stem if filename else ""
    for kind, pat in _FILENAME_KIND:
        if stem and pat.search(stem):
            return kind, "filename"
    return "regular", "default"


def detect_session(text: str) -> Optional[str]:
    m = _SESSION_RE.search(norm_text(text))
    if not m:
        return None
    mon = re.sub(r"\s*([-/&,])\s*", r"\1", m.group("mon")).replace(",", "-").rstrip(".")
    return f"{mon} {m.group('yr')}"


def _parse_date(s: str) -> Optional[str]:
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%b-%Y", "%d-%B-%Y", "%d %b %Y", "%d/%b/%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def detect_dates(text: str) -> Optional[str]:
    t = norm_text(text)
    m = _DECL_DATE_RE.search(t) or _FOOTER_DATE_RE.search(t)
    return _parse_date(m.group(1)) if m else None


def detect_notification(text: str) -> Optional[str]:
    m = _NOTIF_RE.search(norm_text(text))
    return m.group(1) if m else None


# ------------------------------------------------------------------------------------------
# page access
# ------------------------------------------------------------------------------------------


def sniff_file_type(path: Path) -> str:
    """'pdf' | 'zip' | 'html' | 'other' from magic bytes (never trust the extension)."""
    try:
        with open(path, "rb") as f:
            head = f.read(1024)
    except OSError:
        return "other"
    # zip first: a stored (uncompressed) zip of PDFs contains "%PDF-" in its first KB too
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return "zip"
    if b"%PDF-" in head:  # PDF readers accept junk before the header, so do we
        return "pdf"
    low = head.lower()
    if b"<html" in low or b"<!doctype html" in low or b"<head" in low:
        return "html"
    return "other"


def page_lines(page: Any, y_tol: float = 2.5) -> list[list[dict]]:
    """pdfplumber page → visual lines (lists of word dicts sorted by x)."""
    words = page.extract_words(x_tolerance=1.5, y_tolerance=2, keep_blank_chars=False, use_text_flow=False)
    words.sort(key=lambda w: (w["top"], w["x0"]))
    lines: list[list[dict]] = []
    for w in words:
        if lines and abs(w["top"] - lines[-1][0]["top"]) <= y_tol:
            lines[-1].append(w)
        else:
            lines.append([w])
    for ln in lines:
        ln.sort(key=lambda w: w["x0"])
    return lines


def line_text(line: list[dict]) -> str:
    return " ".join(w["text"] for w in line)


def is_table_header_line(text: str) -> bool:
    t = text.upper()
    return "SGPA" in t or ("ROLL" in t and ("NAME" in t or "SR" in t))


def is_summer_header_line(text: str) -> bool:
    """Summer-semester table header: "Sr.No Roll No. Name of Student Failed Courses" — no SGPA/TC."""
    t = text.upper()
    return "SGPA" not in t and "ROLL" in t and "NAME" in t and "FAILED" in t


def header_text_of_page(lines: list[list[dict]]) -> str:
    """Text above the first table header (or the whole page minus footer if there is no table)."""
    out: list[str] = []
    for ln in lines:
        t = line_text(ln)
        if is_table_header_line(t) or FOOTER_MARKERS.match(t):
            break
        out.append(t)
    return "\n".join(out)


def _sample_page_indexes(n: int) -> list[int]:
    idx = {0, 1, n // 2, n - 1} if n else set()
    return sorted(i for i in idx if 0 <= i < n)


# ------------------------------------------------------------------------------------------
# main entry
# ------------------------------------------------------------------------------------------


def classify_pdf(path: Path, filename: Optional[str] = None) -> DtuDocInfo:
    """Classify a (text-layer) DTU PDF from its content. Never raises for bad files."""
    import pdfplumber  # local import keeps module import cheap

    path = Path(path)
    filename = filename or path.name
    info = DtuDocInfo()
    ftype = sniff_file_type(path)
    if ftype != "pdf":
        info.is_pdf = False
        info.readable = False
        info.ignored_reason = {
            "html": "not a PDF — it is a web page (the browser probably saved the Cloudflare check or an "
            "error page). Open the result link in your browser and save the PDF again.",
            "zip": "zip archive (should have been unpacked)",
        }.get(ftype, "not a PDF file")
        return info
    try:
        with pdfplumber.open(path) as pdf:
            info.pages = len(pdf.pages)
            if not info.pages:
                info.readable, info.ignored_reason = False, "PDF has no pages"
                return info
            sampled = _sample_page_indexes(info.pages)
            texts: list[str] = []
            rolls: list[tuple[str, str, str]] = []
            first_header = ""
            sems: list[int] = []
            header_branches: list[Optional[str]] = []
            layout_votes: Counter[str] = Counter()
            n_chars = 0
            n_graphics = 0
            for i in sampled:
                page = pdf.pages[i]
                n_chars += len(page.chars)
                if len(page.chars) < 50:
                    n_graphics += len(page.images) * 1000 + len(page.curves) + len(page.rects)
                lines = page_lines(page)
                texts.append("\n".join(line_text(ln) for ln in lines))
                hdr = header_text_of_page(lines)
                if i == 0:
                    first_header = hdr
                prog_line = programme_text(hdr, fallback=False)
                for s in find_semesters(pre_legend_text(hdr)):
                    if s not in sems:
                        sems.append(s)
                if prog_line.strip() and _BTECH_RE.search(norm_text(prog_line)):
                    header_branches.append(branch_from_name(prog_line))
                for ln in lines:
                    t = line_text(ln).upper()
                    if is_summer_header_line(t):
                        layout_votes["summer"] += 1
                    elif "SGPA" in t and "ROLL" in t:
                        layout_votes["v2024" if t.find("ROLL") < t.find("NAME") else "v2023"] += 1
                    elif "SGPA" in t:
                        layout_votes["generic"] += 1
                    for w in ln:
                        r = parse_roll(w["text"])
                        if r:
                            rolls.append(r)
            # Summer sheets (and other multi-semester files) print one semester per section of
            # pages: read the title block of every page so `semesters` is complete for `dtu status`.
            if (layout_votes.get("summer") or len(sems) > 1) and info.pages > len(sampled):
                for i in range(info.pages):
                    if i in sampled:
                        continue
                    page = pdf.pages[i]
                    top = page.crop((0, 0, page.width, min(page.height, 0.36 * page.height)))
                    for s in find_semesters(pre_legend_text(header_text_of_page(page_lines(top)))):
                        if s not in sems:
                            sems.append(s)
    except Exception as e:  # noqa: BLE001 — truncated / corrupt downloads are common
        logger.info("unreadable PDF %s: %s", path, e)
        info.readable = False
        info.ignored_reason = (
            f"PDF is damaged or incomplete ({type(e).__name__}: {str(e)[:80]}). Download it again."
        )
        return info

    info.has_text = n_chars >= 50 * len(sampled)
    info.looks_scanned = not info.has_text and n_graphics >= 100
    info.header = first_header[:600]
    info.fingerprint = hashlib.sha256(
        (str(info.pages) + "\n" + "\n".join(texts)).encode("utf-8", "replace")
    ).hexdigest()
    if not info.has_text:
        if not info.looks_scanned:
            info.ignored_reason = "PDF has (almost) no text and no scanned images — nothing to read"
        return info  # scanned → caller decides about OCR; nothing else is reliable without text

    full_sample = "\n".join(texts)
    title_block = pre_legend_text(first_header)
    info.program = detect_program(programme_text(first_header))
    info.kind, info.kind_from = detect_kind(title_block, filename)
    info.semesters = sems
    info.semester = sems[0] if len(sems) == 1 else None
    info.exam_session = detect_session(first_header) or detect_session(full_sample)
    info.declaration_date = detect_dates(first_header) or detect_dates(full_sample)
    info.notification_no = detect_notification(first_header) or detect_notification(full_sample)
    info.rolls_sampled = len(rolls)
    info.branches = dict(Counter(r[1] for r in rolls).most_common())
    info.batches = dict(sorted(Counter(r[0] for r in rolls).items()))
    info.layout = layout_votes.most_common(1)[0][0] if layout_votes else None
    if info.layout == "summer" and info.kind_from != "content":
        # "Sr.No Roll No. Name of Student Failed Courses" with per-course grades and no SGPA/TC:
        # DTU's summer-semester sheet (header only says "EXAMINATION HELD IN JULY 2026").
        info.kind, info.kind_from = "supplementary", "layout"

    hb = {b for b in header_branches if b}
    info.header_branch = next(iter(hb)) if len(hb) == 1 and None not in header_branches else None
    info.filename_branch = branch_from_filename(filename)
    if hb and info.filename_branch and info.filename_branch not in hb:
        info.branch_note = f"file name says {info.filename_branch}, header says {'/'.join(sorted(hb))}"
    elif len(hb) > 1:
        info.branch_note = f"several branches in the header: {'/'.join(sorted(hb))}"

    # Programme inferred from rolls when the header does not say (or for sanity). First-year
    # section rolls (25/B19/007) are B.Tech rolls too.
    btech_rolls = sum(n for b, n in info.branches.items() if is_btech_roll_branch(b))
    if info.program == "unknown" and rolls and btech_rolls / len(rolls) >= 0.8:
        info.program = "btech"
    elif info.program == "btech" and rolls and btech_rolls / len(rolls) < 0.5:
        info.program = "unknown"  # header says B.Tech but rolls are another programme's — be safe

    # Drop the grade legend ("RW : Result Withdrawn  RL : Result Later ...") before keyword checks.
    hdr_u = _LEGEND_RE.sub(" ", norm_text(title_block))
    for reason, pat in _NOT_RESULT_PATTERNS:
        if pat.search(hdr_u):
            info.ignored_reason = reason
            return info
    if info.program != "btech":
        info.ignored_reason = (
            f"not a B.Tech result (programme: {info.program})" if info.program != "unknown"
            else "could not recognise a B.Tech result in this file"
        )
        return info
    if not rolls or info.layout is None:
        info.ignored_reason = "no result table (notice / circular?)"
        return info
    return info
