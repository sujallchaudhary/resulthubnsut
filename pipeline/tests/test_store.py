"""Tests for resultpipe.store against the in-memory MongoDB (never production)."""

from __future__ import annotations

import hashlib

import pytest

from resultpipe import grades
from resultpipe.models import (ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult,
                               ValidationReport)
from resultpipe.store import (ApprovalOrderError, BatchStateError, ReadOnlyStoreError, Store, ValidationFailedError,
                              bson_safe)

COLLEGE = "nsut"


# ---- builders ---------------------------------------------------------------------------------------


def subj(code: str, grade: str, credits: float | None = 4, source: str | None = "printed") -> SubjectResult:
    return SubjectResult(subject_code=code, grade=grade, grade_points=grades.grade_points(COLLEGE, grade),
                         credits=credits, credits_source=source if credits is not None else None)


def row(roll: str, sem: int, subjects: list[SubjectResult], sgpa: float | None = None, name: str = "STUDENT",
        branch: str = "UCS", year: str | None = None) -> StudentSemesterResult:
    cr = sum(s.credits or 0 for s in subjects)
    cs = sum(s.credits or 0 for s in subjects if s.grade not in grades.FAIL_GRADES)
    if sgpa is None and cr:
        sgpa = round(sum((s.grade_points or 0) * (s.credits or 0) for s in subjects) / cr, 2)
    return StudentSemesterResult(roll_no=roll, name=name, branch_code=branch, year_of_study=year or roll[:4],
                                 semester=sem, sgpa=sgpa, credits_registered=cr, credits_secured=cs, subjects=subjects)


def make_doc(rows: list[StudentSemesterResult], kind: str = "regular", tag: str = "a",
             source_id: str = "drive-file-1") -> ParsedDocument:
    item = SourceItem(college=COLLEGE, source_id=source_id, title=f"Gazette {tag}", kind=kind,  # type: ignore[arg-type]
                      url="https://example.invalid/x", semester=rows[0].semester if rows else None)
    return ParsedDocument(source=item, file_path=f"/tmp/{tag}.pdf",
                          file_sha256=hashlib.sha256(tag.encode()).hexdigest(), exam_session="NOV-DEC-2026",
                          students=rows, warnings=["w1"])


def ok_report() -> ValidationReport:
    r = ValidationReport()
    r.add("sgpa_recompute", True, "100% match", severity="error", rate=1.0)
    return r


def failed_report() -> ValidationReport:
    r = ValidationReport()
    r.add("sgpa_recompute", False, "61% match", severity="error")
    r.add("names", True, severity="warning")
    return r


def seed_prod(db) -> None:
    """Prod-shaped data, exactly as the backend stores it (semester STRING, marks number)."""
    db.students.insert_many([
        {"rollNo": "2024UCS1001", "name": "ALICE", "branch_code": "UCS", "cgpa": 8.0, "rank": 2, "credits_completed": 20,
         "percentile": 0, "year_of_study": "2024", "branch_rank": 2, "profile_views": 11},
        {"rollNo": "2024UCS1002", "name": "", "branch_code": "UCS", "cgpa": 9.0, "rank": 1, "credits_completed": 20,
         "percentile": 100, "year_of_study": "2024", "branch_rank": 1, "profile_views": 0},
    ])
    db.sgpas.insert_many([
        {"roll_no": "2024UCS1001", "semester": "1", "sgpa": 8.0, "credits_registered": 20, "credits_secured": 20},
        {"roll_no": "2024UCS1002", "semester": "1", "sgpa": 9.0, "credits_registered": 20, "credits_secured": 20},
    ])
    db.scores.insert_many([
        {"roll_no": "2024UCS1001", "subject_code": "CS101", "branch_code": "UCS", "grade": "A", "marks": 8, "semester": "1"},
        {"roll_no": "2024UCS1002", "subject_code": "CS101", "branch_code": "UCS", "grade": "A+", "marks": 9, "semester": "1"},
    ])
    db.cachedstats.insert_many([{"key": k, "data": {}} for k in
                                ("yearWiseStatsV2", "battle:year:2023:2024", "wrapped:v2:2024UCS1001:2",
                                 "wrapped:v2:2023UCS9999:2", "subjectAnalyticsV4:CS201:*:*", "subjectAveragesV2")])


def sem2_doc(**kw) -> ParsedDocument:
    return make_doc([
        row("2024UCS1001", 2, [subj("CS201", "A+"), subj("CS202", "B")]),
        row("2024UCS1002", 2, [subj("CS201", "O"), subj("CS202", "F")], name="BOB"),
        row("2024UCS1003", 2, [subj("CS201", "C"), subj("VAPD0101", "P", credits=0)], name="CAROL"),
    ], **kw)


# ---- sources / runs ------------------------------------------------------------------------------------


