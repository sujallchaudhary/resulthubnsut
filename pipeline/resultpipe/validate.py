"""
Validation of a parsed (and credit-filled) result document before it is staged.

`validate(doc, context)` runs a fixed list of checks and returns a `ValidationReport`. Only
genuine data problems are `error`s (they block `approve` unless overridden); things a human
should glance at (name drift vs the DB, unusual cohort size, a handful of SGPA misprints) are
`warning`s; counts and summaries are `info`.

Checks (name → severity):
    non_empty                 error    document has students, every student has subjects
    known_grades              error    every grade is on the college's scale (or a non-result
                                       placeholder like RL/WH, reported separately as warning)
    grade_points_consistent   error    printed/derived grade points equal the scale value
    sgpa_range                error    printed SGPA within 0–10
    sgpa_recompute            error    < 97% of checkable students reproduce their printed SGPA
                                       from grade points × credits (offenders listed). Partial
                                       rows (extra["partial"]: re-appear rows listing only the
                                       re-taken subjects under a whole-semester SGPA) are skipped.
    totals_consistent         error    printed TOT CRP / TOT CR / CS agree with the subject rows
                                       (warning when only a few students disagree)
    duplicates                error    (roll, semester) repeated with different results, or a
                                       subject repeated within a student (identical repeats:
                                       warning `identical_duplicates`)
    roll_format               error    roll numbers match the college's real DB patterns
    roll_year                 error    year encoded in the roll == year_of_study (warning for
                                       lateral entry)
    batch_years               error    year_of_study ∈ config.BATCH_YEARS
    semester_range            error    semester ∈ 1..8
    credits_present           error    every subject row has credits after inference (warning
                                       when the only gaps are on partial rows, whose credits
                                       cannot be inferred and come from the catalog instead)
    credits_range             error    credits within 0..MAX_CREDIT
    student_drift             warning  name / branch / year differ from existing DB students
    partial_rows              error    > 25% of rows were flagged partial only by inference
                                       (extra["partial_inferred"]: the listed subjects do not
                                       reproduce the printed SGPA) in a document whose header /
                                       file name says regular — the SGPA and totals checks skip
                                       partial rows, so a layout mis-parse would otherwise pass
                                       (info otherwise; data always carries the counts)
    cohort_size               warning  cohort < 50% or > 150% of the existing baseline
    catalog_drift             warning  credits differ from the subject catalog
"""

from __future__ import annotations
from .cohort import cohort_year

import logging
import re
from collections import Counter, defaultdict
from typing import Any, Iterable, Optional

from . import config, grades
from .credits import is_fail, is_partial_scope, recompute_sgpa, sgpa_matches, subject_grade_points
from .models import ParsedDocument, StudentSemesterResult, ValidationReport

logger = logging.getLogger(__name__)

SGPA_MATCH_THRESHOLD = 0.97
PARTIAL_INFERRED_ERROR_SHARE = 0.25  # inferred-partial rows in a regular document → error above this
TOTALS_ERROR_SHARE = 0.01  # > 1% of students with inconsistent printed totals → error
COHORT_LOW, COHORT_HIGH = 0.5, 1.5
MAX_CREDIT = 30.0
MAX_LISTED = 50  # cap on offenders listed in a check's data

# Roll-number patterns, taken from the production DBs (2022–2025 batches):
#   NSUT   2024UBT1002, 2024LCE9001         (year + 'U' regular / 'L' lateral + 2 letters + 4 digits;
#                                            lateral rolls are not in prod yet, seen in the 2025-26 gazettes)
#   IGDTUW 00101012023                      (11 digits, batch = last 4)
#   DTU    2K22/IT/114, 2K22/IT/95, 23/ME/323, 25/CE/015
ROLL_PATTERNS: dict[str, re.Pattern[str]] = {
    "nsut": re.compile(r"^(?P<year>\d{4})[UL][A-Z]{2}\d{4}$"),
    "igdtuw": re.compile(r"^\d{7}(?P<year>\d{4})$"),
    "dtu": re.compile(r"^(?:2K(?P<y2k>\d{2})|(?P<yy>\d{2}))/[A-Z]{2,3}/\d{2,3}$"),
}

# Document kinds whose cohort is naturally partial (only re-examined students).
PARTIAL_KINDS = {"reappear", "supplementary", "revised"}


