"""
Unit tests for the cross-module contracts fixed during integration:

* partial re-appear rows (`extra["partial"]` + `extra["sgpa_scope"] = "semester"`): DTU and IGDTUW
  re-appear sheets list only the re-taken subjects but print the whole-semester SGPA →
  credits.py never uses them as evidence or derives totals from them, validate.py skips them in
  the SGPA / totals checks (missing credits only on such rows is a warning), store.py promotes
  the printed SGPA without clobbering stored credits.
* NSUT back-paper rows with no stored semester never become the semester's SGPA.
* catalog-sourced credits don't re-label catalog entries.
* validation_context gives earlier-semester baselines (per branch for IGDTUW).
* runner records adapter-ignored items as skipped (with the reason) without fetching them.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from resultpipe import config, credits, grades, runner, validate
from resultpipe.models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult
from resultpipe.store import Store

IGDTUW_RAW = config.PIPELINE_DIR / "data" / "raw" / "igdtuw"


def _sub(college: str, code: str, grade: str, cr: float | None) -> SubjectResult:
    return SubjectResult(code, grade, grades.grade_points(college, grade), credits=cr,
                         credits_source="printed" if cr is not None else None)


def _doc(college: str, rows: list[StudentSemesterResult], kind: str = "regular", tag: str = "x") -> ParsedDocument:
    item = SourceItem(college=college, source_id=tag, title=tag, kind=kind)  # type: ignore[arg-type]
    return ParsedDocument(source=item, file_path=f"/tmp/{tag}.pdf",
                          file_sha256=hashlib.sha256(tag.encode()).hexdigest(), students=rows)


def _partial_row(college: str, roll: str, year: str, sem: int, subjects: list[SubjectResult], sgpa: float,
                 **kw) -> StudentSemesterResult:
    return StudentSemesterResult(roll_no=roll, name="N", branch_code="CSE", year_of_study=year, semester=sem,
                                 sgpa=sgpa, subjects=subjects, extra={"partial": True, "sgpa_scope": "semester"}, **kw)


# ---- credits ---------------------------------------------------------------------------------------


def test_partial_rows_are_not_credit_evidence_and_get_no_totals():
    # 30 full rows determine credits 4/2; partial rows (SGPA of the whole semester) would contradict.
    rows = []
    for i in range(30):
        g1, g2 = ["A+", "A", "B+", "B", "C+"][i % 5], ["A", "B", "C", "A+", "D"][i % 5]
        subs = [_sub("igdtuw", "BCS 101", g1, None), _sub("igdtuw", "HMC 101", g2, None)]
        gp1, gp2 = subs[0].grade_points, subs[1].grade_points
        rows.append(StudentSemesterResult(f"{i:07d}012023", "N", "CSE", "2023", 1,
                                          sgpa=round((gp1 * 4 + gp2 * 2) / 6, 2), subjects=subs))
    part = _partial_row("igdtuw", "9999999012023", "2023", 1, [_sub("igdtuw", "BCS 101", "D", None)], 8.4)
    doc = _doc("igdtuw", rows + [part])
    rep = credits.infer_credits(doc)
    assert rep["subjects"]["BCS 101"]["credits"] == 4 and rep["subjects"]["HMC 101"]["credits"] == 2
    assert part.subjects[0].credits == 4  # still filled from the solved value
    assert part.credits_registered is None and part.credits_secured is None  # totals not derived
    assert rows[0].credits_registered == 6


def test_validate_skips_partial_rows_and_downgrades_missing_credits():
    full = StudentSemesterResult("00101012023", "N", "CSE", "2023", 3, sgpa=9.0,
                                 subjects=[_sub("igdtuw", "BCS 301", "A", 4)])
    part = _partial_row("igdtuw", "00201012023", "2023", 3, [_sub("igdtuw", "BCS 205", "C", None)], 7.9)
    rep = validate.validate(_doc("igdtuw", [full, part], kind="reappear"))
    checks = {c.name: c for c in rep.checks}
    assert checks["sgpa_recompute"].ok and checks["sgpa_recompute"].data["partial_rows"] == 1
    assert checks["totals_consistent"].ok
    assert not checks["credits_present"].ok and checks["credits_present"].severity == "warning"
    assert rep.ok
    # the same gap on a full row is still an error
    full.subjects.append(_sub("igdtuw", "BCS 303", "B", None))
    rep2 = validate.validate(_doc("igdtuw", [full, part], kind="reappear"))
    assert next(c for c in rep2.checks if c.name == "credits_present").severity == "error" and not rep2.ok


@pytest.mark.skipif(not (IGDTUW_RAW / "2063.pdf").exists() or not (IGDTUW_RAW / "2016.pdf").exists(),
                    reason="IGDTUW PDFs not cached")
def test_igdtuw_reappear_sheet_rows_flagged_partial_and_validate():
    from resultpipe.colleges import igdtuw

    rea = igdtuw.parse(IGDTUW_RAW / "2063.pdf", SourceItem(college="igdtuw", source_id="2063", title="t",
                                                            kind="reappear"))
    assert rea.students and all(s.extra.get("partial") and s.extra["sgpa_scope"] == "semester" for s in rea.students)
    credits.infer_credits(rea)
    assert validate.validate(rea).ok  # was 4/143 SGPA matches → error before the partial flag
    # unknown kind (manual ingest): detected from the blank cells
    unk = igdtuw.parse(IGDTUW_RAW / "2063.pdf", SourceItem(college="igdtuw", source_id="2063", title="t"))
    assert all(s.extra.get("partial") for s in unk.students)
    reg = igdtuw.parse(IGDTUW_RAW / "2016.pdf", SourceItem(college="igdtuw", source_id="2016", title="t",
                                                            kind="regular"))
    assert not any(s.extra.get("partial") for s in reg.students)


# ---- store -----------------------------------------------------------------------------------------


def _seed_semester(db, roll: str, sem: str, sgpa: float, codes: dict[str, str], cr: int = 20) -> None:
    db.students.insert_one({"rollNo": roll, "name": "N", "branch_code": "UCS", "cgpa": sgpa, "rank": 1,
                            "credits_completed": cr, "percentile": 100, "year_of_study": roll[:4],
                            "branch_rank": 1, "profile_views": 0})
    db.sgpas.insert_one({"roll_no": roll, "semester": sem, "sgpa": sgpa, "credits_registered": cr,
                         "credits_secured": cr})
    db.scores.insert_many([{"roll_no": roll, "subject_code": c, "branch_code": "UCS", "grade": g,
                            "marks": grades.grade_points("nsut", g), "semester": sem} for c, g in codes.items()])


def _ok() -> validate.ValidationReport:
    r = validate.ValidationReport()
    r.add("x", True)
    return r


def test_store_promotes_semester_scope_sgpa_without_touching_registered_credits(mem_db):
    _seed_semester(mem_db, "2024UCS1001", "2", 6.0, {"CS201": "F", "CS202": "A"})
    row = StudentSemesterResult("2024UCS1001", "N", "UCS", "2024", 2, sgpa=7.4, credits_secured=20,
                                subjects=[_sub("nsut", "CS201", "B", 4)],
                                extra={"partial": True, "sgpa_scope": "semester"})
    st = Store("nsut", db=mem_db)
    bid = st.stage(_doc("nsut", [row], kind="reappear", tag="re"), _ok(), {})
    st.approve(bid, run_derive=False)
    sg = mem_db.sgpas.find_one({"roll_no": "2024UCS1001", "semester": "2"})
    assert sg["sgpa"] == 7.4 and sg["credits_registered"] == 20 and sg["credits_secured"] == 20
    assert mem_db.scores.find_one({"roll_no": "2024UCS1001", "subject_code": "CS201"})["grade"] == "B"
    assert mem_db.scores.find_one({"roll_no": "2024UCS1001", "subject_code": "CS202"})["grade"] == "A"


def test_store_backlog_row_without_stored_semester_keeps_no_partial_sgpa(mem_db):
    _seed_semester(mem_db, "2023UCS1001", "1", 8.0, {"CS101": "A"})  # sem 2 not stored
    row = StudentSemesterResult("2023UCS1001", "N", "UCS", "2023", 2, sgpa=0.0, credits_registered=4,
                                credits_secured=0, subjects=[_sub("nsut", "CS201", "F", 4)],
                                extra={"row_type": "backlog"})
    st = Store("nsut", db=mem_db)
    summary = st.approve(st.stage(_doc("nsut", [row], tag="bk"), _ok(), {}), run_derive=False)
    assert mem_db.sgpas.find_one({"roll_no": "2023UCS1001", "semester": "2"}) is None
    assert summary["skipped"]["backlog_sgpa_without_stored_semester"] == 1
    assert mem_db.scores.find_one({"roll_no": "2023UCS1001", "subject_code": "CS201", "semester": "2"})


def test_catalog_sourced_credits_do_not_relabel_catalog(mem_db):
    mem_db.subjects.insert_one({"subject_code": "CS201", "credits": 3, "credits_source": "inferred",
                                "semesters": ["2"], "branches": ["UCS"]})
    sub = _sub("nsut", "CS201", "A", 3)
    sub.credits_source = "catalog"
    row = StudentSemesterResult("2024UCS1009", "N", "UCS", "2024", 2, sgpa=8.0, subjects=[sub])
    st = Store("nsut", db=mem_db)
    st.approve(st.stage(_doc("nsut", [row], tag="cat"), _ok(), {}), run_derive=False)
    d = mem_db.subjects.find_one({"subject_code": "CS201"})
    assert d["credits"] == 3 and d["credits_source"] == "inferred"


def test_validation_context_earlier_semester_baselines(mem_db):
    for i in range(3):
        _seed_semester(mem_db, f"2024UCS100{i}", "1", 8.0, {"CS101": "A"})
    st = Store("nsut", db=mem_db)
    row = StudentSemesterResult("2024UCS1000", "N", "UCS", "2024", 2, sgpa=8.0, subjects=[_sub("nsut", "X", "A", 4)])
    ctx = st.validation_context(_doc("nsut", [row]))
    assert ctx["existing_semester_counts"] == {("2024", 2): 0, ("2024", 1): 3}
    # IGDTUW: per branch
    mem_db.students.update_many({}, {"$set": {"branch_code": "CSE"}})
    ig = Store("igdtuw", db=mem_db)
    row.branch_code = "CSE"
    assert ig.validation_context(_doc("igdtuw", [row]))["existing_semester_counts"] == {
        ("2024", 2, "CSE"): 0, ("2024", 1, "CSE"): 3}


# ---- runner ----------------------------------------------------------------------------------------


class _IgnoringAdapter:
    def __init__(self) -> None:
        self.fetched: list[str] = []
        self.moved: list[tuple[str, str | None]] = []

    def fetch(self, item, dest_dir):  # must not be called for ignored items
        self.fetched.append(item.source_id)
        raise AssertionError("fetched an ignored item")

    def parse(self, path, item):  # pragma: no cover
        raise AssertionError

    def move_processed(self, item, *, category=None):
        self.moved.append((item.source_id, category))


def test_runner_records_ignored_items_as_skipped_without_fetching(mem_db):
    adapter = _IgnoringAdapter()
    item = SourceItem(college="dtu", source_id="abc", title="Notice.pdf", kind="unknown",
                      meta={"ignored_reason": "a notice, not a result"})
    st = Store("dtu", db=mem_db)
    r = runner.process_item(st, adapter, item)
    assert r["status"] == "skipped" and r["reason"] == "ignored: a notice, not a result"
    assert adapter.fetched == [] and adapter.moved == [("abc", "ignored")]
    src = mem_db.pipeline_sources.find_one({"source_id": "abc"})
    assert src["status"] == "skipped" and src["reason"].startswith("ignored:")
    assert "abc" in st.seen_source_ids()


def test_runner_uses_adapter_ignored_warning_as_skip_reason(mem_db, tmp_path):
    f = tmp_path / "x.pdf"
    f.write_bytes(b"%PDF-1.4 x")

    class A(_IgnoringAdapter):
        def parse(self, path, item):
            return ParsedDocument(source=item, file_path=str(path), file_sha256="", students=[],
                                  warnings=["ignored: M.Tech result"])

    r = runner.process_item(Store("dtu", db=mem_db), A(), SourceItem(college="dtu", source_id="m", title="t"),
                            path=Path(f))
    assert r["status"] == "skipped" and r["reason"] == "ignored: M.Tech result"


# ---- validate: NSUT lateral rolls ------------------------------------------------------------------


def test_nsut_lateral_roll_numbers_pass_roll_format():
    assert validate.roll_year("nsut", "2024LCE9001") == "2024"
    assert validate.roll_year("nsut", "2024UBT1002") == "2024"
    assert validate.roll_year("nsut", "2024XCE9001") is None


NSUT_LATERAL = config.PIPELINE_DIR / "data" / "raw" / "nsut" / "18T4AzONlWr-yG-q7QCL0XnFcTslQ0AY2.pdf"


@pytest.mark.skipif(not NSUT_LATERAL.exists(), reason="NSUT lateral gazette not downloaded")
def test_real_nsut_lateral_gazette_validates():
    from resultpipe.colleges import nsut

    doc = nsut.parse(NSUT_LATERAL, SourceItem(college="nsut", source_id=NSUT_LATERAL.stem, kind="lateral",
                                              title="B Tech Lateral Sem 3 2025-26", semester=3,
                                              meta={"link_type": "drive_folder_file"}))
    credits.infer_credits(doc)
    rep = validate.validate(doc)
    assert len(doc.students) == 33 and rep.ok, [c for c in rep.checks if not c.ok]


def test_diff_flags_pass_to_fail_regressions(mem_db):
    _seed_semester(mem_db, "2024UCS1001", "2", 7.0, {"CS201": "B"})
    row = StudentSemesterResult("2024UCS1001", "N", "UCS", "2024", 2, sgpa=0.0,
                                subjects=[_sub("nsut", "CS201", "F", 4)])
    diff, _ = Store("nsut", db=mem_db, read_only=True).diff_against_prod([row])
    assert diff["pass_to_fail_grades"] == 1 and diff["changed_grades"] == 1


def _backlog_row(roll: str = "2023UCS1001", sem: int = 3) -> StudentSemesterResult:
    return StudentSemesterResult(roll, "N", "UCS", roll[:4], sem, sgpa=6.0, credits_registered=4,
                                 credits_secured=4, subjects=[_sub("nsut", "CS301", "B", 4)],
                                 extra={"row_type": "backlog"})


def test_store_backlog_row_reapproved_never_becomes_semester_sgpa(mem_db):
    """Regression: the back-paper guard used to key on 'no stored scores', so after the first
    approve stored the back-paper scores, a second batch with the same row (rectified gazette,
    later back paper) wrote its partial SGPA/TOT CR as the whole semester's sgpas row."""
    _seed_semester(mem_db, "2023UCS1001", "1", 8.0, {"CS101": "A"})  # sem 3 not stored
    st = Store("nsut", db=mem_db)
    s1 = st.approve(st.stage(_doc("nsut", [_backlog_row()], tag="bk1"), _ok(), {}), run_derive=False)
    assert s1["skipped"]["backlog_sgpa_without_stored_semester"] == 1
    s2 = st.approve(st.stage(_doc("nsut", [_backlog_row()], tag="bk2"), _ok(), {}), run_derive=False)
    assert s2["skipped"]["backlog_sgpa_without_stored_semester"] == 1
    assert mem_db.sgpas.find_one({"roll_no": "2023UCS1001", "semester": "3"}) is None
    assert mem_db.scores.count_documents({"roll_no": "2023UCS1001", "semester": "3"}) == 1