def test_sources_status_history_and_seen(mem_db):
    st = Store(COLLEGE, db=mem_db)
    a = SourceItem(college="nsut", source_id="A", title="t")
    b = SourceItem(college="nsut", source_id="B", title="t")
    st.record_source(a, "discovered")
    st.record_source(a, "staged", batch_id="nsut-x")
    st.record_source(b, "discovered")
    assert st.seen_source_ids() == {"A"}  # B interrupted mid-way → retried
    for _ in range(3):
        st.record_source(b, "failed", error="boom")
        if _ < 2:
            assert "B" not in st.seen_source_ids()  # retryable until MAX_FAILED_ATTEMPTS
    assert st.seen_source_ids() == {"A", "B"}
    doc = mem_db.pipeline_sources.find_one({"source_id": "A"})
    assert [h["status"] for h in doc["history"]] == ["discovered", "staged"] and doc["batch_id"] == "nsut-x"
    assert mem_db.pipeline_sources.count_documents({}) == 2
    with pytest.raises(ValueError):
        st.record_source(a, "bogus")


def test_runs(mem_db):
    st = Store(COLLEGE, db=mem_db)
    run_id = st.start_run("watch")
    st.finish_run(run_id, {"discovered": 2, "failed": 0, "staged": ["b"]})
    run = mem_db.pipeline_runs.find_one({"_id": run_id})
    assert run["status"] == "ok" and run["summary"]["discovered"] == 2 and run["duration_s"] is not None


def test_indexes_created(mem_db):
    Store(COLLEGE, db=mem_db).ensure_indexes()
    idx = mem_db.pipeline_batches.index_information()
    assert any(v.get("unique") and [k for k, _ in v["key"]] == ["college", "file_sha256"] for v in idx.values())
    assert any(v.get("unique") for v in mem_db.pipeline_staged.index_information().values())


# ---- staging ----------------------------------------------------------------------------------------


def test_stage_batch_doc_rows_and_diff(mem_db):
    seed_prod(mem_db)
    st = Store(COLLEGE, db=mem_db)
    doc = make_doc([
        row("2024UCS1001", 1, [subj("CS101", "A+")], sgpa=9.0),  # changed grade + sgpa
        row("2024UCS1002", 1, [subj("CS101", "A+")], sgpa=9.0, name="BOB"),  # unchanged (+ fills empty name)
        row("2024UCS1001", 2, [subj("CS201", "A")]),  # new semester
        row("2024UCS1003", 1, [subj("CS101", "B")], name="CAROL"),  # new student
    ], kind="revised")
    doc.students[1].credits_registered = doc.students[1].credits_secured = 20  # same as prod
    bid = st.stage(doc, ok_report(), {"groups": [], "unresolved": []})
    b = st.get_batch(bid)
    assert bid == f"nsut-{doc.file_sha256[:12]}"
    assert b["status"] == "staged" and b["kind"] == "revised" and b["validation_ok"] is True
    assert b["semesters"] == [1, 2] and b["years"] == ["2024"] and b["staged_rows"] == 4
    assert b["counts"]["student_semesters"] == 4 and b["counts"]["credits"] == {"printed": 4}
    d = b["diff"]
    assert (d["new_students"], d["new_student_semesters"], d["changed_grades"], d["changed_sgpas"]) == (1, 2, 1, 1)
    assert d["name_fills"] == 1 and d["unchanged_subject_rows"] == 1
    assert (d["changed_credits_registered"], d["changed_credits_secured"], d["partial_rows"]) == (1, 1, 0)
    assert d["changed_credits_sample"][0] == {"roll_no": "2024UCS1001", "semester": "1", "field": "credits_registered",
                                              "old": 20, "new": 4}
    assert d["changed_grades_sample"][0] == {"roll_no": "2024UCS1001", "semester": "1", "subject_code": "CS101",
                                             "old": "A", "new": "A+"}
    rows = {(r["roll_no"], r["semester"]): r for r in st.staged_rows(bid)}
    r = rows[("2024UCS1001", "2")]
    assert r["semester"] == "2" and r["semester_num"] == 2 and r["diff"]["status"] == "new_semester"
    assert r["subjects"][0] == {"subject_code": "CS201", "grade": "A", "marks": 8, "credits": 4,
                                "credits_source": "printed", "extra": {}}
    assert rows[("2024UCS1002", "1")]["diff"]["status"] == "unchanged"
    # staging never touches prod collections
    assert mem_db.scores.count_documents({}) == 2 and mem_db.students.count_documents({}) == 2


def test_stage_is_idempotent_per_file(mem_db):
    st = Store(COLLEGE, db=mem_db)
    doc = sem2_doc()
    b1 = st.stage(doc, ok_report(), {})
    b2 = st.stage(sem2_doc(), ok_report(), {})
    assert b1 == b2
    assert mem_db.pipeline_batches.count_documents({}) == 1 and mem_db.pipeline_staged.count_documents({}) == 3
    # replace=True re-stages (e.g. parser fix) — still one batch, rows replaced
    doc2 = sem2_doc()
    doc2.students = doc2.students[:2]
    assert st.stage(doc2, ok_report(), {}, replace=True) == b1
    assert mem_db.pipeline_staged.count_documents({"batch_id": b1}) == 2


