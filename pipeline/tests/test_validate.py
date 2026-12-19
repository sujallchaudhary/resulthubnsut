"""Tests for resultpipe.validate."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import bson
import pytest

from resultpipe import credits, grades, validate
from resultpipe.models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult

FIXTURES = Path(__file__).resolve().parent / "fixtures"

CR = {"CS301": 4.0, "CS303": 4.0, "CS305": 3.0, "HS301": 2.0, "VA301": 0.0}
# Each college's result grades (no AB/FD), from its real scale.
SCALES = {c: [g for g in grades.GRADE_POINTS[c] if g not in {"AB", "FD"}] for c in grades.GRADE_POINTS}


def _student(i: int, college: str = "nsut", year: str = "2024", semester: int = 3, roll: str | None = None) -> StudentSemesterResult:
    subs = []
    for k, (code, cr) in enumerate(CR.items()):
        g = SCALES[college][(i + k) % len(SCALES[college])]
        gp = grades.grade_points(college, g)
        subs.append(SubjectResult(subject_code=code, grade=g, grade_points=gp, credits=cr, credits_source="printed"))
    num = sum(s.grade_points * s.credits for s in subs)  # type: ignore[operator]
    den = sum(s.credits for s in subs)  # type: ignore[misc]
    secured = sum(s.credits for s in subs if s.grade != "F")  # type: ignore[misc]
    if roll is None:
        roll = {"nsut": f"{year}UCS{1000 + i:04d}", "igdtuw": f"{i:07d}{year}", "dtu": f"{year[2:]}/CO/{i:03d}"}[college]
    return StudentSemesterResult(
        roll_no=roll, name=f"STUDENT {i}", branch_code="UCS", year_of_study=year, semester=semester,
        sgpa=round(num / den + 1e-9, 2), credits_registered=den, credits_secured=secured, total_credit_points=num,
        subjects=subs,
    )


def make_doc(n: int = 40, college: str = "nsut", kind: str = "regular", **kw) -> ParsedDocument:
    return ParsedDocument(
        source=SourceItem(college=college, source_id="t", title="t", kind=kind),  # type: ignore[arg-type]
        file_path="", file_sha256="", students=[_student(i, college, **kw) for i in range(n)],
    )


def check(rep, name):
    found = [c for c in rep.checks if c.name == name]
    assert found, f"no check {name}: {[c.name for c in rep.checks]}"
    return found[0]


# --- happy path ----------------------------------------------------------------------------


@pytest.mark.parametrize("college", ["nsut", "igdtuw", "dtu"])
def test_clean_document_passes(college):
    doc = make_doc(college=college)
    rep = validate.validate(doc, {})
    assert rep.ok, [(c.name, c.detail) for c in rep.checks if not c.ok]
    json.dumps(rep.to_dict())  # serialisable for pipeline_batches
    bson.encode(rep.to_dict())
    assert check(rep, "sgpa_recompute").data["match_rate"] == 1.0


def test_empty_document():
    doc = make_doc(0)
    rep = validate.validate(doc)
    assert not rep.ok and check(rep, "non_empty").ok is False


# --- grades ----------------------------------------------------------------------------------


def test_unknown_grade_and_gp_mismatch_are_errors():
    doc = make_doc()
    doc.students[0].subjects[0].grade = "Q"
    doc.students[1].subjects[1].grade_points = 3  # grade says otherwise
    rep = validate.validate(doc)
    assert not rep.ok
    assert check(rep, "known_grades").data["unknown"] == {"Q": 1}
    assert check(rep, "grade_points_consistent").data["rows"][0]["roll_no"] == doc.students[1].roll_no


def test_non_result_grade_is_warning_only():
    doc = make_doc()
    doc.students[0].subjects[0].grade = "RL"
    doc.students[0].subjects[0].grade_points = None
    rep = validate.validate(doc)
    c = check(rep, "non_result_grades")
    assert c.severity == "warning" and c.data["counts"] == {"RL": 1}
    assert check(rep, "sgpa_recompute").data["not_checkable"] == 1
    assert rep.ok


# --- SGPA / totals --------------------------------------------------------------------------


def test_sgpa_threshold():
    doc = make_doc(100)
    doc.students[0].sgpa = 9.99  # one misprint: 99% → still ok, offender listed
    rep = validate.validate(doc)
    c = check(rep, "sgpa_recompute")
    assert c.ok and c.data["offenders"][0]["roll_no"] == doc.students[0].roll_no
    for st in doc.students[:5]:
        st.sgpa = 1.23
    rep = validate.validate(doc)
    assert not check(rep, "sgpa_recompute").ok and not rep.ok


def test_sgpa_fail_policy_excluded_is_recognised():
    doc = make_doc()
    for st in doc.students:  # re-print SGPAs with failed credits excluded from the denominator
        den = sum(s.credits for s in st.subjects if s.grade != "F")
        st.sgpa = round(sum(s.grade_points * s.credits for s in st.subjects) / den + 1e-9, 2)
        st.total_credit_points = None
    rep = validate.validate(doc)
    c = check(rep, "sgpa_recompute")
    assert c.ok and c.data["fail_policy"] == "failed credits excluded"


def test_totals_inconsistency_error_vs_warning():
    doc = make_doc(200)
    doc.students[0].total_credit_points += 4  # type: ignore[operator]
    rep = validate.validate(doc)
    c = check(rep, "totals_consistent")
    assert not c.ok and c.severity == "warning" and rep.ok  # 0.5% of students
    for st in doc.students[:10]:
        st.credits_registered = 99
    rep = validate.validate(doc)
    c = check(rep, "totals_consistent")
    assert not c.ok and c.severity == "error" and not rep.ok


# --- duplicates ------------------------------------------------------------------------------


def test_duplicates():
    doc = make_doc()
    doc.students.append(copy.deepcopy(doc.students[0]))  # identical repeat → warning
    rep = validate.validate(doc)
    assert rep.ok and check(rep, "identical_duplicates").severity == "warning"
    other = copy.deepcopy(doc.students[1])
    other.sgpa = 1.0
    doc.students.append(other)  # conflicting repeat → error
    rep = validate.validate(doc)
    assert not check(rep, "duplicates").ok and not rep.ok
    doc = make_doc()
    doc.students[2].subjects.append(copy.deepcopy(doc.students[2].subjects[0]))
    assert not check(validate.validate(doc), "duplicates").ok


# --- rolls / batches -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "college,roll,year",
    [
        ("nsut", "2024UBT1002", "2024"),
        ("igdtuw", "00101012023", "2023"),
        ("dtu", "2K22/IT/114", "2022"),
        ("dtu", "2K22/IT/95", "2022"),
        ("dtu", "23/ME/323", "2023"),
        ("dtu", "25/CE/015", "2025"),
    ],
)
def test_roll_year_real_patterns(college, roll, year):
    assert validate.roll_year(college, roll) == year


@pytest.mark.parametrize(
    "college,roll",
    [("nsut", "2024UBT102"), ("nsut", "24UBT1002"), ("igdtuw", "0010101202"), ("dtu", "24/EP/lll"),
     ("dtu", "24/PE/052 ’"), ("dtu", "25/CH/.073")],
)
def test_bad_rolls(college, roll):
    assert validate.roll_year(college, roll) is None


def test_roll_checks_in_report():
    doc = make_doc()
    doc.students[0].roll_no = "24/EP/lll"
    doc.students[1].year_of_study = "2023"  # roll says 2024
    doc.students[2].year_of_study = "2022"  # lateral: expected roll year − 1 = 2023
    doc.students[2].is_lateral = True
    doc.students[3].year_of_study = "2023"  # lateral joining the previous batch → fine
    doc.students[3].is_lateral = True
    rep = validate.validate(doc)
    assert check(rep, "roll_format").data["rolls"] == ["24/EP/lll"]
    assert [s["roll_no"] for s in check(rep, "roll_year").data["students"]] == [doc.students[1].roll_no]
    lat = check(rep, "roll_year_lateral")
    assert lat.severity == "warning" and [s["roll_no"] for s in lat.data["students"]] == [doc.students[2].roll_no]
    assert not rep.ok


def test_batch_years():
    doc = make_doc(year="2019")
    rep = validate.validate(doc)
    assert not check(rep, "batch_years").ok and check(rep, "batch_years").data["outside"] == {"2019": 40}


# --- credits ---------------------------------------------------------------------------------


def test_missing_and_out_of_range_credits():
    doc = make_doc()
    doc.students[0].subjects[0].credits = None
    doc.students[1].subjects[1].credits = 40
    rep = validate.validate(doc)
    assert check(rep, "credits_present").data["missing"] == {"CS301": 1}
    assert check(rep, "credits_range").data["subjects"] == {"CS303": 40}
    assert not rep.ok


def test_varying_credits_warn():
    doc = make_doc()
    doc.students[0].subjects[2].credits = 4.0
    rep = validate.validate(doc)
    assert check(rep, "credits_uniform").data["subjects"] == {"CS305": [3.0, 4.0]}


def test_catalog_drift_warning():
    doc = make_doc()
    rep = validate.validate(doc, {"catalog": {"CS305": 4.0, "CS301": 4.0}})
    c = check(rep, "catalog_drift")
    assert c.severity == "warning" and c.data["subjects"] == {"CS305": [4.0, 3.0]}


# --- context: drift & cohort size ------------------------------------------------------------


def test_student_drift_warning():
    doc = make_doc()
    existing = {
        doc.students[0].roll_no: {"name": "student  0", "branch_code": "UCS", "year_of_study": "2024"},  # same
        doc.students[1].roll_no: {"name": "SOMEONE ELSE", "branch_code": "UCD", "year_of_study": "2024"},
    }
    rep = validate.validate(doc, {"existing_students": existing})
    c = check(rep, "student_drift")
    assert c.severity == "warning" and not c.ok and rep.ok
    assert c.data["changes"] == [
        {"roll_no": doc.students[1].roll_no, "name": ["SOMEONE ELSE", "STUDENT 1"], "branch_code": ["UCD", "UCS"]}
    ]
    assert c.data["known"] == 2 and c.data["new"] == 38


def test_cohort_size_uses_previous_semester_baseline():
    doc = make_doc(40, semester=3)
    ok = validate.validate(doc, {"existing_semester_counts": {("2024", "2"): 50, ("2024", "1"): 500}})
    assert check(ok, "cohort_size").ok
    small = validate.validate(doc, {"existing_semester_counts": {("2024", 2): 100}})
    c = check(small, "cohort_size")
    assert not c.ok and c.severity == "warning" and c.data["cohorts"][0]["baseline_semester"] == "2"
    assert small.ok  # warnings never block


def test_cohort_size_per_branch_and_backlog_and_partial_kinds():
    doc = make_doc(40, semester=5)
    backlog = make_doc(3, year="2023", semester=5)  # older-batch backlog students in a regular doc
    doc.students += backlog.students
    counts = {("2024", "4", "UCS"): 42, ("2024", "4", "UCD"): 300, ("2023", "5", "UCS"): 400}
    c = check(validate.validate(doc, {"existing_semester_counts": counts}), "cohort_size")
    assert c.ok and c.data["minor_cohorts"] == [{"cohort": ["2023", "5", "UCS"], "students": 3}]
    rev = make_doc(5, kind="reappear")
    c = check(validate.validate(rev, {"existing_semester_counts": {("2024", "3"): 400}}), "cohort_size")
    assert c.ok and c.severity == "info"


# --- real-data fixtures ----------------------------------------------------------------------


def test_real_nsut_fixture_with_printed_credits_validates():
    cohort = json.loads((FIXTURES / "credits_nsut_cohorts.json").read_text())[0]
    students = []
    for s in cohort["students"]:
        subs = [
            SubjectResult(subject_code=c, grade=g, grade_points=gp, credits=cohort["credits"][c], credits_source="printed")
            for c, g, gp in s["subjects"]
        ]
        students.append(
            StudentSemesterResult(
                roll_no=s["roll"], name="", branch_code=cohort["branch"], year_of_study=s["roll"][:4],
                semester=cohort["semester"], sgpa=s["sgpa"], credits_registered=s["tot_cr"],
                total_credit_points=sum(x.grade_points * x.credits for x in subs), subjects=subs,
            )
        )
    doc = ParsedDocument(source=SourceItem(college="nsut", source_id="fx", title="fx"), file_path="", file_sha256="", students=students)
    rep = validate.validate(doc)
    errors = [(c.name, c.detail) for c in rep.checks if not c.ok and c.severity == "error"]
    # The real cohort contains a few older-batch backlog students; nothing else may fail.
    assert all(name == "batch_years" for name, _ in errors), errors
    assert check(rep, "sgpa_recompute").data["match_rate"] == 1.0


def test_real_igdtuw_fixture_after_inference_validates():
    from tests.fixtures.credits_build_fixtures import to_igdtuw_document  # noqa: PLC0415

    cohort = json.loads((FIXTURES / "credits_igdtuw_cohorts.json").read_text())[1]
    doc = to_igdtuw_document(cohort["students"], cohort["semester"], cohort["branch"], cohort["year"])
    credits.infer_credits(doc)
    rep = validate.validate(doc)
    assert rep.ok, [(c.name, c.detail) for c in rep.checks if not c.ok]
    assert check(rep, "credits_present").data["sources"] == {"inferred": sum(len(s["subjects"]) for s in cohort["students"])}


def test_partial_rows_inferred_from_sgpa_mismatch_fail_regular_documents():
    """Partial rows escape sgpa_recompute/totals; when the flag was only inferred from an SGPA
    mismatch and is common in a regular document, the partial_rows check must fail."""
    doc = make_doc(20, college="dtu")
    for st in doc.students[:6]:  # 30% > 25%
        st.sgpa = round(st.sgpa - 1, 2)
        st.extra.update(partial=True, sgpa_scope="semester", partial_inferred=True)
    rep = validate.validate(doc)
    pr = check(rep, "partial_rows")
    assert not pr.ok and pr.severity == "error" and pr.data["inferred_partial_rows"] == 6
    assert check(rep, "sgpa_recompute").ok  # the check partial rows would otherwise slip past
    assert not rep.ok

    # few inferred rows (backlog students in a regular sheet) → fine
    for st in doc.students[2:6]:
        st.extra.pop("partial_inferred")
        st.extra.pop("partial")
        st.sgpa = None
    assert check(validate.validate(doc), "partial_rows").ok

    # rows relabelled reappear from the rows themselves still count as regular by header
    doc2 = make_doc(10, college="dtu", kind="reappear")
    doc2.source.meta.update(kind_from="rows", kind_detected="regular")
    for st in doc2.students:
        st.extra.update(partial=True, partial_inferred=True)
    assert not check(validate.validate(doc2), "partial_rows").ok
    # …but a header/file name that says reappear is trusted
    doc2.source.meta.update(kind_from="filename")
    assert check(validate.validate(doc2), "partial_rows").ok


def test_structural_partial_rows_are_not_flagged():
    """IGDTUW-style partial rows (blank cells, not inferred from SGPA) never trip partial_rows."""
    doc = make_doc(10, college="igdtuw")
    for st in doc.students:
        st.extra.update(partial=True, sgpa_scope="semester")
    pr = check(validate.validate(doc), "partial_rows")
    assert pr.ok and pr.data["partial_rows"] == 10 and pr.data["inferred_partial_rows"] == 0


def test_inconsistent_rows_lists_every_contradictory_row():
    from resultpipe.validate import inconsistent_rows

    doc = make_doc()
    doc.students[0].credits_secured = 999  # CS contradicts the subjects
    doc.students[1].roll_no = "24/EP/lll"  # malformed roll
    bad = inconsistent_rows(doc)
    assert (doc.students[0].roll_no, doc.students[0].semester) in bad
    assert any("roll format" in why for why in bad[(doc.students[1].roll_no, doc.students[1].semester)])
    assert len(bad) == 2
