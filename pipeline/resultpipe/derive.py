"""
Derived statistics: CGPA, credits_completed, rank, branch_rank, percentile, departments,
plus cache invalidation for the Node backend's `cachedstats` collection.

The formulas below were determined EMPIRICALLY against the production databases (read-only,
2026-12-18, all students of every college) so that recomputing unchanged data reproduces the
values the backend already serves:

=========  ==========================================================  ==============================
college    CGPA                                                        ranks / percentile
=========  ==========================================================  ==============================
nsut       round(Σ sgpa·credits_secured / Σ credits_secured, 2)        ordinal (1,2,3,…; ties broken
           → 8649/8649 students reproduced exactly                     by insertion order = _id);
                                                                       pct = (N−r)/(N−1)·100
                                                                       → 8649/8649 rank, branch_rank
                                                                         and percentile match
dtu        round(Σ sgpa·credits_registered / Σ credits_registered, 3)  competition (1,2,2,4);
           → 10480/10481 (credits_secured gives the same result:       pct = (N−r+1)/N·100
             DTU rows have registered == secured)                      → 10506/10506 match
igdtuw     round(mean of the non-zero SGPAs, 3)  (no credits in DB)    competition; pct =
           → 3986/3987                                                 (N−r+1)/N·100 (stored ranks
                                                                       are stale: computed when the
                                                                       2022/2023 cohorts had 3/2
                                                                       more students)
=========  ==========================================================  ==============================

`credits_completed` = Σ credits_secured (nsut 8649/8649, dtu 10478/10481). IGDTUW has no
credits in prod (all 0), so credits_completed is only recomputed when every semester of the
student has known credits; otherwise the existing value is kept.

All per-college choices live in `RULES` and can be overridden per call (`rule=`).

Note: the CONTRACT default (competition ranks + (N−r)/N percentile + credits_registered
weights) does not match NSUT's or DTU's stored data, so the empirically verified rules are used
instead; `DEFAULT_RULE` (used for unknown databases, e.g. tests) is the contract's default.
"""

from __future__ import annotations

import logging
import re
import statistics
from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Literal, Optional

from pymongo import UpdateOne

logger = logging.getLogger(__name__)

CgpaWeight = Literal["credits_secured", "credits_registered", "equal", "equal_nonzero"]
RankMethod = Literal["competition", "ordinal"]
PercentileFormula = Literal["n_minus_r_over_n", "n_minus_r_plus_1_over_n", "n_minus_r_over_n_minus_1"]


@dataclass(frozen=True)
class DeriveRule:
    """How a college's derived fields are computed (see module docstring for the evidence)."""

    cgpa_weight: CgpaWeight = "credits_registered"
    cgpa_round: int = 2
    rank_method: RankMethod = "competition"
    percentile: PercentileFormula = "n_minus_r_over_n"
    # Only recompute credits_completed when every semester has known credits (else keep stored value).
    credits_completed_requires_all_known: bool = True
    # departments.modeCGPA = mode of CGPAs rounded to 1 dp; which value wins a multi-mode tie.
    mode_tiebreak: Literal["max", "min"] = "max"


DEFAULT_RULE = DeriveRule()  # the CONTRACTS.md default

RULES: dict[str, DeriveRule] = {
    "nsut": DeriveRule("credits_secured", 2, "ordinal", "n_minus_r_over_n_minus_1", mode_tiebreak="min"),
    "dtu": DeriveRule("credits_registered", 3, "competition", "n_minus_r_plus_1_over_n"),
    "igdtuw": DeriveRule("equal_nonzero", 3, "competition", "n_minus_r_plus_1_over_n"),
}

# cachedstats keys the backend builds from data that a promotion changes.
CACHE_EXACT_KEYS = ("yearWiseStatsV2", "subjectAveragesV2")
CACHE_PREFIXES = ("battle:", "subjectAnalyticsV4:")
WRAPPED_KEY_RE = re.compile(r"^wrapped:[^:]*:(?P<roll>.+):[^:]*$")  # wrapped:<version>:<roll>:<sem>

_CHUNK = 5000


# --------------------------------------------------------------------------------------------
# Pure computations (no DB) — used by recompute() and by the read-only verification against prod.
# --------------------------------------------------------------------------------------------


