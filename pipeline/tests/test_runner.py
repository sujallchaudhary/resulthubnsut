"""Tests for resultpipe.runner and resultpipe.cli with fake adapters/credits/validate and the in-memory DB."""

from __future__ import annotations

import hashlib
import sys
import types
from pathlib import Path

import pytest

from resultpipe import cli, config, grades, runner
from resultpipe.models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult, ValidationReport
from resultpipe.store import Store

# ---- fakes -------------------------------------------------------------------------------------------


def _row(roll: str, sem: int, grade: str) -> StudentSemesterResult:
    gp = grades.grade_points("nsut", grade)
    return StudentSemesterResult(roll_no=roll, name="N", branch_code="UCS", year_of_study=roll[:4], semester=sem,
                                 sgpa=gp, credits_registered=4, credits_secured=4,
                                 subjects=[SubjectResult("CS201", grade, gp, credits=None)])


class FakeAdapter(types.ModuleType):
    """Stands in for resultpipe.colleges.nsut: items 'ok1', 'ok2', 'bad' (parse error), 'empty'."""

    def __init__(self, ids=("ok1", "ok2", "bad", "empty")):
        super().__init__("resultpipe.colleges.nsut")
        self.ids = list(ids)
        self.discover_calls: list[set] = []
        self.fetched: list[str] = []
        self.moved: list[tuple[str, str | None]] = []

    def move_processed(self, item, *, category=None):  # drop-folder housekeeping (DTU adapter API)
        self.moved.append((item.source_id, category))

    def discover(self, seen_ids):
        self.discover_calls.append(set(seen_ids))
        return [SourceItem(college="nsut", source_id=i, title=f"Gazette {i}", kind="regular", semester=2)
                for i in self.ids if i not in seen_ids]

    def fetch(self, item, dest_dir):
        p = Path(dest_dir) / f"{item.source_id}.pdf"
        p.write_bytes(f"pdf-{item.source_id}".encode())
        self.fetched.append(item.source_id)
        return p

    def parse(self, path, item):
        if item.source_id == "bad":
            raise ValueError("unparseable gazette")
        data = Path(path).read_bytes()
        rows = [] if item.source_id == "empty" else [_row("2024UCS1001", 2, "A"), _row("2024UCS1002", 2, "B")]
        return ParsedDocument(source=item, file_path=str(path), file_sha256=hashlib.sha256(data).hexdigest(),
                              students=rows)


def _fake_credits() -> types.ModuleType:
    m = types.ModuleType("resultpipe.credits")

    def apply_catalog(doc, catalog):
        n = 0
        for s in doc.students:
            for sub in s.subjects:
                if sub.credits is None and sub.subject_code in catalog:
                    sub.credits, sub.credits_source, n = catalog[sub.subject_code], "catalog", n + 1
        return n

    def infer_credits(doc, catalog=None):
        for s in doc.students:
            for sub in s.subjects:
                if sub.credits is None:
                    sub.credits, sub.credits_source = 4, "inferred"
        return {"groups": [{"subjects": ["CS201"], "credits": [4], "students": len(doc.students), "match_rate": 1.0}],
                "unresolved": []}

    m.apply_catalog, m.infer_credits = apply_catalog, infer_credits
    return m


def _fake_validate(fail: bool = False) -> types.ModuleType:
    m = types.ModuleType("resultpipe.validate")
    m.contexts = []

    def validate(doc, context=None):
        m.contexts.append(context)
        r = ValidationReport()
        r.add("fake", not fail, "fake check")
        return r

    m.validate = validate
    return m


