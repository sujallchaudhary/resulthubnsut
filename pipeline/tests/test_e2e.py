"""
End-to-end tests: REAL result files → adapter.parse → credits → validate → Store.stage → CLI show →
CLI approve → derive, against an in-memory MongoDB seeded with a READ-ONLY copy of a slice of
production (one batch + branch per college).

Production is only ever read with find() (to build the slice). The slice is cached under
data/e2e/ (gitignored, mode 600) so later runs work offline; delete the cache or set
RESULTPIPE_E2E_REFRESH=1 to re-read it. Every write goes to the `mem_db` fixture.

The semester contained in the PDF is held back from the seed, so the pipeline has to re-create it;
the re-created rows are then compared with what production holds for them — a full rebuild check
of shapes (CONTRACTS.md "MongoDB"), values, CGPA, ranks, departments and cache invalidation.

Each test skips cleanly when its source files are missing or production can't be reached and no
cached slice exists.
"""

from __future__ import annotations

import logging
import os
import shutil
import time
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from bson import json_util

from resultpipe import cli, config, credits, derive, grades, validate
from resultpipe.models import ParsedDocument, SourceItem
from resultpipe.store import BatchStateError, Store

logger = logging.getLogger(__name__)

NSUT_EVEN = Path("/Volumes/DDrive/codes/resulthubnsutpipeline/original-data/2025-2026/even")
NSUT_SEM6 = NSUT_EVEN / "Gazette Report B Tech Sem 6 2025-26.pdf"
IGDTUW_RAW = config.PIPELINE_DIR / "data" / "raw" / "igdtuw"
DTU_SAMPLES = config.PIPELINE_DIR / "data" / "raw" / "dtu" / "samples"
E2E_CACHE = config.PIPELINE_DIR / "data" / "e2e"

# Exact prod document shapes (CONTRACTS.md "MongoDB"; verified against prod docs read-only).
STUDENT_KEYS = {"_id", "rollNo", "name", "branch_code", "cgpa", "rank", "credits_completed", "percentile",
                "year_of_study", "branch_rank", "profile_views"}
SGPA_KEYS = {"_id", "roll_no", "semester", "sgpa", "credits_registered", "credits_secured"}
SCORE_KEYS = {"_id", "roll_no", "subject_code", "branch_code", "grade", "marks", "semester", "credits",
              "credits_source"}
DEPARTMENT_KEYS = {"_id", "year", "departmentCode", "Name", "AverageCGPA", "highestCGPA", "lowestCGPA",
                   "medianCGPA", "modeCGPA", "branchSize"}


# --------------------------------------------------------------------------------------------
# helpers: read-only prod slice → in-memory seed
# --------------------------------------------------------------------------------------------


def prod_slice(college: str, year: str, branches: list[str], extra_rolls: tuple[str, ...] = ()) -> dict[str, list]:
    """students / sgpas / scores of one batch+branch (+ extra rolls), read from prod with find() only."""
    name = f"{college}-{year}-{'_'.join(branches)}{'-x' + str(len(extra_rolls)) if extra_rolls else ''}.json"
    path = E2E_CACHE / name
    if path.exists() and not os.getenv("RESULTPIPE_E2E_REFRESH"):
        return json_util.loads(path.read_text())
    from pymongo.errors import PyMongoError

    from resultpipe.store import connect

    try:
        db = connect(college)
        q = {"$or": [{"year_of_study": year, "branch_code": {"$in": branches}}, {"rollNo": {"$in": list(extra_rolls)}}]}
        students = list(db.students.find(q))  # READ-ONLY
        rolls = [s["rollNo"] for s in students]
        data = {
            "students": students,
            "sgpas": list(db.sgpas.find({"roll_no": {"$in": rolls}})),  # READ-ONLY
            "scores": list(db.scores.find({"roll_no": {"$in": rolls}})),  # READ-ONLY
        }
    except (PyMongoError, RuntimeError) as e:
        pytest.skip(f"production {college} not reachable and no cached slice ({e})")
    E2E_CACHE.mkdir(parents=True, exist_ok=True)
    path.write_text(json_util.dumps(data))
    path.chmod(0o600)
    return data