def test_stage_dedupes_roll_semester(mem_db):
    st = Store(COLLEGE, db=mem_db)
    doc = make_doc([row("2024UCS1001", 2, [subj("CS201", "B")]), row("2024UCS1001", 2, [subj("CS201", "A")])])
    bid = st.stage(doc, ok_report(), {})
    (r,) = st.staged_rows(bid)
    assert r["subjects"][0]["grade"] == "A"
    assert any("duplicate" in w for w in st.get_batch(bid)["warnings"])


def test_validation_context_and_catalog(mem_db):
    seed_prod(mem_db)
    mem_db.subjects.insert_many([{"subject_code": "CS201", "credits": 4, "credits_source": "printed"},
                                 {"subject_code": "X1", "credits": None}])
    st = Store(COLLEGE, db=mem_db)
    ctx = st.validation_context(make_doc([row("2024UCS1001", 1, [subj("CS101", "A")]),
                                          row("2024UCS1009", 1, [subj("CS101", "A")])]))
    assert ctx["existing_students"] == {"2024UCS1001": {"name": "ALICE", "branch_code": "UCS", "year_of_study": "2024"}}
    assert ctx["existing_semester_counts"] == {("2024", 1): 2}
    assert ctx["catalog"] == {"CS201": 4.0}


def test_get_batch_prefix_and_missing(mem_db):
    st = Store(COLLEGE, db=mem_db)
    bid = st.stage(sem2_doc(), ok_report(), {})
    assert st.get_batch(bid[:9])["_id"] == bid
    with pytest.raises(KeyError):
        st.get_batch("nsut-ffffffff")


# ---- approve / promotion --------------------------------------------------------------------------


def test_full_round_trip_stage_approve_derive(mem_db):
    seed_prod(mem_db)
    st = Store(COLLEGE, db=mem_db)
    bid = st.stage(sem2_doc(), ok_report(), {"groups": []})
    summary = st.approve(bid)

    # scores: exact prod shape, semester STRING, marks = grade points, credits fields
    s = mem_db.scores.find_one({"roll_no": "2024UCS1001", "subject_code": "CS201"}, {"_id": 0})
    assert s == {"roll_no": "2024UCS1001", "subject_code": "CS201", "semester": "2", "grade": "A+", "marks": 9,
                 "branch_code": "UCS", "credits": 4, "credits_source": "printed"}
    assert mem_db.scores.find_one({"subject_code": "VAPD0101"})["credits"] == 0
    assert mem_db.scores.count_documents({}) == 2 + 6
    assert mem_db.scores.count_documents({"semester": {"$type": "int"}}) == 0

    # sgpas
    g = mem_db.sgpas.find_one({"roll_no": "2024UCS1002", "semester": "2"}, {"_id": 0})
    assert g == {"roll_no": "2024UCS1002", "semester": "2", "sgpa": 5.0, "credits_registered": 8, "credits_secured": 4}

    # students: new one inserted with the full prod shape, empty name filled, nothing else clobbered
    new = mem_db.students.find_one({"rollNo": "2024UCS1003"}, {"_id": 0})
    assert set(new) == {"rollNo", "name", "branch_code", "cgpa", "rank", "credits_completed", "percentile",
                        "year_of_study", "branch_rank", "profile_views"}
    assert new["name"] == "CAROL" and new["year_of_study"] == "2024" and new["profile_views"] == 0
    assert mem_db.students.find_one({"rollNo": "2024UCS1002"})["name"] == "BOB"
    alice = mem_db.students.find_one({"rollNo": "2024UCS1001"})
    assert alice["profile_views"] == 11

    # derive ran (nsut rule: Σ sgpa·cs / Σ cs, 2 dp; ordinal ranks)
    assert alice["cgpa"] == round((8.0 * 20 + 7.5 * 8) / 28, 2) == 7.86
    assert new["cgpa"] == 5.0 and new["credits_completed"] == 4
    ranks = sorted(d["rank"] for d in mem_db.students.find({"year_of_study": "2024"}))
    assert ranks == [1, 2, 3]
    assert mem_db.departments.count_documents({"year": "2024", "departmentCode": "UCS"}) == 1

    # subjects catalog
    cat = {d["subject_code"]: d for d in mem_db.subjects.find({}, {"_id": 0})}
    assert cat["CS201"]["credits"] == 4 and cat["CS201"]["credits_source"] == "printed"
    assert cat["CS201"]["semesters"] == ["2"] and cat["CS201"]["branches"] == ["UCS"]
    assert st.subject_catalog() == {"CS201": 4.0, "CS202": 4.0, "VAPD0101": 0.0}

    # caches: global keys + wrapped keys of affected rolls gone, others kept
    left = sorted(d["key"] for d in mem_db.cachedstats.find())
    assert left == ["wrapped:v2:2023UCS9999:2"]

    # batch bookkeeping
    b = st.get_batch(bid)
    assert b["status"] == "promoted" and [h["status"] for h in b["status_history"]] == ["staged", "approved", "promoted"]
    assert b["promotion"]["scores"]["upserted"] == 6 and summary["new_students"] == 1
    assert summary["caches_invalidated"] == 5
    with pytest.raises(BatchStateError):
        st.approve(bid)


