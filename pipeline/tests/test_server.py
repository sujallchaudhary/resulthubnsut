"""
Tests for the local Pipeline API (resultpipe/server.py) — docs/ADMIN_API.md.

Everything runs against the throwaway `mem_db` (prod + staging in one DB) with a temp inbox, raw
dir and lock file. Long operations (watch, backfill, restage) are faked; approve runs the real
Store.approve against mem_db only.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from resultpipe import cli, config, grades, runner, server
from resultpipe.models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult, ValidationReport
from resultpipe.store import ApprovalOrderError, Store

TOKEN = "test-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ORIGIN = "https://www.resulthubnsut.com"
REAL_PAGE = Path(__file__).resolve().parent.parent / "data" / "raw" / "dtu" / "result_page_2026-12-18.html"

LIST_KEYS = {"batch_id", "college", "status", "kind", "title", "semesters", "years", "students", "valid",
             "failed_checks", "diff", "published_at", "created_at", "promoted_at"}
DIFF_KEYS = {"new_students", "new_student_semesters", "changed_grades", "pass_to_fail_grades", "changed_sgpas"}
JOB_KEYS = {"id", "type", "params", "status", "started_at", "finished_at", "result", "error"}


# ---- builders ---------------------------------------------------------------------------------------


def subj(college: str, code: str, grade: str, credits: float = 4) -> SubjectResult:
    return SubjectResult(subject_code=code, grade=grade, grade_points=grades.grade_points(college, grade),
                         credits=credits, credits_source="printed")


def row(college: str, roll: str, sem: int, year: str, branch: str, subjects: list[SubjectResult],
        name: str = "STUDENT") -> StudentSemesterResult:
    cr = sum(s.credits or 0 for s in subjects)
    sgpa = round(sum((s.grade_points or 0) * (s.credits or 0) for s in subjects) / cr, 2)
    return StudentSemesterResult(roll_no=roll, name=name, branch_code=branch, year_of_study=year, semester=sem,
                                 sgpa=sgpa, credits_registered=cr, credits_secured=cr, subjects=subjects)


def doc(college: str, rows: list[StudentSemesterResult], tag: str, kind: str = "regular",
        published: str = "2026-06-01") -> ParsedDocument:
    from datetime import datetime, timezone

    item = SourceItem(college=college, source_id=f"src-{tag}", title=f"Result {tag}", kind=kind,  # type: ignore[arg-type]
                      url="https://example.invalid/x.pdf", semester=rows[0].semester,
                      published_at=datetime.fromisoformat(published).replace(tzinfo=timezone.utc),
                      meta={"filename": f"{tag}.pdf"})
    return ParsedDocument(source=item, file_path=f"/tmp/{tag}.pdf", file_sha256=hashlib.sha256(tag.encode()).hexdigest(),
                          exam_session="MAY 2026", students=rows, warnings=[f"warning for {tag}"])


def report(ok: bool = True) -> ValidationReport:
    r = ValidationReport()
    r.add("sgpa_recompute", ok, "100% match" if ok else "61% match", severity="error")
    r.add("names", True, severity="warning")
    return r


CREDITS = {"groups": [{"semester": 2, "subjects": ["CS201"], "credits": [4], "weak_subjects": ["CS299"]}],
           "unresolved": [{"subject_code": "XX1", "semester": 2, "reason": "n/a"}]}


def seed(db) -> dict:
    """Prod rows for nsut sem 1 + three staged batches (two nsut, one dtu)."""
    db.students.insert_many([
        {"rollNo": "2024UCS1001", "name": "ALICE", "branch_code": "UCS", "year_of_study": "2024", "cgpa": 8.0},
        {"rollNo": "2024UCS1002", "name": "BOB", "branch_code": "UCS", "year_of_study": "2024", "cgpa": 9.0},
    ])
    db.sgpas.insert_many([{"roll_no": r, "semester": "1", "sgpa": 8.0, "credits_registered": 4, "credits_secured": 4}
                          for r in ("2024UCS1001", "2024UCS1002")])
    db.scores.insert_many([{"roll_no": r, "subject_code": "CS101", "grade": "A", "marks": 8, "semester": "1",
                            "branch_code": "UCS"} for r in ("2024UCS1001", "2024UCS1002")])
    nsut = Store("nsut", db=db)
    good = nsut.stage(doc("nsut", [row("nsut", "2024UCS1001", 2, "2024", "UCS", [subj("nsut", "CS201", "A")], "ALICE"),
                                   row("nsut", "2024UCS1002", 2, "2024", "UCS", [subj("nsut", "CS201", "A+")], "BOB")],
                          "good"), report(True), CREDITS)
    bad = nsut.stage(doc("nsut", [row("nsut", "2024UCS1003", 2, "2024", "UCS", [subj("nsut", "CS201", "B")], "CAROL")],
                         "bad", published="2026-06-02"), report(False), {})
    dtu = Store("dtu", db=db).stage(doc("dtu", [row("dtu", "23/CS/001", 4, "2023", "CS", [subj("dtu", "CO202", "A")])],
                                        "dtu1", kind="reappear"), report(True), {})
    return {"good": good, "bad": bad, "dtu": dtu}


# ---- fixtures ---------------------------------------------------------------------------------------


@pytest.fixture
def env(mem_db, monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setattr(runner, "setup_logging", lambda **kw: None)
    monkeypatch.setattr(config, "RAW_DIR", tmp_path / "raw")
    monkeypatch.setattr(config, "DTU_INBOX_DIR", tmp_path / "inbox")
    monkeypatch.delenv("PIPELINE_ADMIN_ORIGINS", raising=False)
    (tmp_path / "raw" / "dtu").mkdir(parents=True)
    (tmp_path / "inbox").mkdir()
    ids = seed(mem_db)
    app = server.create_app(token=TOKEN, store_factory=lambda c: Store(c, db=mem_db), db_factory=lambda c: mem_db,
                            jobs_db=mem_db)
    client = TestClient(app, base_url="http://127.0.0.1:8787")
    yield type("Env", (), {"db": mem_db, "client": client, "app": app, "ids": ids, "tmp": tmp_path})
    app.state.jobs.stop()


def get(env, path, **kw):
    r = env.client.get(path, headers=AUTH, **kw)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["success"] is True and set(body) == {"success", "data", "message"}
    return body["data"]


def post(env, path, json=None, status=200, **kw):
    r = env.client.post(path, headers=AUTH, json=json, **kw)
    assert r.status_code == status, r.text
    return r.json()


def wait_job(env, job_id, statuses=("done", "failed"), timeout=15.0) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        j = get(env, f"/api/jobs/{job_id}")
        if j["status"] in statuses:
            return j
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} never reached {statuses}: {j}")


# ---- auth / CORS -------------------------------------------------------------------------------------


def test_health_needs_no_auth(env):
    r = env.client.get("/api/health")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["ok"] is True and d["colleges"] == ["nsut", "dtu", "igdtuw"]
    assert d["busy"] is False and d["current_job"] is None and d["version"] and d["staging_uri"]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-token"}, {"Authorization": TOKEN},
                                     {"Authorization": f"Basic {TOKEN}"}])
def test_auth_rejects_missing_or_wrong_token(env, headers):
    for path in ("/api/batches", "/api/jobs", "/api/dtu/inbox"):
        r = env.client.get(path, headers=headers)
        assert r.status_code == 401
        assert r.json() == {"success": False, "data": None, "message": "Unauthorized"}
    r = env.client.post("/api/watch", headers=headers, json={})
    assert r.status_code == 401


def test_auth_ok(env):
    assert isinstance(get(env, "/api/batches"), list)


def test_unknown_route_and_host(env):
    r = env.client.get("/api/nope", headers=AUTH)
    assert r.status_code == 404 and r.json()["success"] is False
    r = TestClient(env.app, base_url="http://evil.example").get("/api/health")
    assert r.status_code == 400  # DNS-rebinding guard: only loopback Host headers


def test_cors_preflight_with_private_network_header(env):
    r = env.client.options("/api/batches/x/approve", headers={
        "Origin": ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization, content-type",
        "Access-Control-Request-Private-Network": "true"})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == ORIGIN
    assert r.headers["access-control-allow-private-network"] == "true"
    allowed_headers = r.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed_headers and "content-type" in allowed_headers
    assert {"GET", "POST", "OPTIONS"} <= {m.strip() for m in r.headers["access-control-allow-methods"].split(",")}

    # simple request from an allowed origin carries the CORS header, also on 401
    r = env.client.get("/api/batches", headers={"Origin": "http://localhost:3000"})
    assert r.status_code == 401 and r.headers["access-control-allow-origin"] == "http://localhost:3000"

    r = env.client.options("/api/batches", headers={"Origin": "https://evil.example",
                                                    "Access-Control-Request-Method": "GET"})
    assert r.status_code == 400 and "access-control-allow-origin" not in r.headers


def test_cors_default_and_env_origins(monkeypatch):
    monkeypatch.delenv("PIPELINE_ADMIN_ORIGINS", raising=False)
    assert server.allowed_origins() == ["https://www.resulthubnsut.com", "https://resulthubnsut.com",
                                        "http://localhost:3000"]
    monkeypatch.setenv("PIPELINE_ADMIN_ORIGINS", "http://a.test, http://b.test/")
    assert server.allowed_origins() == ["http://a.test", "http://b.test"]


def test_token_file_created_once_with_mode_600(tmp_path, monkeypatch):
    monkeypatch.delenv("PIPELINE_ADMIN_TOKEN", raising=False)
    p = tmp_path / "admin_token"
    tok, where = server.load_or_create_token(p)
    assert len(tok) >= 40 and where == str(p) and (p.stat().st_mode & 0o777) == 0o600
    assert server.load_or_create_token(p)[0] == tok
    monkeypatch.setenv("PIPELINE_ADMIN_TOKEN", "from-env-token-123456")
    assert server.load_or_create_token(p) == ("from-env-token-123456", "env PIPELINE_ADMIN_TOKEN")


def test_serve_refuses_non_loopback(capsys):
    assert server.serve(host="0.0.0.0", port=8799) == 2
    assert "only listens on 127.0.0.1" in capsys.readouterr().out


# ---- batches -----------------------------------------------------------------------------------------


def test_list_batches_shape_and_filters(env):
    rows = get(env, "/api/batches")
    assert len(rows) == 3
    for b in rows:
        assert LIST_KEYS <= set(b) and set(b["diff"]) == DIFF_KEYS
        assert b["created_at"].endswith("Z") and b["published_at"].endswith("Z")
    good = next(b for b in rows if b["batch_id"] == env.ids["good"])
    assert good["valid"] is True and good["failed_checks"] == [] and good["students"] == 2
    assert good["semesters"] == [2] and good["years"] == ["2024"] and good["diff"]["new_student_semesters"] == 2
    bad = next(b for b in rows if b["batch_id"] == env.ids["bad"])
    assert bad["valid"] is False and bad["failed_checks"] == ["sgpa_recompute"]

    assert {b["batch_id"] for b in get(env, "/api/batches", params={"college": "dtu"})} == {env.ids["dtu"]}
    assert {b["batch_id"] for b in get(env, "/api/batches", params={"valid": "false"})} == {env.ids["bad"]}
    assert len(get(env, "/api/batches", params={"status": "staged", "college": "nsut"})) == 2
    assert get(env, "/api/batches", params={"status": "promoted"}) == []
    assert {b["batch_id"] for b in get(env, "/api/batches", params={"q": "result BAD"})} == {env.ids["bad"]}
    assert env.client.get("/api/batches", params={"college": "xyz"}, headers=AUTH).status_code == 400
    assert env.client.get("/api/batches", params={"status": "nope"}, headers=AUTH).status_code == 400


def test_batch_detail_shape(env):
    d = get(env, f"/api/batches/{env.ids['good']}")
    assert LIST_KEYS <= set(d)
    assert d["validation"]["ok"] is True
    assert set(d["validation"]["checks"][0]) == {"name", "ok", "severity", "detail"}
    assert d["credits"]["groups"][0]["subjects"] == ["CS201"]
    assert d["credits"]["unresolved"][0]["subject_code"] == "XX1" and d["credits"]["weak_subjects"] == ["CS299"]
    assert d["live_diff"]["blocking_reasons"] == [] and d["live_diff"]["new_student_semesters"] == 2
    assert d["warnings"] == ["warning for good"]
    assert set(d["source"]) == {"title", "url", "published_at", "kind", "meta"}
    assert d["source"]["kind"] == "regular" and d["file_path"] == "/tmp/good.pdf"
    # unique prefix works like the CLI; unknown id → 404 envelope
    assert get(env, f"/api/batches/{env.ids['dtu'][:10]}")["batch_id"] == env.ids["dtu"]
    r = env.client.get("/api/batches/nsut-doesnotexist", headers=AUTH)
    assert r.status_code == 404 and r.json()["success"] is False


def test_batch_rows(env):
    d = get(env, f"/api/batches/{env.ids['good']}/rows")
    assert d["total"] == 2 and len(d["rows"]) == 2
    r = d["rows"][0]
    assert set(r) >= {"roll_no", "name", "branch_code", "year_of_study", "semester", "sgpa", "credits_registered",
                      "credits_secured", "is_lateral", "partial", "subjects", "diff"}
    assert r["roll_no"] == "2024UCS1001" and r["semester"] == "2" and r["partial"] is False
    assert set(r["subjects"][0]) == {"subject_code", "grade", "marks", "credits", "credits_source"}
    assert r["diff"]["status"] == "new_semester"
    d = get(env, f"/api/batches/{env.ids['good']}/rows", params={"limit": 1, "offset": 1})
    assert d["total"] == 2 and [x["roll_no"] for x in d["rows"]] == ["2024UCS1002"]
    d = get(env, f"/api/batches/{env.ids['good']}/rows", params={"q": "alice"})
    assert d["total"] == 1 and d["rows"][0]["name"] == "ALICE"


def test_reject(env):
    bid = env.ids["bad"]
    assert post(env, f"/api/batches/{bid}/reject", json={}, status=400)["message"] == "reason is required"
    body = post(env, f"/api/batches/{bid}/reject", json={"reason": "duplicate"})
    assert body["data"] == {"batch_id": bid, "status": "rejected"}
    b = env.db.pipeline_batches.find_one({"_id": bid})
    assert b["status"] == "rejected" and b["reason"] == "duplicate"
    assert get(env, f"/api/batches/{bid}")["live_diff"] is None
    env.db.pipeline_batches.update_one({"_id": env.ids["good"]}, {"$set": {"status": "promoted"}})
    assert post(env, f"/api/batches/{env.ids['good']}/reject", json={"reason": "x"}, status=409)["success"] is False


def test_approve_all_plan(env):
    d = get(env, "/api/approve-all/plan", params={"college": "nsut"})
    assert d["failed_validation"] == 1 and [b["batch_id"] for b in d["batches"]] == [env.ids["good"]]
    assert LIST_KEYS <= set(d["batches"][0])
    assert env.client.get("/api/approve-all/plan", headers=AUTH).status_code == 400


def test_runs_and_sources(env):
    st = Store("nsut", db=env.db)
    run_id = st.start_run("watch")
    st.finish_run(run_id, {"status": "ok", "discovered": 1, "staged": ["x"]})
    st.record_source(SourceItem(college="nsut", source_id="s1", title="Gazette", kind="regular", semester=3),
                     "failed", error="boom")
    runs = get(env, "/api/runs", params={"college": "nsut"})
    assert runs[0]["run_id"] == run_id and set(runs[0]) >= {"run_id", "college", "kind", "started_at",
                                                             "finished_at", "summary"}
    assert runs[0]["summary"]["discovered"] == 1
    src = get(env, "/api/sources", params={"college": "nsut", "status": "failed"})
    assert len(src) == 1
    assert set(src[0]) >= {"source_id", "college", "title", "kind", "semester", "status", "attempts", "last_error",
                           "published_at", "updated_at"}
    assert src[0]["attempts"] == 1 and src[0]["last_error"] == "boom" and src[0]["college"] == "nsut"
    assert len(get(env, "/api/runs", params={"limit": 1})) == 1


# ---- DTU inbox / upload / todo -------------------------------------------------------------------------


def _pdf_bytes() -> bytes:
    return b"%PDF-1.4\n% fake test pdf\n%%EOF\n"


def test_upload_rejects_bad_files(env):
    inbox = Path(config.DTU_INBOX_DIR)
    for name in ("virus.exe", "../../evil.pdf", "..\\evil.pdf", "noext", ".pdf"):
        r = env.client.post("/api/dtu/upload", headers=AUTH, files=[("files[]", (name, _pdf_bytes(), "application/pdf"))])
        assert r.status_code == 400, (name, r.text)
        assert r.json()["success"] is False
    # one bad file → nothing is written
    r = env.client.post("/api/dtu/upload", headers=AUTH, files=[
        ("files[]", ("ok.pdf", _pdf_bytes(), "application/pdf")), ("files[]", ("bad.exe", b"MZ", "x/y"))])
    assert r.status_code == 400
    assert [p for p in inbox.rglob("*") if p.is_file()] == []
    assert not (env.tmp / "evil.pdf").exists()
    assert env.client.post("/api/dtu/upload", headers=AUTH, data={"x": "1"}).status_code == 400


def test_upload_size_limit(env, monkeypatch):
    monkeypatch.setattr(server, "MAX_UPLOAD_BYTES", 10)
    r = env.client.post("/api/dtu/upload", headers=AUTH, files=[("files[]", ("big.pdf", b"x" * 11, "application/pdf"))])
    assert r.status_code == 413
    assert list(Path(config.DTU_INBOX_DIR).iterdir()) == []  # temp file cleaned up


def test_upload_accepts_pdf_and_zip(env):
    files = [("files[]", ("E26 BTECH II CS 1970.pdf", _pdf_bytes(), "application/pdf")),
             ("files[]", ("more.ZIP", b"PK\x05\x06" + b"\0" * 18, "application/zip"))]
    r = env.client.post("/api/dtu/upload", headers=AUTH, files=files)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["saved"] == ["E26 BTECH II CS 1970.pdf", "more.zip"]
    inbox = Path(config.DTU_INBOX_DIR)
    assert (inbox / "E26 BTECH II CS 1970.pdf").read_bytes() == _pdf_bytes()
    assert not [p for p in inbox.iterdir() if p.name.startswith(".upload-")]
    assert isinstance(d["inbox"], list)
    row = next(x for x in d["inbox"] if x["file"] == "E26 BTECH II CS 1970.pdf")
    assert set(row) >= {"file", "sha", "program", "semester", "branch", "kind", "exam_session", "batches", "state",
                        "ignored_reason"}
    # same name, same bytes → kept once; same name, other bytes → suffixed, never overwritten
    r = env.client.post("/api/dtu/upload", headers=AUTH, files=[("files[]", ("E26 BTECH II CS 1970.pdf", _pdf_bytes(), "application/pdf"))])
    assert r.json()["data"]["saved"] == ["E26 BTECH II CS 1970.pdf"]
    other = _pdf_bytes() + b"x"
    r = env.client.post("/api/dtu/upload", headers=AUTH, files=[("files[]", ("E26 BTECH II CS 1970.pdf", other, "application/pdf"))])
    name = r.json()["data"]["saved"][0]
    assert name.startswith("E26 BTECH II CS 1970-") and (inbox / name).read_bytes() == other
    assert get(env, "/api/dtu/inbox") and all("batches" in x for x in get(env, "/api/dtu/inbox"))


def test_safe_upload_name():
    assert server.safe_upload_name("Result (3).pdf") == "Result (3).pdf"
    assert server.safe_upload_name("a<b>|c.PDF") == "a_b__c.pdf"
    with pytest.raises(server.ApiError):
        server.safe_upload_name("../x.pdf")


SAMPLE_PAGE = """<html><body><table>
<tr><td><b>May-26(E-26)</b></td><td>
 B.Tech. II Sem Regular (23,24,25 Batch) : <a href="result_2026/E26_BTECH_II_CS_1970.pdf">CS</a>&nbsp;
 <!--<a href="result_2026/E26_BTECH_II_EC_1970.pdf">EC</a>-->
 <a href="result_2026/E26_BTECH_II_IT_1970.pdf">IT</a><br>
 B.Tech. IV Sem Re-appear : <a href="result_2026/E26_RE_BTECH_BT_4_1966.pdf">BT</a>
 <a href="result_2026/E26_REV_BTECH_EC_II_1985.pdf">EC rev</a>
 <a href="result_2026/E26_CON_BTECH_P1_1950.pdf">Consolidated</a>
 <a href="result_2026/E26_MTECH_STE_II_R1_1989.pdf">MTech</a>