def seed(mem_db: Any, data: dict[str, list], *, hold_back: set[tuple[str, str]] = frozenset(),
         drop_students: set[str] = frozenset()) -> dict[str, list]:
    """Copy the slice into mem_db (same _ids → same rank tie-breaks), minus held-back (roll, sem)s.
    Returns the held-back prod docs {sgpas, scores, students} for later comparison."""
    held: dict[str, list] = {"sgpas": [], "scores": [], "students": []}
    keep: dict[str, list] = {"sgpas": [], "scores": [], "students": []}
    for d in data["students"]:
        (held if d["rollNo"] in drop_students else keep)["students"].append(d)
    for coll in ("sgpas", "scores"):
        for d in data[coll]:
            (held if (d["roll_no"], str(d["semester"])) in hold_back else keep)[coll].append(d)
    for coll, docs in keep.items():
        if docs:
            mem_db[coll].insert_many(docs)
    # prod's uniqueness constraints (in memory only)
    mem_db.students.create_index("rollNo", unique=True)
    mem_db.sgpas.create_index([("roll_no", 1), ("semester", 1)], unique=True)
    mem_db.scores.create_index([("roll_no", 1), ("subject_code", 1), ("semester", 1)], unique=True)
    return held


def seed_caches(mem_db: Any, affected_roll: str, year: str) -> None:
    mem_db.cachedstats.insert_many([
        {"key": "yearWiseStatsV2", "data": {}}, {"key": "subjectAveragesV2", "data": {}},
        {"key": "battle:year:2023:2024", "data": {}}, {"key": "subjectAnalyticsV4:ABC123", "data": {}},
        {"key": f"wrapped:v2:{affected_roll}:3", "data": {}},
        {"key": "wrapped:v2:NOT-A-ROLL-IN-BATCH:3", "data": {}},  # other student: must survive
        {"key": "yearWiseStats", "data": {}}, {"key": f"unrelated:{year}", "data": {}},
    ])


def run_pipeline(store: Store, doc: ParsedDocument) -> tuple[str, Any, dict]:
    """parse output → apply_catalog / infer_credits → validate(context) → stage (the runner's chain)."""
    catalog = store.subject_catalog()
    filled = credits.apply_catalog(doc, catalog)
    credit_report = credits.infer_credits(doc, catalog)
    credit_report.setdefault("catalog_filled", filled)
    report = validate.validate(doc, store.validation_context(doc))
    batch_id = store.stage(doc, report, credit_report)
    return batch_id, report, credit_report


def cli_run(monkeypatch: pytest.MonkeyPatch, mem_db: Any, capsys: pytest.CaptureFixture, *argv: str) -> tuple[int, str]:
    """Run the real CLI with its Store pointed at mem_db."""
    monkeypatch.setattr(cli, "_store", lambda college, **kw: Store(college, db=mem_db, **kw))
    code = cli.main(list(argv))
    return code, capsys.readouterr().out


def filter_doc(doc: ParsedDocument, rolls: set[str]) -> ParsedDocument:
    doc.students = [s for s in doc.students if s.roll_no in rolls]
    return doc


def assert_prod_shapes(mem_db: Any, rolls: list[str], sem: str, *, expect_credits: bool = True) -> None:
    for d in mem_db.sgpas.find({"roll_no": {"$in": rolls}, "semester": sem}):
        assert set(d) == SGPA_KEYS, d
        assert isinstance(d["semester"], str) and isinstance(d["sgpa"], (int, float))
    n = 0
    for d in mem_db.scores.find({"roll_no": {"$in": rolls}, "semester": sem}):
        n += 1
        assert set(d) == SCORE_KEYS if expect_credits else set(d) <= SCORE_KEYS, d
        assert isinstance(d["semester"], str) and isinstance(d["marks"], (int, float))
        assert not isinstance(d["marks"], bool)
        if expect_credits:
            assert isinstance(d["credits"], (int, float)) and d["credits_source"] in ("printed", "inferred", "catalog")
    assert n > 0


