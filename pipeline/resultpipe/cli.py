"""
Command line: `python -m resultpipe <command>` (run from pipeline/ with the venv's python).

    watch    [--college X] [--dry-run] [--max-items N]   one polling pass (what cron runs)
    ingest   <file> --college X [--semester N] [--kind K] [--dry-run]
    batches  [--status S] [--college X]                  list staged/approved/promoted batches
    show     <batch_id> [--rows N]                       batch details: validation, credits, diff
    approve  <batch_id> [--force] [--allow-regression] [--yes]
                                                         promote to production (+ derive + caches)
    approve-all --college X [--dry-run] [--yes]         promote all validated batches, oldest first
    reject   <batch_id> --reason "..."
    restage  [batch_id ...] [--college X] [--failed]      re-parse + re-stage staged batches
    derive   --college X [--years 2023 2024] [--dry-run] recompute CGPA / ranks / departments
    backfill igdtuw --since YYYY-MM-DD [--until …]       historical IGDTUW results
    backfill nsut --archive                              NSUT archive notices
    sources  [--college X] [--status S]                  what the pipeline has seen
    runs     [--college X]                               recent pipeline runs
    compact  [--college X]                               shrink promoted batches' staged rows (automatic after approve)
    dtu open | status | ingest                           DTU drop-folder workflow
    serve    [--port 8787] [--host 127.0.0.1]            local admin API for the dashboard (see server.py)

DTU workflow (the portal is behind a Cloudflare check, so a human downloads the PDFs):
    1. python -m resultpipe dtu open      → opens the DTU result page in YOUR browser + the inbox folder
    2. save the result PDFs into the inbox folder it prints
    3. python -m resultpipe dtu status    → shows what each file was detected as
    4. python -m resultpipe dtu ingest    → parses + stages them; then `batches` / `show` / `approve`
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import webbrowser
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

from . import config, derive, edge, runner
from .store import ApprovalOrderError, BatchStateError, Store, StoreError, ValidationFailedError

logger = logging.getLogger(__name__)

DTU_RESULT_URL = "https://exam.dtu.ac.in/result.htm"
KINDS = ("regular", "lateral", "revised", "reappear", "supplementary", "unknown")


# --------------------------------------------------------------------------------------------
# output helpers
# --------------------------------------------------------------------------------------------


def _fmt(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, float):
        return f"{v:g}"
    if isinstance(v, (list, tuple, set)):
        return ",".join(_fmt(x) for x in v)
    return str(v)


def print_table(rows: Sequence[dict], cols: Sequence[tuple[str, str | Callable[[dict], Any]]],
                max_width: int = 48, out=None) -> None:
    """Plain-text table. cols = [(header, key or fn(row))]."""
    out = out or sys.stdout
    if not rows:
        print("(none)", file=out)
        return
    cells = [[_fmt(c(r) if callable(c) else r.get(c)) for _, c in cols] for r in rows]
    cells = [[x if len(x) <= max_width else x[: max_width - 1] + "…" for x in row] for row in cells]
    widths = [max(len(h), *(len(row[i]) for row in cells)) for i, (h, _) in enumerate(cols)]
    print("  ".join(h.ljust(w) for (h, _), w in zip(cols, widths)), file=out)
    print("  ".join("-" * w for w in widths), file=out)
    for row in cells:
        print("  ".join(x.ljust(w) for x, w in zip(row, widths)), file=out)


def _as_dict(x: Any) -> dict:
    if isinstance(x, dict):
        return x
    if is_dataclass(x) and not isinstance(x, type):
        return asdict(x)
    return dict(getattr(x, "__dict__", {}) or {"value": x})


def _colleges(arg: Optional[str]) -> list[str]:
    return [arg] if arg else list(config.COLLEGES)


def _store(college: str, **kw: Any) -> Store:
    return Store(college, **kw)


def _print_run_summary(summary: dict) -> None:
    if summary.get("status") == "locked":
        print(f"Another pipeline run is in progress ({summary.get('error')}). Nothing done.")
        return
    colleges = summary.get("colleges") or {summary.get("college", "?"): summary}
    for college, s in colleges.items():
        tag = " [dry run — nothing written]" if s.get("dry_run") else ""
        if s.get("error"):
            print(f"\n{college}: FAILED — {s['error']}{tag}")
            continue
        print(f"\n{college}: {s.get('discovered', 0)} new item(s), staged {len(s.get('staged', []))}, "
              f"skipped {s.get('skipped', 0)}, failed {s.get('failed', 0)}{tag}")
        items = s.get("items") or []
        if items:
            print_table(items, [
                ("status", "status"), ("batch", "batch_id"), ("title", "title"), ("students", "students"),
                ("sems", "semesters"), ("valid", "validation_ok"),
                ("new/changed", lambda r: _diff_short(r.get("diff")) if r.get("diff") else None),
                ("error / failed checks", lambda r: r.get("error") or r.get("reason") or r.get("failed_checks") or None),
            ])
    staged = [b for s in colleges.values() for b in s.get("staged", [])]
    if staged:
        print("\nReview with `python -m resultpipe show <batch_id>`, then `approve` or `reject`.")


def _diff_short(d: Optional[dict]) -> str:
    if not d:
        return "-"
    return (f"+{d.get('new_students', 0)} stu, +{d.get('new_student_semesters', 0)} sem, "
            f"~{d.get('changed_grades', 0)} gr, ~{d.get('changed_sgpas', 0)} sgpa")


def _print_approval_check(check: dict) -> None:
    """Print the blocking reasons + newer promoted batches of Store.approval_check()."""
    for n in check.get("newer_promoted") or []:
        print(f"  newer promoted batch {n['batch_id']} ({n.get('kind')}, {n.get('exam_session') or '?'}, published "
              f"{_fmt(n.get('published_at'))}): {n['overlapping_rows']} overlapping student-semester(s) — {n.get('title')}")
    for reason in check.get("blocking") or []:
        print(f"WARNING: {reason}")
    if check.get("blocking"):
        print("  Approving would overwrite newer production data. Reject this batch if it is the older result; "
              "use --allow-regression only if it really is the latest.")


def _find_batch(batch_id: str, college: Optional[str]) -> tuple[Store, dict]:
    """Locate a batch by id/prefix; the college is taken from the id ("nsut-…") when not given."""
    candidates = [college] if college else [c for c in config.COLLEGES if batch_id.startswith(c + "-")] \
        or list(config.COLLEGES)
    errors = []
    for c in candidates:
        st = _store(c)
        try:
            return st, st.get_batch(batch_id)
        except KeyError as e:
            errors.append(str(e))
    raise KeyError("; ".join(errors) or f"no batch {batch_id}")


# --------------------------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------------------------


def cmd_watch(a: argparse.Namespace) -> int:
    summary = runner.run_once(_colleges(a.college), dry_run=a.dry_run, max_items=a.max_items)
    if a.json:
        print(json.dumps(summary, default=str, indent=2))
    else:
        _print_run_summary(summary)
    return 0 if summary.get("status") in ("ok",) else (75 if summary.get("status") == "locked" else 1)


def cmd_ingest(a: argparse.Namespace) -> int:
    s = runner.ingest_file(Path(a.file), a.college, semester=a.semester, kind=a.kind, dry_run=a.dry_run)
    _print_run_summary({"colleges": {a.college: s}})
    return 0 if not s.get("failed") else 1


def cmd_batches(a: argparse.Namespace) -> int:
    rows = []
    for c in _colleges(a.college):
        rows += _store(c).list_batches(a.status)
    rows.sort(key=lambda b: str(b.get("created_at") or ""), reverse=True)
    print_table(rows, [
        ("batch", "_id"), ("status", "status"), ("kind", "kind"), ("sems", "semesters"), ("years", "years"),
        ("rows", lambda b: (b.get("counts") or {}).get("student_semesters")),
        ("valid", "validation_ok"), ("diff vs prod", lambda b: _diff_short(b.get("diff"))),
        ("created", "created_at"), ("title", "title"),
    ])
    return 0


def cmd_show(a: argparse.Namespace) -> int:
    store, b = _find_batch(a.batch_id, a.college)
    print(f"Batch {b['_id']}  [{b['status']}]  {b['college']}")
    print(f"  title        {b.get('title')}")
    print(f"  file         {b.get('file_path')}  (sha256 {b.get('file_sha256', '')[:16]}…)")
    print(f"  session      {b.get('exam_session')}   kind {b.get('kind')}   semesters {_fmt(b.get('semesters'))}"
          f"   years {_fmt(b.get('years'))}")
    print(f"  branches     {_fmt(b.get('branches'))}")
    counts = b.get("counts") or {}
    print(f"  counts       {counts.get('student_semesters')} student-semesters, {counts.get('students')} students, "
          f"{counts.get('subject_rows')} subject rows; credits by source {counts.get('credits')}")
    print(f"  created      {_fmt(b.get('created_at'))}   staged rows in DB: {b.get('staged_rows')}")
    for h in b.get("status_history", []):
        extra = h.get("reason") or h.get("error") or ""
        print(f"  history      {_fmt(h.get('at'))} {h.get('status')} {h.get('by', '')} {extra}")

    v = b.get("validation") or {}
    print(f"\nValidation: {'OK' if b.get('validation_ok') else 'FAILED'}")
    print_table(v.get("checks", []), [("check", "name"), ("ok", "ok"), ("severity", "severity"), ("detail", "detail")],
                max_width=90)

    cr = b.get("credit_report") or {}
    groups = cr.get("groups") or []
    print(f"\nCredits: {len(groups)} inferred subject group(s), {len(cr.get('unresolved') or [])} unresolved")
    if groups:
        print_table(groups[: a.rows], [
            ("subjects", lambda g: g.get("subjects")), ("credits", lambda g: g.get("credits")),
            ("students", "students"), ("match", "match_rate"), ("note", "scale_note")], max_width=70)

    d = b.get("diff") or {}
    check: dict = {}
    if b["status"] in ("staged", "approved"):
        # The stored diff is a snapshot from staging time; batches promoted since may have changed prod.
        check = store.approval_check(b)
        d = check["diff"]
    label = "now" if check else "at staging"
    print(f"\nDiff vs production ({label}): {_diff_short(d)}; new subject rows {d.get('new_subject_rows')}, "
          f"unchanged subject rows {d.get('unchanged_subject_rows')}, name fills {d.get('name_fills')}")
    if check:
        _print_approval_check(check)
    if d.get("changed_grades_sample"):
        print("Changed grades (sample):")
        print_table(d["changed_grades_sample"][: a.rows],
                    [("roll", "roll_no"), ("sem", "semester"), ("subject", "subject_code"), ("old", "old"), ("new", "new")])
    if d.get("partial_rows"):
        print(f"Partial rows (list only some of a semester's stored subjects, e.g. older-batch reappears): "
              f"{d['partial_rows']} — grades merge; their printed SGPA is not used (recomputed when credits are known)")
    if d.get("changed_credits_registered") or d.get("changed_credits_secured"):
        print(f"Credit changes vs prod: credits_registered {d.get('changed_credits_registered')}, "
              f"credits_secured {d.get('changed_credits_secured')} (these move CGPAs)")
        print_table(d.get("changed_credits_sample", [])[: a.rows],
                    [("roll", "roll_no"), ("sem", "semester"), ("field", "field"), ("old", "old"), ("new", "new")])
    if d.get("changed_sgpas_sample"):
        print("Changed SGPAs (sample):")
        print_table(d["changed_sgpas_sample"][: a.rows],
                    [("roll", "roll_no"), ("sem", "semester"), ("old", "old"), ("new", "new")])
    if b.get("warnings"):
        print(f"\nWarnings ({len(b['warnings'])}):")
        for w in b["warnings"][: a.rows]:
            print(f"  - {w}")
    if a.rows and b.get("staged_rows"):
        print(f"\nFirst {a.rows} staged rows:")
        print_table(store.staged_rows(b["_id"])[: a.rows], [
            ("roll", "roll_no"), ("name", "name"), ("branch", "branch_code"), ("year", "year_of_study"),
            ("sem", "semester"), ("sgpa", "sgpa"), ("cr", "credits_registered"), ("cs", "credits_secured"),
            ("subjects", lambda r: len(r.get("subjects", []))), ("diff", lambda r: (r.get("diff") or {}).get("status")),
        ])
    if b.get("promotion"):
        p = b["promotion"]
        print(f"\nPromotion: {json.dumps({k: v for k, v in p.items() if k != 'derive'}, default=str)}")
    return 0


def cmd_approve(a: argparse.Namespace) -> int:
    store, b = _find_batch(a.batch_id, a.college)
    check: dict = {}
    if b["status"] in ("staged", "approved"):
        check = store.approval_check(b)  # diff vs the CURRENT prod state, not the staging snapshot
    d = check.get("diff") or b.get("diff") or {}
    print(f"Approving {b['_id']} ({b['college']}, {b.get('title')}): {(b.get('counts') or {}).get('student_semesters')} "
          f"student-semesters; diff vs prod now: {_diff_short(d)}; "
          f"validation {'OK' if b.get('validation_ok') else 'FAILED'}")
    if check:
        _print_approval_check(check)
    if not a.yes and sys.stdin.isatty():
        if input("Write this batch to PRODUCTION? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return 1
    try:
        summary = store.approve(b["_id"], allow_failed_validation=a.force, allow_regression=a.allow_regression)
    except (ValidationFailedError, BatchStateError, ApprovalOrderError) as e:
        print(f"Refused: {e}")
        return 2
    print(f"Promoted. students {summary['students']}, sgpas {summary['sgpas']}, scores {summary['scores']}, "
          f"subjects {summary['subjects']}, new students {summary['new_students']}")
    if summary.get("skipped"):
        print(f"  skipped: {summary['skipped']}")
    dv = summary.get("derive") or {}
    print(f"  derive: {dv.get('students')} students in years {list((dv.get('years') or {}).keys())}, "
          f"{dv.get('updated')} updated ({dv.get('cgpa_changed')} CGPA changes); "
          f"caches invalidated: {summary.get('caches_invalidated')}")
    return 0


_KIND_ORDER = {"regular": 0, "lateral": 0, "revised": 1, "reappear": 2, "supplementary": 2}


def approval_plan(store: Store) -> list[dict]:
    """
    Staged batches that passed validation, in a safe promotion order: oldest result first
    (source published_at, then exam session), and within the same date regular/lateral sheets
    before revised, before reappear/supplementary — so a later sheet always lands after the one it
    updates. Failed-validation batches are never included; review those one by one.
    """
    rows = list(store.sdb.pipeline_batches.find({"college": store.college, "status": "staged",
                                                  "validation.ok": True}))
    far_past = datetime(1970, 1, 1, tzinfo=timezone.utc)

    def key(b: dict) -> tuple:
        pub = (b.get("source") or {}).get("published_at") or b.get("created_at") or far_past
        if isinstance(pub, datetime) and pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
        return (pub, _KIND_ORDER.get(b.get("kind") or "", 3), b["_id"])

    return sorted(rows, key=key)


def cmd_approve_all(a: argparse.Namespace) -> int:
    store = _store(a.college)
    plan = approval_plan(store)
    failed = store.sdb.pipeline_batches.count_documents({"college": a.college, "status": "staged",
                                                         "validation.ok": False})
    if not plan:
        print(f"{a.college}: no validated staged batches." + (f" ({failed} failed validation — review those with `show`.)" if failed else ""))
        return 0
    rows = sum((b.get("counts") or {}).get("student_semesters") or 0 for b in plan)
    print(f"{a.college}: {len(plan)} validated batch(es), {rows} student-semesters, oldest first:")
    for b in plan[: a.preview]:
        pub = (b.get("source") or {}).get("published_at")
        print(f"  {b['_id']}  {str(pub)[:10]:10}  {b.get('kind') or '?':13} {(b.get('title') or '')[:60]}")
    if len(plan) > a.preview:
        print(f"  … and {len(plan) - a.preview} more")
    if failed:
        print(f"  ({failed} batch(es) failed validation and are NOT included.)")
    if a.dry_run:
        return 0
    if not a.yes and sys.stdin.isatty():
        if input(f"Write these {len(plan)} batches to PRODUCTION, in this order? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return 1
    done = 0
    for b in plan:
        try:
            summary = store.approve(b["_id"])
        except (ValidationFailedError, BatchStateError, ApprovalOrderError) as e:
            print(f"Stopped at {b['_id']} ({b.get('title')}): {e}\n{done} batch(es) promoted before it. "
                  f"Inspect it with `show {b['_id']}`, then `approve`/`reject` it and re-run approve-all.")
            return 2
        done += 1
        print(f"  [{done}/{len(plan)}] {b['_id']} promoted (sgpas {summary['sgpas']}, scores {summary['scores']}, "
              f"new students {summary['new_students']})")
    print(f"Done: {done} batch(es) promoted.")
    return 0


def cmd_reject(a: argparse.Namespace) -> int:
    store, b = _find_batch(a.batch_id, a.college)
    try:
        store.reject(b["_id"], a.reason)
    except BatchStateError as e:
        print(f"Refused: {e}")
        return 2
    print(f"Rejected {b['_id']}.")
    return 0


def cmd_restage(a: argparse.Namespace) -> int:
    rows = []
    for college in _colleges(a.college):
        for r in runner.restage(college, a.batch_ids or None, failed_only=a.failed):
            rows.append({"college": college, **r})
    if not rows:
        print("Nothing to re-stage.")
        return 0
    print_table(rows, [("college", "college"), ("batch", "batch_id"), ("valid before", "before_ok"),
                       ("valid after", "after_ok"), ("students", "rows"), ("error", "error")])
    return 1 if any(r.get("error") for r in rows) else 0


def cmd_derive(a: argparse.Namespace) -> int:
    store = _store(a.college, read_only=a.dry_run)
    s = derive.recompute(store.db, years=a.years, college=a.college, dry_run=a.dry_run)
    print(f"{a.college}: rule {s['rule']}")
    print_table([{"year": y, **v} for y, v in s["years"].items()],
                [("year", "year"), ("students", "students"), ("updated", "updated"), ("cgpa changed", "cgpa_changed"),
                 ("departments", "departments")])
    if not a.dry_run:
        n = derive.invalidate_caches(store.db)
        print(f"caches invalidated: {n}")
        print(f"cloudflare cache: {edge.purge_edge()}")
    else:
        print("[dry run — nothing written]")
    return 0


def backfill_items(college: str, *, since: Optional[str] = None, until: Optional[str] = None,
                   archive: bool = False) -> list:
    """
    The historical SourceItems `backfill` processes (shared by the CLI and the admin server).
    igdtuw: everything listed on the portal between `since` and `until` (YYYY-MM-DD, until defaults
    to today); nsut: current + archive notices (`archive` must be set). Raises ValueError for bad
    arguments (and for DTU, which has no portal backfill).
    """
    from .colleges import get_adapter

    if college == "igdtuw":
        if not since:
            raise ValueError("backfill igdtuw needs --since YYYY-MM-DD")
        start = datetime.strptime(since, "%Y-%m-%d").date()
        end = datetime.strptime(until, "%Y-%m-%d").date() if until else datetime.now(timezone.utc).date()
        return list(get_adapter(college).list_all(start, end))
    if college == "nsut":
        if not archive:
            raise ValueError("backfill nsut needs --archive")
        # The adapter skips already-seen ids itself; runner.backfill filters again.
        return list(get_adapter(college).discover(_store("nsut", read_only=True).seen_source_ids(),
                                                  include_archive=True))
    raise ValueError("DTU has no portal backfill — drop the PDFs into the inbox and run `dtu ingest`.")


def cmd_backfill(a: argparse.Namespace) -> int:
    try:
        items = backfill_items(a.college, since=a.since, until=a.until, archive=a.archive)
    except ValueError as e:
        print(e)
        return 2
    print(f"{a.college}: {len(items)} item(s) listed")
    s = runner.backfill(a.college, items, dry_run=a.dry_run, max_items=a.max_items)
    _print_run_summary({"colleges": {a.college: s}})
    return 0 if not s.get("failed") else 1


def cmd_sources(a: argparse.Namespace) -> int:
    rows = []
    for c in _colleges(a.college):
        rows += [{**d, "college": c} for d in _store(c).list_sources(a.status, limit=a.limit)]
    print_table(rows, [("college", "college"), ("status", "status"), ("source_id", "source_id"), ("kind", "kind"),
                       ("sem", "semester"), ("published", "published_at"), ("batch", "batch_id"),
                       ("tries", "attempts"), ("updated", "updated_at"), ("title", "title"),
                       ("error", lambda r: r.get("error") or r.get("reason"))])
    return 0


def cmd_compact(a: argparse.Namespace) -> int:
    for c in _colleges(a.college):
        r = _store(c).compact_promoted()
        print(f"{c}: compacted {r['rows']} staged row(s) in {r['batches']} promoted batch(es)")
    return 0


def cmd_runs(a: argparse.Namespace) -> int:
    rows = []
    for c in _colleges(a.college):
        rows += _store(c).list_runs(a.limit)
    rows.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
    print_table(rows, [("run", "_id"), ("kind", "kind"), ("status", "status"), ("started", "started_at"),
                       ("secs", "duration_s"),
                       ("discovered", lambda r: (r.get("summary") or {}).get("discovered")),
                       ("staged", lambda r: len((r.get("summary") or {}).get("staged") or [])),
                       ("failed", lambda r: (r.get("summary") or {}).get("failed")),
                       ("error", lambda r: (r.get("summary") or {}).get("error"))])
    return 0


def cmd_serve(a: argparse.Namespace) -> int:
    from .server import serve

    return serve(host=a.host, port=a.port)


def _dtu_adapter() -> Any:
    from .colleges import get_adapter

    return get_adapter("dtu")


def cmd_dtu(a: argparse.Namespace) -> int:
    inbox = config.DTU_INBOX_DIR
    if a.dtu_cmd == "open":
        # Opens the page in the user's OWN browser (any Cloudflare check is theirs to complete);
        # the pipeline itself never requests exam.dtu.ac.in.
        adapter = _dtu_adapter()
        if hasattr(adapter, "open_portal"):
            info = adapter.open_portal(open_browser=True, open_folder=not a.no_folder)
            print(f"Opened {info.get('url', DTU_RESULT_URL)} in your browser.\n")
            print(info.get("instructions") or f"Save the result PDFs into {info.get('inbox', inbox)}")
            return 0
        inbox.mkdir(parents=True, exist_ok=True)
        webbrowser.open(DTU_RESULT_URL)
        if not a.no_folder and sys.platform == "darwin":
            subprocess.run(["open", str(inbox)], check=False)
        print(f"Opened {DTU_RESULT_URL} in your browser.\n\nSave the B.Tech result PDFs into:\n  {inbox}\n")
        print("Then run:\n  python -m resultpipe dtu status    # check what each file was detected as\n"
              "  python -m resultpipe dtu ingest    # parse + stage (nothing goes live until `approve`)")
        return 0
    if a.dtu_cmd == "status":
        adapter = _dtu_adapter()
        try:
            known: Any = _store("dtu").source_statuses()  # sha256 → staged / skipped / failed …
        except Exception as e:  # noqa: BLE001 — status must work even if the DB is unreachable
            logger.warning("DTU status without pipeline state (%s)", e)
            known = None
        try:
            rows = [_as_dict(r) for r in adapter.inbox_status(known)]
        except TypeError:  # adapter without the `known` parameter
            rows = [_as_dict(r) for r in adapter.inbox_status()]
        if hasattr(adapter, "format_status"):
            print(f"DTU inbox: {inbox}\n")
            print(adapter.format_status(rows))
            return 0
        print(f"DTU inbox: {inbox}")
        print_table(rows, [
            ("file", lambda r: r.get("file") or r.get("name") or (Path(r["path"]).name if r.get("path") else None)),
            ("college", "college"), ("program", "program"), ("sem", "semester"),
            ("branch", lambda r: r.get("branch") or r.get("branch_code") or r.get("branch_hint")),
            ("kind", "kind"), ("duplicate", lambda r: r.get("duplicate") or r.get("duplicate_of")),
            ("state", "state"),
            ("ignored", lambda r: r.get("ignored_reason") or r.get("ignored") or r.get("reason")),
        ], max_width=60)
        if rows:
            print("\nRun `python -m resultpipe dtu ingest` to stage the usable files.")
        return 0
    if a.dtu_cmd == "ingest":
        summary = runner.run_once(["dtu"], dry_run=a.dry_run)
        _print_run_summary(summary)
        return 0 if summary.get("status") == "ok" else 1
    return 2


# --------------------------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m resultpipe", description="Result scraping pipeline",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging on the console")
    sub = p.add_subparsers(dest="cmd", required=True)
    college = dict(choices=config.COLLEGES)

    s = sub.add_parser("watch", help="one polling pass over the portals (cron)")
    s.add_argument("--college", **college)
    s.add_argument("--dry-run", action="store_true", help="no database writes")
    s.add_argument("--max-items", type=int, help="process at most N new items per college")
    s.add_argument("--json", action="store_true", help="print the raw summary as JSON")
    s.set_defaults(fn=cmd_watch)

    s = sub.add_parser("ingest", help="ingest a local result file")
    s.add_argument("file")
    s.add_argument("--college", required=True, **college)
    s.add_argument("--semester", type=int)
    s.add_argument("--kind", choices=KINDS)
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_ingest)

    s = sub.add_parser("batches", help="list batches")
    s.add_argument("--status", choices=("staged", "approved", "promoted", "rejected"))
    s.add_argument("--college", **college)
    s.set_defaults(fn=cmd_batches)

    s = sub.add_parser("show", help="show one batch")
    s.add_argument("batch_id")
    s.add_argument("--college", **college)
    s.add_argument("--rows", type=int, default=15, help="sample rows to print")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("approve", help="promote a staged batch to production")
    s.add_argument("batch_id")
    s.add_argument("--college", **college)
    s.add_argument("--force", action="store_true", help="promote even if validation failed")
    s.add_argument("--allow-regression", action="store_true",
                   help="promote even if it would overwrite newer production data (pass→fail grades vs the current "
                        "prod state, or a newer promoted batch over the same student-semesters)")
    s.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    s.set_defaults(fn=cmd_approve)

    s = sub.add_parser("approve-all", help="promote every validated staged batch of a college, oldest first")
    s.add_argument("--college", choices=config.COLLEGES, required=True)
    s.add_argument("--dry-run", action="store_true", help="only print the plan")
    s.add_argument("--preview", type=int, default=25, help="how many planned batches to list")
    s.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    s.set_defaults(fn=cmd_approve_all)

    s = sub.add_parser("reject", help="reject a staged batch")
    s.add_argument("batch_id")
    s.add_argument("--college", **college)
    s.add_argument("--reason", required=True)
    s.set_defaults(fn=cmd_reject)

    s = sub.add_parser("restage", help="re-parse + re-stage staged batches (after a fix / new credits)")
    s.add_argument("batch_ids", nargs="*")
    s.add_argument("--college", choices=config.COLLEGES)
    s.add_argument("--failed", action="store_true", help="only batches that failed validation")
    s.set_defaults(fn=cmd_restage)

    s = sub.add_parser("derive", help="recompute CGPA / ranks / percentiles / departments")
    s.add_argument("--college", required=True, **college)
    s.add_argument("--years", nargs="+")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_derive)

    s = sub.add_parser("backfill", help="ingest historical results")
    s.add_argument("college", choices=("igdtuw", "nsut", "dtu"))
    s.add_argument("--since", help="igdtuw: YYYY-MM-DD")
    s.add_argument("--until", help="igdtuw: YYYY-MM-DD (default now)")
    s.add_argument("--archive", action="store_true", help="nsut: include the old-notices archive")
    s.add_argument("--max-items", type=int)
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_backfill)

    s = sub.add_parser("sources", help="list discovered sources")
    s.add_argument("--college", **college)
    s.add_argument("--status")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(fn=cmd_sources)

    s = sub.add_parser("runs", help="recent pipeline runs")
    s.add_argument("--college", **college)
    s.add_argument("--limit", type=int, default=10)
    s.set_defaults(fn=cmd_runs)

    s = sub.add_parser("compact", help="shrink staged rows of promoted batches to key stubs (saves Atlas space)")
    s.add_argument("--college", **college)
    s.set_defaults(fn=cmd_compact)

    s = sub.add_parser("dtu", help="DTU drop-folder workflow")
    dsub = s.add_subparsers(dest="dtu_cmd", required=True)
    o = dsub.add_parser("open", help="open the DTU result page in your browser + the inbox folder")
    o.add_argument("--no-folder", action="store_true", help="don't open the inbox folder")
    dsub.add_parser("status", help="what's in the inbox and how each file was detected")
    i = dsub.add_parser("ingest", help="parse + stage the inbox files")
    i.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_dtu)

    s = sub.add_parser("serve", help="local admin API for the dashboard (127.0.0.1 only)")
    s.add_argument("--port", type=int, default=8787)
    s.add_argument("--host", default="127.0.0.1", help="loopback address to bind (127.0.0.1 / ::1 / localhost)")
    s.set_defaults(fn=cmd_serve)
    return p


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    runner.setup_logging(verbose=args.verbose)
    try:
        return int(args.fn(args) or 0)
    except KeyError as e:
        print(f"Not found: {e.args[0] if e.args else e}")
        return 2
    except (StoreError, FileNotFoundError) as e:
        print(f"Error: {e}")
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