@pytest.fixture
def env(mem_db, monkeypatch, tmp_path):
    """Fake modules + raw dir + lock in tmp; every Store goes to mem_db."""
    adapter = FakeAdapter()
    validate = _fake_validate()
    monkeypatch.setitem(sys.modules, "resultpipe.colleges.nsut", adapter)
    monkeypatch.setitem(sys.modules, "resultpipe.credits", _fake_credits())
    monkeypatch.setitem(sys.modules, "resultpipe.validate", validate)
    monkeypatch.setattr(config, "RAW_DIR", tmp_path / "raw")
    monkeypatch.setattr(runner, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setattr(runner, "setup_logging", lambda **kw: None)  # keep test noise out of data/logs
    monkeypatch.setattr(cli, "_store", lambda college, **kw: Store(college, db=mem_db, **kw))
    return types.SimpleNamespace(db=mem_db, adapter=adapter, validate=validate, tmp=tmp_path,
                                 factory=lambda college: mem_db)


# ---- runner ------------------------------------------------------------------------------------------


def test_run_once_stages_records_and_isolates_failures(env):
    out = runner.run_once(["nsut"], db_factory=env.factory)
    s = out["colleges"]["nsut"]
    assert out["status"] == "partial"  # 'bad' failed, others fine
    assert (s["discovered"], len(s["staged"]), s["skipped"], s["failed"]) == (4, 2, 1, 1)
    db = env.db
    statuses = {d["source_id"]: d["status"] for d in db.pipeline_sources.find()}
    assert statuses == {"ok1": "staged", "ok2": "staged", "bad": "failed", "empty": "skipped"}
    bad = db.pipeline_sources.find_one({"source_id": "bad"})
    assert "unparseable" in bad["error"] and bad["attempts"] == 1
    assert db.pipeline_batches.count_documents({"status": "staged"}) == 2  # never auto-approved
    assert db.scores.count_documents({}) == 0
    b = db.pipeline_batches.find_one({"_id": s["staged"][0]})
    assert b["counts"]["credits"] == {"inferred": 2} and b["credit_report"]["groups"][0]["credits"] == [4]
    assert env.adapter.moved == [("ok1", None), ("ok2", None), ("empty", "ignored")]  # 'bad' stays for retry
    run = db.pipeline_runs.find_one({"_id": s["run_id"]})
    assert run["status"] == "partial" and run["summary"]["failed"] == 1
    assert env.validate.contexts[0]["existing_semester_counts"] == {("2024", 2): 0}  # Store.validation_context passed

    # Second pass: staged/skipped items are "seen"; the failed one is retried (attempt 2).
    out2 = runner.run_once(["nsut"], db_factory=env.factory)
    assert env.adapter.discover_calls[-1] == {"ok1", "ok2", "empty"}
    assert [i["source_id"] for i in out2["colleges"]["nsut"]["items"]] == ["bad"]
    assert db.pipeline_sources.find_one({"source_id": "bad"})["attempts"] == 2


def test_dry_run_makes_zero_db_writes(env):
    env.db.students.insert_one({"rollNo": "2024UCS1001", "name": "A", "branch_code": "UCS", "year_of_study": "2024"})
    before = env.db.command("dbHash")
    out = runner.run_once(["nsut"], dry_run=True, db_factory=env.factory)
    after = env.db.command("dbHash")
    assert after["md5"] == before["md5"] and after["collections"] == before["collections"]
    s = out["colleges"]["nsut"]
    assert s["run_id"] is None and s["staged"] == [] and env.adapter.moved == []
    ok = [i for i in s["items"] if i["status"] == "would_stage"]
    assert len(ok) == 2 and ok[0]["diff"]["new_students"] == 1 and ok[0]["validation_ok"]


def test_max_items(env):
    s = runner.run_once(["nsut"], max_items=1, db_factory=env.factory)["colleges"]["nsut"]
    assert s["discovered"] == 4 and len(s["items"]) == 1 and env.adapter.fetched == ["ok1"]


def test_discovery_failure_is_contained(env, monkeypatch):
    def boom(seen):
        raise ConnectionError("portal down")

    monkeypatch.setattr(env.adapter, "discover", boom)
    out = runner.run_once(["nsut"], db_factory=env.factory)
    assert out["colleges"]["nsut"]["status"] == "failed" and "portal down" in out["colleges"]["nsut"]["error"]
    assert env.db.pipeline_runs.find_one({"status": "failed"}) is not None


def test_lock_prevents_overlapping_runs(env):
    with runner.run_lock():
        out = runner.run_once(["nsut"], db_factory=env.factory)
    assert out["status"] == "locked"
    assert env.db.pipeline_batches.count_documents({}) == 0
    assert runner.run_once(["nsut"], db_factory=env.factory)["status"] == "partial"  # lock released


def test_ingest_file_copies_and_stages(env):
    f = env.tmp / "Gazette Sem 2.pdf"
    f.write_bytes(b"pdf-manual")
    s = runner.ingest_file(f, "nsut", semester=2, kind="reappear", db_factory=env.factory)
    assert len(s["staged"]) == 1
    sha = runner.sha256_file(f)
    src = env.db.pipeline_sources.find_one({"source_id": sha})
    assert src["kind"] == "reappear" and src["semester"] == 2 and src["meta"]["manual"] is True
    assert (config.RAW_DIR / "nsut" / "manual" / f"{sha[:12]}-{f.name}").exists()
    assert env.db.pipeline_batches.find_one()["kind"] == "reappear"
    # same file again → same batch (idempotent)
    s2 = runner.ingest_file(f, "nsut", db_factory=env.factory)
    assert s2["staged"] == s["staged"] and env.db.pipeline_batches.count_documents({}) == 1


def test_backfill_skips_seen(env):
    runner.run_once(["nsut"], db_factory=env.factory)
    items = [SourceItem(college="nsut", source_id=i, title=i, kind="regular") for i in ("ok1", "old9")]
    s = runner.backfill("nsut", items, db_factory=env.factory)
    assert s["already_seen"] == 1 and [i["source_id"] for i in s["items"]] == ["old9"]


# ---- CLI -----------------------------------------------------------------------------------------------


def test_cli_batches_show_approve_reject(env, capsys, monkeypatch):
    monkeypatch.setattr(runner, "run_once", lambda *a, **k: _real_run_once(*a, db_factory=env.factory, **k))
    assert cli.main(["watch", "--college", "nsut"]) == 1  # 'bad' failed → non-zero exit for cron logs
    out = capsys.readouterr().out
    assert "staged 2" in out and "unparseable" in out

    assert cli.main(["batches", "--college", "nsut"]) == 0
    out = capsys.readouterr().out
    ids = [b["_id"] for b in env.db.pipeline_batches.find()]
    assert all(i in out for i in ids) and "staged" in out

    assert cli.main(["show", ids[0], "--rows", "5"]) == 0
    out = capsys.readouterr().out
    assert "Validation: OK" in out and "2024UCS1001" in out and "Diff vs production" in out

    assert cli.main(["approve", ids[0], "--yes"]) == 0
    assert "Promoted." in capsys.readouterr().out
    assert env.db.scores.count_documents({"semester": "2"}) == 2
    assert cli.main(["approve", ids[0], "--yes"]) == 2  # already promoted → refused
    assert cli.main(["reject", ids[1], "--reason", "duplicate"]) == 0
    assert env.db.pipeline_batches.find_one({"_id": ids[1]})["status"] == "rejected"
    assert cli.main(["show", "nsut-doesnotexist"]) == 2

    assert cli.main(["sources", "--college", "nsut"]) == 0
    assert "failed" in capsys.readouterr().out
    assert cli.main(["runs", "--college", "nsut"]) == 0
    assert cli.main(["derive", "--college", "nsut", "--dry-run"]) == 0
    assert "dry run" in capsys.readouterr().out


_real_run_once = runner.run_once


def test_cli_dtu_open_and_status_fallback(env, capsys, monkeypatch):
    """Minimal DTU adapter (only inbox_status): the CLI opens the browser itself and renders the table."""
    opened = []
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: None)
    fake = types.ModuleType("resultpipe.colleges.dtu")
    fake.inbox_status = lambda: [
        {"file": "B.Tech 5th sem CO.pdf", "college": "dtu", "program": "btech", "semester": 5, "branch": "CO",
         "kind": "regular", "duplicate": False, "ignored_reason": None},
        {"file": "MBA.pdf", "college": "dtu", "program": "mba", "semester": None, "branch": None, "kind": None,
         "duplicate": False, "ignored_reason": "not B.Tech"},
    ]
    monkeypatch.setitem(sys.modules, "resultpipe.colleges.dtu", fake)
    assert cli.main(["dtu", "open"]) == 0
    assert opened == ["https://exam.dtu.ac.in/result.htm"]
    assert str(config.DTU_INBOX_DIR) in capsys.readouterr().out
    assert cli.main(["dtu", "status"]) == 0
    out = capsys.readouterr().out
    assert "B.Tech 5th sem CO.pdf" in out and "not B.Tech" in out