def roll_year(college: str, roll: str) -> Optional[str]:
    """Admission year encoded in a roll number, or None if the roll doesn't match the pattern."""
    pat = ROLL_PATTERNS.get(college)
    m = pat.match(roll) if pat else None
    if not m:
        return None
    d = m.groupdict()
    if d.get("year"):
        return d["year"]
    yy = d.get("y2k") or d.get("yy")
    return f"20{yy}" if yy else None


def _norm_name(s: Any) -> str:
    return " ".join(str(s or "").upper().replace(".", " ").split())


def _sample(items: Iterable[Any], n: int = MAX_LISTED) -> list[Any]:
    out = []
    for i, x in enumerate(items):
        if i >= n:
            break
        out.append(x)
    return out


# --- individual checks ---------------------------------------------------------------------


def _check_non_empty(doc: ParsedDocument, rep: ValidationReport) -> None:
    empty = [st.roll_no for st in doc.students if not st.subjects]
    if not doc.students:
        rep.add("non_empty", False, "document has no students")
        return
    rep.add(
        "non_empty",
        not empty,
        f"{len(doc.students)} students; {len(empty)} without subject rows" if empty else f"{len(doc.students)} students",
        rolls_without_subjects=_sample(empty),
    )


def _check_grades(doc: ParsedDocument, rep: ValidationReport) -> None:
    college = doc.source.college
    unknown: Counter[str] = Counter()
    unknown_rolls: list[str] = []
    non_result: Counter[str] = Counter()
    gp_bad: list[dict[str, Any]] = []
    for st in doc.students:
        for sub in st.subjects:
            g = grades.normalize_grade(sub.grade)
            if not grades.is_known_grade(college, g):
                unknown[g] += 1
                unknown_rolls.append(st.roll_no)
                continue
            if g in grades.NON_RESULT_GRADES:
                non_result[g or "<blank>"] += 1
                continue
            expected = grades.grade_points(college, g)
            if sub.grade_points is not None and expected is not None and abs(float(sub.grade_points) - expected) > 1e-6:
                gp_bad.append(
                    {"roll_no": st.roll_no, "subject_code": sub.subject_code, "grade": g,
                     "grade_points": sub.grade_points, "expected": expected}
                )
    rep.add(
        "known_grades",
        not unknown,
        f"unknown grades: {dict(unknown)}" if unknown else "all grades on the college scale",
        unknown=dict(unknown),
        rolls=_sample(dict.fromkeys(unknown_rolls)),
    )
    if non_result:
        rep.add(
            "non_result_grades",
            False,
            f"placeholder grades present (not staged as results): {dict(non_result)}",
            severity="warning",
            counts=dict(non_result),
        )
    rep.add(
        "grade_points_consistent",
        not gp_bad,
        f"{len(gp_bad)} rows whose grade points don't match the grade" if gp_bad else "grade points match grades",
        rows=_sample(gp_bad),
    )


def _check_ranges(doc: ParsedDocument, rep: ValidationReport) -> None:
    bad_sgpa = [st.roll_no for st in doc.students if st.sgpa is not None and not (0 <= st.sgpa <= 10)]
    rep.add(
        "sgpa_range",
        not bad_sgpa,
        f"{len(bad_sgpa)} SGPAs outside 0-10" if bad_sgpa else "SGPAs within 0-10",
        rolls=_sample(bad_sgpa),
    )
    bad_sem = sorted({st.semester for st in doc.students if not (1 <= int(st.semester) <= 8)})
    rep.add("semester_range", not bad_sem, f"semesters outside 1-8: {bad_sem}" if bad_sem else "semesters 1-8", semesters=bad_sem)


def _checkable(college: str, st: StudentSemesterResult) -> bool:
    if st.sgpa is None or not st.subjects or is_partial_scope(st):
        return False
    return all(sub.credits is not None and subject_grade_points(college, sub) is not None for sub in st.subjects)


def official_totals_accepted(st: StudentSemesterResult) -> bool:
    """
    Rows whose printed SGPA/TC knowingly disagree with their printed grades in a pattern the
    adapter identified (DTU May-2026 sem 6: elective AE324m counted as 0 points for non-AE
    students). Owner's decision: store DTU's official printed SGPA/TC as-is — such rows are not
    validation errors and are not left out of a merge (they're listed as a warning).
    """
    return bool((st.extra.get("dtu_inconsistent") or {}).get("zeroed_course"))


