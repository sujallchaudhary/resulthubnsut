"""NSUT summer-semester sheets: parse → place in semester → promote keeping the better grade."""

from pathlib import Path

import pytest

from resultpipe import config, grades
from resultpipe.colleges import nsut, nsut_summer as ns
from resultpipe.models import SourceItem
from resultpipe.store import Store

LINES = [
    "S. No.: NSUT/2025-26/SUMMER/225",
    "The Result of the following candidates of BACHELOR OF TECHNOLOGY - Summer Semester examination held in JUL - 2026 is shown here under:-",
    "S. No. Roll No Name of Student Subj Code Subj Name Grade",
    "1 2020UBT1009 SHARAD KUMAR BTBTC12 GENETICS F",
    "2 2023UCS1001 ASHA RANI COCSC301 DATA STRUCTURES-II A",
    "3 2023UCS1001 ASHA RANI COCSC302 DBMS D",
    "4 2023UCS1002 KUNAL COCSC301 DATA STRUCTURES-II B",
    "THAKUR RAGHWENDRA",
    "5 2023UCS1003 MISSING ROW COCSC999 NOT TAKEN BEFORE A",
    "END OF RESULTS BACHELOR OF TECHNOLOGY - SUMMER SEMESTER - HELD IN JUL - 2026",
    "The Result of the following candidates of BACHELOR OF DESIGN - Summer Semester examination held in JUL - 2026 is shown here under:-",
    "6 2023UBD9001 DESIGN STUDENT BDDNC119 COMMUNICATION DESIGN A",
    "END OF RESULTS BACHELOR OF DESIGN - SUMMER SEMESTER - HELD IN JUL - 2026",
]


def _item():
    return SourceItem(college="nsut", source_id="summer-test", title="Result (Phase - I) of Summer Semester", kind="supplementary")


def test_parse_summer_keeps_btech_only_and_batches(monkeypatch):
    monkeypatch.setattr(config, "BATCH_YEARS", ("2022", "2023", "2024", "2025", "2026"))
    doc = ns.parse_summer(Path("x.pdf"), _item(), LINES, "sha")
    assert doc.exam_session == "SUMMER JUL-2026"
    assert [(s.roll_no, s.subjects[0].subject_code, s.subjects[0].grade) for s in doc.students] == [
        ("2023UCS1001", "COCSC301", "A"), ("2023UCS1001", "COCSC302", "D"),
        ("2023UCS1002", "COCSC301", "B"), ("2023UCS1003", "COCSC999", "A"),
    ]  # 2020 batch dropped, B.Des section ignored
    assert doc.students[0].subjects[0].extra["subject_name"] == "DATA STRUCTURES-II"
    assert all(s.extra["needs_semester"] and s.extra["row_type"] == "summer" for s in doc.students)
    assert any("2020" in w for w in doc.warnings)


def test_resolve_semesters_places_and_merges_and_drops_unknown(monkeypatch):
    monkeypatch.setattr(config, "BATCH_YEARS", ("2023",))
    doc = ns.parse_summer(Path("x.pdf"), _item(), LINES, "sha")
    stored = {("2023UCS1001", "COCSC301"): "3", ("2023UCS1001", "COCSC302"): "3", ("2023UCS1002", "COCSC301"): "3"}
    info = ns.resolve_semesters(doc, lambda pairs: {p: stored[p] for p in pairs if p in stored})
    assert info == {"placed": 3, "unplaced": 1}
    by = {(s.roll_no, s.semester): sorted(x.subject_code for x in s.subjects) for s in doc.students}
    assert by == {("2023UCS1001", 3): ["COCSC301", "COCSC302"], ("2023UCS1002", 3): ["COCSC301"]}
    assert any("COCSC999" in w for w in doc.warnings)


