"""
All MongoDB I/O of the pipeline: sources, runs, staging, approval/promotion, subject catalog.

One `Store` per college database. Pipeline-owned collections (same DB as the college's prod data):

    pipeline_sources   one doc per discovered SourceItem, unique (college, source_id), status history
    pipeline_runs      one doc per polling pass / CLI ingest
    pipeline_batches   one doc per staged file (unique (college, file_sha256)) — validation, credit
                       report, diff vs prod, status staged → approved → promoted | rejected
    pipeline_staged    one doc per staged student-semester, keyed by batch_id

Promotion (`approve`) writes the backend's collections in EXACTLY the shapes it reads
(semester as STRING, marks = grade points number, new credits fields), never deletes prod rows,
then recomputes derived stats (derive.recompute) and invalidates cachedstats entries.
"""

from __future__ import annotations

import dataclasses
import getpass
import itertools
import logging
import os
import re
import socket
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from pymongo import ASCENDING, DESCENDING, MongoClient, UpdateOne
from pymongo.errors import DuplicateKeyError

from . import config, derive, edge, grades
from .models import ParsedDocument, SourceItem, StudentSemesterResult, SubjectResult, ValidationReport

logger = logging.getLogger(__name__)

SOURCE_STATUSES = ("discovered", "fetched", "parsed", "staged", "skipped", "failed")
# Sources in these states are re-processed on the next pass (a crash mid-way, or a retryable failure).
_IN_PROGRESS = ("discovered", "fetched", "parsed")
MAX_FAILED_ATTEMPTS = 3

# Merge policy groups (CONTRACTS.md "Promotion merge policy").
FULL_KINDS = ("regular", "lateral")
# Rows that may only IMPROVE a stored grade — re-attempts of a course the student already has a
# result for: summer-semester rows (nsut_summer.py) and NSUT back-paper rows (older-batch students
# re-sitting a course inside a regular gazette, row_type "backlog"). A failed improvement attempt
# (stored C, back paper F) must not erase the earlier pass, so such a grade replaces the stored one
# only when it has more grade points. Set by the adapter in extra["row_type"].
BEST_GRADE_ROW_TYPES = {"summer", "backlog"}


# Colleges where a staged FAIL never replaces a PASS already in production (owner's rule for DTU,
# whose older data came from a third-party import that may include later reappear passes we don't
# have the sheet for). The stored pass is kept, the conflict is counted, and that semester's SGPA
# is recomputed from the merged grades so it stays consistent with them.
KEEP_STORED_PASS_COLLEGES = {"dtu"}