def _check_official_totals(doc: ParsedDocument, rep: ValidationReport) -> None:
    rows = [st for st in doc.students if official_totals_accepted(st)]
    if rows:
        codes = Counter(st.extra["dtu_inconsistent"]["zeroed_course"] for st in rows)
        rep.add("official_totals_accepted", True,
                f"{len(rows)} student(s) keep DTU's printed SGPA/TC although it counts {dict(codes)} as 0 points",
                severity="warning", rolls=_sample([st.roll_no for st in rows]), courses=dict(codes))


def _check_sgpa(doc: ParsedDocument, rep: ValidationReport) -> None:
    college = doc.source.college
    checkable = [st for st in doc.students if _checkable(college, st) and not official_totals_accepted(st)]
    n_partial = sum(1 for st in doc.students if is_partial_scope(st))
    partial_note = f"; {n_partial} partial re-appear rows skipped" if n_partial else ""
    if not checkable:
        rep.add(
            "sgpa_recompute",
            True,
            "no student has printed SGPA + credits for every subject; nothing to recompute" + partial_note,
            severity="warning",
            partial_rows=n_partial,
        )
        return

    def offenders(fail_in_den: bool) -> list[StudentSemesterResult]:
        return [
            st for st in checkable
            if not sgpa_matches(recompute_sgpa(college, st, fail_in_den=fail_in_den), st.sgpa)
        ]

    bad = offenders(True)
    policy = "failed credits counted"
    if bad and any(is_fail(sub.grade) for st in bad for sub in st.subjects):
        alt = offenders(False)
        if len(alt) < len(bad):
            bad, policy = alt, "failed credits excluded"
    rate = 1 - len(bad) / len(checkable)
    skipped = len(doc.students) - len(checkable)
    rows = [
        {
            "roll_no": st.roll_no,
            "semester": st.semester,
            "printed": st.sgpa,
            "computed": round(recompute_sgpa(college, st, fail_in_den=policy.endswith("counted")) or 0.0, 4),
        }
        for st in bad
    ]
    rep.add(
        "sgpa_recompute",
        rate >= SGPA_MATCH_THRESHOLD,
        f"{len(checkable) - len(bad)}/{len(checkable)} students reproduce their SGPA ({rate:.1%}, {policy})"
        + (f"; {skipped} not checkable" if skipped else "") + partial_note,
        match_rate=round(rate, 4),
        partial_rows=n_partial,
        checked=len(checkable),
        not_checkable=skipped,
        fail_policy=policy,
        offenders=_sample(rows),
    )


def _check_partial_rows(doc: ParsedDocument, rep: ValidationReport) -> None:
    """
    Guard the partial-row escape hatch. Partial rows are skipped by sgpa_recompute and
    totals_consistent, so when an adapter infers "partial" from an SGPA mismatch
    (extra["partial_inferred"]), a mis-parsed document would pass those checks. Fail when such rows
    are common in a document whose header / file name (not the rows) says it is a regular result.
    """
    n = len(doc.students)
    n_partial = sum(1 for st in doc.students if is_partial_scope(st))
    inferred = [st for st in doc.students if is_partial_scope(st) and st.extra.get("partial_inferred")]
    meta = doc.source.meta or {}
    # An adapter that relabels a document from its rows records the header-derived kind.
    header_kind = meta.get("kind_detected", doc.source.kind) if meta.get("kind_from") == "rows" else doc.source.kind
    share = len(inferred) / n if n else 0.0
    data = dict(partial_rows=n_partial, inferred_partial_rows=len(inferred), share=round(share, 4),
                header_kind=header_kind, kind=doc.source.kind, rolls=_sample([st.roll_no for st in inferred]))
    if header_kind in PARTIAL_KINDS:
        rep.add("partial_rows", True, f"{n_partial}/{n} partial rows in a {header_kind} document", severity="info", **data)
    elif share > PARTIAL_INFERRED_ERROR_SHARE:
        rep.add(
            "partial_rows", False,
            f"{len(inferred)}/{n} rows ({share:.0%}) were flagged partial because their subjects do not reproduce the "
            f"printed SGPA, but the header/file name says {header_kind}"
            + (f" (relabelled {doc.source.kind} from the rows)" if doc.source.kind != header_kind else "")
            + " — possibly a layout mis-parse; inspect the PDF, then approve with --force if it really is a re-appear sheet",
            **data,
        )
    else:
        rep.add("partial_rows", True, f"{n_partial}/{n} partial rows ({len(inferred)} inferred)",
                severity="info", **data)


