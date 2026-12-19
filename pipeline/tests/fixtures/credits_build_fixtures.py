"""
Build ground-truth credit cohorts from NSUT text gazettes (which print per-subject credits),
and optionally write small anonymised JSON fixtures for tests/test_credits.py.

This is a dev/benchmark tool, not part of the pipeline. It is deliberately independent of the
real NSUT adapter: it reads the text layer token-by-token, takes every `GR GP CRP` triple
after the roll number, and derives each subject's credits from CRP / GP; subjects are then
given the cohort-wide modal value, and a student is kept only if Σ CRP == TOT CRP and
Σ Cr == TOT CR (so wrapping/garbling never leaks into the ground truth).

Usage (from pipeline/):
    .venv/bin/python tests/fixtures/credits_build_fixtures.py bench      # accuracy report
    .venv/bin/python tests/fixtures/credits_build_fixtures.py write      # (re)write fixtures
    (`write` also reads two IGDTUW cohorts from the production DB — find() only.)
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

PIPELINE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PIPELINE_DIR))

from resultpipe import credits  # noqa: E402
from resultpipe.models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult  # noqa: E402

PDF_ROOT = Path("/Volumes/DDrive/codes/resulthubnsutpipeline/original-data/2025-2026")
FIXTURE_DIR = Path(__file__).resolve().parent

GRADES = {"O", "A+", "A", "B+", "B", "C", "D", "P", "F", "FD", "AB"}
CODE_RE = re.compile(r"^(?=[A-Z0-9]*\d{2})[A-Z]{2}[A-Z0-9]{3,}$")
ROLL_RE = re.compile(r"^\d{4}U[A-Z]{2}\d{4}$")
SGPA_RE = re.compile(r"^\d{1,2}\.\d\d$")
SEM_RE = re.compile(r"Semester:\s*(\d+)")


def _is_int(t: str) -> bool:
    return t.isdigit()


def parse_gazette(path: Path) -> list[dict[str, Any]]:
    """Return raw student dicts: roll, semester, codes, triples, tot_cr, tot_crp, sgpa."""
    import pdfplumber

    out: list[dict[str, Any]] = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            m = SEM_RE.search(text)
            sem = int(m.group(1)) if m else None
            lines = text.splitlines()
            # Block starts at a line ending in ≥1 subject codes (the name + codes line).
            starts = []
            for i, ln in enumerate(lines):
                toks = ln.split()
                n_codes = 0
                for t in reversed(toks):
                    if CODE_RE.match(t):
                        n_codes += 1
                    else:
                        break
                if n_codes and n_codes < len(toks):
                    starts.append((i, toks[len(toks) - n_codes :]))
            for bi, (i, codes) in enumerate(starts):
                end = starts[bi + 1][0] if bi + 1 < len(starts) else len(lines)
                toks = " ".join(lines[i + 1 : end]).split()
                roll_i = next((k for k, t in enumerate(toks) if ROLL_RE.match(t)), None)
                sg_i = next((k for k, t in enumerate(toks) if SGPA_RE.match(t) and roll_i is not None and k > roll_i), None)
                if roll_i is None or sg_i is None or sg_i < 2:
                    continue
                seg = toks[roll_i + 1 : sg_i + 2]
                triples = []
                k = 0
                while k + 2 < len(seg):
                    g, a, b = seg[k], seg[k + 1], seg[k + 2].rstrip("*")
                    if g in GRADES and _is_int(a) and _is_int(b):
                        triples.append((g, int(a), int(b), seg[k + 2].endswith("*")))
                        k += 3
                    else:
                        k += 1
                try:
                    tot_cr, tot_crp = int(toks[sg_i - 2]), int(toks[sg_i - 1])
                    cs = int(toks[sg_i + 1]) if sg_i + 1 < len(toks) and _is_int(toks[sg_i + 1]) else None
                except ValueError:
                    continue
                out.append(
                    {
                        "roll": toks[roll_i],
                        "semester": sem,
                        "codes": codes,
                        "triples": triples,
                        "tot_cr": tot_cr,
                        "tot_crp": tot_crp,
                        "sgpa": float(toks[sg_i]),
                        "cs": cs,
                    }
                )
    return out


def _cached_parse(pdf: Path) -> list[dict[str, Any]]:
    """parse_gazette with an optional JSON cache (set CREDITS_BENCH_CACHE=<dir>)."""
    cache_dir = os.environ.get("CREDITS_BENCH_CACHE")
    if not cache_dir:
        return parse_gazette(pdf)
    cache = Path(cache_dir) / f"{pdf.parent.name}-{pdf.stem}.json"
    if cache.exists():
        return json.loads(cache.read_text())
    raw = parse_gazette(pdf)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(raw))
    return raw


def ground_truth(raw: list[dict[str, Any]]) -> tuple[dict[str, float], list[dict[str, Any]], int]:
    """Subject → credits (modal CRP/GP over passing rows) and the students consistent with it."""
    votes: dict[str, Counter] = defaultdict(Counter)
    for s in raw:
        if len(s["triples"]) != len(s["codes"]):
            continue
        for code, (g, gp, crp, _) in zip(s["codes"], s["triples"]):
            if gp > 0 and crp % gp == 0:
                votes[code][crp // gp] += 1
    truth = {c: float(v.most_common(1)[0][0]) for c, v in votes.items()}
    good, dropped = [], 0
    for s in raw:
        ok = len(s["triples"]) == len(s["codes"]) and all(c in truth for c in s["codes"])
        if ok:
            crs = [truth[c] for c in s["codes"]]
            ok = (
                sum(t[2] for t in s["triples"]) == s["tot_crp"]
                and sum(crs) == s["tot_cr"]
                and all(t[2] == t[1] * cr for t, cr in zip(s["triples"], crs))
            )
        if ok:
            good.append(s)
        else:
            dropped += 1
    return truth, good, dropped


def to_document(students: list[dict[str, Any]], truth: dict[str, float] | None, *, with_tot_cr: bool = False) -> ParsedDocument:
    """ParsedDocument with credits hidden (truth=None) or filled as printed."""
    rows = []
    for s in students:
        subs = [
            SubjectResult(
                subject_code=c,
                grade=g,
                grade_points=float(gp),
                credits=(truth[c] if truth else None),
                credits_source=("printed" if truth else None),
            )
            for c, (g, gp, _crp, _f) in zip(s["codes"], s["triples"])
        ]
        rows.append(
            StudentSemesterResult(
                roll_no=s["roll"],
                name="",
                branch_code=s["roll"][4:7],
                year_of_study=s["roll"][:4],
                semester=s["semester"],
                sgpa=s["sgpa"],
                credits_registered=float(s["tot_cr"]) if with_tot_cr else None,
                total_credit_points=float(s["tot_crp"]) if with_tot_cr else None,
                subjects=subs,
            )
        )
    return ParsedDocument(
        source=SourceItem(college="nsut", source_id="bench", title="bench"),
        file_path="",
        file_sha256="",
        students=rows,
    )


def cohorts(students: list[dict[str, Any]]) -> dict[tuple[int, str], list[dict[str, Any]]]:
    """(semester, branch) cohorts — what one IGDTUW-style document would contain."""
    out: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for s in students:
        out[(s["semester"], s["roll"][4:7])].append(s)
    return out


def bench(with_tot_cr: bool = False) -> dict[str, Any]:
    pdfs = sorted(PDF_ROOT.glob("*/Gazette Report B Tech Sem *.pdf"))
    agg = Counter()
    rows_out = []
    t_all = time.time()
    for pdf in pdfs:
        raw = _cached_parse(pdf)
        truth, good, dropped = ground_truth(raw)
        agg["raw"] += len(raw)
        agg["dropped"] += dropped
        for key, members in sorted(cohorts(good).items()):
            doc = to_document(members, None, with_tot_cr=with_tot_cr)
            t = time.time()
            rep = credits.infer_credits(doc)
            dt = time.time() - t
            subj = {c for s in members for c in s["codes"]}
            got = {sub.subject_code: sub.credits for st in doc.students for sub in st.subjects}
            exact = sum(1 for c in subj if got.get(c) == truth[c])
            matched = sum(cp["matched"] for cp in rep["components"])
            evid = sum(cp["evidence"] for cp in rep["components"])
            # Student-level: every one of the student's credits recovered exactly.
            stu_exact = sum(
                1 for s in members if all(got.get(c) == truth[c] for c in s["codes"])
            )
            agg["cohorts"] += 1
            agg["cohorts_exact"] += exact == len(subj)
            agg["subjects"] += len(subj)
            agg["subjects_exact"] += exact
            agg["students"] += len(members)
            agg["students_all_credits_exact"] += stu_exact
            agg["sgpa_matched"] += matched
            agg["sgpa_evidence"] += evid
            wrong = {c: (got.get(c), truth[c]) for c in subj if got.get(c) != truth[c]}
            rows_out.append((pdf.name, key, len(members), len(subj), exact, matched, evid, round(dt, 2), wrong,
                             [cp["confidence"] for cp in rep["components"]]))
    agg["seconds"] = round(time.time() - t_all, 1)
    return {"agg": dict(agg), "rows": rows_out}


def write_fixtures() -> None:
    """Small anonymised cohorts: roll serials replaced, names dropped."""
    specs = [
        ("even/Gazette Report B Tech Sem 4 2025-26.pdf", 4, "UBT"),  # fails + 0-credit VAPD electives
        ("odd/Gazette Report B Tech Sem 5 2025-26.pdf", 5, "UBT"),  # 5–7 subjects, electives
        ("odd/Gazette Report B Tech Sem 5 2025-26.pdf", 5, "UCS"),  # large cohort, electives
    ]
    out = []
    for rel, sem, branch in specs:
        raw = parse_gazette(PDF_ROOT / rel)
        truth, good, _ = ground_truth(raw)
        members = cohorts(good)[(sem, branch)]
        subj = sorted({c for s in members for c in s["codes"]})
        students = []
        for n, s in enumerate(members, 1):
            students.append(
                {
                    "roll": f"{s['roll'][:7]}{n:04d}",
                    "sgpa": s["sgpa"],
                    "tot_cr": s["tot_cr"],
                    "subjects": [[c, g, gp] for c, (g, gp, _crp, _f) in zip(s["codes"], s["triples"])],
                }
            )
        out.append(
            {
                "source": rel,
                "semester": sem,
                "branch": branch,
                "credits": {c: truth[c] for c in subj},
                "students": students,
            }
        )
        print(f"{rel} sem {sem} {branch}: {len(students)} students, {len(subj)} subjects")
    (FIXTURE_DIR / "credits_nsut_cohorts.json").write_text(json.dumps(out, indent=None, separators=(",", ":")))


def write_igdtuw_fixture() -> None:
    """Two IGDTUW cohorts from the production DB (READ-ONLY: find() only), anonymised.

    IGDTUW prints no credits, so these are regression fixtures: the expected credits are the
    ones inference found when the fixture was written (100% SGPA reproduction).
    """
    from pymongo import MongoClient

    from resultpipe import config

    db = MongoClient(config.mongo_uri("igdtuw")).get_default_database()
    specs = [("2023", "5", "CSE"), ("2022", "6", "CSE-AI")]  # plain cohort; elective groups
    out = []
    for year, sem, branch in specs:
        rolls = [d["rollNo"] for d in db.students.find({"year_of_study": year, "branch_code": branch}, {"rollNo": 1})]
        sg = {d["roll_no"]: d["sgpa"] for d in db.sgpas.find({"roll_no": {"$in": rolls}, "semester": sem})}
        subs: dict[str, list] = defaultdict(list)
        for d in db.scores.find({"roll_no": {"$in": rolls}, "semester": sem}):
            subs[d["roll_no"]].append([d["subject_code"], d["grade"], float(d["marks"])])
        students = []
        for n, roll in enumerate(sorted(r for r in subs if r in sg), 1):
            students.append({"roll": f"{n:07d}{year}", "sgpa": float(sg[roll]), "subjects": sorted(subs[roll])})
        doc = to_igdtuw_document(students, int(sem), branch, year)
        rep = credits.infer_credits(doc)
        found = {code: d["credits"] for code, d in rep["subjects"].items()}
        out.append({"source": f"prod igdtuw {year} sem {sem} {branch}", "semester": int(sem), "branch": branch,
                    "year": year, "credits": found, "students": students})
        print(f"igdtuw {year} sem {sem} {branch}: {len(students)} students, credits {found}")
    (FIXTURE_DIR / "credits_igdtuw_cohorts.json").write_text(json.dumps(out, separators=(",", ":")))


def to_igdtuw_document(students: list[dict[str, Any]], semester: int, branch: str, year: str) -> ParsedDocument:
    """ParsedDocument (credits hidden) from fixture-style IGDTUW student dicts."""
    rows = [
        StudentSemesterResult(
            roll_no=s["roll"], name="", branch_code=branch, year_of_study=year, semester=semester,
            sgpa=s["sgpa"],
            subjects=[SubjectResult(subject_code=c, grade=g, grade_points=gp) for c, g, gp in s["subjects"]],
        )
        for s in students
    ]
    return ParsedDocument(
        source=SourceItem(college="igdtuw", source_id="fixture", title="fixture"),
        file_path="", file_sha256="", students=rows,
    )


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "bench"
    if cmd == "write":
        write_fixtures()
        write_igdtuw_fixture()
    else:
        res = bench(with_tot_cr="--tot-cr" in sys.argv)
        for r in res["rows"]:
            if r[4] != r[3] or "-v" in sys.argv:
                print(r)
        print(json.dumps(res["agg"], indent=1))
