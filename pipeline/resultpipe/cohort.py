"""Which batch (students.year_of_study) a student belongs to."""

from __future__ import annotations


def cohort_year(roll_year: str, is_lateral: bool) -> str:
    """
    Admission batch for ranking/grouping. Lateral-entry students are admitted directly into the
    2nd year, so they study (and are ranked) with the batch admitted one year earlier than the year
    encoded in their roll number — verified on real sheets: NSUT 2024LCE9001 and IGDTUW
    …2024 LE enrolments take 5th-semester courses in Dec 2025, alongside the 2023 batch.
    """
    if is_lateral and roll_year.isdigit():
        return str(int(roll_year) - 1)
    return roll_year