def _check_totals(doc: ParsedDocument, rep: ValidationReport) -> None:
    """Printed TOT CRP / TOT CR / CS vs the subject rows (only where printed and computable)."""
    college = doc.source.college
    issues: list[dict[str, Any]] = []
    checked = 0
    for st in doc.students:
        if (is_partial_scope(st) or official_totals_accepted(st) or not st.subjects
                or any(sub.credits is None for sub in st.subjects)):
            continue
        gps = [subject_grade_points(college, sub) for sub in st.subjects]
        if any(g is None for g in gps):
            continue
        crp = sum(g * sub.credits for g, sub in zip(gps, st.subjects))  # type: ignore[operator]
        cr = sum(sub.credits for sub in st.subjects)  # type: ignore[misc]
        secured = sum(sub.credits for sub in st.subjects if not is_fail(sub.grade))  # type: ignore[misc]
        problems = []
        if st.total_credit_points is not None:
            checked += 1
            if abs(crp - st.total_credit_points) > 1e-6:
                problems.append(f"TOT CRP printed {st.total_credit_points:g} vs Σ GP×Cr {crp:g}")
            if st.credits_registered and st.sgpa is not None and not sgpa_matches(
                st.total_credit_points / st.credits_registered, st.sgpa
            ):
                problems.append(
                    f"TOT CRP/TOT CR = {st.total_credit_points / st.credits_registered:.4f} vs SGPA {st.sgpa}"
                )
        if st.credits_registered is not None and abs(cr - st.credits_registered) > 1e-6:
            problems.append(f"TOT CR {st.credits_registered:g} vs Σ Cr {cr:g}")
        if st.credits_secured is not None and abs(secured - st.credits_secured) > 1e-6:
            problems.append(f"CS {st.credits_secured:g} vs Σ passed Cr {secured:g}")
        if problems:
            issues.append({"roll_no": st.roll_no, "semester": st.semester, "problems": problems})
    n = len(doc.students) or 1
    share = len(issues) / n
    severity = "error" if share > TOTALS_ERROR_SHARE else "warning"
    rep.add(
        "totals_consistent",
        not issues,
        f"{len(issues)} students with inconsistent totals ({share:.1%})" if issues
        else f"printed totals consistent ({checked} with TOT CRP)",
        severity=severity if issues else "error",
        students=_sample(issues),
    )


def _signature(st: StudentSemesterResult) -> tuple:
    return (
        st.sgpa,
        tuple(sorted((sub.subject_code, grades.normalize_grade(sub.grade), sub.grade_points, sub.credits) for sub in st.subjects)),
    )


def _check_duplicates(doc: ParsedDocument, rep: ValidationReport) -> None:
    """Duplicate students / subject rows.

    Identical repeats (real gazettes do print a student twice, e.g. NSUT 2025-26 sem 1 lists
    19 students twice) are a warning — the store can keep one copy. Repeats that disagree
    (different grades/SGPA for the same roll) are an error.
    """
    by_key: dict[tuple[str, int], list[StudentSemesterResult]] = defaultdict(list)
    for st in doc.students:
        by_key[(st.roll_no, st.semester)].append(st)
    identical, conflicting = [], []
    for (roll, sem), sts in by_key.items():
        if len(sts) < 2:
            continue
        item = {"roll_no": roll, "semester": sem, "count": len(sts)}
        (identical if len({_signature(x) for x in sts}) == 1 else conflicting).append(item)
    dup_rows = []
    for st in doc.students:
        codes = Counter(sub.subject_code for sub in st.subjects)
        for code, n in codes.items():
            if n > 1:
                dup_rows.append({"roll_no": st.roll_no, "semester": st.semester, "subject_code": code, "count": n})
    ok = not conflicting and not dup_rows
    rep.add(
        "duplicates",
        ok,
        "no conflicting duplicates" if ok
        else f"{len(conflicting)} students repeated with different results, {len(dup_rows)} repeated subject rows",
        students=_sample(conflicting),
        rows=_sample(dup_rows),
    )
    if identical:
        rep.add(
            "identical_duplicates",
            False,
            f"{len(identical)} students printed more than once with identical results (keep one)",
            severity="warning",
            students=_sample(identical),
        )