def test_promotion_is_idempotent_on_retry(mem_db):
    """A crash mid-promotion leaves the batch 'approved'; approving again converges to the same state."""
    seed_prod(mem_db)
    st = Store(COLLEGE, db=mem_db)
    bid = st.stage(sem2_doc(), ok_report(), {})
    st._promote_rows(st.staged_rows(bid), "regular")  # simulate a partial first attempt
    mem_db.pipeline_batches.update_one({"_id": bid}, {"$set": {"status": "approved"}})
    st.approve(bid)
    assert mem_db.scores.count_documents({}) == 8 and mem_db.students.count_documents({}) == 3


def test_approve_refuses_failed_validation_unless_forced(mem_db):
    st = Store(COLLEGE, db=mem_db)
    bid = st.stage(sem2_doc(), failed_report(), {})
    with pytest.raises(ValidationFailedError, match="sgpa_recompute"):
        st.approve(bid)
    assert mem_db.scores.count_documents({}) == 0 and st.get_batch(bid)["status"] == "staged"
    st.approve(bid, allow_failed_validation=True)
    b = st.get_batch(bid)
    assert b["status"] == "promoted" and b["forced"] is True


def test_reappear_merge_replaces_only_staged_rows(mem_db):
    seed_prod(mem_db)
    st = Store(COLLEGE, db=mem_db)
    st.approve(st.stage(sem2_doc(), ok_report(), {}))
    assert mem_db.sgpas.find_one({"roll_no": "2024UCS1002", "semester": "2"})["sgpa"] == 5.0  # O + F
    # Reappear: BOB passes CS202 (F → B). The row lists only CS202 → partial: grade replaced, other
    # subjects untouched, SGPA recomputed from the merged scores (credits known) instead of trusting
    # a partial print.
    re1 = make_doc([row("2024UCS1002", 2, [subj("CS202", "B")], name="BOB")], kind="reappear", tag="re1")
    re1.students[0].sgpa = None
    re1.students[0].credits_registered = re1.students[0].credits_secured = None
    s1 = st.approve(st.stage(re1, ok_report(), {}))
    assert st.get_batch(f"nsut-{re1.file_sha256[:12]}")["diff"]["partial_rows"] == 1
    assert mem_db.scores.find_one({"roll_no": "2024UCS1002", "subject_code": "CS202"})["grade"] == "B"
    assert mem_db.scores.find_one({"roll_no": "2024UCS1002", "subject_code": "CS201"})["grade"] == "O"
    g = mem_db.sgpas.find_one({"roll_no": "2024UCS1002", "semester": "2"}, {"_id": 0})
    assert (g["sgpa"], g["credits_registered"], g["credits_secured"]) == (8.0, 8, 8)
    assert s1["partial_rows"] == 1 and s1["partial_sgpa_recomputed"] == 1
    assert mem_db.scores.count_documents({}) == 8  # nothing deleted, nothing duplicated
    # A printed partial SGPA (9.5 over CS202 alone) is NOT taken either.
    re2 = make_doc([row("2024UCS1002", 2, [subj("CS202", "A")], sgpa=9.5, name="BOB")], kind="supplementary", tag="re2")
    st.approve(st.stage(re2, ok_report(), {}))
    assert mem_db.sgpas.find_one({"roll_no": "2024UCS1002", "semester": "2"})["sgpa"] == 9.0
    # A revised row covering every stored subject → its printed SGPA replaces the stored one.
    rev = make_doc([row("2024UCS1002", 2, [subj("CS201", "A+"), subj("CS202", "A")], sgpa=8.5, name="BOB")],
                   kind="revised", tag="rev")
    st.approve(st.stage(rev, ok_report(), {}))
    assert mem_db.sgpas.find_one({"roll_no": "2024UCS1002", "semester": "2"})["sgpa"] == 8.5
    assert mem_db.sgpas.count_documents({"roll_no": "2024UCS1002"}) == 2


