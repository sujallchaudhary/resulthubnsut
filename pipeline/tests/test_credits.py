"""Tests for resultpipe.credits (catalog application + credit inference)."""

from __future__ import annotations

import json
import random
import time
from pathlib import Path

import bson
import pytest

from resultpipe import credits, grades
from resultpipe.models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult

FIXTURES = Path(__file__).resolve().parent / "fixtures"


# --- helpers -------------------------------------------------------------------------------


def _round2(x: float) -> float:
    """Round half-up to 2 dp, like the colleges' result software."""
    return float(int(x * 100 + 0.5 + 1e-9)) / 100


def make_doc(
    college: str,
    plan: list[tuple[dict[str, float], int]],
    *,
    semester: int = 3,
    seed: int = 1,
    fail_rate: float = 0.05,
    fail_in_den: bool = True,
    tot_cr: bool = False,
) -> tuple[ParsedDocument, dict[str, float]]:
    """Synthetic cohort: plan = [(subject → credits, n_students), …]. Returns (doc, truth)."""
    rng = random.Random(seed)
    scale = [g for g in grades.GRADE_POINTS[college] if g not in grades.FAIL_GRADES]
    students = []
    truth: dict[str, float] = {}
    n = 0
    for subjects, count in plan:
        truth.update(subjects)
        for _ in range(count):
            n += 1
            subs = []
            for code in subjects:
                g = "F" if rng.random() < fail_rate else rng.choice(scale)
                subs.append(SubjectResult(subject_code=code, grade=g, grade_points=grades.grade_points(college, g)))
            num = sum(s.grade_points * subjects[s.subject_code] for s in subs)  # type: ignore[operator]
            den = sum(subjects[s.subject_code] for s in subs if fail_in_den or s.grade != "F")
            sgpa = _round2(num / den) if den else 0.0
            students.append(
                StudentSemesterResult(
                    roll_no=f"2024UCS{n:04d}", name=f"S{n}", branch_code="UCS", year_of_study="2024",
                    semester=semester, sgpa=sgpa, subjects=subs,
                    credits_registered=float(sum(subjects.values())) if tot_cr else None,
                )
            )
    doc = ParsedDocument(
        source=SourceItem(college=college, source_id="t", title="t"), file_path="", file_sha256="", students=students
    )
    return doc, truth


def credits_of(doc: ParsedDocument) -> dict[str, float | None]:
    return {sub.subject_code: sub.credits for st in doc.students for sub in st.subjects}


# --- apply_catalog -------------------------------------------------------------------------


def test_apply_catalog_fills_missing_only_and_is_space_insensitive():
    doc, _ = make_doc("igdtuw", [({"BCS 301": 4, "BCS 353": 1}, 3)])
    doc.students[0].subjects[0].credits = 9.0  # printed: never overwritten
    doc.students[0].subjects[0].credits_source = "printed"
    filled = credits.apply_catalog(doc, {"BCS301": 4.0, "BCS 353": 1.0})
    assert filled == 5
    assert doc.students[0].subjects[0].credits == 9.0
    assert all(s.credits_source == "catalog" for st in doc.students[1:] for s in st.subjects)
    assert credits.apply_catalog(doc, {}) == 0


# --- inference on synthetic cohorts --------------------------------------------------------


def test_recovers_exact_credits_and_fills_totals():
    truth = {"BCS 301": 4, "BCS 303": 4, "BIT 301": 4, "HMC 301": 3, "GEC 301": 2, "BCS 353": 1}
    doc, truth = make_doc("igdtuw", [(truth, 120)])
    rep = credits.infer_credits(doc)
    assert credits_of(doc) == truth
    comp = rep["components"][0]
    assert comp["match_rate"] == 1.0 and comp["confidence"] == "high"
    assert rep["unresolved"] == []
    st = doc.students[0]
    assert st.credits_registered == 18
    assert st.credits_secured == sum(truth[s.subject_code] for s in st.subjects if s.grade != "F")
    assert all(s.credits_source == "inferred" for s in st.subjects)
    # report groups: one subject set, aligned credits list
    g = rep["groups"][0]
    assert dict(zip(g["subjects"], g["credits"])) == truth and g["match_rate"] == 1.0
    assert "scale_note" in g and g["students"] == 120
    bson.encode(rep)  # the store persists the report in MongoDB: keys must be strings