def _check_rolls(doc: ParsedDocument, rep: ValidationReport) -> None:
    college = doc.source.college
    bad_format: list[str] = []
    year_mismatch: list[dict[str, Any]] = []
    lateral_mismatch: list[dict[str, Any]] = []
    for st in doc.students:
        y = roll_year(college, st.roll_no)
        if y is None:
            bad_format.append(st.roll_no)
        elif cohort_year(y, st.is_lateral) != str(st.year_of_study):
            item = {"roll_no": st.roll_no, "roll_year": y, "year_of_study": st.year_of_study}
            (lateral_mismatch if st.is_lateral else year_mismatch).append(item)
    rep.add(
        "roll_format",
        not bad_format,
        f"{len(bad_format)} roll numbers don't match the {college} pattern" if bad_format else "roll numbers well-formed",
        rolls=_sample(bad_format),
        pattern=ROLL_PATTERNS[college].pattern if college in ROLL_PATTERNS else None,
    )
    rep.add(
        "roll_year",
        not year_mismatch,
        f"{len(year_mismatch)} students whose roll year differs from year_of_study" if year_mismatch
        else "roll years match year_of_study",
        students=_sample(year_mismatch),
    )
    if lateral_mismatch:
        rep.add(
            "roll_year_lateral",
            False,
            f"{len(lateral_mismatch)} lateral-entry students whose year_of_study isn't roll year − 1",
            severity="warning",
            students=_sample(lateral_mismatch),
        )
    years = Counter(str(st.year_of_study) for st in doc.students)
    outside = {y: n for y, n in years.items() if y not in config.BATCH_YEARS}
    rep.add(
        "batch_years",
        not outside,
        f"students outside BATCH_YEARS {config.BATCH_YEARS}: {outside}" if outside else f"batches {dict(years)}",
        outside=outside,
    )


def _check_credits(doc: ParsedDocument, rep: ValidationReport) -> None:
    missing: Counter[str] = Counter()
    missing_on_full_rows = 0
    out_of_range: dict[str, float] = {}
    sources: Counter[str] = Counter()
    per_code: dict[str, set[float]] = defaultdict(set)
    for st in doc.students:
        for sub in st.subjects:
            if sub.credits is None:
                missing[sub.subject_code] += 1
                missing_on_full_rows += not is_partial_scope(st)
                continue
            sources[sub.credits_source or "unknown"] += 1
            per_code[sub.subject_code].add(float(sub.credits))
            if not (0 <= sub.credits <= MAX_CREDIT):
                out_of_range[sub.subject_code] = sub.credits
    rep.add(
        "credits_present",
        not missing,
        (f"{sum(missing.values())} subject rows ({len(missing)} subjects) without credits"
         + ("" if missing_on_full_rows else " — all on partial re-appear rows (not inferable; catalog fills them)"))
        if missing else f"credits on every subject row ({dict(sources)})",
        severity="error" if missing_on_full_rows else "warning",
        missing=dict(_sample(missing.most_common())),
        sources=dict(sources),
    )
    rep.add(
        "credits_range",
        not out_of_range,
        f"credits outside 0-{MAX_CREDIT:g}: {out_of_range}" if out_of_range else "credits within range",
        subjects=out_of_range,
    )
    varying = {c: sorted(v) for c, v in per_code.items() if len(v) > 1}
    if varying:
        # The same subject printed with different credits for different students: usually a
        # parse slip (or a different scheme for backlog students) — worth a look.
        rep.add(
            "credits_uniform",
            False,
            f"{len(varying)} subjects with more than one credit value in this document",
            severity="warning",
            subjects=dict(_sample(varying.items())),
        )


def _check_drift(doc: ParsedDocument, rep: ValidationReport, existing: dict[str, dict[str, Any]]) -> None:
    if not existing:
        rep.add("student_drift", True, "no existing students to compare", severity="info")
        return
    changes: list[dict[str, Any]] = []
    known = 0
    for st in doc.students:
        old = existing.get(st.roll_no)
        if not old:
            continue
        known += 1
        diff = {}
        if old.get("name") and st.name and _norm_name(old["name"]) != _norm_name(st.name):
            diff["name"] = [old["name"], st.name]
        if old.get("branch_code") and st.branch_code and old["branch_code"] != st.branch_code:
            diff["branch_code"] = [old["branch_code"], st.branch_code]
        if old.get("year_of_study") and str(old["year_of_study"]) != str(st.year_of_study):
            diff["year_of_study"] = [old["year_of_study"], st.year_of_study]
        if diff:
            changes.append({"roll_no": st.roll_no, **diff})
    rep.add(
        "student_drift",
        not changes,
        f"{len(changes)}/{known} known students differ from the DB (name/branch/year)" if changes
        else f"{known} known students consistent with the DB; {len(doc.students) - known} new",
        severity="warning",
        changes=_sample(changes),
        known=known,
        new=len(doc.students) - known,
    )