def test_partial_row_with_semester_scope_uses_printed_sgpa(mem_db):
    """DTU-style row: lists only the failed course but prints the whole-semester SGPA/credits."""
    seed_prod(mem_db)
    mem_db.scores.insert_one({"roll_no": "2024UCS1001", "subject_code": "CS102", "branch_code": "UCS", "grade": "F",
                              "marks": 0, "semester": "1"})
    st = Store(COLLEGE, db=mem_db)
    doc = make_doc([row("2024UCS1001", 1, [subj("CS102", "F")], sgpa=7.6)], kind="revised", tag="dtu-like")
    r = doc.students[0]
    r.credits_registered, r.credits_secured, r.extra = 20, 16, {"sgpa_scope": "semester"}
    bid = st.stage(doc, ok_report(), {})
    assert st.get_batch(bid)["diff"]["partial_rows"] == 0
    s = st.approve(bid)
    g = mem_db.sgpas.find_one({"roll_no": "2024UCS1001", "semester": "1"})
    assert (g["sgpa"], g["credits_registered"], g["credits_secured"]) == (7.6, 20, 16) and s["partial_rows"] == 0


def test_partial_row_keeps_sgpa_when_credits_unknown(mem_db):
    """Legacy prod scores have no credits and the catalog doesn't know the subject → SGPA kept."""
    seed_prod(mem_db)  # 2024UCS1001 sem 1: CS101 A, sgpa 8.0, no credits anywhere
    mem_db.scores.insert_one({"roll_no": "2024UCS1001", "subject_code": "CS102", "branch_code": "UCS", "grade": "F",
                              "marks": 0, "semester": "1"})
    st = Store(COLLEGE, db=mem_db)
    doc = make_doc([row("2024UCS1001", 1, [subj("CS102", "B")], sgpa=6.0)], kind="regular", tag="old")
    s = st.approve(st.stage(doc, ok_report(), {}))
    assert mem_db.scores.find_one({"subject_code": "CS102"})["grade"] == "B"
    assert mem_db.sgpas.find_one({"roll_no": "2024UCS1001", "semester": "1"})["sgpa"] == 8.0
    assert s["skipped"] == {"partial_row_sgpa_kept": 1}


def test_non_result_grades_are_never_promoted(mem_db):
    st = Store(COLLEGE, db=mem_db)
    doc = make_doc([row("2024UCS1001", 2, [subj("CS201", "A"), SubjectResult("CS202", "RL")])])
    summary = st.approve(st.stage(doc, ok_report(), {}))
    assert mem_db.scores.count_documents({"subject_code": "CS202"}) == 0
    assert summary["skipped"] == {"grade_RL": 1}


def test_catalog_keeps_printed_over_inferred(mem_db):
    mem_db.subjects.insert_one({"subject_code": "CS201", "credits": 4, "credits_source": "printed",
                                "semesters": ["2"], "branches": ["UCS"]})
    st = Store(COLLEGE, db=mem_db)
    doc = make_doc([row("2024UCS1001", 3, [subj("CS201", "A", credits=3, source="inferred")], branch="UIT")])
    st.approve(st.stage(doc, ok_report(), {}))
    d = mem_db.subjects.find_one({"subject_code": "CS201"})
    assert (d["credits"], d["credits_source"]) == (4, "printed")
    assert d["semesters"] == ["2", "3"] and d["branches"] == ["UCS", "UIT"]


def test_reject(mem_db):
    st = Store(COLLEGE, db=mem_db)
    bid = st.stage(sem2_doc(), ok_report(), {})
    st.reject(bid, "wrong semester detected")
    b = st.get_batch(bid)
    assert b["status"] == "rejected" and b["reason"] == "wrong semester detected"
    with pytest.raises(BatchStateError):
        st.approve(bid)
    assert [x["_id"] for x in st.list_batches("rejected")] == [bid]
    bid2 = st.stage(make_doc([row("2024UCS1001", 2, [subj("CS201", "A")])], tag="z"), ok_report(), {})
    st.approve(bid2)
    with pytest.raises(BatchStateError):
        st.reject(bid2, "too late")


def test_read_only_store_refuses_writes(mem_db):
    st = Store(COLLEGE, db=mem_db, read_only=True)
    before = mem_db.command("dbHash")["md5"]
    with pytest.raises(ReadOnlyStoreError):
        st.stage(sem2_doc(), ok_report(), {})
    with pytest.raises(ReadOnlyStoreError):
        st.record_source(SourceItem(college="nsut", source_id="A", title="t"), "discovered")
    with pytest.raises(ReadOnlyStoreError):
        st.start_run("watch")
    st.seen_source_ids(), st.subject_catalog(), st.diff_against_prod(sem2_doc().students)  # reads are fine
    assert mem_db.command("dbHash")["md5"] == before


def test_bson_safe():
    from pathlib import Path

    out = bson_safe({("2024", 1): {1, 2}, "p": Path("/x"), "l": list(range(5)), "o": object()}, max_list=3)
    assert out["2024|1"] == [1, 2] and out["p"] == "/x" and out["l"] == [0, 1, 2, "… 2 more"]
    assert isinstance(out["o"], str)


# ---- approval order (regression: the guard used the diff frozen at staging time) -------------------


def _dated(doc: ParsedDocument, day: int) -> ParsedDocument:
    from datetime import datetime, timezone

    doc.source.published_at = datetime(2026, 6, day, tzinfo=timezone.utc)
    return doc