def college_for_db(db: Any) -> Optional[str]:
    """Best-effort college from a database name (resulthubnsut / resulthubdtu / resulthubigdtuw)."""
    name = str(getattr(db, "name", "")).lower()
    for college in ("igdtuw", "nsut", "dtu"):  # igdtuw first: "igdtuw" contains "dtu"
        if college in name:
            return college
    return None


def rule_for(college: Optional[str]) -> DeriveRule:
    return RULES.get(college or "", DEFAULT_RULE)


def _num(v: Any) -> Optional[float]:
    """Float or None; tolerates strings (some legacy prod fields are strings)."""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def compute_cgpa(sgpa_rows: Iterable[dict], rule: DeriveRule) -> tuple[Optional[float], Optional[float]]:
    """
    (cgpa, credits_completed) from a student's `sgpas` rows.

    cgpa is None when there is no usable SGPA (caller keeps the stored value).
    credits_completed is None when it can't be computed reliably (caller keeps the stored value).

    Credit-weighted rules weight every semester by its credits, so semesters stored with 0 credits
    simply drop out — exactly how the stored prod CGPAs were produced (e.g. NSUT/DTU rows with
    sgpa 0 / credits 0 for withheld semesters, or an NSUT row with sgpa 9 but credits 0). Only when
    NO semester has credits (IGDTUW-style data) does it fall back to equal weights of the non-zero
    SGPAs. (CONTRACTS.md said "equal weights when any semester lacks credits"; that reproduces
    fewer stored values — 43 NSUT and 128 DTU students would change — so it is not used.)
    """
    rows = [r for r in sgpa_rows if _num(r.get("sgpa")) is not None]
    if not rows:
        return None, None
    sg = [_num(r["sgpa"]) or 0.0 for r in rows]
    reg = [_num(r.get("credits_registered")) or 0.0 for r in rows]
    sec = [_num(r.get("credits_secured")) or 0.0 for r in rows]
    # A semester "lacks credits" when it has a real SGPA but no registered credits.
    all_known = not any(g > 0 and c <= 0 for g, c in zip(sg, reg))
    any_known = any(c > 0 for c in reg)

    weight = rule.cgpa_weight
    if weight in ("credits_secured", "credits_registered") and not any_known:
        weight = "equal_nonzero"

    if weight == "equal_nonzero":
        nz = [x for x in sg if x > 0]
        value = sum(nz) / len(nz) if nz else 0.0
    elif weight == "equal":
        value = sum(sg) / len(sg)
    else:
        w = sec if weight == "credits_secured" else reg
        total = sum(w)
        value = sum(a * b for a, b in zip(sg, w)) / total if total > 0 else 0.0

    credits_completed: Optional[float] = sum(sec)
    if rule.credits_completed_requires_all_known and not (all_known and any_known):
        credits_completed = None
    if credits_completed is not None and float(credits_completed).is_integer():
        credits_completed = int(credits_completed)
    return round(value, rule.cgpa_round), credits_completed


def _percentile(n: int, r: int, formula: PercentileFormula) -> float:
    if formula == "n_minus_r_over_n_minus_1":
        value = 100.0 if n <= 1 else (n - r) / (n - 1) * 100
    elif formula == "n_minus_r_plus_1_over_n":
        value = (n - r + 1) / n * 100
    else:
        value = (n - r) / n * 100
    return round(value, 2)


def _rank_list(students: list[dict], method: RankMethod) -> list[int]:
    """Ranks for students already sorted by (cgpa desc, tie-break)."""
    out: list[int] = []
    for i, s in enumerate(students):
        if method == "competition" and i > 0 and _cg(s) == _cg(students[i - 1]):
            out.append(out[-1])
        else:
            out.append(i + 1)
    return out


def _cg(s: dict) -> float:
    return _num(s.get("cgpa")) or 0.0


def _sort_key(s: dict) -> tuple:
    # CGPA desc; ties by _id (insertion order) — reproduces NSUT's ordinal ranks exactly.
    oid = s.get("_id")
    return (-_cg(s), str(oid) if oid is not None else "", s.get("rollNo", ""))