def test_cli_dtu_delegates_to_adapter_helpers(env, capsys, monkeypatch):
    calls = {}
    fake = types.ModuleType("resultpipe.colleges.dtu")
    fake.open_portal = lambda **kw: calls.setdefault("open", kw) and {
        "url": "https://exam.dtu.ac.in/result.htm", "inbox": "/x/inbox", "instructions": "1. download\n2. drop"}

    def inbox_status(known=None):
        calls["known"] = known
        return [{"file": "a.pdf", "state": "staged"}]

    fake.inbox_status = inbox_status
    fake.format_status = lambda rows: f"TABLE {rows[0]['file']} {rows[0]['state']}"
    monkeypatch.setitem(sys.modules, "resultpipe.colleges.dtu", fake)
    env.db.pipeline_sources.insert_one({"college": "dtu", "source_id": "sha-a", "status": "staged"})

    assert cli.main(["dtu", "open", "--no-folder"]) == 0
    assert calls["open"] == {"open_browser": True, "open_folder": False}
    assert "1. download" in capsys.readouterr().out
    assert cli.main(["dtu", "status"]) == 0
    assert calls["known"] == {"sha-a": "staged"} and "TABLE a.pdf staged" in capsys.readouterr().out


def test_print_table_truncates(capsys):
    cli.print_table([{"a": "x" * 100, "b": None, "c": [1, 2]}], [("A", "a"), ("B", "b"), ("C", "c")], max_width=10)
    out = capsys.readouterr().out.splitlines()
    assert out[2].startswith("xxxxxxxxx…") and "-" in out[2] and "1,2" in out[2]