def test_store_backlog_reapprove_after_crash_between_score_and_sgpa_writes(mem_db):
    """A crash after the score upserts but before the sgpa upserts leaves the batch 'approved';
    re-running approve must still not turn the back-paper SGPA into the semester's SGPA."""
    _seed_semester(mem_db, "2023UCS1001", "1", 8.0, {"CS101": "A"})
    st = Store("nsut", db=mem_db)
    bid = st.stage(_doc("nsut", [_backlog_row()], tag="bk-crash"), _ok(), {})
    for r in st.staged_rows(bid):  # the score writes of the crashed first attempt
        for s in r["subjects"]:
            mem_db.scores.insert_one({"roll_no": r["roll_no"], "subject_code": s["subject_code"], "branch_code": "UCS",
                                      "grade": s["grade"], "marks": s["marks"], "semester": r["semester"]})
    mem_db.pipeline_batches.update_one({"_id": bid}, {"$set": {"status": "approved"}})
    summary = st.approve(bid, run_derive=False)
    assert summary["skipped"]["backlog_sgpa_without_stored_semester"] == 1
    assert mem_db.sgpas.find_one({"roll_no": "2023UCS1001", "semester": "3"}) is None


def test_store_backlog_row_covering_stored_semester_updates_sgpa(mem_db):
    """With a real stored semester (sgpa row) that the back-paper row fully covers, its printed
    SGPA is the semester's SGPA and is promoted as before."""
    _seed_semester(mem_db, "2023UCS1001", "3", 0.0, {"CS301": "F"}, cr=4)
    st = Store("nsut", db=mem_db)
    s = st.approve(st.stage(_doc("nsut", [_backlog_row()], tag="bk-cover"), _ok(), {}), run_derive=False)
    assert "backlog_sgpa_without_stored_semester" not in s["skipped"]
    assert mem_db.sgpas.find_one({"roll_no": "2023UCS1001", "semester": "3"})["sgpa"] == 6.0