def _regular_and_reappear() -> tuple[ParsedDocument, ParsedDocument]:
    """Regular sheet (CS202 F, published Jun 1) and its re-appear sheet (CS202 B, published Jun 20)."""
    regular = _dated(make_doc([row("2024UCS1001", 2, [subj("CS201", "A"), subj("CS202", "F")], name="ALICE")],
                              tag="reg", source_id="reg"), 1)
    reappear = _dated(make_doc([row("2024UCS1001", 2, [subj("CS201", "A"), subj("CS202", "B")], name="ALICE")],
                               kind="reappear", tag="re", source_id="re"), 20)
    return regular, reappear


def test_approve_rechecks_order_against_current_prod(mem_db):
    """Both sheets staged before either is promoted → both staged diffs say 0 pass→fail. Approving
    the re-appear first and then the regular sheet must be refused, not silently revert B → F."""
    seed_prod(mem_db)
    st = Store(COLLEGE, db=mem_db)
    regular, reappear = _regular_and_reappear()
    bid_reg = st.stage(regular, ok_report(), {})
    bid_re = st.stage(reappear, ok_report(), {})
    assert st.get_batch(bid_reg)["diff"]["pass_to_fail_grades"] == 0  # stale snapshot
    st.approve(bid_re, run_derive=False)

    check = st.approval_check(bid_reg)
    assert check["diff"]["pass_to_fail_grades"] == 1
    assert [n["batch_id"] for n in check["newer_promoted"]] == [bid_re]
    with pytest.raises(ApprovalOrderError, match="pass grade in production to a fail grade") as ei:
        st.approve(bid_reg, run_derive=False)
    assert ei.value.check["newer_promoted"][0]["batch_id"] == bid_re
    assert st.get_batch(bid_reg)["status"] == "staged"
    assert mem_db.scores.find_one({"roll_no": "2024UCS1001", "subject_code": "CS202"})["grade"] == "B"
    sg = mem_db.sgpas.find_one({"roll_no": "2024UCS1001", "semester": "2"})["sgpa"]
    assert sg == 7.0  # (8·4 + 6·4) / 8 — the re-appear SGPA, not the regular one

    # an explicit override still works and is recorded
    st.approve(bid_reg, allow_regression=True, run_derive=False)
    b = st.get_batch(bid_reg)
    assert b["status"] == "promoted" and b["regression_allowed"] is True
    assert b["diff_at_approve"]["pass_to_fail_grades"] == 1
    assert mem_db.scores.find_one({"roll_no": "2024UCS1001", "subject_code": "CS202"})["grade"] == "F"


def test_approve_in_publication_order_is_not_blocked(mem_db):
    seed_prod(mem_db)
    st = Store(COLLEGE, db=mem_db)
    regular, reappear = _regular_and_reappear()
    bid_reg, bid_re = st.stage(regular, ok_report(), {}), st.stage(reappear, ok_report(), {})
    st.approve(bid_reg, run_derive=False)
    assert st.approval_check(bid_re)["blocking"] == []
    st.approve(bid_re, run_derive=False)
    assert mem_db.scores.find_one({"roll_no": "2024UCS1001", "subject_code": "CS202"})["grade"] == "B"


def test_approve_blocks_older_sheet_over_newer_revision_without_fail_grades(mem_db):
    """No pass→fail involved (A+ → A), but a newer promoted revision covers the same rows."""
    seed_prod(mem_db)
    st = Store(COLLEGE, db=mem_db)
    old = _dated(make_doc([row("2024UCS1001", 2, [subj("CS201", "A")])], tag="old", source_id="old"), 1)
    rev = _dated(make_doc([row("2024UCS1001", 2, [subj("CS201", "A+")])], kind="revised", tag="rev",
                          source_id="rev"), 15)
    bid_old, bid_rev = st.stage(old, ok_report(), {}), st.stage(rev, ok_report(), {})
    st.approve(bid_rev, run_derive=False)
    with pytest.raises(ApprovalOrderError, match="newer promoted batch"):
        st.approve(bid_old, run_derive=False)
    assert mem_db.scores.find_one({"roll_no": "2024UCS1001", "subject_code": "CS201"})["grade"] == "A+"
    # the same older sheet is harmless once it changes nothing (identical data) → allowed
    same = _dated(make_doc([row("2024UCS1001", 2, [subj("CS201", "A+")])], tag="same", source_id="same"), 2)
    assert st.approval_check(st.stage(same, ok_report(), {}))["blocking"] == []


def test_dtu_sgpas_store_earned_credits_as_registered():
    """DTU prod convention: credits_registered holds the printed TC (credits earned)."""
    from resultpipe.store import prod_credit_fields

    assert prod_credit_fields("dtu", 20, 16) == {"credits_registered": 16, "credits_secured": 16}
    assert prod_credit_fields("dtu", 20, None) == {"credits_registered": 20, "credits_secured": None}
    assert prod_credit_fields("nsut", 20, 16) == {"credits_registered": 20, "credits_secured": 16}