def test_electives_share_one_value_per_subject():
    core = {"CO301": 4, "CO303": 4, "CO305": 3, "CO307": 3}
    plan = [
        ({**core, "EL311": 4, "LAB351": 1}, 80),
        ({**core, "EL313": 3, "LAB351": 1}, 40),
        ({**core, "EL315": 2, "LAB351": 1}, 6),  # small elective group
    ]
    doc, truth = make_doc("dtu", plan)
    rep = credits.infer_credits(doc)
    assert credits_of(doc) == truth
    assert len(rep["components"]) == 1  # one connected component through the core subjects
    assert len(rep["groups"]) == 3
    assert all(g["match_rate"] == 1.0 for g in rep["groups"])


def test_zero_credit_subjects():
    plan = [
        ({"BT401": 4, "BT402": 4, "BT403": 4, "BT404": 4, "BT405": 4, "VAPD0101": 0}, 60),
        ({"BT401": 4, "BT402": 4, "BT403": 4, "BT404": 4, "BT405": 4, "VAPD0115": 0}, 40),
    ]
    doc, truth = make_doc("nsut", plan, semester=4)
    credits.infer_credits(doc)
    assert credits_of(doc) == truth


def test_fail_policy_detected_both_ways():
    plan = [({"A101": 4, "A102": 4, "A103": 4, "A104": 3, "A105": 3, "A106": 2}, 150)]
    for counted in (True, False):
        doc, truth = make_doc("igdtuw", plan, fail_rate=0.15, fail_in_den=counted, seed=7)
        rep = credits.infer_credits(doc)
        assert credits_of(doc) == truth
        assert rep["fail_policy"]["3"] == ("counted" if counted else "excluded")


def test_catalog_anchor_pins_scale():
    # All-equal credits: ratios are 1:1:…; without anchors priors pick 4 (ambiguous).
    plan = [({"M201": 3, "M202": 3, "M203": 3, "M204": 3, "M205": 3, "M206": 3}, 60)]
    doc, _ = make_doc("igdtuw", plan)
    rep = credits.infer_credits(doc)
    assert set(credits_of(doc).values()) == {4.0}
    assert rep["components"][0]["confidence"] == "medium"
    assert "ambiguous" in rep["components"][0]["scale_note"]

    doc, truth = make_doc("igdtuw", plan)
    rep = credits.infer_credits(doc, catalog={"M201": 3})
    assert credits_of(doc) == truth
    assert rep["catalog_filled"] == 60
    assert doc.students[0].subjects[0].credits_source in {"catalog", "inferred"}
    assert "known credits" in rep["components"][0]["scale_note"]


def test_printed_totals_pin_scale():
    plan = [({"M201": 3, "M202": 3, "M203": 3, "M204": 3, "M205": 3, "M206": 3}, 60)]
    doc, truth = make_doc("dtu", plan, tot_cr=True)
    rep = credits.infer_credits(doc)
    assert credits_of(doc) == truth
    assert "printed credit totals" in rep["components"][0]["scale_note"]
    assert rep["components"][0]["confidence"] == "high"


def test_project_heavy_semester_scale():
    """NSUT 8th-sem shape: 8-credit project + a varying number of 4-credit electives."""
    proj = {"PRJ23": 8}
    plan = [
        ({**proj, "DN18": 4}, 30),
        ({**proj}, 25),
        ({**proj, "DN18": 4, "EO07": 4}, 10),
        ({**proj, "EO07": 4, "EO09": 4, "DN17": 4}, 6),
        ({**proj, "EO09": 4}, 4),
    ]
    doc, truth = make_doc("nsut", plan, semester=8)
    credits.infer_credits(doc)
    assert credits_of(doc) == truth


def test_non_result_grades_and_unresolved():
    doc, truth = make_doc("igdtuw", [({"X1": 4, "X2": 3, "X3": 2, "X4": 4, "X5": 3}, 50)])
    # A student with RL is not evidence but still gets credits filled.
    doc.students[0].subjects[0].grade = "RL"
    doc.students[0].subjects[0].grade_points = None
    # A subject only taken by a student without a printed SGPA can't be inferred.
    lonely = StudentSemesterResult(
        roll_no="2024UCS9999", name="Z", branch_code="UCS", year_of_study="2024", semester=3, sgpa=None,
        subjects=[SubjectResult(subject_code="ZZ999", grade="A", grade_points=9)],
    )
    doc.students.append(lonely)
    rep = credits.infer_credits(doc)
    assert doc.students[0].subjects[0].credits == truth[doc.students[0].subjects[0].subject_code]
    assert [u["subject_code"] for u in rep["unresolved"]] == ["ZZ999"]
    assert lonely.subjects[0].credits is None and lonely.credits_registered is None


