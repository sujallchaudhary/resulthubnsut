"""
Classification of IGDTUW result titles (private helper of the IGDTUW adapter).

The results list mixes every programme (B.Tech, M.Tech, Ph.D course work, MBA, MCA, B.Arch, BBA,
B.Sc, M.Plan), one-off results for individual students, and combined "Supplementary RESULT July
2026 Part 3"-style documents that bundle several programmes in one PDF. Titles are typed by hand
and are very inconsistent::

    "B.Tech CSE 5th Semester Result December 2025"
    "B.Tech_LE_CSEAI_4th sem_May 2026.pdf"
    "B. Tech - ECE_AI 2nd Sem 2026"
    "LE_B.Tech_DMAM_4th_RE_May 2026"
    "B.Tech. CSE AI 2nd, 4th, 6th and 8th Semester Re- Appear Result May 2025"
    "Results of Reappear Exam, May 2023 for B. Tech ECE/CSE/CSE-AI/MAE/DMAM/IT, 4th semester"
    "Supplementary RESULT July 2026 Part 1"           (mixed programmes -> parse filters B.Tech)
    "Supplementary Result of Tapashya"                (individual, programme unknown -> skipped)

`classify_title()` decides whether a row may contain B.Tech results and extracts semester(s),
branch(es) (DB branch_code vocabulary) and the result kind. The PDF header ("Programme : B.TECH
CSE*") is authoritative; the title is only used to decide what to download and as a hint.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Optional

# --------------------------------------------------------------------------------------------
# Branches: (DB branch_code, regex over the normalised UPPER-CASE text). Order matters: the
# compound "-AI" branches must be matched (and consumed) before the plain CSE / ECE patterns.
# --------------------------------------------------------------------------------------------
_SEP = r"[\s\-_]*"
BRANCH_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("CSE-AI", re.compile(rf"\bCSE{_SEP}AI\b")),
    ("ECE-AI", re.compile(rf"\bECE{_SEP}(?:&{_SEP})?AI\b")),
    ("AIML", re.compile(rf"\bAI{_SEP}(?:&|AND)?{_SEP}ML\b|\bAIML\b")),
    ("MC", re.compile(rf"\bM{_SEP}&{_SEP}C\b|\bMATHEMATICS\s+(?:AND|&)\s+COMPUTING\b|\bMAC\b")),
    ("DMAM", re.compile(r"\bDMAM\b")),
    ("MAE", re.compile(r"\bMAE\b")),
    ("CSE", re.compile(r"\bCSE\b")),
    ("ECE", re.compile(r"\bECE\b")),
    ("IT", re.compile(r"\bIT\b")),
]

BTECH_RE = re.compile(r"\bB\s*\.?\s*TECH\b", re.I)

# Programmes we never ingest. Checked only when the title does not name B.Tech, except for the
# patterns in _ALWAYS_EXCLUDE which win even then (e.g. "Mid-Term Result B.Tech ..." is not a
# semester result).
_NON_BTECH_RE = re.compile(
    r"\bM\s*\.?\s*TECH\b|\bPH\s*\.?\s*D\b|\bCOURSE\s*WORK\b|\bM\s*\.?\s*B\s*\.?\s*A\b|\bM\s*\.?\s*C\s*\.?\s*A\b"
    r"|\bB\s*\.?\s*ARCH\b|\bB\s*\.?\s*B\s*\.?\s*A\b|\bB\s*\.?\s*SC\b|\bM\s*\.?\s*SC\b|\bM\s*\.?\s*PLAN\b"
    r"|\bM\s*\.\s*ARCH\b|\bMGMT\b|\bNCC\b",  # M.Arch needs the dot: "MARCH" is a month
    re.I,
)
_ALWAYS_EXCLUDE_RE = re.compile(r"\bMID\s*-?\s*TERM\b|\bM\s*\.?\s*TECH\b|\bPH\s*\.?\s*D\b", re.I)

_REVISED_RE = re.compile(r"\bREVIS(?:ED|ION)\b", re.I)
_SUPPL_RE = re.compile(r"\bSUPPL", re.I)  # also catches the "Suppltmentary" typo
_REAPPEAR_RE = re.compile(r"\bRE\s*-?\s*APPEAR|\bRE\b", re.I)  # "RE" as its own token = reappear
_LATERAL_RE = re.compile(r"\bLE\b|\bLATERAL\b", re.I)
_RL_RE = re.compile(r"\bRL\b")  # "Result Later" case of one student
_ENROLL_RE = re.compile(r"\b\d{11}\b")
_INDIVIDUAL_RE = re.compile(r"\bMS\b\.?|\bRESULT\s+OF\s+(?!B\s*\.?\s*TECH|LE\b|LATERAL)[A-Z]", re.I)
_ORDINAL_RE = re.compile(r"\b(\d{1,2})\s*(?:ST|ND|RD|TH)\b", re.I)
_BATCH_RANGE_RE = re.compile(r"\((20\d\d)\s*-\s*(20\d\d)\)")

# Words that may make up a *generic* multi-programme title ("Reappear Result December 2025",
# "Supplementary RESULT July 2026 Part 3", "Revision of Result, December 2024 Examination").
_GENERIC_WORDS = {
    "RESULT", "RESULTS", "OF", "THE", "EXAM", "EXAMINATION", "EXAMINATIONS", "PART", "END", "TERM",
    "REVISED", "REVISION", "REAPPEAR", "RE", "APPEAR", "SUPPLEMENTARY", "ADDITIONAL", "EVEN", "ODD",
    "SEMESTER", "SEM", "AND", "DEC", "JAN", "FEB", "MAR", "APR", "JUN", "JUL", "AUG", "SEP", "SEPT",
    "OCT", "NOV", "JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST",
    "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER", "PDF",
}
# Words that may precede "B.Tech" in a cohort title ("Results of Reappear Exam, May 2023 for B.
# Tech ...", "LE_B.Tech_...", "Lateral Entry BTech ..."). Anything else before "B.Tech" is taken to
# be a student's name ("Bhavika_B.Tech_CSE_4th_May_2026.pdf", "Sakshi Raj RL BTech DMAM ...").
_PREFIX_WORDS = _GENERIC_WORDS | {"FOR", "LE", "LATERAL", "ENTRY", "REGULAR", "V", "RL", "NON", "CBCS"}


@dataclass
class TitleInfo:
    """What a result title tells us."""

    title: str
    is_btech: bool
    reason: str  # why it was accepted / rejected (for logs and tests)
    kind: str = "unknown"  # models.SourceKind
    lateral: bool = False
    semesters: list[int] = field(default_factory=list)
    branches: list[str] = field(default_factory=list)  # DB branch codes named in the title
    mixed: bool = False  # generic title: PDF may bundle several programmes; parse() filters B.Tech
    individual: bool = False  # result of one named student
    batch_range: Optional[tuple[int, int]] = None  # "(2022-2026)" when printed

    @property
    def semester(self) -> Optional[int]:
        return self.semesters[0] if len(self.semesters) == 1 else None

    @property
    def branch(self) -> Optional[str]:
        return self.branches[0] if len(self.branches) == 1 else None


def normalize_title(title: str) -> str:
    """Unescape HTML entities, drop a trailing '.pdf', turn underscores into spaces, collapse spaces."""
    t = html.unescape(title or "")
    t = re.sub(r"\.pdf\s*$", "", t.strip(), flags=re.I)
    t = t.replace("_", " ").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", t).strip()


def find_branches(text: str) -> list[str]:
    """All DB branch codes named in `text`, in order of appearance, each once."""
    t = normalize_title(text).upper()
    found: list[tuple[int, str]] = []
    for code, pat in BRANCH_PATTERNS:
        for m in pat.finditer(t):
            found.append((m.start(), code))
        # consume matches so that e.g. "CSE AI" is not also counted as CSE
        t = pat.sub(lambda m: " " * len(m.group(0)), t)
    out: list[str] = []
    for _, code in sorted(found):
        if code not in out:
            out.append(code)
    return out


def branch_from_programme(programme: str) -> Optional[str]:
    """Branch code from a PDF 'Programme : B.TECH CSE-AI*' value (None if not exactly one)."""
    found = find_branches(programme.replace("*", " "))
    return found[0] if len(found) == 1 else None


def is_btech_programme(programme: str) -> bool:
    return bool(BTECH_RE.search(programme or ""))


def find_semesters(text: str) -> list[int]:
    t = _BATCH_RANGE_RE.sub(" ", normalize_title(text))
    sems: list[int] = []
    for m in _ORDINAL_RE.finditer(t):
        n = int(m.group(1))
        if 1 <= n <= 8 and n not in sems:
            sems.append(n)
    return sems


def _kind(t: str, lateral: bool, individual: bool) -> str:
    if _REVISED_RE.search(t):
        return "revised"
    if _SUPPL_RE.search(t):
        return "supplementary"
    if _REAPPEAR_RE.search(t):
        return "reappear"
    if individual or _RL_RE.search(t):
        # A one-student result (withheld/"RL" case declared later): merge only that student's rows.
        return "revised"
    return "lateral" if lateral else "regular"


def _is_generic(t: str) -> bool:
    """True if the title consists only of result/kind/month/year words (no programme, no name)."""
    words = re.findall(r"[A-Z]+|\d+", t.upper())
    rest = [w for w in words if w not in _GENERIC_WORDS and not w.isdigit()]
    return bool(words) and not rest and bool(_REVISED_RE.search(t) or _SUPPL_RE.search(t) or _REAPPEAR_RE.search(t))


def _named_prefix(t: str) -> bool:
    """True if words other than result/kind/date words precede 'B.Tech' (i.e. a student's name)."""
    m = BTECH_RE.search(t)
    if not m:
        return False
    words = re.findall(r"[A-Z]+", t[: m.start()].upper())
    return any(w not in _PREFIX_WORDS for w in words)


def classify_title(title: str) -> TitleInfo:
    """Classify one result title. See module docstring."""
    t = normalize_title(title)
    lateral = bool(_LATERAL_RE.search(t))
    individual = bool(_ENROLL_RE.search(t) or _INDIVIDUAL_RE.search(t) or _named_prefix(t))
    br = _BATCH_RANGE_RE.search(t)
    info = TitleInfo(
        title=title,
        is_btech=False,
        reason="",
        lateral=lateral,
        semesters=find_semesters(t),
        branches=find_branches(t),
        individual=individual,
        batch_range=(int(br.group(1)), int(br.group(2))) if br else None,
    )

    if _ALWAYS_EXCLUDE_RE.search(t):
        info.reason = "excluded programme / mid-term"
        return info

    if BTECH_RE.search(t):
        info.is_btech = True
        info.mixed = bool(_NON_BTECH_RE.search(t))  # e.g. "Reappear Result of B.Tech/BBA/B.Arch ..."
        info.kind = _kind(t, lateral, individual)
        info.reason = "b.tech title" + (" (individual student)" if individual else "")
        return info

    if _NON_BTECH_RE.search(t):
        info.reason = "non-B.Tech programme"
        return info

    if _is_generic(t):
        # Combined document (e.g. "Supplementary RESULT July 2026 Part 2"): contains B.Tech sections
        # next to B.Arch/MBA/...; parse() keeps only "Programme : B.TECH" sections.
        info.is_btech = True
        info.mixed = True
        info.kind = _kind(t, lateral, False)
        info.reason = "generic multi-programme result"
        return info

    # Mentions a branch (e.g. "Result of BTech AI & ML" typo'd without B.Tech) but no programme?
    # Titles like "LE CSE 3rd Semester Result" would land here; be strict: branch + semester.
    if info.branches and info.semesters and not individual:
        info.is_btech = True
        info.kind = _kind(t, lateral, False)
        info.reason = "branch + semester without programme name"
        return info

    info.reason = "individual or unrecognised non-B.Tech title" if individual else "unrecognised title"
    return info