def test_subject_catalog_uses_valid_staged_batches(mem_db):
    """Credits from validated staged batches fill codes the prod catalog lacks (printed beats inferred)."""
    from resultpipe.store import Store

    st = Store("igdtuw", db=mem_db)
    mem_db.subjects.insert_one({"subject_code": "AAA 101", "credits": 3})
    mem_db.pipeline_batches.insert_many([
        {"_id": "igdtuw-ok", "college": "igdtuw", "status": "staged", "validation": {"ok": True}},
        {"_id": "igdtuw-bad", "college": "igdtuw", "status": "staged", "validation": {"ok": False}},
    ])
    sub = lambda code, cr, src: {"subject_code": code, "credits": cr, "credits_source": src}
    mem_db.pipeline_staged.insert_many([
        {"batch_id": "igdtuw-ok", "roll_no": "r1", "semester": "3",
         "subjects": [sub("BCS 301", 4, "inferred"), sub("AAA 101", 9, "printed"), sub("HMC 301", 3, "inferred")]},
        {"batch_id": "igdtuw-ok", "roll_no": "r2", "semester": "3",
         "subjects": [sub("BCS 301", 4, "inferred"), sub("HMC 301", 2, "printed")]},
        {"batch_id": "igdtuw-bad", "roll_no": "r3", "semester": "3", "subjects": [sub("XYZ 999", 5, "inferred")]},
    ])
    cat = st.subject_catalog()
    assert cat["AAA 101"] == 3  # prod catalog wins
    assert cat["BCS 301"] == 4
    assert cat["HMC 301"] == 2  # one printed vote outweighs one inferred vote
    assert "XYZ 999" not in cat  # failed-validation batches don't contribute
    assert st.subject_catalog(include_staged=False) == {"AAA 101": 3.0}


def test_approval_plan_orders_oldest_first_regular_before_reappear(mem_db):
    from datetime import datetime, timezone

    from resultpipe.cli import approval_plan
    from resultpipe.store import Store

    d = lambda day: datetime(2026, 1, day, tzinfo=timezone.utc)
    mem_db.pipeline_batches.insert_many([
        {"_id": "b-reappear", "college": "igdtuw", "status": "staged", "validation": {"ok": True},
         "kind": "reappear", "source": {"published_at": d(5)}},
        {"_id": "b-regular", "college": "igdtuw", "status": "staged", "validation": {"ok": True},
         "kind": "regular", "source": {"published_at": d(5)}},
        {"_id": "b-old", "college": "igdtuw", "status": "staged", "validation": {"ok": True},
         "kind": "supplementary", "source": {"published_at": d(1)}},
        {"_id": "b-failed", "college": "igdtuw", "status": "staged", "validation": {"ok": False},
         "kind": "regular", "source": {"published_at": d(2)}},
        {"_id": "b-done", "college": "igdtuw", "status": "promoted", "validation": {"ok": True},
         "kind": "regular", "source": {"published_at": d(3)}},
    ])
    plan = approval_plan(Store("igdtuw", db=mem_db))
    assert [b["_id"] for b in plan] == ["b-old", "b-regular", "b-reappear"]


def test_dtu_keeps_stored_pass_and_recomputes_sgpa(mem_db):
    """Owner's DTU rule: an official sheet's F never replaces a stored pass; SGPA follows the merged grades."""
    from resultpipe import validate
    from resultpipe.models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult
    from resultpipe.store import Store

    mem_db.students.insert_one({"rollNo": "2K22/CO/381", "name": "X", "branch_code": "CO", "year_of_study": "2022"})
    mem_db.scores.insert_one({"roll_no": "2K22/CO/381", "subject_code": "CO327", "branch_code": "CO", "grade": "B+",
                              "marks": 7, "semester": "7"})
    mem_db.sgpas.insert_one({"roll_no": "2K22/CO/381", "semester": "7", "sgpa": 7.5, "credits_registered": 8,
                             "credits_secured": 8})
    store = Store("dtu", db=mem_db)
    row = StudentSemesterResult(
        roll_no="2K22/CO/381", name="X", branch_code="CO", year_of_study="2022", semester=7, sgpa=4.0,
        credits_registered=8, credits_secured=4,
        subjects=[SubjectResult("CO327", "F", 0, 4, "printed"), SubjectResult("CO329", "O", 10, 4, "printed")])
    doc = ParsedDocument(source=SourceItem(college="dtu", source_id="s", title="t", kind="regular"),
                         file_path="x", file_sha256="sha-dtu", students=[row])
    batch = store.stage(doc, validate.validate(doc, store.validation_context(doc)), {})
    chk = store.approval_check(store.get_batch(batch))
    assert chk["diff"]["pass_to_fail_grades"] == 0 and chk["diff"]["kept_stored_pass"] == 1
    summary = store.approve(batch, allow_failed_validation=True)
    assert summary["skipped"]["kept_stored_pass"] == 1
    g = {d["subject_code"]: d["grade"] for d in mem_db.scores.find()}
    assert g == {"CO327": "B+", "CO329": "O"}
    sg = mem_db.sgpas.find_one({"semester": "7"})
    assert sg["sgpa"] == round((7 * 4 + 10 * 4) / 8, 2)  # recomputed from merged grades, not the printed 4.0