def assert_ranks_consistent(mem_db: Any, year: str, rule: derive.DeriveRule) -> None:
    """Ranks follow CGPA (desc) within the year and within each branch."""
    studs = list(mem_db.students.find({"year_of_study": year}))
    by_branch: dict[str, list] = {}
    for s in studs:
        by_branch.setdefault(s["branch_code"], []).append(s)
    for field, groups in (("rank", {"all": studs}), ("branch_rank", by_branch)):
        for members in groups.values():
            ordered = sorted(members, key=lambda s: s[field])
            cg = [float(s["cgpa"]) for s in ordered]
            assert cg == sorted(cg, reverse=True), f"{field} not ordered by CGPA"
            assert ordered[0][field] == 1
            if rule.rank_method == "ordinal":
                assert [s[field] for s in ordered] == list(range(1, len(ordered) + 1))


# --------------------------------------------------------------------------------------------
# NSUT: real 2025-26 Sem 6 gazette, 2023 batch, one branch
# --------------------------------------------------------------------------------------------

NSUT_YEAR, NSUT_BRANCH = "2023", "UCB"


@pytest.mark.skipif(not NSUT_SEM6.exists(), reason="NSUT 2025-26 gazettes not available (DDrive not mounted)")
def test_e2e_nsut_gazette_rebuilds_semester(mem_db, monkeypatch, capsys):
    from resultpipe.colleges import nsut

    data = prod_slice("nsut", NSUT_YEAR, [NSUT_BRANCH])
    rolls = sorted(s["rollNo"] for s in data["students"])
    assert len(rolls) > 30
    dropped = rolls[0]  # this student is removed from the seed: approve must insert it
    held = seed(mem_db, data, hold_back={(r, "6") for r in rolls}, drop_students={dropped})
    seed_caches(mem_db, rolls[1], NSUT_YEAR)
    prod_students = {s["rollNo"]: s for s in data["students"]}

    item = SourceItem(college="nsut", source_id="1TvKCDYTg-0rxZKbOzRhOmDMUD98AZtWF", title=NSUT_SEM6.stem,
                      kind="regular", semester=6, meta={"link_type": "drive_folder_file"})
    t0 = time.time()
    doc = filter_doc(nsut.parse(NSUT_SEM6, item), set(rolls))
    parse_s = time.time() - t0
    n_rows = len(doc.students)  # some rolls are RL (withheld) in the gazette
    assert n_rows >= 0.85 * len(rolls), (n_rows, len(rolls))
    assert doc.semesters == {6}

    store = Store("nsut", db=mem_db)
    batch_id, report, credit_report = run_pipeline(store, doc)
    assert report.ok, [c for c in report.checks if not c.ok]
    assert credit_report["filled_subject_rows"] == 0  # NSUT prints every credit
    batch = store.get_batch(batch_id)
    assert batch["status"] == "staged" and batch["staged_rows"] == len(doc.students)
    assert batch["diff"]["new_student_semesters"] == len(doc.students)  # sem 6 was held back
    assert batch["diff"]["new_students"] == (1 if any(s.roll_no == dropped for s in doc.students) else 0)
    assert store.stage(doc, report, credit_report) == batch_id  # idempotent

    code, out = cli_run(monkeypatch, mem_db, capsys, "show", batch_id, "--rows", "3")
    assert code == 0 and "Validation: OK" in out and batch_id in out
    code, out = cli_run(monkeypatch, mem_db, capsys, "approve", batch_id, "--yes")
    assert code == 0 and "Promoted." in out, out
    with pytest.raises(BatchStateError):
        store.approve(batch_id)

    b = store.get_batch(batch_id)
    promo = b["promotion"]
    assert b["status"] == "promoted" and promo["caches_invalidated"] >= 5

    # --- prod shapes ------------------------------------------------------------------------
    assert_prod_shapes(mem_db, rolls, "6")
    new = mem_db.students.find_one({"rollNo": dropped})
    if new is not None:
        assert set(new) == STUDENT_KEYS and new["year_of_study"] == NSUT_YEAR and new["rank"] >= 1
    for d in mem_db.scores.find({"roll_no": {"$in": rolls}, "semester": "6"}):
        assert d["credits_source"] == "printed" and d["marks"] == grades.grade_points("nsut", d["grade"])

    # --- values vs production's own sem-6 rows -----------------------------------------------
    prod_sg = {d["roll_no"]: d for d in held["sgpas"]}
    mine_sg = {d["roll_no"]: d for d in mem_db.sgpas.find({"roll_no": {"$in": rolls}, "semester": "6"})}
    common = sorted(set(prod_sg) & set(mine_sg))
    sgpa_eq = sum(abs(float(prod_sg[r]["sgpa"]) - float(mine_sg[r]["sgpa"])) < 0.005 for r in common)
    cr_eq = sum(prod_sg[r].get("credits_registered") == mine_sg[r]["credits_registered"] for r in common)
    cs_eq = sum(prod_sg[r].get("credits_secured") == mine_sg[r]["credits_secured"] for r in common)
    prod_gr = {(d["roll_no"], d["subject_code"]): grades.normalize_grade(d["grade"]) for d in held["scores"]}
    mine_gr = {(d["roll_no"], d["subject_code"]): d["grade"]
               for d in mem_db.scores.find({"roll_no": {"$in": rolls}, "semester": "6"})}
    gr_common = set(prod_gr) & set(mine_gr)
    gr_eq = sum(prod_gr[k] == mine_gr[k] for k in gr_common)
    assert sgpa_eq == len(common) and gr_eq >= 0.99 * len(gr_common)

    # --- derive: CGPA (Σ sgpa·cs / Σ cs, 2 dp), ordinal ranks, departments ----------------------
    mine_st = {d["rollNo"]: d for d in mem_db.students.find({"year_of_study": NSUT_YEAR})}
    cg_common = [r for r in rolls if r in mine_st and r in prod_students]
    cgpa_eq = sum(abs(float(mine_st[r]["cgpa"]) - float(prod_students[r]["cgpa"])) < 0.005 for r in cg_common)
    br_eq = sum(mine_st[r]["branch_rank"] == prod_students[r]["branch_rank"] for r in cg_common)
    cc_eq = sum(mine_st[r]["credits_completed"] == prod_students[r]["credits_completed"] for r in cg_common)
    assert cgpa_eq >= 0.9 * len(cg_common)
    assert_ranks_consistent(mem_db, NSUT_YEAR, derive.RULES["nsut"])
    dept = mem_db.departments.find_one({"year": NSUT_YEAR, "departmentCode": NSUT_BRANCH})
    assert dept is not None and set(dept) == DEPARTMENT_KEYS and dept["branchSize"] == len(mine_st)

    # --- caches + catalog -----------------------------------------------------------------------
    keys = {d["key"] for d in mem_db.cachedstats.find()}
    assert keys == {"wrapped:v2:NOT-A-ROLL-IN-BATCH:3", "yearWiseStats", f"unrelated:{NSUT_YEAR}"}, keys
    cat = {d["subject_code"]: d for d in mem_db.subjects.find()}
    assert cat and all(d["credits_source"] == "printed" and "6" in d["semesters"] for d in cat.values())

    logger.warning(
        "E2E NSUT sem6 %s %s: parse %.1fs, %d rows staged; sgpa %d/%d, credits_registered %d/%d, "
        "credits_secured %d/%d, grades %d/%d equal to prod; cgpa %d/%d, branch_rank %d/%d, "
        "credits_completed %d/%d equal to prod; %d subjects in catalog; promotion %s",
        NSUT_YEAR, NSUT_BRANCH, parse_s, len(doc.students), sgpa_eq, len(common), cr_eq, len(common), cs_eq,
        len(common), gr_eq, len(gr_common), cgpa_eq, len(cg_common), br_eq, len(cg_common), cc_eq, len(cg_common),
        len(cat), {k: promo[k] for k in ("sgpas", "scores", "students", "new_students", "caches_invalidated")},
    )


