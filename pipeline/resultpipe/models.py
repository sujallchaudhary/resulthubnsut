"""
Shared data contracts for the result pipeline.

Every college adapter produces these objects; every downstream stage (credit inference,
validation, staging, promotion) consumes them. Do not add college-specific fields here —
put them in `extra` / `meta` instead.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Literal, Optional

College = Literal["nsut", "dtu", "igdtuw"]

# What kind of result document a source is. Drives how promotion merges it:
#   regular       – first declaration of a semester's result (full cohort)
#   lateral       – regular result for lateral-entry students (merged like regular)
#   revised       – corrected re-issue; overrides matching (roll, subject, sem) rows
#   reappear      – reappear / re-exam / makeup; overrides matching rows (usually only F/FD rows)
#   supplementary – supplementary exam; same merge policy as reappear
SourceKind = Literal["regular", "lateral", "revised", "reappear", "supplementary", "unknown"]

CreditsSource = Literal["printed", "inferred", "catalog"]


@dataclass
class SourceItem:
    """Something discovered on a portal (or dropped in the DTU inbox) that may contain results."""

    college: College
    source_id: str  # stable, unique per college: nsut → drive file id, igdtuw → se_id, dtu → sha256 of file
    title: str
    url: Optional[str] = None
    published_at: Optional[datetime] = None
    kind: SourceKind = "unknown"
    program: str = "btech"  # only "btech" is ingested; adapters must skip everything else
    semester: Optional[int] = None
    branch_hint: Optional[str] = None  # adapter's best guess, already mapped to DB branch_code if possible
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SubjectResult:
    subject_code: str  # as printed, whitespace-collapsed (IGDTUW codes contain a space: "BCS 301")
    grade: str  # normalized: stripped + uppercased, "0" → "O"
    grade_points: Optional[float] = None  # 0–10, from grades.grade_points() or printed GP
    credits: Optional[float] = None
    credits_source: Optional[CreditsSource] = None
    extra: dict[str, Any] = field(default_factory=dict)  # e.g. printed CRP, fail marker "*"


@dataclass
class StudentSemesterResult:
    roll_no: str  # exactly as stored in the DB `students.rollNo` / `scores.roll_no`
    name: str
    branch_code: str  # DB branch_code vocabulary for that college (see grades.py / adapters)
    year_of_study: str  # admission batch, e.g. "2024" — matches students.year_of_study
    semester: int
    sgpa: Optional[float] = None  # as printed
    credits_registered: Optional[float] = None  # TOT CR (NSUT prints it; others inferred)
    credits_secured: Optional[float] = None  # CS
    total_credit_points: Optional[float] = None  # TOT CRP when printed
    subjects: list[SubjectResult] = field(default_factory=list)
    is_lateral: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedDocument:
    source: SourceItem
    file_path: str
    file_sha256: str
    exam_session: Optional[str] = None  # human label, e.g. "APR-MAY-2026" / "December 2025"
    students: list[StudentSemesterResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def semesters(self) -> set[int]:
        return {s.semester for s in self.students}


@dataclass
class Check:
    name: str
    ok: bool
    severity: Literal["error", "warning", "info"] = "error"
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class ValidationReport:
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks if c.severity == "error")

    def add(self, name: str, ok: bool, detail: str = "", severity: str = "error", **data: Any) -> Check:
        c = Check(name=name, ok=ok, severity=severity, detail=detail, data=data)  # type: ignore[arg-type]
        self.checks.append(c)
        return c

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "checks": [asdict(c) for c in self.checks]}
