"""
Grade scales per college. Grade points are on a 0–10 scale and are what the DB stores in
`scores.marks` (the backend treats `marks` as grade points).

Scales were confirmed against the production data (median marks per grade per college).
"""

from __future__ import annotations

from typing import Optional

GRADE_POINTS: dict[str, dict[str, float]] = {
    "nsut": {"O": 10, "A+": 9, "A": 8, "B+": 7, "B": 6, "C": 5, "D": 4, "P": 4, "F": 0, "FD": 0, "AB": 0},
    "dtu": {"O": 10, "A+": 9, "A": 8, "B+": 7, "B": 6, "C": 5, "P": 4, "F": 0, "AB": 0},
    "igdtuw": {"A+": 10, "A": 9, "B+": 8, "B": 7, "C+": 6, "C": 5, "D": 4, "F": 0, "AB": 0},
}

# Grades that mean "not passed" (credits not secured).
FAIL_GRADES = {"F", "FD", "AB"}
# Placeholders that are not a result yet (withheld / result later). Never stage these as a grade.
NON_RESULT_GRADES = {"", "RL", "WH", "RW", "UFM"}


def normalize_grade(raw: object) -> str:
    """Strip/uppercase and repair the "0" → "O" OCR/import error."""
    g = ("" if raw is None else str(raw)).strip().upper()
    return "O" if g == "0" else g


def grade_points(college: str, grade: str) -> Optional[float]:
    """Grade points for a normalized grade, or None if the grade is unknown/non-result."""
    return GRADE_POINTS[college].get(normalize_grade(grade))


def is_known_grade(college: str, grade: str) -> bool:
    g = normalize_grade(grade)
    return g in GRADE_POINTS[college] or g in NON_RESULT_GRADES