def _seed(mem_db):
    """Student 1: sem 3 = COCSC301 F (4cr), COCSC302 B (4cr), COCSC303 A (4cr) → SGPA (0+24+32)/12."""
    mem_db.students.insert_many([
        {"rollNo": "2023UCS1001", "name": "ASHA RANI", "branch_code": "UCS", "year_of_study": "2023", "cgpa": 4.67},
        {"rollNo": "2023UCS1002", "name": "KUNAL", "branch_code": "UCS", "year_of_study": "2023", "cgpa": 9.0},
    ])
    for roll, rows in {"2023UCS1001": [("COCSC301", "F", 0), ("COCSC302", "B", 6), ("COCSC303", "A", 8)],
                       "2023UCS1002": [("COCSC301", "A", 8), ("COCSC302", "A", 8), ("COCSC303", "A", 8)]}.items():
        for code, g, m in rows:
            mem_db.scores.insert_one({"roll_no": roll, "subject_code": code, "branch_code": "UCS", "grade": g,
                                      "marks": m, "semester": "3", "credits": 4, "credits_source": "printed"})
    mem_db.sgpas.insert_many([
        {"roll_no": "2023UCS1001", "semester": "3", "sgpa": 4.67, "credits_registered": 12, "credits_secured": 8},
        {"roll_no": "2023UCS1002", "semester": "3", "sgpa": 8.0, "credits_registered": 12, "credits_secured": 12},
    ])


def test_promotion_keeps_better_grade_and_recomputes_sgpa(mem_db, monkeypatch):
    monkeypatch.setattr(config, "BATCH_YEARS", ("2023",))
    _seed(mem_db)
    store = Store("nsut", db=mem_db)
    doc = ns.parse_summer(Path("x.pdf"), _item(), LINES, "sha")
    nsut.resolve_semesters(doc, store.subject_semesters)
    from resultpipe import credits, validate

    credits.apply_catalog(doc, store.subject_catalog())
    credits.infer_credits(doc, store.subject_catalog())
    rep = validate.validate(doc, store.validation_context(doc))
    batch = store.stage(doc, rep, {})
    staged = store.get_batch(batch)
    # student 1: F→A is an improvement, B→D is not; student 2: A→B is not
    assert staged["diff"]["not_higher_kept"] == 2
    assert staged["diff"]["pass_to_fail_grades"] == 0
    summary = store.approve(batch, allow_failed_validation=True)

    g = {(d["roll_no"], d["subject_code"]): d["grade"] for d in mem_db.scores.find()}
    assert g[("2023UCS1001", "COCSC301")] == "A"  # improved
    assert g[("2023UCS1001", "COCSC302")] == "B"  # summer D was worse → stored B kept
    assert g[("2023UCS1002", "COCSC301")] == "A"  # summer B was worse → stored A kept
    s1 = mem_db.sgpas.find_one({"roll_no": "2023UCS1001", "semester": "3"})
    assert s1["sgpa"] == round((8 * 4 + 6 * 4 + 8 * 4) / 12, 2) and s1["credits_secured"] == 12
    s2 = mem_db.sgpas.find_one({"roll_no": "2023UCS1002", "semester": "3"})
    assert s2["sgpa"] == 8.0  # untouched
    assert summary["summer_improved_semesters"] == 1


def test_real_summer_and_makeup_sheets(monkeypatch):
    summer = config.RAW_DIR / "nsut" / "1Zbvy5Pm2g3u_ePHD6rhQxfBqNQBRqq-7.pdf"
    makeup = config.RAW_DIR / "nsut" / "1NvkBBrQFnV-YGCANjGOCGWp8SPp_jkTZ.pdf"
    if not summer.exists() or not makeup.exists():
        pytest.skip("real NSUT summer/make-up samples not downloaded")
    monkeypatch.setattr(config, "BATCH_YEARS", ("2022", "2023", "2024", "2025", "2026"))
    doc = nsut.parse(summer, _item())
    assert doc.source.kind == "supplementary" and len(doc.students) > 200
    assert all(grades.grade_points("nsut", s.subjects[0].grade) is not None for s in doc.students)
    mk = nsut.parse(makeup, _item())
    assert not mk.students and mk.warnings[0].startswith("ignored:")


def test_learn_credits_from_prod_recovers_unknown_course(mem_db):
    """XX101 (unknown, truly 2 credits) is learned from stored SGPAs of several students."""
    store = Store("nsut", db=mem_db)
    known = {"AA101": 4.0, "BB101": 4.0}
    cases = [("r1", [("AA101", 8), ("BB101", 6), ("XX101", 10)]), ("r2", [("AA101", 9), ("BB101", 7), ("XX101", 5)]),
             ("r3", [("AA101", 5), ("BB101", 10), ("XX101", 8)]), ("r4", [("AA101", 6), ("BB101", 6), ("XX101", 0)])]
    for roll, subs in cases:
        crp = sum(gp * (2 if code == "XX101" else 4) for code, gp in subs)
        mem_db.sgpas.insert_one({"roll_no": roll, "semester": "1", "sgpa": round(crp / 10, 2)})
        for code, gp in subs:
            mem_db.scores.insert_one({"roll_no": roll, "semester": "1", "subject_code": code, "grade": "A", "marks": gp})
    assert store.learn_credits_from_prod({"XX101"}, known) == {"XX101": 2.0}
    # a semester being recomputed is never used as evidence
    assert store.learn_credits_from_prod({"XX101"}, known, exclude={(r, "1") for r, _ in cases}) == {}