def assign_ranks(students: list[dict], rule: DeriveRule) -> dict[Any, dict[str, float]]:
    """
    {student key: {rank, branch_rank, percentile}} for one admission year's students.
    The key is `_id` when present, else `rollNo`. N = all students of the year (incl. cgpa 0).
    """
    ordered = sorted(students, key=_sort_key)
    n = len(ordered)
    out: dict[Any, dict[str, float]] = {}
    for s, r in zip(ordered, _rank_list(ordered, rule.rank_method)):
        out[s.get("_id", s.get("rollNo"))] = {"rank": r, "percentile": _percentile(n, r, rule.percentile)}
    by_branch: dict[str, list[dict]] = defaultdict(list)
    for s in ordered:
        by_branch[s.get("branch_code") or ""].append(s)
    for group in by_branch.values():
        for s, r in zip(group, _rank_list(group, rule.rank_method)):
            out[s.get("_id", s.get("rollNo"))]["branch_rank"] = r
    return out


def department_stats(year: str, students: list[dict], rule: DeriveRule = DEFAULT_RULE) -> list[dict]:
    """
    Per-branch stats for one year (shape of the old generate_department_stats.py). Verified on prod:
    mean/median/min/max (2 dp) and branchSize match every NSUT and DTU department; modeCGPA is the
    mode of CGPAs rounded to 1 dp (DTU 59/59, IGDTUW 33/33; NSUT 64/72 — the rest are genuine ties).
    `Name` is not produced here (set to the code only when a department is first inserted).
    """
    by_branch: dict[str, list[float]] = defaultdict(list)
    for s in students:
        cg = _num(s.get("cgpa"))
        if cg is not None:
            by_branch[s.get("branch_code") or "Unknown"].append(cg)
    pick = max if rule.mode_tiebreak == "max" else min
    out = []
    for code, cgpas in sorted(by_branch.items()):
        out.append(
            {
                "year": year,
                "departmentCode": code,
                "AverageCGPA": round(statistics.mean(cgpas), 2),
                "highestCGPA": round(max(cgpas), 2),
                "lowestCGPA": round(min(cgpas), 2),
                "medianCGPA": round(statistics.median(cgpas), 2),
                "modeCGPA": pick(statistics.multimode(round(c, 1) for c in cgpas)),
                "branchSize": len(cgpas),
            }
        )
    return out


def plan_year(
    students: list[dict],
    sgpas_by_roll: dict[str, list[dict]],
    rule: DeriveRule,
    recompute_rolls: Optional[set[str]],
) -> tuple[list[dict], dict[Any, dict]]:
    """
    Compute new derived fields for one year (pure). Returns (students with updated cgpa,
    {key: changed fields}). `recompute_rolls=None` means recompute every student's CGPA;
    otherwise only those rolls (plus students with no stored cgpa) — others keep their CGPA.
    """
    updated: list[dict] = []
    changes: dict[Any, dict] = defaultdict(dict)
    for s in students:
        s = dict(s)
        key = s.get("_id", s.get("rollNo"))
        roll = s.get("rollNo")
        if recompute_rolls is None or roll in recompute_rolls or s.get("cgpa") is None:
            cgpa, cc = compute_cgpa(sgpas_by_roll.get(roll, []), rule)
            if cgpa is not None and _num(s.get("cgpa")) != cgpa:
                changes[key]["cgpa"] = cgpa
                s["cgpa"] = cgpa
            if cgpa is None and s.get("cgpa") is None:
                changes[key]["cgpa"] = 0
                s["cgpa"] = 0
            if cc is not None and _num(s.get("credits_completed")) != cc:
                changes[key]["credits_completed"] = cc
        updated.append(s)
    by_key = {s.get("_id", s.get("rollNo")): s for s in updated}
    for key, fields in assign_ranks(updated, rule).items():
        current = by_key[key]
        for f, v in fields.items():
            if _num(current.get(f)) != v:
                changes[key][f] = v
    return updated, {k: v for k, v in changes.items() if v}


# --------------------------------------------------------------------------------------------
# DB operations
# --------------------------------------------------------------------------------------------


def _chunks(seq: list, n: int = _CHUNK) -> Iterable[list]:
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