def _gp(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
OVERRIDE_KINDS = ("revised", "reappear", "supplementary", "unknown")

_CHUNK = 1000
_MAX_SAMPLE = 50  # samples of changed grades / sgpas kept on the batch doc

_clients: dict[str, MongoClient] = {}


class StoreError(RuntimeError):
    """Base error for store operations the caller should report to the user."""


class ReadOnlyStoreError(StoreError):
    """A write was attempted on a read-only Store (dry runs)."""


class BatchStateError(StoreError):
    """The batch is not in a state that allows the requested transition."""


class ValidationFailedError(StoreError):
    """approve() on a batch whose validation failed, without allow_failed_validation."""


class ApprovalOrderError(StoreError):
    """approve() would undo newer production data (pass→fail grades against the CURRENT prod
    state, or a newer promoted batch covers the same student-semesters), without allow_regression."""

    def __init__(self, message: str, check: dict) -> None:
        super().__init__(message)
        self.check = check


# --------------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------------



# How each college's existing `sgpas` rows store credits. DTU's prod data (and its official
# cumulative GPA, which derive reproduces with credits_registered weights) uses the printed TC —
# credits *earned* — for credits_registered too; NSUT/IGDTUW store the true registered total.
_SGPA_CREDITS_EARNED_AS_REGISTERED = {"dtu"}


def prod_credit_fields(college: str, registered: Any, secured: Any) -> dict[str, Any]:
    """Map parsed (registered, secured) credits to the college's stored sgpas convention."""
    if college in _SGPA_CREDITS_EARNED_AS_REGISTERED and secured is not None:
        registered = secured
    return {"credits_registered": registered, "credits_secured": secured}

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def connect(college: str) -> Any:
    """The college's production database (one shared client per URI)."""
    uri = config.mongo_uri(college)
    if uri not in _clients:
        _clients[uri] = MongoClient(uri, serverSelectionTimeoutMS=20_000, appname="resultpipe")
    return _clients[uri].get_default_database()


def _num_out(v: Optional[float]) -> Optional[float | int]:
    """Store integral floats as ints (matches existing prod docs: marks 9, credits 4)."""
    if v is None:
        return None
    f = float(v)
    return int(f) if f.is_integer() else f


def bson_safe(obj: Any, max_list: Optional[int] = None) -> Any:
    """Make arbitrary report/meta data storable: str keys, lists for sets/tuples, str for paths…"""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        obj = dataclasses.asdict(obj)
    if isinstance(obj, dict):
        return {str(k) if not isinstance(k, tuple) else "|".join(map(str, k)): bson_safe(v, max_list)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        seq = sorted(obj, key=str) if isinstance(obj, (set, frozenset)) else list(obj)
        if max_list is not None and len(seq) > max_list:
            seq = seq[:max_list] + [f"… {len(seq) - max_list} more"]
        return [bson_safe(v, max_list) for v in seq]
    if isinstance(obj, (str, int, float, bool, datetime)) or obj is None:
        return obj
    if isinstance(obj, Path):
        return str(obj)
    return str(obj)


def _chunks(seq: list, n: int = _CHUNK) -> Iterable[list]:
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


def _sem(s: Any) -> str:
    """Semester as the STRING the prod collections use."""
    return str(int(s)) if isinstance(s, (int, float)) or str(s).isdigit() else str(s)


def _aware(v: Any) -> Optional[datetime]:
    """A datetime as tz-aware UTC (Mongo returns naive UTC datetimes); None for anything else."""
    if not isinstance(v, datetime):
        return None
    return v if v.tzinfo is not None else v.replace(tzinfo=timezone.utc)


def _published_at(batch: dict) -> Optional[datetime]:
    """When the batch's source was published on the portal (SourceItem.published_at), if known."""
    return _aware((batch.get("source") or {}).get("published_at"))


def _row_from_staged(d: dict) -> StudentSemesterResult:
    """Rebuild the parts of a StudentSemesterResult that diff_against_prod reads from a staged doc."""
    return StudentSemesterResult(
        roll_no=d["roll_no"], name=d.get("name") or "", branch_code=d.get("branch_code") or "",
        year_of_study=str(d.get("year_of_study") or ""), semester=int(d.get("semester_num") or d["semester"]),
        sgpa=d.get("sgpa"), credits_registered=d.get("credits_registered"), credits_secured=d.get("credits_secured"),
        subjects=[SubjectResult(subject_code=s["subject_code"], grade=s.get("grade") or "",
                                grade_points=s.get("marks"), credits=s.get("credits"))
                  for s in d.get("subjects", [])],
        extra=d.get("extra") or {},
    )


def _bulk(coll: Any, ops: list) -> dict[str, int]:
    """Run UpdateOne ops in chunks; return aggregated counts."""
    out = Counter()
    for chunk in _chunks(ops):
        r = coll.bulk_write(chunk, ordered=False)
        out["matched"] += r.matched_count
        out["modified"] += r.modified_count
        out["upserted"] += r.upserted_count
    out["ops"] = len(ops)
    return dict(out)


# --------------------------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------------------------


class Store:
    """MongoDB access for one college. `db` is injected by tests; defaults to the prod database."""

    def __init__(self, college: str, db: Any = None, *, staging_db: Any = None, read_only: bool = False) -> None:
        """
        `db` is the college's production database (students/sgpas/scores/subjects/cachedstats).
        `staging_db` holds the pipeline_* collections; it defaults to the local staging MongoDB
        (localdb.py) — never the production cluster. Tests that pass only `db` get both in one DB.
        """
        if college not in config.COLLEGES:
            raise ValueError(f"unknown college {college!r}")
        self.college = college
        self.db = db if db is not None else connect(college)
        if staging_db is not None:
            self.sdb = staging_db
        elif db is not None:
            self.sdb = db  # injected test database
        else:
            from . import localdb

            self.sdb = localdb.staging_db(college)
        self.read_only = read_only
        self._indexes_ready = False

    # ---- infrastructure ---------------------------------------------------------------------

    def _writable(self) -> None:
        if self.read_only:
            raise ReadOnlyStoreError(f"Store({self.college}) is read-only (dry run)")
        if not self._indexes_ready:
            self.ensure_indexes()

    def ensure_indexes(self) -> None:
        """Create the pipeline (staging) collections' indexes. Idempotent; touches only the staging DB."""
        if self.read_only:
            raise ReadOnlyStoreError("ensure_indexes on a read-only Store")
        db = self.sdb
        db.pipeline_sources.create_index([("college", ASCENDING), ("source_id", ASCENDING)], unique=True)
        db.pipeline_sources.create_index([("status", ASCENDING)])
        db.pipeline_runs.create_index([("started_at", DESCENDING)])
        db.pipeline_batches.create_index([("college", ASCENDING), ("file_sha256", ASCENDING)], unique=True)
        db.pipeline_batches.create_index([("status", ASCENDING), ("created_at", DESCENDING)])
        db.pipeline_staged.create_index(
            [("batch_id", ASCENDING), ("roll_no", ASCENDING), ("semester", ASCENDING)], unique=True
        )
        self._indexes_ready = True

    # ---- sources ----------------------------------------------------------------------------

    def seen_source_ids(self) -> set[str]:
        """
        Source ids the adapters should NOT return again: everything recorded except items that
        were interrupted mid-way (discovered/fetched/parsed) and failures with < MAX attempts.
        """
        seen: set[str] = set()
        for d in self.sdb.pipeline_sources.find({"college": self.college},
                                               {"source_id": 1, "status": 1, "attempts": 1}):
            status = d.get("status")
            if status in _IN_PROGRESS:
                continue
            if status == "failed" and d.get("attempts", 0) < MAX_FAILED_ATTEMPTS:
                continue
            seen.add(d["source_id"])
        return seen

    def record_source(self, item: SourceItem, status: str, **fields: Any) -> None:
        """Upsert the source doc with its latest status (+ arbitrary fields) and append to history."""
        if status not in SOURCE_STATUSES:
            raise ValueError(f"bad source status {status!r}")
        self._writable()
        now = utcnow()
        fields = bson_safe(fields, max_list=200)
        item_fields = bson_safe(item.to_dict())
        item_fields.pop("college", None)
        item_fields.pop("source_id", None)
        update: dict[str, Any] = {
            "$set": {**item_fields, "status": status, "updated_at": now, **fields},
            "$setOnInsert": {"first_seen_at": now},
            "$push": {"history": {"status": status, "at": now,
                                  **{k: v for k, v in fields.items() if k in ("error", "batch_id", "file_path", "reason")}}},
        }
        if status == "failed":
            update["$inc"] = {"attempts": 1}
        self.sdb.pipeline_sources.update_one({"college": self.college, "source_id": item.source_id}, update, upsert=True)

    def source_statuses(self) -> dict[str, str]:
        """{source_id: latest status} — e.g. for the DTU inbox status (DTU source_id = file sha256)."""
        return {d["source_id"]: d.get("status") for d in
                self.sdb.pipeline_sources.find({"college": self.college}, {"source_id": 1, "status": 1})}

    def list_sources(self, status: Optional[str] = None, limit: int = 200) -> list[dict]:
        q: dict[str, Any] = {"college": self.college}
        if status:
            q["status"] = status
        return list(self.sdb.pipeline_sources.find(q, {"history": 0}).sort("updated_at", DESCENDING).limit(limit))

    # ---- runs -------------------------------------------------------------------------------

    def start_run(self, kind: str) -> str:
        self._writable()
        run_id = f"{self.college}-{utcnow():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}"
        self.sdb.pipeline_runs.insert_one({
            "_id": run_id, "college": self.college, "kind": kind, "status": "running",
            "started_at": utcnow(), "host": socket.gethostname(), "pid": os.getpid(),
        })
        return run_id

    def finish_run(self, run_id: str, summary: dict) -> None:
        self._writable()
        run = self.sdb.pipeline_runs.find_one({"_id": run_id}, {"started_at": 1}) or {}
        now = utcnow()
        started = run.get("started_at")
        if started is not None and started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        self.sdb.pipeline_runs.update_one({"_id": run_id}, {"$set": {
            "status": summary.get("status", "failed" if summary.get("failed") else "ok"),
            "finished_at": now,
            "duration_s": round((now - started).total_seconds(), 1) if started else None,
            "summary": bson_safe(summary, max_list=200),
        }})

    def list_runs(self, limit: int = 20) -> list[dict]:
        return list(self.sdb.pipeline_runs.find({"college": self.college}).sort("started_at", DESCENDING).limit(limit))

    # ---- context for credits / validation -------------------------------------------------

    def subject_catalog(self, *, include_staged: bool = True) -> dict[str, float]:
        """
        {subject_code: credits}: the production `subjects` catalog, plus — for codes it doesn't
        have yet — credits from staged batches that passed validation (most common value per code,
        printed credits preferred over inferred). Small sheets (a handful of lateral-entry or
        reappear students) can't pin credits down from SGPAs alone; the regular sheet of the same
        semester, staged alongside, already has them.
        """
        catalog = {d["subject_code"]: float(d["credits"])
                   for d in self.db.subjects.find({"credits": {"$ne": None}}, {"subject_code": 1, "credits": 1})
                   if d.get("credits") is not None}
        if not include_staged:
            return catalog
        good = [b["_id"] for b in self.sdb.pipeline_batches.find(
            {"college": self.college, "status": {"$in": ["staged", "approved", "promoted"]}, "validation.ok": True},
            {"_id": 1})]
        if not good:
            return catalog
        votes: dict[str, Counter] = {}
        for row in self.sdb.pipeline_staged.aggregate([
            {"$match": {"batch_id": {"$in": good}}},
            {"$unwind": "$subjects"},
            {"$match": {"subjects.credits": {"$ne": None},
                        "subjects.credits_source": {"$in": ["printed", "inferred"]}}},
            {"$group": {"_id": {"code": "$subjects.subject_code", "cr": "$subjects.credits",
                                "src": "$subjects.credits_source"}, "n": {"$sum": 1}}},
        ]):
            k = row["_id"]
            weight = row["n"] * (10 if k["src"] == "printed" else 1)
            votes.setdefault(k["code"], Counter())[float(k["cr"])] += weight
        for code, c in votes.items():
            catalog.setdefault(code, c.most_common(1)[0][0])
        return catalog

    def subject_semesters(self, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
        """
        READ-ONLY: {(roll, subject_code): semester} for courses the student already has in
        production — used to place summer-semester grades, which carry no semester. When a course
        appears in more than one semester (repeated), the latest semester wins.
        """
        out: dict[tuple[str, str], str] = {}
        rolls = sorted({r for r, _ in pairs})
        wanted = set(pairs)
        for chunk in _chunks(rolls, 5000):
            for d in self.db.scores.find({"roll_no": {"$in": chunk}},
                                         {"_id": 0, "roll_no": 1, "subject_code": 1, "semester": 1}):
                key = (d["roll_no"], d["subject_code"])
                if key in wanted:
                    sem = str(d["semester"])
                    if key not in out or (sem.isdigit() and out[key].isdigit() and int(sem) > int(out[key])):
                        out[key] = sem
        return out

    def validation_context(self, doc: ParsedDocument) -> dict:
        """
        Read-only context for validate.validate():
          existing_students:        {roll: {name, branch_code, year_of_study}} for the doc's rolls
          existing_semester_counts: {(year: str, semester: int): n students with an sgpa row}
                                    for the doc's (year, semester) pairs (0 when none yet) plus
                                    every earlier semester of those years that has rows — the
                                    baseline for a new semester's cohort-size check. IGDTUW
                                    publishes one PDF per branch, so its keys are
                                    (year, semester, branch_code).
          catalog:                  subject_catalog()
        """
        rolls = sorted({s.roll_no for s in doc.students})
        existing: dict[str, dict] = {}
        for chunk in _chunks(rolls, 5000):
            for d in self.db.students.find({"rollNo": {"$in": chunk}},
                                           {"_id": 0, "rollNo": 1, "name": 1, "branch_code": 1, "year_of_study": 1}):
                existing[d["rollNo"]] = {k: d.get(k) for k in ("name", "branch_code", "year_of_study")}

        per_branch = self.college == "igdtuw"
        keys = {(s.year_of_study, int(s.semester)) + ((s.branch_code,) if per_branch else ()) for s in doc.students}
        years = sorted({k[0] for k in keys})
        max_sem = max((k[1] for k in keys), default=0)
        sems = [str(n) for n in range(1, max_sem + 1)]
        counts: Counter = Counter({k: 0 for k in keys})
        if years:
            info = {d["rollNo"]: (d.get("year_of_study"), d.get("branch_code"))
                    for d in self.db.students.find({"year_of_study": {"$in": years}},
                                                   {"_id": 0, "rollNo": 1, "year_of_study": 1, "branch_code": 1})}
            for chunk in _chunks(list(info), 5000):
                for d in self.db.sgpas.find({"semester": {"$in": sems}, "roll_no": {"$in": chunk}},
                                            {"_id": 0, "roll_no": 1, "semester": 1}):
                    year, branch = info[d["roll_no"]]
                    try:
                        sem = int(d["semester"])
                    except (TypeError, ValueError):
                        continue
                    counts[(year, sem) + ((branch,) if per_branch else ())] += 1
        return {"existing_students": existing, "existing_semester_counts": dict(counts),
                "catalog": self.subject_catalog()}

    # ---- staging ----------------------------------------------------------------------------

    def _batch_id(self, sha256: str) -> str:
        return f"{self.college}-{sha256[:12]}"

    def _marks(self, subj: Any) -> Optional[float]:
        if subj.grade_points is not None:
            return float(subj.grade_points)
        return grades.grade_points(self.college, subj.grade)

    def diff_against_prod(self, rows: list[StudentSemesterResult]) -> tuple[dict, dict[tuple[str, str], dict]]:
        """
        Compare staged rows with the college's prod collections (read-only).
        Returns (summary, {(roll, semester_str): per-row diff}).
        """
        rolls = sorted({r.roll_no for r in rows})
        sems = sorted({_sem(r.semester) for r in rows})
        students: dict[str, dict] = {}
        sgpas: dict[tuple[str, str], dict] = {}
        scores: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
        for chunk in _chunks(rolls, 5000):
            for d in self.db.students.find({"rollNo": {"$in": chunk}}, {"_id": 0, "rollNo": 1, "name": 1}):
                students[d["rollNo"]] = d
            for d in self.db.sgpas.find({"roll_no": {"$in": chunk}, "semester": {"$in": sems}}, {"_id": 0}):
                sgpas[(d["roll_no"], str(d["semester"]))] = d
            for d in self.db.scores.find({"roll_no": {"$in": chunk}, "semester": {"$in": sems}},
                                         {"_id": 0, "roll_no": 1, "semester": 1, "subject_code": 1, "grade": 1,
                                          "marks": 1}):
                scores[(d["roll_no"], str(d["semester"]))][d["subject_code"]] = d

        summary = Counter()
        changed_grades: list[dict] = []
        changed_sgpas: list[dict] = []
        changed_credits: list[dict] = []
        per_row: dict[tuple[str, str], dict] = {}
        new_rolls = set()
        for r in rows:
            key = (r.roll_no, _sem(r.semester))
            prev_sgpa = sgpas.get(key)
            prev_scores = scores.get(key, {})
            row_diff: dict[str, Any] = {"changed_grades": [], "new_subjects": 0}
            if r.roll_no not in students:
                new_rolls.add(r.roll_no)
                row_diff["status"] = "new_student"
            elif prev_sgpa is None and not prev_scores:
                row_diff["status"] = "new_semester"
            else:
                row_diff["status"] = "existing"
            if r.roll_no in students and not (students[r.roll_no].get("name") or "").strip() and r.name:
                summary["name_fills"] += 1
            if prev_sgpa is None and not prev_scores:
                summary["new_student_semesters"] += 1
            for subj in r.subjects:
                old = prev_scores.get(subj.subject_code)
                if old is None:
                    row_diff["new_subjects"] += 1
                    summary["new_subject_rows"] += 1
                elif ((r.extra or {}).get("row_type") in BEST_GRADE_ROW_TYPES
                      and _gp(old.get("marks")) is not None and subj.grade_points is not None
                      and float(subj.grade_points) <= _gp(old.get("marks"))):
                    # summer grade not better than the stored one → it won't be applied
                    summary["not_higher_kept"] += 1
                elif grades.normalize_grade(old.get("grade")) != subj.grade:
                    change = {"roll_no": r.roll_no, "semester": key[1], "subject_code": subj.subject_code,
                              "old": old.get("grade"), "new": subj.grade}
                    row_diff["changed_grades"].append(change)
                    summary["changed_grades"] += 1
                    old_g = grades.normalize_grade(old.get("grade"))
                    if (self.college in KEEP_STORED_PASS_COLLEGES and subj.grade in grades.FAIL_GRADES
                            and old_g and old_g not in grades.FAIL_GRADES and old_g not in grades.NON_RESULT_GRADES):
                        summary["kept_stored_pass"] += 1  # promotion keeps the stored pass
                    elif subj.grade in grades.FAIL_GRADES and old_g not in grades.FAIL_GRADES:
                        # e.g. a regular gazette approved AFTER the re-appear result that upgraded
                        # the grade: promoting would undo the upgrade — make it visible.
                        summary["pass_to_fail_grades"] += 1
                    if len(changed_grades) < _MAX_SAMPLE:
                        changed_grades.append(change)
                else:
                    summary["unchanged_subject_rows"] += 1
            partial = is_partial_row({x.subject_code for x in r.subjects}, set(prev_scores), r.extra)
            if partial:
                row_diff["partial"] = True
                summary["partial_rows"] += 1
            if prev_sgpa is not None and r.sgpa is not None and not partial:
                try:
                    old_sgpa = float(prev_sgpa.get("sgpa"))
                except (TypeError, ValueError):
                    old_sgpa = None
                if old_sgpa is None or abs(old_sgpa - float(r.sgpa)) > 0.005:
                    row_diff["sgpa_prev"] = prev_sgpa.get("sgpa")
                    summary["changed_sgpas"] += 1
                    if len(changed_sgpas) < _MAX_SAMPLE:
                        changed_sgpas.append({"roll_no": r.roll_no, "semester": key[1],
                                              "old": prev_sgpa.get("sgpa"), "new": r.sgpa})
                else:
                    summary["unchanged_sgpas"] += 1
            if prev_sgpa is not None and not partial:
                # Credits drive CGPA weights (NSUT: credits_secured), so surface every change.
                as_stored = prod_credit_fields(self.college, r.credits_registered, r.credits_secured)
                for f in ("credits_registered", "credits_secured"):
                    new_v, old_v = as_stored[f], derive._num(prev_sgpa.get(f))
                    if new_v is not None and (old_v is None or abs(old_v - float(new_v)) > 1e-6):
                        row_diff.setdefault("credits_prev", {})[f] = prev_sgpa.get(f)
                        summary[f"changed_{f}"] += 1
                        if len(changed_credits) < _MAX_SAMPLE:
                            changed_credits.append({"roll_no": r.roll_no, "semester": key[1], "field": f,
                                                    "old": prev_sgpa.get(f), "new": new_v})
            if row_diff["status"] == "existing" and not row_diff["changed_grades"] and not row_diff["new_subjects"] \
                    and "sgpa_prev" not in row_diff and "credits_prev" not in row_diff:
                row_diff["status"] = "unchanged"
            summary[f"rows_{row_diff['status']}"] += 1
            per_row[key] = row_diff
        out = {
            "new_students": len(new_rolls),
            "new_student_semesters": summary["new_student_semesters"],
            "changed_grades": summary["changed_grades"],
            "pass_to_fail_grades": summary["pass_to_fail_grades"],
            "changed_sgpas": summary["changed_sgpas"],
            "new_subject_rows": summary["new_subject_rows"],
            "unchanged_subject_rows": summary["unchanged_subject_rows"],
            "not_higher_kept": summary["not_higher_kept"],
            "kept_stored_pass": summary["kept_stored_pass"],
            "unchanged_sgpas": summary["unchanged_sgpas"],
            "name_fills": summary["name_fills"],
            "partial_rows": summary["partial_rows"],
            "changed_credits_registered": summary["changed_credits_registered"],
            "changed_credits_secured": summary["changed_credits_secured"],
            "rows": {k[5:]: v for k, v in summary.items() if k.startswith("rows_")},
            "changed_grades_sample": changed_grades,
            "changed_sgpas_sample": changed_sgpas,
            "changed_credits_sample": changed_credits,
        }
        return out, per_row

    def stage(self, doc: ParsedDocument, report: ValidationReport, credit_report: dict, *,
              replace: bool = False) -> str:
        """
        Stage a parsed document as a batch (+ one pipeline_staged doc per student-semester).
        Idempotent: the same file (sha256) maps to the same batch id; staging it again returns the
        existing batch unchanged. replace=True re-stages a not-yet-promoted batch (e.g. after a
        parser fix).
        """
        self._writable()
        if not doc.file_sha256:
            raise StoreError("ParsedDocument.file_sha256 is required for staging")
        batch_id = self._batch_id(doc.file_sha256)
        existing = self.sdb.pipeline_batches.find_one({"college": self.college, "file_sha256": doc.file_sha256},
                                                     {"status": 1})
        if existing is not None:
            if not replace:
                logger.info("file %s already staged as %s (%s) — not re-staging", doc.file_sha256[:12],
                            existing["_id"], existing.get("status"))
                return existing["_id"]
            if existing.get("status") in ("approved", "promoted"):
                raise BatchStateError(f"batch {existing['_id']} is {existing['status']}; cannot re-stage")
            batch_id = existing["_id"]
            self.sdb.pipeline_batches.delete_one({"_id": batch_id})
        # Remove orphans of an interrupted earlier attempt (rows are written before the batch doc).
        self.sdb.pipeline_staged.delete_many({"batch_id": batch_id})

        # De-duplicate (roll, semester): later rows win (e.g. a corrected row further down the PDF).
        rows_by_key: dict[tuple[str, str], StudentSemesterResult] = {}
        dupes = 0
        for r in doc.students:
            key = (r.roll_no, _sem(r.semester))
            dupes += key in rows_by_key
            rows_by_key[key] = r
        rows = list(rows_by_key.values())
        warnings = list(doc.warnings)
        if dupes:
            warnings.append(f"{dupes} duplicate (roll, semester) rows in the document; the last one was kept")

        diff, per_row = self.diff_against_prod(rows)
        now = utcnow()
        credit_counts = Counter()
        staged_docs = []
        for r in rows:
            key = (r.roll_no, _sem(r.semester))
            subjects = []
            for s in r.subjects:
                credit_counts[s.credits_source or ("missing" if s.credits is None else "unknown")] += 1
                subjects.append({
                    "subject_code": s.subject_code, "grade": s.grade, "marks": _num_out(self._marks(s)),
                    "credits": _num_out(s.credits), "credits_source": s.credits_source,
                    "extra": bson_safe(s.extra),
                })
            staged_docs.append({
                "batch_id": batch_id, "college": self.college, "roll_no": r.roll_no, "semester": key[1],
                "semester_num": int(r.semester), "name": r.name, "branch_code": r.branch_code,
                "year_of_study": str(r.year_of_study), "sgpa": r.sgpa,
                "credits_registered": _num_out(r.credits_registered), "credits_secured": _num_out(r.credits_secured),
                "total_credit_points": r.total_credit_points, "is_lateral": r.is_lateral,
                "subjects": subjects, "extra": bson_safe(r.extra), "diff": per_row.get(key, {}), "staged_at": now,
            })
        for chunk in _chunks(staged_docs):
            self.sdb.pipeline_staged.insert_many(chunk, ordered=False)

        item = doc.source
        batch = {
            "_id": batch_id, "college": self.college, "status": "staged",
            "status_history": [{"status": "staged", "at": now}],
            "source_id": item.source_id, "title": item.title, "source": bson_safe(item.to_dict()),
            "file_path": str(doc.file_path), "file_sha256": doc.file_sha256, "exam_session": doc.exam_session,
            "kind": item.kind, "semesters": sorted(doc.semesters),
            "years": sorted({str(r.year_of_study) for r in rows}),
            "branches": sorted({r.branch_code for r in rows}),
            "counts": {"student_semesters": len(rows), "students": len({r.roll_no for r in rows}),
                       "subject_rows": sum(len(r.subjects) for r in rows), "credits": dict(credit_counts)},
            "validation": bson_safe(report.to_dict(), max_list=200), "validation_ok": bool(report.ok),
            "credit_report": bson_safe(credit_report or {}, max_list=200),
            "diff": diff, "warnings": bson_safe(warnings, max_list=200),
            "created_at": now, "updated_at": now,
        }
        try:
            self.sdb.pipeline_batches.insert_one(batch)
        except DuplicateKeyError:  # another process staged the same file first (runs are locked, so rare)
            logger.warning("batch %s was staged concurrently; keeping the other copy", batch_id)
            return batch_id
        logger.info("staged %s: %d student-semesters, sems %s, years %s, validation %s, diff new=%d changed=%d",
                    batch_id, len(rows), batch["semesters"], batch["years"], "ok" if report.ok else "FAILED",
                    diff["new_student_semesters"], diff["changed_grades"])
        return batch_id

    # ---- batches ----------------------------------------------------------------------------

    def list_batches(self, status: Optional[str] = None) -> list[dict]:
        q: dict[str, Any] = {"college": self.college}
        if status:
            q["status"] = status
        proj = {"validation.checks.data": 0, "credit_report": 0, "diff.changed_grades_sample": 0,
                "diff.changed_sgpas_sample": 0}
        return list(self.sdb.pipeline_batches.find(q, proj).sort("created_at", DESCENDING))

    def get_batch(self, batch_id: str) -> dict:
        """Batch by id or unique id prefix. Raises KeyError if none / ambiguous."""
        b = self.sdb.pipeline_batches.find_one({"_id": batch_id})
        if b is None:
            matches = list(self.sdb.pipeline_batches.find({"_id": {"$regex": "^" + re.escape(batch_id)}}).limit(2))
            if len(matches) == 1:
                b = matches[0]
            elif len(matches) > 1:
                raise KeyError(f"batch id prefix {batch_id!r} is ambiguous")
        if b is None:
            raise KeyError(f"no batch {batch_id!r} for {self.college}")
        b["staged_rows"] = self.sdb.pipeline_staged.count_documents({"batch_id": b["_id"]})
        return b

    def staged_rows(self, batch_id: str) -> list[dict]:
        return list(self.sdb.pipeline_staged.find({"batch_id": batch_id}, {"_id": 0}))

    def compact_promoted(self, batch_id: Optional[str] = None) -> dict:
        """
        Shrink the staged rows of promoted batches to key stubs {batch_id, roll_no, semester}.

        Once a batch is promoted its grades/SGPAs/credits live in production (and the subjects
        catalog), so the full rows are dead weight — and staging may share the 512 MB Atlas free
        tier with production. The stubs keep approval_check's "newer promoted batch covers these
        student-semesters" guard working; nothing else reads promoted rows. Idempotent.
        """
        q: dict[str, Any] = {"college": self.college, "status": "promoted", "rows_compacted_at": None}
        if batch_id:
            q["_id"] = batch_id
        batches = [b["_id"] for b in self.sdb.pipeline_batches.find(q, {"_id": 1})]
        rows = 0
        for bid in batches:
            res = self.sdb.pipeline_staged.update_many(
                {"batch_id": bid, "compacted": {"$ne": True}},
                [{"$replaceWith": {"_id": "$_id", "batch_id": "$batch_id", "roll_no": "$roll_no",
                                   "semester": "$semester", "compacted": True}}])
            rows += res.modified_count
            self.sdb.pipeline_batches.update_one({"_id": bid}, {"$set": {"rows_compacted_at": utcnow()}})
        return {"batches": len(batches), "rows": rows}

    def _set_status(self, batch_id: str, status: str, **fields: Any) -> None:
        now = utcnow()
        self.sdb.pipeline_batches.update_one({"_id": batch_id}, {
            "$set": {"status": status, "updated_at": now, **fields},
            "$push": {"status_history": {"status": status, "at": now, "by": _whoami(),
                                         **{k: v for k, v in fields.items() if k in ("reason", "error")}}},
        })

    def reject(self, batch_id: str, reason: str) -> None:
        self._writable()
        b = self.get_batch(batch_id)
        if b["status"] in ("promoted", "approved"):
            raise BatchStateError(f"batch {b['_id']} is {b['status']}; cannot reject")
        self._set_status(b["_id"], "rejected", reason=reason, rejected_at=utcnow())
        logger.info("rejected %s: %s", b["_id"], reason)

    # ---- promotion --------------------------------------------------------------------------

    def approval_check(self, batch: dict | str, rows: Optional[list[dict]] = None) -> dict:
        """
        Read-only pre-promotion check against the CURRENT prod state (the batch's stored `diff` is a
        snapshot from staging time and goes stale once other batches are promoted):
          diff            diff_against_prod of the staged rows, recomputed now
          newer_promoted  promoted batches published AFTER this one that cover some of the same
                          (roll, semester) keys this batch would change — promoting this one now
                          would overwrite their newer grades/SGPAs (e.g. a regular sheet approved
                          after its re-appear sheet)
          blocking        human-readable reasons approve() refuses without allow_regression
        """
        b = self.get_batch(batch) if isinstance(batch, str) else batch
        rows = self.staged_rows(b["_id"]) if rows is None else rows
        diff, per_row = self.diff_against_prod([_row_from_staged(r) for r in rows])
        # Keys this batch would actually change (unchanged / brand-new rows can't undo anything).
        # Re-attempt rows (summer / back paper) only ever raise grades, so they can't undo a newer
        # result either — they never count as overwriting a newer promoted batch.
        only_raise = {(r["roll_no"], r["semester"]) for r in rows
                      if (r.get("extra") or {}).get("row_type") in BEST_GRADE_ROW_TYPES}
        changing = {k for k, v in per_row.items() if v.get("status") == "existing" and k not in only_raise}

        newer: list[dict] = []
        overlap_keys: dict[str, set[tuple[str, str]]] = defaultdict(set)
        mine = _published_at(b)
        if mine is not None and changing:
            rolls = sorted({k[0] for k in changing})
            sems = sorted({k[1] for k in changing})
            overlap: Counter = Counter()
            for chunk in _chunks(rolls, 5000):
                for d in self.sdb.pipeline_staged.find(
                        {"roll_no": {"$in": chunk}, "semester": {"$in": sems}, "batch_id": {"$ne": b["_id"]}},
                        {"_id": 0, "batch_id": 1, "roll_no": 1, "semester": 1}):
                    if (d["roll_no"], d["semester"]) in changing:
                        overlap[d["batch_id"]] += 1
                        overlap_keys[d["batch_id"]].add((d["roll_no"], d["semester"]))
            if overlap:
                for o in self.sdb.pipeline_batches.find({"_id": {"$in": list(overlap)}, "status": "promoted"},
                                                       {"title": 1, "kind": 1, "source.published_at": 1,
                                                        "exam_session": 1, "promoted_at": 1}):
                    theirs = _published_at(o)
                    if theirs is not None and theirs > mine:
                        newer.append({"batch_id": o["_id"], "title": o.get("title"), "kind": o.get("kind"),
                                      "exam_session": o.get("exam_session"), "published_at": theirs,
                                      "overlapping_rows": overlap[o["_id"]]})
        newer.sort(key=lambda x: x["published_at"])

        blocking: list[str] = []
        if diff.get("pass_to_fail_grades"):
            blocking.append(f"{diff['pass_to_fail_grades']} grade(s) would go from a pass grade in production to a "
                            "fail grade (an older result than one already promoted?)")
        for n in newer:
            blocking.append(f"newer promoted batch {n['batch_id']} ({n.get('kind')}, published "
                            f"{n['published_at']:%Y-%m-%d}) covers {n['overlapping_rows']} of the student-semesters "
                            "this batch would change")
        newer_keys = set().union(*(overlap_keys[n["batch_id"]] for n in newer)) if newer else set()
        return {"diff": diff, "newer_promoted": newer, "blocking": blocking, "newer_keys": newer_keys}

    def approve(self, batch_id: str, *, allow_failed_validation: bool = False, allow_regression: bool = False,
                older_raise_only: bool = False, run_derive: bool = True) -> dict:
        """
        Promote a staged batch into the prod collections (merge policy in CONTRACTS.md), recompute
        derived stats for the affected years, invalidate caches, and record the summary on the batch.
        A batch left in "approved" (crash mid-promotion) can be approved again: every write is an
        idempotent upsert.

        Before writing, the diff is recomputed against the current prod state (approval_check):
        pass→fail grade changes or a newer promoted batch over the same student-semesters raise
        ApprovalOrderError unless allow_regression — approving an older sheet after a newer one
        would silently undo the newer grades.
        """
        self._writable()
        b = self.get_batch(batch_id)
        batch_id = b["_id"]
        if b["status"] == "promoted":
            raise BatchStateError(f"batch {batch_id} is already promoted")
        if b["status"] == "rejected":
            raise BatchStateError(f"batch {batch_id} was rejected ({b.get('reason')}); re-stage it to approve")
        if not b.get("validation_ok", False) and not allow_failed_validation:
            failed = [c["name"] for c in b.get("validation", {}).get("checks", [])
                      if not c.get("ok") and c.get("severity") == "error"]
            raise ValidationFailedError(f"batch {batch_id} failed validation ({', '.join(failed) or '?'}); "
                                        "use --force to promote anyway")
        rows = self.staged_rows(batch_id)
        check = self.approval_check(b, rows)
        raise_only_keys: set[tuple[str, str]] = set()
        if older_raise_only and check.get("newer_keys"):
            # Older sheet after newer promoted ones: for the student-semesters those newer batches
            # cover, only grade INCREASES are applied and the older printed SGPA isn't written —
            # nothing newer is undone; every other row merges normally.
            raise_only_keys = set(check["newer_keys"])
            check = dict(check, blocking=[x for x in check["blocking"] if not x.startswith("newer promoted batch")])
        if check["blocking"] and not allow_regression:
            raise ApprovalOrderError(f"batch {batch_id} would undo newer production data: "
                                     + "; ".join(check["blocking"])
                                     + " — reject it, or use --allow-regression if this really is the latest result",
                                     check)
        self._set_status(batch_id, "approved", approved_at=utcnow(), approved_by=_whoami(),
                         forced=bool(allow_failed_validation and not b.get("validation_ok", False)),
                         regression_allowed=bool(allow_regression and check["blocking"]),
                         diff_at_approve=bson_safe(check["diff"], max_list=_MAX_SAMPLE))

        kind = b.get("kind") or "unknown"
        try:
            summary = self._promote_rows(rows, kind, raise_only_keys=raise_only_keys)
            if raise_only_keys:
                summary["raise_only_rows"] = len(raise_only_keys)
            rolls = sorted({r["roll_no"] for r in rows})
            years = sorted({r["year_of_study"] for r in rows})
            if run_derive:
                summary["derive"] = derive.recompute(self.db, years=years, roll_nos=rolls, college=self.college)
                summary["caches_invalidated"] = derive.invalidate_caches(self.db, rolls)
            summary["edge_cache"] = edge.purge_edge()
        except Exception as e:
            self._set_status(batch_id, "approved", error=f"{type(e).__name__}: {e}")
            logger.exception("promotion of %s failed; batch left in 'approved' — fix and re-run approve", batch_id)
            raise
        summary["kind"] = kind
        summary["promoted_at"] = utcnow()
        self._set_status(batch_id, "promoted", promotion=bson_safe(summary, max_list=50), promoted_at=summary["promoted_at"])
        logger.info("promoted %s: %s", batch_id, {k: v for k, v in summary.items() if k != "derive"})
        try:
            self.compact_promoted(batch_id)
        except Exception as e:  # noqa: BLE001 — space-saving only; promotion already succeeded
            logger.warning("could not compact staged rows of %s: %s", batch_id, e)
        return summary

    def _promote_rows(self, rows: list[dict], kind: str, *, raise_only_keys: Optional[set] = None) -> dict:
        """Write staged rows into students / sgpas / scores / subjects. Never deletes anything.
        raise_only_keys: (roll, semester) rows where only grade increases apply and the printed SGPA
        isn't written (an older sheet promoted after newer ones — see approve(older_raise_only))."""
        raise_only_keys = raise_only_keys or set()
        full = kind in FULL_KINDS
        now = utcnow()
        rolls = sorted({r["roll_no"] for r in rows})
        existing_students: dict[str, dict] = {}
        for chunk in _chunks(rolls, 5000):
            for d in self.db.students.find({"rollNo": {"$in": chunk}}, {"_id": 0, "rollNo": 1, "name": 1}):
                existing_students[d["rollNo"]] = d

        # Subjects already stored per (roll, semester): decides whether a staged row is partial.
        # Stored sgpa rows: a back-paper row's printed SGPA may only update an existing semester.
        sems = sorted({r["semester"] for r in rows})
        prev_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
        prev_marks: dict[tuple[str, str, str], Optional[float]] = {}
        prev_sgpa_keys: set[tuple[str, str]] = set()
        improved_keys: set[tuple[str, str]] = set()  # best-grade rows whose grade actually went up
        prev_grades: dict[tuple[str, str, str], str] = {}
        kept_pass_keys: set[tuple[str, str]] = set()  # KEEP_STORED_PASS_COLLEGES conflicts
        for chunk in _chunks(rolls, 5000):
            for d in self.db.scores.find({"roll_no": {"$in": chunk}, "semester": {"$in": sems}},
                                         {"_id": 0, "roll_no": 1, "semester": 1, "subject_code": 1, "marks": 1, "grade": 1}):
                prev_codes[(d["roll_no"], str(d["semester"]))].add(d["subject_code"])
                prev_marks[(d["roll_no"], str(d["semester"]), d["subject_code"])] = _gp(d.get("marks"))
                prev_grades[(d["roll_no"], str(d["semester"]), d["subject_code"])] = grades.normalize_grade(d.get("grade"))
            for d in self.db.sgpas.find({"roll_no": {"$in": chunk}, "semester": {"$in": sems}},
                                        {"_id": 0, "roll_no": 1, "semester": 1}):
                prev_sgpa_keys.add((d["roll_no"], str(d["semester"])))

        student_ops: list = []
        sgpa_ops: list = []
        partial_keys: list[tuple[str, str]] = []
        score_ops: list = []
        skipped = Counter()
        seen_new: set[str] = set()
        subject_agg: dict[str, dict] = {}

        for r in rows:
            roll, sem = r["roll_no"], r["semester"]
            # students: insert unknown ones (derive fills cgpa/rank/…); fill empty names.
            if roll not in existing_students and roll not in seen_new:
                seen_new.add(roll)
                student_ops.append(UpdateOne({"rollNo": roll}, {"$setOnInsert": {
                    "rollNo": roll, "name": r.get("name") or "", "branch_code": r["branch_code"],
                    "cgpa": 0, "rank": 0, "credits_completed": 0, "percentile": 0,
                    "year_of_study": r["year_of_study"], "branch_rank": 0, "profile_views": 0,
                }}, upsert=True))
            elif roll in existing_students and not (existing_students[roll].get("name") or "").strip() and r.get("name"):
                student_ops.append(UpdateOne({"rollNo": roll, "name": {"$in": ["", None]}}, {"$set": {"name": r["name"]}}))

            # sgpas: upsert the printed SGPA — unless the row is partial (it lists only some of the
            # semester's stored subjects, e.g. an older-batch student's reappear subjects inside a
            # regular gazette: its printed SGPA covers just those subjects). Partial rows get their
            # SGPA recomputed from the merged scores after the score upserts, when credits are known.
            staged_codes = {s["subject_code"] for s in r.get("subjects", [])}
            stored_codes = prev_codes.get((roll, sem), set())
            if is_partial_row(staged_codes, stored_codes, r.get("extra")):
                partial_keys.append((roll, sem))
            elif (r.get("extra") or {}).get("row_type") == "backlog" and (roll, sem) not in prev_sgpa_keys:
                # NSUT back-paper row (older batch re-taking some subjects inside a regular
                # gazette) with no stored semester SGPA to update: its printed SGPA/TOT CR cover
                # only the re-taken subjects, so it must not become the semester's SGPA. Keyed on
                # the sgpa row, not on stored scores: the back-paper scores this very row wrote in
                # an earlier approve (or a crashed attempt of this one) are no semester to merge into.
                skipped["backlog_sgpa_without_stored_semester"] += 1
            elif (roll, sem) in raise_only_keys:
                skipped["older_sgpa_not_written"] += 1  # newer data owns this semester's SGPA
            elif r.get("sgpa") is not None:
                set_fields: dict[str, Any] = {"sgpa": r["sgpa"]}
                on_insert: dict[str, Any] = {}
                credit_vals = prod_credit_fields(self.college, r.get("credits_registered"), r.get("credits_secured"))
                for f in ("credits_registered", "credits_secured"):
                    if credit_vals[f] is not None:
                        set_fields[f] = credit_vals[f]
                    else:
                        on_insert[f] = 0  # backend schema default
                update: dict[str, Any] = {"$set": set_fields}
                if on_insert:
                    update["$setOnInsert"] = on_insert
                sgpa_ops.append(UpdateOne({"roll_no": roll, "semester": sem}, update, upsert=True))
            else:
                skipped["sgpa_not_printed" if not full else "sgpa_missing"] += 1

            # scores: upsert each subject (a reappear/revised row replaces the prior grade).
            for s in r.get("subjects", []):
                grade = s.get("grade") or ""
                if grade in grades.NON_RESULT_GRADES or s.get("marks") is None:
                    skipped[f"grade_{grade or 'blank'}"] += 1
                    continue
                if self.college in KEEP_STORED_PASS_COLLEGES and grade in grades.FAIL_GRADES:
                    old_g = prev_grades.get((roll, sem, s["subject_code"]))
                    if old_g and old_g not in grades.FAIL_GRADES and old_g not in grades.NON_RESULT_GRADES:
                        skipped["kept_stored_pass"] += 1
                        kept_pass_keys.add((roll, sem))
                        if s.get("credits") is not None:  # keep the grade, but the sheet's credits are still right
                            score_ops.append(UpdateOne(
                                {"roll_no": roll, "subject_code": s["subject_code"], "semester": sem},
                                {"$set": {"credits": s["credits"], "credits_source": s.get("credits_source")}}))
                        continue
                if (r.get("extra") or {}).get("row_type") in BEST_GRADE_ROW_TYPES or (roll, sem) in raise_only_keys:
                    old = prev_marks.get((roll, sem, s["subject_code"]))
                    if old is not None and float(s["marks"]) <= old:
                        skipped["not_higher_than_stored"] += 1
                        continue
                    improved_keys.add((roll, sem))
                set_fields = {"grade": grade, "marks": s["marks"], "branch_code": r["branch_code"]}
                if s.get("credits") is not None:
                    set_fields["credits"] = s["credits"]
                    set_fields["credits_source"] = s.get("credits_source")
                # Upserts copy the equality filter (roll_no, subject_code, semester) into new docs.
                score_ops.append(UpdateOne({"roll_no": roll, "subject_code": s["subject_code"], "semester": sem},
                                           {"$set": set_fields}, upsert=True))
                agg = subject_agg.setdefault(s["subject_code"], {"credits": Counter(), "sources": Counter(),
                                                                  "semesters": set(), "branches": set()})
                if s.get("credits") is not None and s.get("credits_source") != "catalog":
                    # credits that came from the catalog itself carry no new evidence
                    agg["credits"][s["credits"]] += 1
                    agg["sources"][s.get("credits_source") or "inferred"] += 1
                agg["semesters"].add(sem)
                agg["branches"].add(r["branch_code"])

        self.db.subjects.create_index([("subject_code", ASCENDING)], unique=True)  # prod catalog; idempotent
        summary: dict[str, Any] = {
            "rows": len(rows), "students": _bulk(self.db.students, student_ops), "new_students": len(seen_new),
            "sgpas": _bulk(self.db.sgpas, sgpa_ops), "scores": _bulk(self.db.scores, score_ops),
            "subjects": _bulk(self.db.subjects, self._subject_ops(subject_agg, now)),
            "partial_rows": len(partial_keys),
        }
        # Re-attempt rows (summer / back paper): recompute only semesters where a grade actually
        # improved and that have a stored SGPA — a re-attempt alone never creates a semester SGPA.
        best_keys = {(r["roll_no"], r["semester"]) for r in rows
                     if (r.get("extra") or {}).get("row_type") in BEST_GRADE_ROW_TYPES} | set(raise_only_keys)
        partial_keys = partial_keys + [k for k in improved_keys if k in raise_only_keys and k not in partial_keys]
        partial_keys = [k for k in partial_keys
                        if k not in best_keys or (k in improved_keys and k in prev_sgpa_keys)]
        # A kept stored pass makes the sheet's printed SGPA describe grades we didn't write:
        # recompute those semesters from the merged grades instead.
        partial_keys = list(dict.fromkeys(partial_keys + sorted(kept_pass_keys)))
        recomputed, kept = self._recompute_partial_sgpas(partial_keys)
        summary["partial_sgpa_recomputed"] = recomputed
        summary["summer_improved_semesters"] = len(improved_keys & best_keys)  # summer + back-paper
        if kept:
            skipped["partial_row_sgpa_kept"] = kept
        summary["skipped"] = dict(skipped)
        return summary

    def learn_credits_from_prod(self, codes: Iterable[str], known: dict[str, float], *,
                                exclude: Optional[set[tuple[str, str]]] = None, sample: int = 400,
                                rounds: int = 3) -> dict[str, float]:
        """
        READ-ONLY. Learn credits for subject codes nobody has printed/catalogued yet (old-scheme
        courses, 0-credit value-added courses) from production itself: in every stored
        student-semester where that code is the *only* subject with unknown credits, just a few
        credit values c ∈ 0..8 reproduce the stored SGPA (Σ gp·cr incl. F, rounded to 2 dp). A
        value is accepted when ≥ 3 such student-semesters agree and it clearly wins the vote.
        Repeated a few rounds so newly learned codes unlock semesters with two unknowns.
        `exclude`: (roll, semester) keys whose stored SGPA is about to be replaced.
        """
        exclude = exclude or set()
        known = dict(known)
        learned: dict[str, float] = {}
        todo_all = {c for c in codes if c not in known}
        for _ in range(rounds):
            todo = [c for c in todo_all if c not in learned]
            if not todo:
                break
            keys: set[tuple[str, str]] = set()
            for code in todo:
                for d in self.db.scores.find({"subject_code": code}, {"_id": 0, "roll_no": 1, "semester": 1}).limit(sample):
                    k = (d["roll_no"], str(d["semester"]))
                    if k not in exclude:
                        keys.add(k)
            if not keys:
                break
            rolls = sorted({k[0] for k in keys})
            subs: dict[tuple[str, str], list[dict]] = defaultdict(list)
            sgpa: dict[tuple[str, str], float] = {}
            for chunk in _chunks(rolls, 2000):
                for d in self.db.scores.find({"roll_no": {"$in": chunk}},
                                             {"_id": 0, "roll_no": 1, "semester": 1, "subject_code": 1, "grade": 1,
                                              "marks": 1, "credits": 1}):
                    k = (d["roll_no"], str(d["semester"]))
                    if k in keys:
                        subs[k].append(d)
                for d in self.db.sgpas.find({"roll_no": {"$in": chunk}}, {"_id": 0, "roll_no": 1, "semester": 1, "sgpa": 1}):
                    k = (d["roll_no"], str(d["semester"]))
                    if k in keys and derive._num(d.get("sgpa")) is not None:
                        sgpa[k] = float(derive._num(d.get("sgpa")))
            votes: dict[str, Counter] = defaultdict(Counter)
            for k, rows in subs.items():
                target = sgpa.get(k)
                if target is None or target <= 0:
                    continue
                unknowns: list[tuple[str, float]] = []
                cr_sum, crp_sum, usable = 0.0, 0.0, True
                for d in rows:
                    g = grades.normalize_grade(d.get("grade"))
                    gp = derive._num(d.get("marks"))
                    if g in grades.NON_RESULT_GRADES or gp is None:
                        usable = False
                        break
                    cr = d.get("credits") if d.get("credits") is not None else known.get(d["subject_code"], learned.get(d["subject_code"]))
                    if cr is None:
                        unknowns.append((d["subject_code"], gp))
                        continue
                    cr_sum += float(cr)
                    crp_sum += gp * float(cr)
                # up to 3 unknown codes (courses that always occur together) are solved jointly
                if (not usable or not unknowns or len(unknowns) > 3
                        or any(c not in todo for c, _ in unknowns) or len({c for c, _ in unknowns}) != len(unknowns)):
                    continue
                combos = []
                for vec in itertools.product(range(0, 9), repeat=len(unknowns)):
                    tot_cr = cr_sum + sum(vec)
                    if tot_cr <= 0:
                        continue
                    tot_crp = crp_sum + sum(gp * c for (_, gp), c in zip(unknowns, vec))
                    if abs(round(tot_crp / tot_cr, 2) - target) <= 0.006:
                        combos.append(vec)
                if 0 < len(combos) <= 3 * len(unknowns):
                    w = 1.0 / len(combos)
                    for vec in combos:
                        for (code, _), c in zip(unknowns, vec):
                            votes[code][c] += w
            for code, v in votes.items():
                ranked = v.most_common(2)
                total = sum(v.values())
                top_c, top_w = ranked[0]
                second_w = ranked[1][1] if len(ranked) > 1 else 0.0
                if total >= 3 and top_w >= 0.6 * total and top_w >= 2 * second_w:
                    learned[code] = float(top_c)
        if learned:
            logger.info("%s: learned credits from production for %d code(s): %s", self.college, len(learned),
                        dict(list(learned.items())[:12]))
        return learned

    def _recompute_partial_sgpas(self, keys: list[tuple[str, str]]) -> tuple[int, int]:
        """
        For partial rows: SGPA = Σ gp·cr / Σ cr over ALL stored subjects of that (roll, semester)
        (after this batch's grades were merged), credits from scores.credits or the subject catalog.
        Rows where any subject's credits are unknown keep their stored SGPA. Returns (recomputed, kept).
        """
        if not keys:
            return 0, 0
        catalog = self.subject_catalog()
        wanted = set(keys)
        by_key: dict[tuple[str, str], list[dict]] = defaultdict(list)
        rolls = sorted({k[0] for k in keys})
        sems = sorted({k[1] for k in keys})
        for chunk in _chunks(rolls, 5000):
            for d in self.db.scores.find({"roll_no": {"$in": chunk}, "semester": {"$in": sems}},
                                         {"_id": 0, "roll_no": 1, "semester": 1, "subject_code": 1, "grade": 1,
                                          "marks": 1, "credits": 1}):
                key = (d["roll_no"], str(d["semester"]))
                if key in wanted:
                    by_key[key].append(d)
        # Codes still without credits (old-scheme / 0-credit value-added courses): learn them from
        # production's own SGPAs, and record them in the catalog for next time.
        missing = {d["subject_code"] for rows in by_key.values() for d in rows
                   if d.get("credits") is None and d["subject_code"] not in catalog}
        if missing:
            learned = self.learn_credits_from_prod(missing, catalog, exclude=wanted)
            catalog.update(learned)
            if learned:
                now = utcnow()
                _bulk(self.db.subjects, [UpdateOne({"subject_code": c}, {"$setOnInsert": {
                    "subject_code": c, "credits": cr, "credits_source": "inferred", "semesters": [], "branches": [],
                    "updated_at": now}}, upsert=True) for c, cr in learned.items()])
        ops, kept = [], 0
        for key in keys:
            total_cr = total_crp = secured = 0.0
            ok = bool(by_key.get(key))
            for d in by_key.get(key, []):
                cr = d.get("credits") if d.get("credits") is not None else catalog.get(d["subject_code"])
                gp = derive._num(d.get("marks"))
                if cr is None or gp is None:
                    ok = False
                    break
                total_cr += float(cr)
                total_crp += gp * float(cr)
                if grades.normalize_grade(d.get("grade")) not in grades.FAIL_GRADES:
                    secured += float(cr)
            if not ok or total_cr <= 0:
                kept += 1
                continue
            ops.append(UpdateOne({"roll_no": key[0], "semester": key[1]}, {"$set": {
                "sgpa": round(total_crp / total_cr, 2),
                **prod_credit_fields(self.college, _num_out(total_cr), _num_out(secured))}}, upsert=True))
        _bulk(self.db.sgpas, ops)
        return len(ops), kept

    def _subject_ops(self, agg: dict[str, dict], now: datetime) -> list:
        """
        Catalog upserts. Credits: the batch's majority value. Source priority printed > catalog >
        inferred: an existing printed value is never overwritten by a lower-priority one.
        """
        priority = {"printed": 3, "catalog": 2, "inferred": 1, None: 0}
        existing = {d["subject_code"]: d for d in self.db.subjects.find({"subject_code": {"$in": list(agg)}},
                                                                         {"subject_code": 1, "credits": 1, "credits_source": 1})}
        ops = []
        for code, a in agg.items():
            update: dict[str, Any] = {
                "$set": {"updated_at": now},
                "$addToSet": {"semesters": {"$each": sorted(a["semesters"])}, "branches": {"$each": sorted(a["branches"])}},
                "$setOnInsert": {"subject_code": code},
            }
            if a["credits"]:
                credits = a["credits"].most_common(1)[0][0]
                source = max(a["sources"], key=lambda s: priority.get(s, 0))
                prev = existing.get(code)
                prev_rank = priority.get(prev.get("credits_source")) if prev and prev.get("credits") is not None else 0
                if priority.get(source, 0) >= (prev_rank or 0):
                    update["$set"].update({"credits": credits, "credits_source": source})
                elif prev and prev.get("credits") != credits:
                    logger.warning("subject %s: keeping %s credits %s over batch's %s %s", code,
                                   prev.get("credits_source"), prev.get("credits"), source, credits)
            elif code not in existing:
                update["$setOnInsert"].update({"credits": None, "credits_source": None})
            ops.append(UpdateOne({"subject_code": code}, update, upsert=True))
        return ops


def is_partial_row(staged_codes: set[str], stored_codes: set[str], extra: Optional[dict] = None) -> bool:
    """
    A staged row is partial when it doesn't cover every subject already stored for its semester —
    then its printed SGPA/credits describe only the listed subjects and must not replace the
    stored semester values. Adapters whose layout lists only some subjects but prints
    whole-semester SGPA/credits (e.g. DTU's "failed courses" column) set
    `StudentSemesterResult.extra["sgpa_scope"] = "semester"` to have the printed values used.
    """
    if (extra or {}).get("sgpa_scope") == "semester":
        return False
    return bool(stored_codes) and not stored_codes <= staged_codes


def _whoami() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 — no user in some cron environments
        return "unknown"