class _Counts:
    """Baseline cohort counts keyed (year, semester[, branch]) with keys normalised to str."""

    def __init__(self, counts: dict[Any, int]):
        self.data: dict[tuple[str, ...], int] = {}
        for k, v in (counts or {}).items():
            if isinstance(k, str):
                k = tuple(re.split(r"[|:,/]", k))
            if isinstance(k, (tuple, list)) and len(k) >= 2:
                self.data[tuple(str(x) for x in k)] = int(v)

    @property
    def per_branch(self) -> bool:
        return any(len(k) == 3 for k in self.data)

    def get(self, *key: Any) -> Optional[int]:
        return self.data.get(tuple(str(x) for x in key))


def _check_cohort_size(doc: ParsedDocument, rep: ValidationReport, counts: dict[Any, int]) -> None:
    """Compare each (year, semester) cohort with the DB baseline.

    Baseline = existing count for the same (year, semester) if any (re-ingest / revision),
    else the closest earlier semester of the same batch (the usual case: a new semester's
    first result vs last semester's cohort). If the context provides per-branch counts
    ((year, semester, branch) keys) and the document covers only some branches (IGDTUW
    publishes one PDF per branch), the comparison is per branch.
    """
    kind = doc.source.kind
    if kind in PARTIAL_KINDS:
        rep.add("cohort_size", True, f"skipped for {kind} documents (partial cohorts expected)", severity="info")
        return
    if not counts:
        rep.add("cohort_size", True, "no baseline counts available", severity="info")
        return
    base_counts = _Counts(counts)
    per_branch = base_counts.per_branch

    groups: Counter[tuple] = Counter()
    for st in doc.students:
        key = (str(st.year_of_study), str(st.semester)) + ((st.branch_code,) if per_branch else ())
        groups[key] += 1

    def baseline(key: tuple) -> tuple[Optional[int], Optional[str]]:
        exact = base_counts.get(*key)
        if exact:
            return exact, key[1]
        year, sem, *rest = key
        for s in range(int(sem) - 1, 0, -1):
            n = base_counts.get(year, s, *rest)
            if n:
                return n, str(s)
        return None, None

    findings = []
    no_base = []
    minor = []
    # The main batch of each semester (and branch) is the largest one. A regular gazette also
    # lists backlog students of older batches doing that semester's subjects (NSUT 2025-26
    # sem 1: ~290 students of batch 2023); they are not "the cohort" and are only listed.
    main_year: dict[tuple, tuple[int, str]] = {}
    for key, n in groups.items():
        rest = key[1:]
        if n > main_year.get(rest, (0, ""))[0]:
            main_year[rest] = (n, key[0])
    for key, n in sorted(groups.items()):
        if main_year[key[1:]][1] != key[0]:
            minor.append({"cohort": list(key), "students": n})
            continue
        base, base_sem = baseline(key)
        if base is None:
            no_base.append(list(key))
            continue
        ratio = n / base
        if ratio < COHORT_LOW or ratio > COHORT_HIGH:
            findings.append(
                {"cohort": list(key), "students": n, "baseline": base, "baseline_semester": base_sem,
                 "ratio": round(ratio, 2)}
            )
    rep.add(
        "cohort_size",
        not findings,
        f"{len(findings)} cohorts outside {COHORT_LOW:.0%}-{COHORT_HIGH:.0%} of baseline" if findings
        else "cohort sizes in line with the DB",
        severity="warning",
        cohorts=findings,
        no_baseline=no_base,
        minor_cohorts=minor,
    )


