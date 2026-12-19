"""Tests for resultpipe.derive — pure rules, DB recompute (in-memory), cache invalidation.

Set RESULTPIPE_PROD_READ_TESTS=1 to also run the read-only check against the production DBs
(only find() is used) that recomputing unchanged data reproduces the stored values.
"""

from __future__ import annotations

import os

import pytest
from bson import ObjectId

from resultpipe import derive
from resultpipe.derive import DeriveRule


def sg(sem: str, sgpa: float, reg: float, sec: float | None = None) -> dict:
    return {"semester": sem, "sgpa": sgpa, "credits_registered": reg, "credits_secured": reg if sec is None else sec}


# ---- compute_cgpa ------------------------------------------------------------------------------


def test_cgpa_nsut_weights_by_credits_secured():
    rows = [sg("1", 8.0, 20, 20), sg("2", 6.0, 24, 12)]
    cgpa, cc = derive.compute_cgpa(rows, derive.RULES["nsut"])
    assert cgpa == round((8 * 20 + 6 * 12) / 32, 2) == 7.25
    assert cc == 32


def test_cgpa_dtu_weights_by_registered_and_drops_zero_credit_semesters():
    # A withheld semester stored as sgpa 0 / credits 0 must not drag the CGPA down (matches prod).
    rows = [sg("1", 0, 0, 0), sg("2", 7.0, 20), sg("3", 9.0, 22)]
    cgpa, cc = derive.compute_cgpa(rows, derive.RULES["dtu"])
    assert cgpa == round((7 * 20 + 9 * 22) / 42, 3)
    assert cc == 42


def test_cgpa_igdtuw_mean_of_nonzero_and_credits_completed_kept_when_unknown():
    rows = [sg("1", 9.0, 0, 0), sg("2", 0, 0, 0), sg("3", 8.0, 0, 0)]
    cgpa, cc = derive.compute_cgpa(rows, derive.RULES["igdtuw"])
    assert cgpa == 8.5
    assert cc is None  # no credits known → caller keeps the stored credits_completed


def test_cgpa_weighted_rule_falls_back_to_equal_when_no_credits_at_all():
    cgpa, _ = derive.compute_cgpa([sg("1", 9.0, 0), sg("2", 7.0, 0)], derive.RULES["nsut"])
    assert cgpa == 8.0


def test_cgpa_none_without_sgpas_and_tolerates_string_numbers():
    assert derive.compute_cgpa([], derive.DEFAULT_RULE) == (None, None)
    rows = [{"semester": "1", "sgpa": "8", "credits_registered": "20", "credits_secured": "20"}]
    assert derive.compute_cgpa(rows, derive.DEFAULT_RULE) == (8.0, 20)


# ---- ranks / percentiles / departments ---------------------------------------------------------


def _students(cgpas: list[float], branches: list[str] | None = None) -> list[dict]:
    branches = branches or ["A"] * len(cgpas)
    return [{"_id": ObjectId(), "rollNo": f"R{i}", "cgpa": c, "branch_code": b} for i, (c, b) in
            enumerate(zip(cgpas, branches))]


def test_competition_ranks_and_percentile():
    st = _students([9.0, 8.0, 8.0, 7.0], ["A", "B", "A", "B"])
    r = derive.assign_ranks(st, DeriveRule(rank_method="competition", percentile="n_minus_r_over_n"))
    got = [(r[s["_id"]]["rank"], r[s["_id"]]["branch_rank"], r[s["_id"]]["percentile"]) for s in st]
    assert got == [(1, 1, 75.0), (2, 1, 50.0), (2, 2, 50.0), (4, 2, 0.0)]


def test_dtu_percentile_formula():
    st = _students([9.0, 8.0, 8.0, 7.0])
    r = derive.assign_ranks(st, derive.RULES["dtu"])
    assert [r[s["_id"]]["percentile"] for s in st] == [100.0, 75.0, 75.0, 25.0]