# --------------------------------------------------------------------------------------------
# IGDTUW: regular CSE sem 5 (credits inferred) then a re-appear sheet (partial rows)
# --------------------------------------------------------------------------------------------

IGDTUW_REGULAR = IGDTUW_RAW / "2016.pdf"  # B.Tech CSE 5th Semester Result December 2025 (2023 batch)
IGDTUW_REAPPEAR = IGDTUW_RAW / "2063.pdf"  # Reappear Result December 2025 (43 sections)


@pytest.mark.skipif(not (IGDTUW_REGULAR.exists() and IGDTUW_REAPPEAR.exists()),
                    reason="IGDTUW PDFs not cached under data/raw/igdtuw")
def test_e2e_igdtuw_regular_then_reappear(mem_db, monkeypatch, capsys):
    from resultpipe.colleges import igdtuw

    data = prod_slice("igdtuw", "2023", ["CSE", "CSE-AI"])
    prod_students = {s["rollNo"]: s for s in data["students"]}
    cse = sorted(r for r, s in prod_students.items() if s["branch_code"] == "CSE")
    rolls = sorted(prod_students)
    held = seed(mem_db, data, hold_back={(r, "5") for r in cse})
    seed_caches(mem_db, cse[0], "2023")
    store = Store("igdtuw", db=mem_db)

    # ---- 1. regular sheet: no printed credits → inferred ------------------------------------
    item = SourceItem(college="igdtuw", source_id="2016", title="B.Tech CSE 5th Semester Result December 2025",
                      kind="regular", semester=5, branch_hint="CSE")
    doc = filter_doc(igdtuw.parse(IGDTUW_REGULAR, item), set(rolls))
    n_rows = len(doc.students)
    assert n_rows >= 0.95 * len(cse), (n_rows, len(cse))
    batch_id, report, credit_report = run_pipeline(store, doc)
    assert report.ok, [c for c in report.checks if not c.ok]
    inferred = {code.replace(" ", ""): v["credits"] for code, v in credit_report["subjects"].items()}
    assert inferred == {"BIT301": 4, "BAS301": 4, "BCS303": 4, "HMC301": 3, "BCS353": 1, "GEC301": 2, "BCS301": 4}
    code, out = cli_run(monkeypatch, mem_db, capsys, "approve", batch_id, "--yes")
    assert code == 0 and "Promoted." in out, out
    assert_prod_shapes(mem_db, cse, "5")

    prod_sg = {d["roll_no"]: float(d["sgpa"]) for d in held["sgpas"]}
    mine_sg = {d["roll_no"]: float(d["sgpa"]) for d in mem_db.sgpas.find({"roll_no": {"$in": cse}, "semester": "5"})}
    sg_common = set(prod_sg) & set(mine_sg)
    sgpa_eq = sum(abs(prod_sg[r] - mine_sg[r]) < 0.005 for r in sg_common)
    # credits_registered / secured are now filled from the inferred credits (prod has 0)
    tot = Counter(d["credits_registered"] for d in mem_db.sgpas.find({"roll_no": {"$in": cse}, "semester": "5"}))
    assert sgpa_eq == len(sg_common) and tot.most_common(1)[0][0] == 22
    prod_gr = {(d["roll_no"], d["subject_code"]): grades.normalize_grade(d["grade"]) for d in held["scores"]}
    mine_gr = {(d["roll_no"], d["subject_code"]): d["grade"]
               for d in mem_db.scores.find({"roll_no": {"$in": cse}, "semester": "5"})}
    gr_common = set(prod_gr) & set(mine_gr)
    gr_eq = sum(prod_gr[k] == mine_gr[k] for k in gr_common)
    assert gr_eq == len(gr_common) and len(gr_common) >= 0.95 * len(prod_gr)

    mine_st = {d["rollNo"]: d for d in mem_db.students.find({"year_of_study": "2023"})}
    cgpa_eq = sum(abs(float(mine_st[r]["cgpa"]) - float(prod_students[r]["cgpa"])) < 0.0005 for r in rolls)
    assert cgpa_eq >= 0.98 * len(rolls)
    assert_ranks_consistent(mem_db, "2023", derive.RULES["igdtuw"])
    cat = {d["subject_code"]: d for d in mem_db.subjects.find()}
    assert {d["credits_source"] for d in cat.values()} == {"inferred"}

    # ---- 2. combined re-appear sheet: partial rows, whole-semester printed SGPA ----------------
    item2 = SourceItem(college="igdtuw", source_id="2063", title="Reappear Result December 2025", kind="reappear",
                       meta={"mixed": True})
    doc2 = filter_doc(igdtuw.parse(IGDTUW_REAPPEAR, item2), set(rolls))
    assert doc2.students and all(s.extra.get("partial") and s.extra.get("sgpa_scope") == "semester"
                                 for s in doc2.students)
    before_sg = {(d["roll_no"], d["semester"]): d for d in mem_db.sgpas.find({"roll_no": {"$in": rolls}})}
    before_sc = {(d["roll_no"], d["semester"], d["subject_code"]): d
                 for d in mem_db.scores.find({"roll_no": {"$in": rolls}})}
    batch2, report2, _ = run_pipeline(store, doc2)
    failed = [c.name for c in report2.checks if not c.ok and c.severity == "error"]
    assert report2.ok, failed
    b2 = store.get_batch(batch2)
    code, out = cli_run(monkeypatch, mem_db, capsys, "show", batch2)
    assert code == 0 and "Validation: OK" in out
    code, out = cli_run(monkeypatch, mem_db, capsys, "approve", batch2, "--yes")
    assert code == 0 and "Promoted." in out, out

    upgraded = sgpa_set = untouched_ok = untouched = 0
    for st in doc2.students:
        sem = str(st.semester)
        sg = mem_db.sgpas.find_one({"roll_no": st.roll_no, "semester": sem})
        if st.sgpa is not None:
            assert abs(float(sg["sgpa"]) - st.sgpa) < 0.005  # printed whole-semester SGPA promoted
            sgpa_set += 1
            prev = before_sg.get((st.roll_no, sem))
            if prev is not None:  # credits never overwritten with None / listed-subject sums
                assert sg["credits_registered"] == prev.get("credits_registered")
        listed = {s.subject_code for s in st.subjects}
        for s in st.subjects:
            d = mem_db.scores.find_one({"roll_no": st.roll_no, "semester": sem, "subject_code": s.subject_code})
            assert d["grade"] == s.grade
            old = before_sc.get((st.roll_no, sem, s.subject_code))
            upgraded += old is not None and grades.normalize_grade(old["grade"]) != s.grade
        for (r, sm, c), old in before_sc.items():  # subjects not on the sheet are untouched
            if r == st.roll_no and sm == sem and c not in listed:
                untouched += 1
                now = mem_db.scores.find_one({"_id": old["_id"]})
                untouched_ok += now["grade"] == old["grade"]
    assert untouched_ok == untouched and sgpa_set > 0
    mine_st = {d["rollNo"]: d for d in mem_db.students.find({"rollNo": {"$in": [s.roll_no for s in doc2.students]}})}
    for r, s in mine_st.items():  # IGDTUW CGPA = mean of non-zero SGPAs, 3 dp
        sg = [float(d["sgpa"]) for d in mem_db.sgpas.find({"roll_no": r}) if float(d["sgpa"]) > 0]
        assert abs(s["cgpa"] - round(sum(sg) / len(sg), 3)) < 1e-9
    logger.warning(
        "E2E IGDTUW 2023 CSE/CSE-AI: regular 2016 → %d rows, sgpa %d/%d, grades %d/%d equal to prod, cgpa %d/%d "
        "equal to prod, credits %s; reappear 2063 → %d rows (all partial), %d grades changed (diff %d), "
        "%d printed SGPAs promoted, %d other subject rows untouched; validation warnings %s",
        len(doc.students), sgpa_eq, len(sg_common), gr_eq, len(gr_common), cgpa_eq, len(rolls), inferred,
        len(doc2.students), upgraded, b2["diff"]["changed_grades"], sgpa_set, untouched,
        [c.name for c in report2.checks if not c.ok],
    )