def _check_catalog(doc: ParsedDocument, rep: ValidationReport, catalog: dict[str, float]) -> None:
    if not catalog:
        return
    drift: dict[str, list[float]] = {}
    for st in doc.students:
        for sub in st.subjects:
            ref = catalog.get(sub.subject_code)
            if ref is not None and sub.credits is not None and abs(float(ref) - sub.credits) > 1e-6:
                drift[sub.subject_code] = [float(ref), float(sub.credits)]
    rep.add(
        "catalog_drift",
        not drift,
        f"{len(drift)} subjects whose credits differ from the catalog" if drift else "credits agree with the catalog",
        severity="warning",
        subjects=drift,
    )


# --- public --------------------------------------------------------------------------------


def validate(doc: ParsedDocument, context: dict | None = None) -> ValidationReport:
    """Run all checks on `doc` (after credit inference). See module docstring for the list.

    context (from Store.validation_context) may include:
        existing_students: {roll: {"name", "branch_code", "year_of_study"}}
        existing_semester_counts: {(year, semester): n} — optionally (year, semester, branch)
        catalog: {subject_code: credits}
    """
    context = context or {}
    rep = ValidationReport()
    _check_non_empty(doc, rep)
    if not doc.students:
        return rep
    _check_grades(doc, rep)
    _check_ranges(doc, rep)
    _check_credits(doc, rep)
    _check_sgpa(doc, rep)
    _check_totals(doc, rep)
    _check_partial_rows(doc, rep)
    _check_official_totals(doc, rep)
    _check_duplicates(doc, rep)
    _check_rolls(doc, rep)
    _check_drift(doc, rep, context.get("existing_students") or {})
    _check_cohort_size(doc, rep, context.get("existing_semester_counts") or {})
    _check_catalog(doc, rep, context.get("catalog") or {})
    failed = [c.name for c in rep.checks if not c.ok and c.severity == "error"]
    warned = [c.name for c in rep.checks if not c.ok and c.severity == "warning"]
    logger.info(
        "validate %s/%s: %d students, errors=%s warnings=%s",
        doc.source.college, doc.source.source_id, len(doc.students), failed or "none", warned or "none",
    )
    return rep


def inconsistent_rows(doc: ParsedDocument) -> dict[tuple[str, int], list[str]]:
    """
    Every (roll, semester) whose OWN printed data contradicts itself — the rows that make
    totals_consistent / sgpa_recompute / roll_format fail — with the reasons. Used to promote a
    sheet's consistent students while leaving out the handful the source PDF gets wrong.
    """
    college = doc.source.college
    out: dict[tuple[str, int], list[str]] = {}

    def add(st: StudentSemesterResult, why: str) -> None:
        out.setdefault((st.roll_no, st.semester), []).append(why)

    # totals (same rules as _check_totals, without the listing cap)
    for st in doc.students:
        if (is_partial_scope(st) or official_totals_accepted(st) or not st.subjects
                or any(sub.credits is None for sub in st.subjects)):
            continue
        gps = [subject_grade_points(college, sub) for sub in st.subjects]
        if any(g is None for g in gps):
            continue
        crp = sum(g * sub.credits for g, sub in zip(gps, st.subjects))  # type: ignore[operator]
        cr = sum(sub.credits for sub in st.subjects)  # type: ignore[misc]
        secured = sum(sub.credits for sub in st.subjects if not is_fail(sub.grade))  # type: ignore[misc]
        if st.total_credit_points is not None and abs(crp - st.total_credit_points) > 1e-6:
            add(st, "TOT CRP")
        if st.credits_registered is not None and abs(cr - st.credits_registered) > 1e-6:
            add(st, "TOT CR")
        if st.credits_secured is not None and abs(secured - st.credits_secured) > 1e-6:
            add(st, "credits secured")
    # SGPA recompute, with the same per-sheet policy choice as _check_sgpa (failed credits counted
    # vs excluded — whichever the sheet's students follow)
    checkable = [st for st in doc.students if _checkable(college, st) and not official_totals_accepted(st)]
    bad_counted = [st for st in checkable if not sgpa_matches(recompute_sgpa(college, st, fail_in_den=True), st.sgpa)]
    bad_excluded = [st for st in checkable if not sgpa_matches(recompute_sgpa(college, st, fail_in_den=False), st.sgpa)]
    for st in (bad_excluded if len(bad_excluded) < len(bad_counted) else bad_counted):
        add(st, "SGPA")
    # malformed roll numbers
    for st in doc.students:
        if roll_year(college, st.roll_no) is None:
            add(st, "roll format")
    return out