def test_string_marks_and_printed_credits_untouched():
    doc, truth = make_doc("nsut", [({"C1": 4, "C2": 4, "C3": 2, "C4": 4, "C5": 3}, 40)])
    for st in doc.students:
        for sub in st.subjects:
            sub.grade_points = str(int(sub.grade_points))  # type: ignore[arg-type]  # prod marks can be strings
        st.subjects[0].credits, st.subjects[0].credits_source = 4.0, "printed"
    credits.infer_credits(doc)
    assert credits_of(doc) == truth
    assert all(st.subjects[0].credits_source == "printed" for st in doc.students)


def test_performance_large_cohort():
    core = {f"C{i}": c for i, c in enumerate([4, 4, 4, 3, 3, 2, 1])}
    plan = [({**core, "E1": 4, "E2": 3}, 500), ({**core, "E3": 4, "E2": 3}, 350), ({**core, "E4": 2, "E5": 4}, 150)]
    doc, truth = make_doc("dtu", plan, seed=3)
    t = time.perf_counter()
    rep = credits.infer_credits(doc)
    elapsed = time.perf_counter() - t
    assert credits_of(doc) == truth
    assert rep["components"][0]["evidence"] == 1000
    assert elapsed < 10, f"inference took {elapsed:.1f}s"


# --- real-data fixtures --------------------------------------------------------------------


def _nsut_fixture_doc(cohort: dict) -> ParsedDocument:
    rows = [
        StudentSemesterResult(
            roll_no=s["roll"], name="", branch_code=cohort["branch"], year_of_study=s["roll"][:4],
            semester=cohort["semester"], sgpa=s["sgpa"],
            subjects=[SubjectResult(subject_code=c, grade=g, grade_points=gp) for c, g, gp in s["subjects"]],
        )
        for s in cohort["students"]
    ]
    return ParsedDocument(
        source=SourceItem(college="nsut", source_id="fx", title="fx"), file_path="", file_sha256="", students=rows
    )


@pytest.mark.parametrize("idx", [0, 1, 2])
def test_real_nsut_cohorts_recover_printed_credits(idx):
    """Cohorts from NSUT 2025-26 text gazettes (credits printed there), credits hidden."""
    cohort = json.loads((FIXTURES / "credits_nsut_cohorts.json").read_text())[idx]
    doc = _nsut_fixture_doc(cohort)
    rep = credits.infer_credits(doc)
    got = credits_of(doc)
    assert got == cohort["credits"], {k: (got[k], v) for k, v in cohort["credits"].items() if got[k] != v}
    assert sum(c["matched"] for c in rep["components"]) == len(cohort["students"])
    for st, s in zip(doc.students, cohort["students"]):
        assert st.credits_registered == s["tot_cr"]


@pytest.mark.parametrize("idx", [0, 1])
def test_real_igdtuw_cohorts_regression(idx):
    """IGDTUW prod cohorts (no credits printed anywhere): 100% SGPA reproduction."""
    from tests.fixtures.credits_build_fixtures import to_igdtuw_document  # noqa: PLC0415

    cohort = json.loads((FIXTURES / "credits_igdtuw_cohorts.json").read_text())[idx]
    doc = to_igdtuw_document(cohort["students"], cohort["semester"], cohort["branch"], cohort["year"])
    rep = credits.infer_credits(doc)
    assert {k: v["credits"] for k, v in rep["subjects"].items()} == cohort["credits"]
    assert all(c["match_rate"] == 1.0 for c in rep["components"])


def test_real_nsut_gazette_pdf(nsut_pdf_dir):
    """End-to-end on a whole text gazette (8th sem: 8-credit projects + electives)."""
    from tests.fixtures.credits_build_fixtures import cohorts, ground_truth, parse_gazette, to_document  # noqa: PLC0415

    pdf = nsut_pdf_dir / "2025-2026/even/Gazette Report B Tech Sem 8 2025-26.pdf"
    if not pdf.exists():
        pytest.skip("sem 8 gazette not available")
    truth, good, _ = ground_truth(parse_gazette(pdf))
    exact = total = 0
    for members in cohorts(good).values():
        doc = to_document(members, None)
        credits.infer_credits(doc)
        got = credits_of(doc)
        exact += sum(got[c] == truth[c] for c in got)
        total += len(got)
    assert total > 100 and exact / total >= 0.98