def _load_sgpas(db: Any, rolls: list[str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    proj = {"_id": 0, "roll_no": 1, "semester": 1, "sgpa": 1, "credits_registered": 1, "credits_secured": 1}
    for chunk in _chunks(rolls):
        for row in db.sgpas.find({"roll_no": {"$in": chunk}}, proj):
            out[row["roll_no"]].append(row)
    return out


def recompute(
    db: Any,
    years: list[str] | None = None,
    roll_nos: list[str] | None = None,
    *,
    college: Optional[str] = None,
    rule: Optional[DeriveRule] = None,
    dry_run: bool = False,
) -> dict:
    """
    Recompute derived fields in `db` (a pymongo Database of ONE college).

    - CGPA / credits_completed: for `roll_nos` (if given) else for every student of `years`.
    - rank / branch_rank / percentile: for the whole of every affected year.
    - departments: upserted for every affected (year, branch).
    years=None and roll_nos=None → all years. With dry_run=True nothing is written (the
    returned summary says what would change).
    """
    college = college or college_for_db(db)
    rule = rule or rule_for(college)
    recompute_rolls = set(roll_nos) if roll_nos else None

    if years is None and roll_nos:
        years = sorted(
            {d["year_of_study"] for d in db.students.find({"rollNo": {"$in": list(roll_nos)}}, {"year_of_study": 1})}
        )
    if years is None:
        years = sorted(y for y in db.students.distinct("year_of_study") if y)
    years = [str(y) for y in years]

    proj = {"rollNo": 1, "branch_code": 1, "year_of_study": 1, "cgpa": 1, "credits_completed": 1,
            "rank": 1, "branch_rank": 1, "percentile": 1}
    summary: dict[str, Any] = {"college": college, "rule": asdict(rule), "years": {}, "dry_run": dry_run,
                               "students": 0, "updated": 0, "cgpa_changed": 0, "departments_upserted": 0}
    for year in years:
        students = list(db.students.find({"year_of_study": year}, proj))
        if not students:
            continue
        sgpas = _load_sgpas(db, [s["rollNo"] for s in students])
        updated, changes = plan_year(students, sgpas, rule, recompute_rolls)
        cgpa_changed = sum(1 for c in changes.values() if "cgpa" in c)
        ops = [UpdateOne({"_id": k}, {"$set": fields}) for k, fields in changes.items()]
        depts = department_stats(year, updated, rule)
        dept_ops = [
            UpdateOne(
                {"year": d["year"], "departmentCode": d["departmentCode"]},
                {"$set": {k: v for k, v in d.items() if k not in ("year", "departmentCode")},
                 "$setOnInsert": {"Name": d["departmentCode"]}},
                upsert=True,
            )
            for d in depts
        ]
        if not dry_run:
            for chunk in _chunks(ops, 1000):
                db.students.bulk_write(chunk, ordered=False)
            if dept_ops:
                db.departments.bulk_write(dept_ops, ordered=False)
        summary["years"][year] = {"students": len(students), "updated": len(changes), "cgpa_changed": cgpa_changed,
                                  "departments": len(depts)}
        summary["students"] += len(students)
        summary["updated"] += len(changes)
        summary["cgpa_changed"] += cgpa_changed
        summary["departments_upserted"] += len(dept_ops)
        logger.info("derive %s year %s: %d students, %d updated (%d cgpa), %d departments%s", college, year,
                    len(students), len(changes), cgpa_changed, len(depts), " [dry-run]" if dry_run else "")
    return summary


def stale_cache_keys(db: Any, roll_nos: Iterable[str] = ()) -> list[str]:
    """cachedstats keys made stale by a promotion touching `roll_nos` (read-only)."""
    rolls = set(roll_nos)
    prefix_re = "^(" + "|".join(re.escape(p) for p in CACHE_PREFIXES) + "|wrapped:)"
    keys = [d["key"] for d in db.cachedstats.find({"key": {"$regex": prefix_re}}, {"key": 1, "_id": 0})]
    stale = [k for k in CACHE_EXACT_KEYS if db.cachedstats.count_documents({"key": k}, limit=1)]
    for k in keys:
        if k.startswith("wrapped:"):
            m = WRAPPED_KEY_RE.match(k)
            if m and m.group("roll") in rolls:
                stale.append(k)
        else:
            stale.append(k)
    return stale


def invalidate_caches(db: Any, roll_nos: Iterable[str] = ()) -> int:
    """Delete stale cachedstats entries (see CONTRACTS.md). Returns the number deleted."""
    keys = stale_cache_keys(db, roll_nos)
    deleted = 0
    for chunk in _chunks(keys, 1000):
        deleted += db.cachedstats.delete_many({"key": {"$in": chunk}}).deleted_count
    logger.info("invalidated %d cachedstats entries", deleted)
    return deleted


__all__ = [
    "DeriveRule", "RULES", "DEFAULT_RULE", "compute_cgpa", "assign_ranks", "department_stats", "plan_year",
    "recompute", "invalidate_caches", "stale_cache_keys", "college_for_db", "rule_for",
]