# --------------------------------------------------------------------------------------------
# DTU: drop-folder flow (inbox → status → watch → staged/skipped → approve)
# --------------------------------------------------------------------------------------------

DTU_REGULAR = DTU_SAMPLES / "023_BTECH_IT_2_1733.pdf"  # B.Tech IT sem II, May 2024 (2023 batch)
DTU_REAPPEAR = DTU_SAMPLES / "E26_RE_BTECH_BT_4_1966.pdf"  # 1 re-appear row, 2K22/BT/64 sem 4


def _age(*paths: Path) -> None:
    old = time.time() - 3600
    for p in paths:
        os.utime(p, (old, old))


@pytest.mark.skipif(not (DTU_REGULAR.exists() and DTU_REAPPEAR.exists()), reason="DTU sample PDFs not available")
def test_e2e_dtu_inbox_flow(mem_db, tmp_path, monkeypatch, capsys):
    from resultpipe import runner
    from resultpipe.colleges import dtu

    inbox, raw = tmp_path / "inbox", tmp_path / "raw"
    inbox.mkdir()
    monkeypatch.setattr(config, "DTU_INBOX_DIR", inbox)
    monkeypatch.setattr(config, "RAW_DIR", raw)
    monkeypatch.setenv("PIPELINE_OCR", "off")
    monkeypatch.setenv("PIPELINE_DTU_STUDENT_INDEX", "off")

    data = prod_slice("dtu", "2023", ["IT"], extra_rolls=("2K22/BT/64",))
    it_rolls = sorted(s["rollNo"] for s in data["students"] if s["branch_code"] == "IT")
    held = seed(mem_db, data, hold_back={(r, "2") for r in it_rolls})
    prod_students = {s["rollNo"]: s for s in data["students"]}
    bt_before = mem_db.sgpas.find_one({"roll_no": "2K22/BT/64", "semester": "4"})

    # What the owner does: save PDFs from the browser into the inbox (with the usual mess).
    (inbox / "Downloads").mkdir()
    files = [shutil.copy(DTU_REGULAR, inbox / "Downloads" / "result.pdf"),
             shutil.copy(DTU_REGULAR, inbox / "result (1).pdf"),  # same file saved twice
             shutil.copy(DTU_REAPPEAR, inbox / DTU_REAPPEAR.name)]
    cf = inbox / "result(2).pdf"  # a Cloudflare interstitial saved with a .pdf name
    cf.write_text("<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>cf</body></html>")
    _age(*map(Path, files), cf)

    status = dtu.inbox_status()
    assert len(status) == 4
    table = dtu.format_status(status)
    assert "result.pdf" in table and "result(2).pdf" in table

    out = runner.run_once(["dtu"], db_factory=lambda c: mem_db, use_lock=False)
    s = out["colleges"]["dtu"]
    staged = [r for r in s["items"] if r["status"] == "staged"]
    skipped = [r for r in s["items"] if r["status"] == "skipped"]
    assert s["failed"] == 0 and len(staged) == 2, s["items"]
    assert skipped and all(r["reason"].startswith("ignored:") for r in skipped), skipped
    assert all(r["validation_ok"] for r in staged), [(r["title"], r["failed_checks"]) for r in staged]
    assert not [p for p in inbox.iterdir() if p.is_file()]  # everything filed away
    assert len(list((inbox / "processed").rglob("*.pdf"))) == 3
    assert list((inbox / "ignored").rglob("result(2).pdf"))
    assert runner.run_once(["dtu"], db_factory=lambda c: mem_db, use_lock=False)["colleges"]["dtu"]["items"] == []

    # pipeline state as `dtu status` shows it
    srcs = Store("dtu", db=mem_db).source_statuses()
    assert sorted(Counter(srcs.values()).items()) == [("skipped", len(skipped)), ("staged", 2)]

    reg = next(r for r in staged if r["students"] > 100)
    rea = next(r for r in staged if r["students"] < 10)
    store = Store("dtu", db=mem_db)
    assert store.get_batch(rea["batch_id"])["kind"] == "reappear"
    code, out_ = cli_run(monkeypatch, mem_db, capsys, "approve", reg["batch_id"], "--yes")
    assert code == 0 and "Promoted." in out_, out_
    code, out_ = cli_run(monkeypatch, mem_db, capsys, "approve", rea["batch_id"], "--yes")
    assert code == 0 and "Promoted." in out_, out_

    assert_prod_shapes(mem_db, it_rolls, "2")
    prod_sg = {d["roll_no"]: d for d in held["sgpas"]}
    mine_sg = {d["roll_no"]: d for d in mem_db.sgpas.find({"roll_no": {"$in": it_rolls}, "semester": "2"})}
    common = set(prod_sg) & set(mine_sg)
    sgpa_eq = sum(abs(float(prod_sg[r]["sgpa"]) - float(mine_sg[r]["sgpa"])) < 0.005 for r in common)
    cs_eq = sum(prod_sg[r].get("credits_secured") == mine_sg[r]["credits_secured"] for r in common)
    cr_eq = sum(prod_sg[r].get("credits_registered") == mine_sg[r]["credits_registered"] for r in common)
    assert sgpa_eq >= 0.99 * len(common) and len(common) >= 0.9 * len(it_rolls)
    mine_st = {d["rollNo"]: d for d in mem_db.students.find({"rollNo": {"$in": it_rolls}})}
    cgpa_eq = sum(abs(float(mine_st[r]["cgpa"]) - float(prod_students[r]["cgpa"])) < 0.0005 for r in it_rolls)
    assert_ranks_consistent(mem_db, "2023", derive.RULES["dtu"])

    # the re-appear row: printed whole-semester SGPA + TC promoted, registered credits kept
    bt = mem_db.sgpas.find_one({"roll_no": "2K22/BT/64", "semester": "4"})
    assert bt["sgpa"] == 4.79 and bt["credits_secured"] == 22
    if bt_before is not None:
        assert bt["credits_registered"] == bt_before["credits_registered"]
    logger.warning(
        "E2E DTU inbox: %d files → %d staged, %d skipped (%s); IT sem 2 sgpa %d/%d equal to prod, "
        "credits_secured %d/%d, credits_registered %d/%d (prod stores TC in both), cgpa %d/%d equal to prod; "
        "re-appear 2K22/BT/64 sem 4 sgpa %s→%s",
        len(status), len(staged), len(skipped), [r["reason"][:60] for r in skipped], sgpa_eq, len(common), cs_eq,
        len(common), cr_eq, len(common), cgpa_eq, len(it_rolls), (bt_before or {}).get("sgpa"), bt["sgpa"],
    )