</td></tr>
<tr><td><b>Jul-26(Summer-2026)</b></td><td>B.Tech.(2K21/2K22 Batch): <a href="result_2026/SUM26_BTECH_2122_AE_1977.pdf">AE</a></td></tr>
<tr><td><b>------</b></td><td>Revised Result B.Tech.(EE) : <a href="result_2026/E26_REV_BTECH_EE_IV_1986.pdf">IV Sem</a></td></tr>
<tr><td><b>Dec-24</b></td><td>B.Tech : <a href="result_2025/O24_BTECH_III_CS_1800.pdf">CS</a></td></tr>
</table></body></html>"""


def test_parse_results_page():
    items = server.parse_results_page(SAMPLE_PAGE)
    names = [i["filename"] for i in items]
    assert names == ["E26_BTECH_II_CS_1970.pdf", "E26_BTECH_II_IT_1970.pdf", "E26_RE_BTECH_BT_4_1966.pdf",
                     "E26_REV_BTECH_EC_II_1985.pdf", "SUM26_BTECH_2122_AE_1977.pdf", "E26_REV_BTECH_EE_IV_1986.pdf"]
    cs = items[0]
    assert cs == {"filename": "E26_BTECH_II_CS_1970.pdf", "url": "https://exam.dtu.ac.in/result_2026/E26_BTECH_II_CS_1970.pdf",
                  "session": "E26", "kind": "regular", "semester": 2, "branch": "CS",
                  "group": "May-26(E-26) — B.Tech. II Sem Regular (23,24,25 Batch)", "batches": None}
    assert (items[2]["kind"], items[2]["semester"], items[2]["branch"]) == ("reappear", 4, "BT")
    assert items[2]["group"].endswith("B.Tech. IV Sem Re-appear")
    assert (items[3]["kind"], items[3]["semester"], items[3]["branch"]) == ("revised", 2, "EC")
    assert (items[4]["kind"], items[4]["branch"], items[4]["batches"]) == ("supplementary", "AE", ["2021", "2022"])
    assert items[5]["group"] == "Revised Result B.Tech.(EE)" and (items[5]["semester"], items[5]["branch"]) == (4, "EE")
    assert "O24_BTECH_III_CS_1800.pdf" in [i["filename"] for i in server.parse_results_page(SAMPLE_PAGE, all_sessions=True)]


def test_todo_from_real_saved_page(env):
    if not REAL_PAGE.exists():
        pytest.skip("saved DTU results page not available")
    pages = env.tmp / "raw" / "dtu"
    shutil.copy(REAL_PAGE, pages / REAL_PAGE.name)
    d = get(env, "/api/dtu/todo")
    assert d["page_saved_at"].endswith("Z") and d["page_file"] == REAL_PAGE.name
    items = d["items"]
    names = {i["filename"] for i in items}
    assert len(items) > 150 and d["listed"] == len(items) and d["ingested"] == 0
    assert all(set(i) >= {"filename", "url", "session", "kind", "semester", "branch", "group"} for i in items)
    assert {i["session"] for i in items} == {"O25", "E26", "SUM26"}
    assert all(i["url"].startswith("https://exam.dtu.ac.in/result_2026/") and "BTECH" in i["filename"] for i in items)
    assert "E26_BTECH_II_CS_1970.pdf" in names and "E26_CON_BTECH_P1_1950.pdf" not in names
    assert "E26_BTECH_II_EC_1970.pdf" not in names  # commented out on the page
    assert {i["kind"] for i in items} == {"regular", "reappear", "revised", "supplementary"}
    cs = next(i for i in items if i["filename"] == "E26_BTECH_II_CS_1970.pdf")
    assert (cs["semester"], cs["branch"], cs["kind"]) == (2, "CS", "regular") and "II Sem" in cs["group"]

    # already ingested: a recorded source (by file name) or a file in the inbox's processed/ folder
    processed = Path(config.DTU_INBOX_DIR) / "processed" / "2026-12"
    processed.mkdir(parents=True)
    (processed / "E26_BTECH_II_CS_1970.pdf").write_bytes(b"%PDF")
    Store("dtu", db=env.db).record_source(SourceItem(college="dtu", source_id="abc", title="x",
                                                     meta={"filename": "E26_BTECH_II_AE_1970.pdf"}), "staged")
    d2 = get(env, "/api/dtu/todo")
    names2 = {i["filename"] for i in d2["items"]}
    assert names - names2 == {"E26_BTECH_II_CS_1970.pdf", "E26_BTECH_II_AE_1970.pdf"} and d2["ingested"] == 2
    assert len(get(env, "/api/dtu/todo", params={"all": "true"})["items"]) > len(d2["items"])


def test_todo_without_page_and_results_page_upload(env):
    d = get(env, "/api/dtu/todo")
    assert d["page_saved_at"] is None and d["items"] == []
    r = env.client.post("/api/dtu/results-page", headers=AUTH, files={"file": ("result.htm", b"<html>hello</html>", "text/html")})
    assert r.status_code == 400 and "DTU results page" in r.json()["message"]
    r = env.client.post("/api/dtu/results-page", headers=AUTH, files={"file": ("result.htm", SAMPLE_PAGE.encode(), "text/html")})
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert [i["filename"] for i in d["items"]][:2] == ["E26_BTECH_II_CS_1970.pdf", "E26_BTECH_II_IT_1970.pdf"]
    assert len(list((env.tmp / "raw" / "dtu").glob("result_page_*.html"))) == 1
    assert get(env, "/api/dtu/todo")["items"] == d["items"]


# ---- jobs --------------------------------------------------------------------------------------------


def test_job_lifecycle_queue_and_log_tailing(env, monkeypatch):
    release = threading.Event()
    started = threading.Event()
    calls = []

    def fake_run_once(colleges=None, *, dry_run=False, max_items=None, db_factory=None, use_lock=True):
        calls.append((colleges, dry_run))
        log = logging.getLogger("resultpipe.runner")
        log.info("%s: %d new item(s)%s", "dtu", 3, "")
        log.info("%s %s → %s %s", "dtu", "file-1", "staged", "dtu-1")
        print("printed by the operation")
        started.set()
        assert release.wait(10)
        log.info("%s %s → %s %s", "dtu", "file-2", "staged", "dtu-2")
        log.warning("%s %s → %s %s", "dtu", "file-3", "failed", "boom")
        return {"status": "partial", "dry_run": dry_run,
                "colleges": {"dtu": {"discovered": 3, "staged": ["dtu-1", "dtu-2"], "skipped": 0, "failed": 1}}}

    monkeypatch.setattr(runner, "run_once", fake_run_once)
    j1 = post(env, "/api/watch", json={"college": "dtu", "dry_run": True})["data"]
    assert JOB_KEYS <= set(j1) and j1["type"] == "watch" and j1["params"] == {"college": "dtu", "dry_run": True}
    assert started.wait(10)
    assert wait_job(env, j1["id"], ("running",))["status"] == "running"
    h = env.client.get("/api/health").json()["data"]
    assert h["busy"] is True and h["current_job"] == j1["id"]

    # a second job while one runs → 200, queued (never 409)
    j2 = post(env, "/api/watch", json={})["data"]
    assert j2["status"] == "queued"
    assert get(env, f"/api/jobs/{j2['id']}")["status"] == "queued"

    first = get(env, f"/api/jobs/{j1['id']}")
    assert "printed by the operation" in first["log"] and any("file-1" in x for x in first["log"])
    assert first["log_next"] == len(first["log"])
    assert first["progress"] == {"done": 1, "total": 3}
    nothing = get(env, f"/api/jobs/{j1['id']}", params={"since": first["log_next"]})
    assert nothing["log"] == [] and nothing["log_next"] == first["log_next"]

    release.set()
    done = wait_job(env, j1["id"])
    assert done["status"] == "done" and done["error"] is None and done["finished_at"].endswith("Z")
    assert done["result"]["colleges"]["dtu"]["staged"] == ["dtu-1", "dtu-2"]
    assert done["progress"] == {"done": 3, "total": 3}
    tail = get(env, f"/api/jobs/{j1['id']}", params={"since": first["log_next"]})
    assert tail["log"] and any("file-2" in x for x in tail["log"]) and not any("file-1" in x for x in tail["log"])
    assert tail["log_next"] == first["log_next"] + len(tail["log"])

    assert wait_job(env, j2["id"])["status"] == "done"
    assert calls == [(["dtu"], True), (None, False)]
    listed = get(env, "/api/jobs")
    assert [j["id"] for j in listed[:2]] == [j2["id"], j1["id"]] and JOB_KEYS <= set(listed[0])
    assert env.db.pipeline_jobs.find_one({"_id": j1["id"]})["status"] == "done"  # persisted summary
    assert env.client.get("/api/jobs/job-nope", headers=AUTH).status_code == 404


def test_job_failure_and_lock_conflict(env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("portal down")

    monkeypatch.setattr(runner, "run_once", boom)
    j = wait_job(env, post(env, "/api/watch", json={})["data"]["id"])
    assert j["status"] == "failed" and j["error"] == "RuntimeError: portal down"
    assert any("Traceback" in x for x in j["log"])

    monkeypatch.setattr(runner, "run_once", lambda *a, **k: {"status": "locked", "error": "another run holds x"})
    j = wait_job(env, post(env, "/api/watch", json={})["data"]["id"])
    assert j["status"] == "failed" and "lock" in j["error"]

    with runner.run_lock():  # e.g. the scheduled watch is running
        j = wait_job(env, post(env, f"/api/batches/{env.ids['good']}/approve", json={})["data"]["id"])
    assert j["status"] == "failed" and "holds the lock" in j["error"]
    assert env.db.pipeline_batches.find_one({"_id": env.ids["good"]})["status"] == "staged"


def test_approve_job_promotes_into_test_db(env):
    j = post(env, f"/api/batches/{env.ids['good']}/approve", json={})["data"]
    assert j["params"] == {"batch_id": env.ids["good"], "college": "nsut", "force": False, "allow_regression": False,
                           "older_raise_only": False}
    j = wait_job(env, j["id"])
    assert j["status"] == "done", j
    assert j["result"]["batch_id"] == env.ids["good"] and j["result"]["promotion"]["rows"] == 2
    assert env.db.sgpas.count_documents({"semester": "2"}) == 2  # mem_db stands in for production
    assert get(env, f"/api/batches/{env.ids['good']}")["status"] == "promoted"
    assert post(env, "/api/batches/nsut-nope/approve", json={}, status=404)["success"] is False


def test_approve_refusals_are_structured(env, monkeypatch):
    # validation
    j = wait_job(env, post(env, f"/api/batches/{env.ids['bad']}/approve", json={})["data"]["id"])
    assert j["status"] == "failed" and "failed validation" in j["error"]
    assert j["result"] == {"refused": True, "reason_type": "validation",
                           "blocking_reasons": ["sgpa_recompute: 61% match"], "batch_id": env.ids["bad"]}
    # state: approving twice
    wait_job(env, post(env, f"/api/batches/{env.ids['good']}/approve", json={})["data"]["id"])
    j = wait_job(env, post(env, f"/api/batches/{env.ids['good']}/approve", json={})["data"]["id"])
    assert j["status"] == "failed" and j["result"]["reason_type"] == "state"
    assert j["result"]["refused"] is True and "already promoted" in j["result"]["blocking_reasons"][0]

    # order
    def refuse(self, batch_id, **kw):
        raise ApprovalOrderError("would undo newer production data", {
            "blocking": ["2 grade(s) would go from a pass grade to a fail grade"],
            "diff": {"pass_to_fail_grades": 2}, "newer_promoted": []})

    monkeypatch.setattr(Store, "approve", refuse)
    j = wait_job(env, post(env, f"/api/batches/{env.ids['dtu']}/approve", json={"allow_regression": False})["data"]["id"])
    assert j["status"] == "failed" and j["error"] == "would undo newer production data"
    assert j["result"]["reason_type"] == "order" and j["result"]["batch_id"] == env.ids["dtu"]
    assert j["result"]["blocking_reasons"] == ["2 grade(s) would go from a pass grade to a fail grade"]
    assert j["result"]["pass_to_fail_grades"] == 2
    assert post(env, f"/api/batches/{env.ids['dtu']}/approve", json={"force": "maybe"}, status=400)


def test_approve_force_passes_flags(env, monkeypatch):
    seen = {}

    def fake_approve(self, batch_id, *, allow_failed_validation=False, allow_regression=False, older_raise_only=False,
                     run_derive=True):
        seen.update(batch_id=batch_id, force=allow_failed_validation, regression=allow_regression)
        return {"rows": 1, "sgpas": {}, "scores": {}, "new_students": 0}

    monkeypatch.setattr(Store, "approve", fake_approve)
    j = wait_job(env, post(env, f"/api/batches/{env.ids['bad']}/approve",
                           json={"force": True, "allow_regression": True})["data"]["id"])
    assert j["status"] == "done" and seen == {"batch_id": env.ids["bad"], "force": True, "regression": True}


def test_approve_all_job_progress_and_stop_at_first_refusal(env, monkeypatch):
    nsut = Store("nsut", db=env.db)
    second = nsut.stage(doc("nsut", [row("nsut", "2024UCS1001", 3, "2024", "UCS", [subj("nsut", "CS301", "A")])],
                            "good2", published="2026-07-01"), report(True), {})
    third = nsut.stage(doc("nsut", [row("nsut", "2024UCS1001", 4, "2024", "UCS", [subj("nsut", "CS401", "A")])],
                           "good3", published="2026-08-01"), report(True), {})
    real = Store.approve

    def approve(self, batch_id, **kw):
        if batch_id == third:
            raise ApprovalOrderError("newer data", {"blocking": ["newer promoted batch x covers 1"], "diff": {}})
        return real(self, batch_id, **kw)

    monkeypatch.setattr(Store, "approve", approve)
    assert post(env, "/api/approve-all", json={}, status=400)["success"] is False
    j = wait_job(env, post(env, "/api/approve-all", json={"college": "nsut"})["data"]["id"])
    assert j["status"] == "failed" and j["progress"] == {"done": 2, "total": 3}
    assert j["result"]["refused"] is True and j["result"]["reason_type"] == "order"
    assert j["result"]["batch_id"] == third and j["result"]["promoted"] == [env.ids["good"], second]
    assert j["result"]["blocking_reasons"] == ["newer promoted batch x covers 1"]
    assert any("[2/3]" in x for x in j["log"])

    monkeypatch.setattr(Store, "approve", real)
    j = wait_job(env, post(env, "/api/approve-all", json={"college": "nsut"})["data"]["id"])
    assert j["status"] == "done" and j["result"]["promoted"] == [third] and j["result"]["failed_validation"] == 1
    assert j["progress"] == {"done": 1, "total": 1}


def test_restage_job(env, monkeypatch):
    calls = []

    def fake_restage(college, batch_ids=None, *, failed_only=False, store=None):
        calls.append((college, batch_ids, failed_only, store.college))
        return [{"batch_id": batch_ids[0], "before_ok": False, "after_ok": True, "rows": 1}]

    monkeypatch.setattr(runner, "restage", fake_restage)
    j = wait_job(env, post(env, "/api/restage", json={"college": "nsut", "failed_only": True})["data"]["id"])
    assert j["status"] == "done" and j["progress"] == {"done": 1, "total": 1}
    assert calls == [("nsut", [env.ids["bad"]], True, "nsut")]
    assert j["result"]["batches"][0]["after_ok"] is True and j["result"]["errors"] == 0
    j = wait_job(env, post(env, "/api/restage", json={"college": "nsut", "batch_ids": [env.ids["good"]]})["data"]["id"])
    assert j["progress"] == {"done": 1, "total": 1} and calls[-1][1] == [env.ids["good"]]
    assert post(env, "/api/restage", json={"college": "nsut", "batch_ids": "x"}, status=400)
    assert post(env, "/api/restage", json={}, status=400)


def test_backfill_job(env, monkeypatch):
    assert post(env, "/api/backfill", json={"college": "dtu"}, status=400)
    assert post(env, "/api/backfill", json={"college": "igdtuw"}, status=400)
    assert post(env, "/api/backfill", json={"college": "igdtuw", "since": "2023-13-01"}, status=400)
    assert post(env, "/api/backfill", json={"college": "nsut"}, status=400)
    listed = []

    def fake_items(college, *, since=None, until=None, archive=False):
        listed.append((college, since, until, archive))
        return [SourceItem(college=college, source_id=f"s{i}", title=f"t{i}") for i in range(4)]

    def fake_backfill(college, items, *, dry_run=False, max_items=None, db_factory=None, use_lock=True):
        log = logging.getLogger("resultpipe.runner")
        log.info("backfill %s: %d listed, %d already seen, %d to process", college, len(items), 2, 2)
        for i in items[:2]:
            log.info("%s %s → %s %s", college, i.title, "staged", "b")
        return {"staged": ["b", "b"], "skipped": 0, "failed": 0, "already_seen": 2, "dry_run": dry_run}

    monkeypatch.setattr(cli, "backfill_items", fake_items)
    monkeypatch.setattr(runner, "backfill", fake_backfill)
    j = wait_job(env, post(env, "/api/backfill", json={"college": "igdtuw", "since": "2023-01-01",
                                                       "dry_run": True})["data"]["id"])
    assert j["status"] == "done" and j["progress"] == {"done": 2, "total": 2}
    assert listed == [("igdtuw", "2023-01-01", None, False)] and j["result"]["dry_run"] is True
    j = wait_job(env, post(env, "/api/backfill", json={"college": "nsut", "archive": True})["data"]["id"])
    assert j["status"] == "done" and listed[-1] == ("nsut", None, None, True)


def test_persisted_jobs_survive_memory_trim(env, monkeypatch):
    monkeypatch.setattr(runner, "run_once", lambda *a, **k: {"status": "ok", "colleges": {}})
    jobs = env.app.state.jobs
    jobs.keep = 1
    first = wait_job(env, post(env, "/api/watch", json={})["data"]["id"])
    second = wait_job(env, post(env, "/api/watch", json={})["data"]["id"])
    assert jobs.get(first["id"]) is None  # trimmed from memory …
    old = get(env, f"/api/jobs/{first['id']}")  # … still served from pipeline_jobs
    assert old["status"] == "done" and old["log"] and old["log_next"] == len(old["log"])
    assert [j["id"] for j in get(env, "/api/jobs")][:2] == [second["id"], first["id"]]
    env.db.pipeline_jobs.update_one({"_id": first["id"]}, {"$set": {"status": "running"}})
    assert jobs.mark_interrupted() == 1
    assert get(env, f"/api/jobs/{first['id']}")["status"] == "failed"


# ---- contract checks requested by the dashboard -------------------------------------------------------


def test_login_check_jobs_limit_1(env):
    for headers in ({}, {"Authorization": "Bearer nope"}):
        r = env.client.get("/api/jobs?limit=1", headers=headers)
        assert r.status_code == 401 and r.json() == {"success": False, "data": None, "message": "Unauthorized"}
    r = env.client.get("/api/jobs?limit=1", headers=AUTH)
    assert r.status_code == 200 and r.json()["success"] is True and r.json()["data"] == []


def test_multipart_field_names(env):
    # files[] (repeatable) is the dashboard's field; plain `files` is accepted too
    r = env.client.post("/api/dtu/upload", headers=AUTH, files=[("files[]", ("a.pdf", _pdf_bytes(), "application/pdf")),
                                                                 ("files[]", ("b.pdf", _pdf_bytes() + b"b", "application/pdf"))])
    assert r.status_code == 200 and r.json()["data"]["saved"] == ["a.pdf", "b.pdf"]
    r = env.client.post("/api/dtu/upload", headers=AUTH, files=[("files", ("c.pdf", _pdf_bytes() + b"c", "application/pdf"))])
    assert r.status_code == 200 and r.json()["data"]["saved"] == ["c.pdf"]
    # results page: field `file`
    r = env.client.post("/api/dtu/results-page", headers=AUTH, files={"file": ("result.htm", SAMPLE_PAGE.encode(), "text/html")})
    assert r.status_code == 200 and r.json()["data"]["items"]
    r = env.client.post("/api/dtu/results-page", headers=AUTH, files={"page": ("result.htm", SAMPLE_PAGE.encode(), "text/html")})
    assert r.status_code == 400


def test_job_detail_has_log_fields_and_null_progress(env, monkeypatch):
    monkeypatch.setattr(Store, "approve", lambda self, bid, **kw: {"rows": 0})
    j = wait_job(env, post(env, f"/api/batches/{env.ids['good']}/approve", json={})["data"]["id"])
    assert {"log", "log_next", "progress"} <= set(j) and j["progress"] is None and j["log_next"] == len(j["log"])


def test_dtu_inbox_ready_waits_for_quiet_burst(tmp_path):
    from resultpipe.server import dtu_inbox_ready

    assert not dtu_inbox_ready(tmp_path)  # empty
    (tmp_path / "processed").mkdir()
    (tmp_path / "processed" / "old.pdf").write_bytes(b"%PDF")
    assert not dtu_inbox_ready(tmp_path)  # only processed files
    f = tmp_path / "E26_BTECH_II_CS_1970.pdf"
    f.write_bytes(b"%PDF")
    now = f.stat().st_mtime
    assert not dtu_inbox_ready(tmp_path, now=now + 10)  # still downloading
    assert dtu_inbox_ready(tmp_path, now=now + 120)  # burst finished
    (tmp_path / ".upload-x.part").write_bytes(b"x")
    assert dtu_inbox_ready(tmp_path, now=now + 120)  # hidden temp files ignored


def test_dtu_autowatch_queues_one_watch(tmp_path):
    from resultpipe.server import DtuInboxWatcher

    class FakeJobs:
        def __init__(self):
            self.jobs, self.submitted = {}, []

        def submit(self, type_, params):
            from types import SimpleNamespace

            j = SimpleNamespace(type=type_, params=params, status="queued")
            self.jobs[len(self.jobs)] = j
            self.submitted.append(j)
            return j

    import os

    f = tmp_path / "x.pdf"
    f.write_bytes(b"%PDF")
    os.utime(f, (f.stat().st_atime - 600, f.stat().st_mtime - 600))
    jobs = FakeJobs()
    w = DtuInboxWatcher(jobs, tmp_path)
    assert w.tick() is not None and w.tick() is None  # second tick: a watch is already queued
    assert jobs.submitted[0].params == {"college": "dtu", "dry_run": False, "auto": True}


def test_watch_scheduler_queues_one_watch_for_all_colleges():
    from types import SimpleNamespace

    from resultpipe.server import WatchScheduler

    class FakeJobs:
        def __init__(self):
            self.jobs = {}

        def submit(self, type_, params):
            j = SimpleNamespace(type=type_, params=params, status="queued")
            self.jobs[len(self.jobs)] = j
            return j

    jobs = FakeJobs()
    s = WatchScheduler(jobs, 30)
    assert s.interval_s == 1800
    first = s.tick()
    assert first.params == {"college": None, "dry_run": False, "auto": True}
    assert s.tick() is None  # a watch is still queued
    first.status = "done"
    assert s.tick() is not None


def test_watch_every_min_env(monkeypatch):
    from resultpipe.server import watch_every_min

    monkeypatch.delenv("PIPELINE_WATCH_EVERY_MIN", raising=False)
    assert watch_every_min() == 0
    monkeypatch.setenv("PIPELINE_WATCH_EVERY_MIN", "30")
    assert watch_every_min() == 30
    monkeypatch.setenv("PIPELINE_WATCH_EVERY_MIN", "soon")
    assert watch_every_min() == 0


def test_allowed_hosts_from_env(monkeypatch):
    from resultpipe.server import env_allowed_hosts

    monkeypatch.delenv("PIPELINE_ALLOWED_HOSTS", raising=False)
    assert env_allowed_hosts() == ["127.0.0.1", "localhost", "::1", "[::1]"]
    monkeypatch.setenv("PIPELINE_ALLOWED_HOSTS", "pipeline.example.com, ")
    assert env_allowed_hosts()[-1] == "pipeline.example.com"


def test_serve_refuses_public_bind_unless_container(monkeypatch, capsys):
    from resultpipe import server

    monkeypatch.delenv("PIPELINE_BIND_ANY", raising=False)
    assert server.serve(host="0.0.0.0", port=0) == 2
    assert "PIPELINE_BIND_ANY" in capsys.readouterr().out


def test_health_never_shows_staging_credentials(monkeypatch):
    from resultpipe import localdb

    monkeypatch.setenv("PIPELINE_STAGING_URI", "mongodb+srv://user:s3cret@cluster0.x.mongodb.net/db?retryWrites=true")
    assert localdb.safe_staging_uri() == "mongodb+srv://cluster0.x.mongodb.net/db"