def test_older_sheet_after_newer_only_raises_grades(mem_db):
    """older_raise_only: an older sheet promoted after a newer one never lowers what the newer one set;
    rows the newer batch doesn't cover merge normally."""
    from datetime import datetime, timezone

    from resultpipe import validate
    from resultpipe.models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult
    from resultpipe.store import ApprovalOrderError, Store

    for roll in ("24/PE/071", "24/PE/072"):
        mem_db.students.insert_one({"rollNo": roll, "name": roll, "branch_code": "PE", "year_of_study": "2024"})
    # prod after the NEWER summer sheet: 24/PE/071 improved to A in PE201
    mem_db.scores.insert_one({"roll_no": "24/PE/071", "subject_code": "PE201", "branch_code": "PE", "grade": "A",
                              "marks": 8, "semester": "3", "credits": 4, "credits_source": "printed"})
    mem_db.scores.insert_one({"roll_no": "24/PE/071", "subject_code": "PE203", "branch_code": "PE", "grade": "B",
                              "marks": 6, "semester": "3", "credits": 4, "credits_source": "printed"})
    mem_db.sgpas.insert_one({"roll_no": "24/PE/071", "semester": "3", "sgpa": 7.0, "credits_registered": 8,
                             "credits_secured": 8})
    mem_db.pipeline_batches.insert_one({"_id": "sum", "college": "dtu", "status": "promoted", "kind": "supplementary",
                                        "source": {"published_at": datetime(2026, 9, 16, tzinfo=timezone.utc)}})
    mem_db.pipeline_staged.insert_one({"batch_id": "sum", "roll_no": "24/PE/071", "semester": "3", "subjects": []})
    store = Store("dtu", db=mem_db)
    item = SourceItem(college="dtu", source_id="o25", title="O25 PE III", kind="regular",
                      published_at=datetime(2026, 2, 18, tzinfo=timezone.utc))
    sub = lambda c, g, m: SubjectResult(c, g, m, 4, "printed")
    rows = [StudentSemesterResult("24/PE/071", "24/PE/071", "PE", "2024", 3, sgpa=6.0, credits_registered=8,
                                  credits_secured=8, subjects=[sub("PE201", "C", 5), sub("PE203", "B+", 7)]),
            StudentSemesterResult("24/PE/072", "24/PE/072", "PE", "2024", 3, sgpa=9.0, credits_registered=8,
                                  credits_secured=8, subjects=[sub("PE201", "O", 10), sub("PE203", "A", 8)])]
    doc = ParsedDocument(source=item, file_path="x", file_sha256="sha-old", students=rows)
    batch = store.stage(doc, validate.validate(doc, store.validation_context(doc)), {})
    import pytest

    with pytest.raises(ApprovalOrderError):
        store.approve(batch)
    summary = store.approve(batch, older_raise_only=True)
    g = {(d["roll_no"], d["subject_code"]): d["grade"] for d in mem_db.scores.find()}
    assert g[("24/PE/071", "PE201")] == "A"  # newer summer A kept (older C ignored)
    assert g[("24/PE/071", "PE203")] == "B+"  # an increase from the older sheet still applies
    assert g[("24/PE/072", "PE201")] == "O"  # uncovered student merges normally
    assert mem_db.sgpas.find_one({"roll_no": "24/PE/071"})["sgpa"] == round((8 * 4 + 7 * 4) / 8, 2)
    assert mem_db.sgpas.find_one({"roll_no": "24/PE/072"})["sgpa"] == 9.0
    assert summary["raise_only_rows"] == 1


def test_promoted_rows_are_compacted_to_key_stubs(mem_db):
    """After promotion the full staged rows shrink to {batch_id, roll_no, semester}; the newer-batch
    guard still sees them, and compact_promoted is idempotent."""
    seed_prod(mem_db)
    st = Store(COLLEGE, db=mem_db)
    regular, reappear = _regular_and_reappear()
    bid_reg, bid_re = st.stage(regular, ok_report(), {}), st.stage(reappear, ok_report(), {})
    st.approve(bid_re, run_derive=False)

    stubs = st.staged_rows(bid_re)
    assert stubs and all(set(r) == {"batch_id", "roll_no", "semester", "compacted"} for r in stubs)
    assert st.get_batch(bid_re)["rows_compacted_at"] is not None
    assert "subjects" in st.staged_rows(bid_reg)[0]  # still-staged batch untouched
    assert [n["batch_id"] for n in st.approval_check(bid_reg)["newer_promoted"]] == [bid_re]
    assert st.compact_promoted() == {"batches": 0, "rows": 0}