def test_nsut_ordinal_ranks_break_ties_by_insertion_order():
    st = _students([8.0, 9.0, 8.0])  # ObjectIds increase in creation order
    r = derive.assign_ranks(st, derive.RULES["nsut"])
    assert [r[s["_id"]]["rank"] for s in st] == [2, 1, 3]
    assert [r[s["_id"]]["percentile"] for s in st] == [50.0, 100.0, 0.0]  # (N-r)/(N-1)
    one = _students([5.0])
    assert derive.assign_ranks(one, derive.RULES["nsut"])[one[0]["_id"]]["percentile"] == 100.0


def test_department_stats_shape_and_mode_tiebreak():
    st = _students([8.04, 7.96, 6.0, 6.01, 9.0])
    (d,) = derive.department_stats("2024", st, derive.RULES["dtu"])
    assert d == {"year": "2024", "departmentCode": "A", "AverageCGPA": 7.4, "highestCGPA": 9.0, "lowestCGPA": 6.0,
                 "medianCGPA": 7.96, "modeCGPA": 8.0, "branchSize": 5}
    (d_min,) = derive.department_stats("2024", st, derive.RULES["nsut"])
    assert d_min["modeCGPA"] == 6.0


def test_college_for_db():
    class N:  # minimal stand-in with a .name
        def __init__(self, name):
            self.name = name

    assert derive.college_for_db(N("resulthubigdtuw")) == "igdtuw"
    assert derive.college_for_db(N("resulthubdtu")) == "dtu"
    assert derive.college_for_db(N("resulthubnsut")) == "nsut"
    assert derive.college_for_db(N("test_3")) is None


# ---- recompute against the in-memory DB ----------------------------------------------------------


def _seed(db) -> None:
    db.students.insert_many([
        {"rollNo": "2024UCS1", "name": "A", "branch_code": "UCS", "year_of_study": "2024", "cgpa": 0, "rank": 0,
         "credits_completed": 0, "percentile": 0, "branch_rank": 0, "profile_views": 3},
        {"rollNo": "2024UCS2", "name": "B", "branch_code": "UCS", "year_of_study": "2024", "cgpa": 7.5, "rank": 9,
         "credits_completed": 20, "percentile": 0, "branch_rank": 0, "profile_views": 0},
        {"rollNo": "2024UEC1", "name": "C", "branch_code": "UEC", "year_of_study": "2024", "cgpa": 9.0, "rank": 1,
         "credits_completed": 20, "percentile": 100, "branch_rank": 1, "profile_views": 0},
        {"rollNo": "2023UCS1", "name": "D", "branch_code": "UCS", "year_of_study": "2023", "cgpa": 5.0, "rank": 7,
         "credits_completed": 0, "percentile": 0, "branch_rank": 7, "profile_views": 0},
    ])
    db.sgpas.insert_many([
        {"roll_no": "2024UCS1", "semester": "1", "sgpa": 8.0, "credits_registered": 20, "credits_secured": 20},
        {"roll_no": "2024UCS1", "semester": "2", "sgpa": 9.0, "credits_registered": 20, "credits_secured": 20},
        {"roll_no": "2024UCS2", "semester": "1", "sgpa": 6.0, "credits_registered": 20, "credits_secured": 20},
        {"roll_no": "2024UEC1", "semester": "1", "sgpa": 9.0, "credits_registered": 20, "credits_secured": 20},
        {"roll_no": "2023UCS1", "semester": "1", "sgpa": 4.0, "credits_registered": 20, "credits_secured": 20},
    ])