def test_cli_approve_shows_live_diff_and_refuses_out_of_order(mem_db, monkeypatch, capsys):
    """Regression: `show`/`approve` used the diff frozen at staging; approving an older regular sheet
    after its re-appear sheet silently reverted the upgraded grades."""
    import hashlib
    from datetime import datetime, timezone

    from resultpipe.models import SourceItem, StudentSemesterResult, SubjectResult, ValidationReport

    def doc(tag: str, kind: str, grade: str, day: int) -> ParsedDocument:
        subs = [SubjectResult("CS201", "A", 8, credits=4, credits_source="printed"),
                SubjectResult("CS202", grade, grades.grade_points("nsut", grade), credits=4, credits_source="printed")]
        st = StudentSemesterResult("2024UCS1001", "ALICE", "UCS", "2024", 2,
                                   sgpa=round(sum(s.grade_points * 4 for s in subs) / 8, 2), subjects=subs)
        item = SourceItem(college="nsut", source_id=tag, title=tag, kind=kind,  # type: ignore[arg-type]
                          published_at=datetime(2026, 6, day, tzinfo=timezone.utc))
        return ParsedDocument(source=item, file_path=f"/tmp/{tag}.pdf",
                              file_sha256=hashlib.sha256(tag.encode()).hexdigest(), students=[st])

    ok = ValidationReport()
    ok.add("x", True)
    store = Store("nsut", db=mem_db)
    bid_reg = store.stage(doc("reg", "regular", "F", 1), ok, {})
    bid_re = store.stage(doc("re", "reappear", "B", 20), ok, {})
    code, _ = cli_run(monkeypatch, mem_db, capsys, "approve", bid_re, "--yes")
    assert code == 0
    code, out = cli_run(monkeypatch, mem_db, capsys, "show", bid_reg, "--rows", "0")
    assert code == 0 and "Diff vs production (now)" in out and "pass grade in production to a fail" in out
    assert f"newer promoted batch {bid_re}" in out
    code, out = cli_run(monkeypatch, mem_db, capsys, "approve", bid_reg, "--yes")
    assert code == 2 and "Refused" in out and "--allow-regression" in out
    assert mem_db.scores.find_one({"roll_no": "2024UCS1001", "subject_code": "CS202"})["grade"] == "B"
    code, out = cli_run(monkeypatch, mem_db, capsys, "approve", bid_reg, "--yes", "--allow-regression")
    assert code == 0 and mem_db.scores.find_one({"subject_code": "CS202"})["grade"] == "F"