# ---- real data (skips cleanly when the reference PDFs / adapters aren't available) ----------------------


def test_real_nsut_gazette_ingest_stage_approve(mem_db, nsut_pdf_dir, monkeypatch, tmp_path):
    """Real NSUT gazette → real adapter + credits → stage → approve, all in the in-memory DB."""
    pdf = nsut_pdf_dir / "2025-2026" / "odd" / "Gazette Report B Tech Sem 7 2025-26.pdf"
    if not pdf.exists():
        pytest.skip("Sem 7 gazette not available")
    try:
        import resultpipe.colleges.nsut  # noqa: F401
        import resultpipe.credits  # noqa: F401
    except ImportError as e:
        pytest.skip(f"adapter/credits not available: {e}")
    try:
        import resultpipe.validate  # noqa: F401
    except ImportError:
        monkeypatch.setitem(sys.modules, "resultpipe.validate", _fake_validate())
    monkeypatch.setattr(config, "RAW_DIR", tmp_path / "raw")
    monkeypatch.setattr(runner, "LOCK_PATH", tmp_path / "pipeline.lock")

    s = runner.ingest_file(pdf, "nsut", semester=7, kind="regular", db_factory=lambda c: mem_db)
    assert s["failed"] == 0 and len(s["staged"]) == 1, s["items"]
    st = Store("nsut", db=mem_db)
    b = st.get_batch(s["staged"][0])
    assert b["counts"]["student_semesters"] > 1000 and b["semesters"] == [7]
    assert b["counts"]["credits"].get("printed", 0) == b["counts"]["subject_rows"]  # NSUT prints credits
    st.approve(b["_id"], allow_failed_validation=True)
    assert mem_db.sgpas.count_documents({"semester": "7"}) == b["counts"]["student_semesters"]
    assert mem_db.scores.count_documents({"semester": {"$not": {"$type": "string"}}}) == 0
    assert mem_db.students.count_documents({"rank": 0}) == 0  # derive ranked every new student