def test_recompute_all_students_of_a_year(mem_db):
    _seed(mem_db)
    s = derive.recompute(mem_db, years=["2024"], rule=derive.RULES["nsut"])
    assert s["students"] == 3 and s["cgpa_changed"] == 2
    st = {d["rollNo"]: d for d in mem_db.students.find()}
    assert st["2024UCS1"]["cgpa"] == 8.5 and st["2024UCS1"]["credits_completed"] == 40
    assert st["2024UCS2"]["cgpa"] == 6.0
    assert [st[r]["rank"] for r in ("2024UEC1", "2024UCS1", "2024UCS2")] == [1, 2, 3]
    assert st["2024UCS1"]["branch_rank"] == 1 and st["2024UCS2"]["branch_rank"] == 2
    assert st["2024UCS1"]["percentile"] == 50.0
    assert st["2024UCS1"]["profile_views"] == 3  # untouched fields stay
    assert st["2023UCS1"]["cgpa"] == 5.0 and st["2023UCS1"]["rank"] == 7  # other years untouched
    depts = {d["departmentCode"]: d for d in mem_db.departments.find({"year": "2024"})}
    assert depts["UCS"]["branchSize"] == 2 and depts["UCS"]["Name"] == "UCS" and depts["UCS"]["highestCGPA"] == 8.5
    assert mem_db.departments.count_documents({"year": "2023"}) == 0


def test_recompute_roll_scope_keeps_other_cgpas_but_reranks_whole_year(mem_db):
    _seed(mem_db)
    derive.recompute(mem_db, roll_nos=["2024UCS1"], rule=derive.RULES["dtu"])
    st = {d["rollNo"]: d for d in mem_db.students.find()}
    assert st["2024UCS1"]["cgpa"] == 8.5
    assert st["2024UCS2"]["cgpa"] == 7.5  # not in roll scope → stored CGPA kept (may be official)
    assert st["2024UCS2"]["rank"] == 3 and st["2024UEC1"]["rank"] == 1  # ranks recomputed year-wide
    assert st["2023UCS1"]["rank"] == 7  # year not affected


def test_recompute_dry_run_writes_nothing(mem_db):
    _seed(mem_db)
    before = mem_db.command("dbHash")["md5"]
    s = derive.recompute(mem_db, dry_run=True)
    assert s["updated"] > 0
    assert mem_db.command("dbHash")["md5"] == before


def test_invalidate_caches(mem_db):
    keys = ["yearWiseStatsV2", "subjectAveragesV2", "battle:branch:UCS:UEC", "subjectAnalyticsV4:CS101:*:*",
            "wrapped:v3:2024UCS1:3", "wrapped:v3:2024UCS2:3", "wrapped:v3:2K22/IT/114:5",
            "yearWiseStats", "subjectAnalyticsV2:CS101"]
    mem_db.cachedstats.insert_many([{"key": k, "data": {}} for k in keys])
    n = derive.invalidate_caches(mem_db, ["2024UCS1", "2K22/IT/114"])
    assert n == 6
    left = sorted(d["key"] for d in mem_db.cachedstats.find())
    assert left == ["subjectAnalyticsV2:CS101", "wrapped:v3:2024UCS2:3", "yearWiseStats"]


# ---- optional: read-only check against production -------------------------------------------------


@pytest.mark.skipif(os.getenv("RESULTPIPE_PROD_READ_TESTS") != "1", reason="set RESULTPIPE_PROD_READ_TESTS=1")
@pytest.mark.parametrize("college,year", [("nsut", "2024"), ("dtu", "2024")])
def test_rules_reproduce_production_values(college, year):
    """READ-ONLY: recomputing an unchanged year reproduces the stored cgpa/rank/percentile."""
    from resultpipe.store import connect

    db = connect(college)
    students = list(db.students.find({"year_of_study": year}, {"rollNo": 1, "branch_code": 1, "year_of_study": 1,
                                                                "cgpa": 1, "credits_completed": 1, "rank": 1,
                                                                "branch_rank": 1, "percentile": 1}))
    sgpas = derive._load_sgpas(db, [s["rollNo"] for s in students])
    _, changes = derive.plan_year(students, sgpas, derive.RULES[college], None)
    assert len(changes) <= len(students) * 0.001, list(changes.items())[:5]