def test_backlog_row_never_lowers_a_stored_pass(mem_db):
    """NSUT back-paper row in a later gazette: F on an improvement attempt keeps the stored C; an
    F→pass back paper is applied. Approval isn't blocked as a pass→fail regression."""
    from resultpipe.models import StudentSemesterResult, SubjectResult
    from resultpipe import validate

    mem_db.students.insert_one({"rollNo": "2023UCS1633", "name": "X", "branch_code": "UCS", "year_of_study": "2023"})
    for code, g, m in [("COCSC301", "D", 4), ("COCSC302", "F", 0), ("COCSC303", "A", 8)]:
        mem_db.scores.insert_one({"roll_no": "2023UCS1633", "subject_code": code, "branch_code": "UCS", "grade": g,
                                  "marks": m, "semester": "3", "credits": 4, "credits_source": "printed"})
    mem_db.sgpas.insert_one({"roll_no": "2023UCS1633", "semester": "3", "sgpa": 4.0, "credits_registered": 12,
                             "credits_secured": 8})
    store = Store("nsut", db=mem_db)
    item = SourceItem(college="nsut", source_id="gz", title="Gazette Sem 3", kind="regular")
    from resultpipe.models import ParsedDocument
    row = StudentSemesterResult(
        roll_no="2023UCS1633", name="X", branch_code="UCS", year_of_study="2023", semester=3, sgpa=2.0,
        credits_registered=8, credits_secured=4,
        subjects=[SubjectResult("COCSC301", "F", 0, 4, "printed"), SubjectResult("COCSC302", "B", 6, 4, "printed")],
        extra={"row_type": "backlog"})
    doc = ParsedDocument(source=item, file_path="x", file_sha256="sha-bl", students=[row])
    batch = store.stage(doc, validate.validate(doc, store.validation_context(doc)), {})
    assert store.approval_check(store.get_batch(batch))["diff"]["pass_to_fail_grades"] == 0
    store.approve(batch, allow_failed_validation=True)
    g = {d["subject_code"]: d["grade"] for d in mem_db.scores.find()}
    assert g == {"COCSC301": "D", "COCSC302": "B", "COCSC303": "A"}
    sg = mem_db.sgpas.find_one({"semester": "3"})
    assert sg["sgpa"] == round((4 * 4 + 6 * 4 + 8 * 4) / 12, 2) and sg["credits_secured"] == 12


def test_summer_batch_not_blocked_by_newer_revision(mem_db, monkeypatch):
    """A summer sheet promoted after a newer revised sheet isn't refused: it can only raise grades."""
    from datetime import datetime, timezone

    monkeypatch.setattr(config, "BATCH_YEARS", ("2023",))
    _seed(mem_db)
    store = Store("nsut", db=mem_db)
    # a newer, already-promoted revised batch covering the same student-semesters
    mem_db.pipeline_batches.insert_one({"_id": "rev", "college": "nsut", "status": "promoted", "kind": "revised",
                                        "source": {"published_at": datetime(2026, 10, 30, tzinfo=timezone.utc)}})
    mem_db.pipeline_staged.insert_many([{"batch_id": "rev", "roll_no": r, "semester": "3", "subjects": []}
                                        for r in ("2023UCS1001", "2023UCS1002")])
    item = _item()
    item.published_at = datetime(2026, 9, 16, tzinfo=timezone.utc)
    doc = ns.parse_summer(Path("x.pdf"), item, LINES, "sha-sum")
    nsut.resolve_semesters(doc, store.subject_semesters)
    from resultpipe import validate

    batch = store.stage(doc, validate.validate(doc, store.validation_context(doc)), {})
    chk = store.approval_check(store.get_batch(batch))
    assert chk["newer_promoted"] == [] and not chk["blocking"]
    store.approve(batch, allow_failed_validation=True)
    assert mem_db.scores.find_one({"roll_no": "2023UCS1001", "subject_code": "COCSC301"})["grade"] == "A"
