"""
Orchestration of one polling pass (cron/launchd calls `python -m resultpipe watch`).

For each college adapter:
    discover(seen) → record → fetch (to data/raw/<college>/) → parse → credits.apply_catalog +
    credits.infer_credits → validate (with Store.validation_context) → Store.stage
Every item is processed inside its own try/except so one bad PDF never blocks the others.
Nothing is ever auto-approved. A `pipeline_runs` doc is written per college and everything is
logged to data/logs/pipeline.log. A lock file prevents overlapping runs.

dry_run=True performs ZERO database writes (the Store is opened read-only; reads are allowed so
the summary can show validation results and the diff against prod). Files are still downloaded
to (and reused from) the raw cache.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib
import logging
import logging.handlers
import shutil
import traceback
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import config
from .colleges import get_adapter
from .models import ParsedDocument, SourceItem
from .store import Store, bson_safe

logger = logging.getLogger(__name__)

LOCK_PATH = config.DATA_DIR / "pipeline.lock"
LOG_PATH = config.LOG_DIR / "pipeline.log"

DbFactory = Callable[[str], Any]


class RunLocked(RuntimeError):
    """Another pipeline process holds the lock."""


# --------------------------------------------------------------------------------------------
# infrastructure: logging + lock
# --------------------------------------------------------------------------------------------


def setup_logging(verbose: bool = False, console: bool = True) -> None:
    """Root logging → data/logs/pipeline.log (rotating) + stderr. Safe to call more than once."""
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if not any(getattr(h, "_resultpipe", False) for h in root.handlers):
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        fh._resultpipe = True  # type: ignore[attr-defined]
        root.addHandler(fh)
        if console:
            sh = logging.StreamHandler()
            sh.setFormatter(logging.Formatter("%(levelname)-7s %(message)s"))
            sh.setLevel(logging.DEBUG if verbose else logging.WARNING)
            sh._resultpipe = True  # type: ignore[attr-defined]
            root.addHandler(sh)
    for noisy in ("pymongo", "urllib3", "pdfminer", "pdfplumber", "filelock"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


@contextmanager
def run_lock(path: Optional[Path] = None) -> Iterator[None]:
    """Exclusive, non-blocking process lock (flock is released automatically if we crash)."""
    path = Path(path or LOCK_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise RunLocked(f"another resultpipe run holds {path}") from e
        fh.seek(0)
        fh.truncate()
        fh.write(f"{datetime.now(timezone.utc).isoformat()}\n")
        fh.flush()
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _credits_mod() -> Any:
    return importlib.import_module("resultpipe.credits")


def _validate_mod() -> Any:
    return importlib.import_module("resultpipe.validate")


def _open_store(college: str, dry_run: bool, db_factory: Optional[DbFactory]) -> Store:
    db = db_factory(college) if db_factory else None
    return Store(college, db=db, read_only=dry_run)


# --------------------------------------------------------------------------------------------
# per-item / per-document processing
# --------------------------------------------------------------------------------------------


def resolve_with_prod(adapter: Any, doc: ParsedDocument, store: Store) -> None:
    """Adapters whose documents need production context to be complete (NSUT summer sheets carry
    no semester) expose resolve_semesters(doc, lookup); the lookup is read-only."""
    hook = getattr(adapter, "resolve_semesters", None)
    if hook and any(s.extra.get("needs_semester") for s in doc.students):
        info = hook(doc, store.subject_semesters)
        logger.info("%s: placed %s summer row(s), %s unplaced", doc.file_path, info.get("placed"), info.get("unplaced"))


def process_document(store: Store, doc: ParsedDocument, *, dry_run: bool = False) -> dict:
    """credits → validation → stage (or, in a dry run, a read-only diff). Returns an item summary."""
    credits = _credits_mod()
    validate = _validate_mod()
    catalog = store.subject_catalog()
    filled = credits.apply_catalog(doc, catalog)
    credit_report = credits.infer_credits(doc, catalog) or {}
    if isinstance(credit_report, dict):
        credit_report.setdefault("catalog_filled", filled)
    context = store.validation_context(doc)
    report = validate.validate(doc, context)
    failed = [c.name for c in report.checks if not c.ok and c.severity == "error"]
    out: dict[str, Any] = {
        "students": len(doc.students), "semesters": sorted(doc.semesters),
        "years": sorted({s.year_of_study for s in doc.students}),
        "validation_ok": report.ok, "failed_checks": failed, "catalog_filled": filled,
        "unresolved_credits": len((credit_report or {}).get("unresolved", []) or []),
    }
    if dry_run:
        diff, _ = store.diff_against_prod(doc.students)
        out["diff"] = {k: v for k, v in diff.items() if not k.endswith("_sample")}
        out["status"] = "would_stage"
    else:
        out["batch_id"] = store.stage(doc, report, credit_report)
        out["status"] = "staged"
    return out


def process_item(store: Store, adapter: Any, item: SourceItem, *, dry_run: bool = False,
                 path: Optional[Path] = None) -> dict:
    """discover-record → fetch → parse → process_document for one SourceItem. Never raises."""
    college = store.college
    result: dict[str, Any] = {"source_id": item.source_id, "title": item.title, "kind": item.kind}

    def record(status: str, **fields: Any) -> None:
        if not dry_run:
            store.record_source(item, status, **fields)

    try:
        record("discovered")
        ignored = (item.meta or {}).get("ignored_reason")
        if ignored:
            # The adapter already knows this is not a B.Tech result (DTU inbox: notices, M.Tech,
            # duplicates, Cloudflare HTML saved as .pdf …): record it as skipped, don't parse it.
            result.update(status="skipped", reason=f"ignored: {ignored}")
            record("skipped", reason=result["reason"])
            if not dry_run:
                _file_away(adapter, item, "ignored")
            return result
        if path is None:
            path = Path(adapter.fetch(item, config.Paths(college).raw))
        sha = sha256_file(path)
        result["file"] = str(path)
        record("fetched", file_path=str(path), file_sha256=sha)

        doc = adapter.parse(path, item)
        doc.file_sha256 = doc.file_sha256 or sha
        doc.file_path = doc.file_path or str(path)
        resolve_with_prod(adapter, doc, store)
        record("parsed", students=len(doc.students), semesters=sorted(doc.semesters), warnings=doc.warnings[:50])
        if not doc.students:
            reason = next((w for w in doc.warnings if w.startswith("ignored:")),
                          "no in-scope B.Tech students in the document")
            result.update(status="skipped", reason=reason, warnings=doc.warnings[:10])
            record("skipped", reason=result["reason"])
            if not dry_run:
                _file_away(adapter, item, "ignored")
            return result

        result.update(process_document(store, doc, dry_run=dry_run))
        if not dry_run:
            record("staged", batch_id=result["batch_id"], validation_ok=result["validation_ok"])
            _file_away(adapter, item, None)
    except Exception as e:  # noqa: BLE001 — per-item isolation is the point
        logger.error("%s item %s (%s) failed: %s\n%s", college, item.source_id, item.title, e, traceback.format_exc())
        result.update(status="failed", error=f"{type(e).__name__}: {e}")
        try:
            record("failed", error=result["error"])
        except Exception:  # noqa: BLE001
            logger.exception("could not record failure for %s", item.source_id)
    return result


def _file_away(adapter: Any, item: SourceItem, category: Optional[str]) -> None:
    """Drop-folder adapters (DTU) move handled inbox files to processed/ or ignored/ subfolders."""
    move = getattr(adapter, "move_processed", None)
    if move is None:
        return
    try:
        move(item) if category is None else move(item, category=category)
    except Exception:  # noqa: BLE001 — housekeeping must never fail the item
        logger.warning("could not move %s out of the inbox", item.source_id, exc_info=True)


def _process_items(college: str, items: list[SourceItem], *, kind: str, dry_run: bool,
                   db_factory: Optional[DbFactory], adapter: Any, store: Store,
                   discovered: Optional[int] = None) -> dict:
    run_id = None if dry_run else store.start_run(kind)
    summary: dict[str, Any] = {"college": college, "run_id": run_id, "kind": kind, "dry_run": dry_run,
                               "discovered": len(items) if discovered is None else discovered,
                               "items": [], "staged": [], "skipped": 0, "failed": 0}
    try:
        for item in items:
            r = process_item(store, adapter, item, dry_run=dry_run)
            summary["items"].append(r)
            if r["status"] == "staged":
                summary["staged"].append(r["batch_id"])
            elif r["status"] == "skipped":
                summary["skipped"] += 1
            elif r["status"] == "failed":
                summary["failed"] += 1
            logger.info("%s %s → %s %s", college, item.title, r["status"], r.get("batch_id") or r.get("error") or "")
    finally:
        summary["status"] = "partial" if summary["failed"] else "ok"
        if run_id:
            store.finish_run(run_id, summary)
    return summary


# --------------------------------------------------------------------------------------------
# entry points
# --------------------------------------------------------------------------------------------


def run_once(colleges: list[str] | None = None, *, dry_run: bool = False, max_items: Optional[int] = None,
             db_factory: Optional[DbFactory] = None, use_lock: bool = True) -> dict:
    """
    One polling pass over `colleges` (default: all). Returns
    {"dry_run", "started_at", "colleges": {college: summary}} — or {"status": "locked"} if another
    run is in progress. `max_items` caps how many new items per college are processed (politeness
    for first runs / testing). `db_factory(college)` overrides the database (tests).
    """
    colleges = list(colleges or config.COLLEGES)
    if not logging.getLogger().handlers:  # called programmatically (not via the CLI): still log to file
        setup_logging(console=False)
    out: dict[str, Any] = {"dry_run": dry_run, "started_at": datetime.now(timezone.utc).isoformat(), "colleges": {}}
    try:
        with (run_lock() if use_lock else nullcontext()):
            for college in colleges:
                out["colleges"][college] = _watch_college(college, dry_run=dry_run, max_items=max_items,
                                                          db_factory=db_factory)
    except RunLocked as e:
        logger.warning("%s — skipping this pass", e)
        return {"status": "locked", "error": str(e), "dry_run": dry_run}
    out["status"] = "partial" if any(c.get("failed") or c.get("error") for c in out["colleges"].values()) else "ok"
    return out


def _watch_college(college: str, *, dry_run: bool, max_items: Optional[int],
                   db_factory: Optional[DbFactory]) -> dict:
    try:
        adapter = get_adapter(college)
        store = _open_store(college, dry_run, db_factory)
        seen = store.seen_source_ids()
        items = adapter.discover(seen)
        items = [i for i in items if i.source_id not in seen]
    except Exception as e:  # noqa: BLE001 — a broken adapter/portal must not stop other colleges
        logger.error("%s discovery failed: %s\n%s", college, e, traceback.format_exc())
        summary = {"college": college, "status": "failed", "error": f"{type(e).__name__}: {e}", "failed": 1,
                   "items": [], "staged": [], "dry_run": dry_run}
        if not dry_run:
            try:
                st = _open_store(college, False, db_factory)
                st.finish_run(st.start_run("watch"), summary)
            except Exception:  # noqa: BLE001
                logger.exception("could not record failed run for %s", college)
        return summary
    discovered = len(items)
    if max_items is not None:
        items = items[:max_items]
    logger.info("%s: %d new item(s)%s", college, discovered,
                f", processing {len(items)}" if len(items) != discovered else "")
    return _process_items(college, items, kind="watch", dry_run=dry_run, db_factory=db_factory,
                          adapter=adapter, store=store, discovered=discovered)


def ingest_file(path: Path, college: str, *, semester: Optional[int] = None, kind: Optional[str] = None,
                dry_run: bool = False, db_factory: Optional[DbFactory] = None, use_lock: bool = True) -> dict:
    """
    Manually ingest one local file (any college). The file is copied into
    data/raw/<college>/manual/ for provenance; source_id = its sha256 (same as DTU inbox items).
    """
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    sha = sha256_file(path)
    dest_dir = config.Paths(college).raw / "manual"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{sha[:12]}-{path.name}"
    if not dest.exists():
        shutil.copy2(path, dest)
    item = SourceItem(college=college, source_id=sha, title=path.name, url=None,  # type: ignore[arg-type]
                      kind=kind or "unknown", semester=semester, meta={"manual": True, "original_path": str(path)})
    with (run_lock() if use_lock else nullcontext()):
        adapter = get_adapter(college)
        store = _open_store(college, dry_run, db_factory)
        return _process_items(college, [item], kind="ingest", dry_run=dry_run, db_factory=db_factory,
                              adapter=_FileAdapter(adapter, dest), store=store)


def backfill(college: str, items: list[SourceItem], *, dry_run: bool = False, max_items: Optional[int] = None,
             db_factory: Optional[DbFactory] = None, use_lock: bool = True) -> dict:
    """Process an explicit list of historical SourceItems (skipping ones already seen)."""
    with (run_lock() if use_lock else nullcontext()):
        adapter = get_adapter(college)
        store = _open_store(college, dry_run, db_factory)
        seen = store.seen_source_ids()
        todo = [i for i in items if i.source_id not in seen]
        logger.info("backfill %s: %d listed, %d already seen, %d to process", college, len(items),
                    len(items) - len(todo), len(todo) if max_items is None else min(len(todo), max_items))
        if max_items is not None:
            todo = todo[:max_items]
        summary = _process_items(college, todo, kind="backfill", dry_run=dry_run, db_factory=db_factory,
                                 adapter=adapter, store=store, discovered=len(items))
        summary["already_seen"] = len(items) - len([i for i in items if i.source_id not in seen])
        return summary


class _FileAdapter:
    """Wraps an adapter so fetch() returns an already-local file (manual ingest)."""

    def __init__(self, adapter: Any, path: Path) -> None:
        self._adapter, self._path = adapter, path

    def fetch(self, item: SourceItem, dest_dir: Path) -> Path:  # noqa: ARG002
        return self._path

    def parse(self, path: Path, item: SourceItem) -> ParsedDocument:
        return self._adapter.parse(path, item)

    def __getattr__(self, name: str) -> Any:  # optional hooks (resolve_semesters, …)
        return getattr(self._adapter, name)


__all__ = ["run_once", "ingest_file", "backfill", "process_item", "process_document", "setup_logging",
           "run_lock", "RunLocked", "sha256_file", "bson_safe"]


def restage(college: str, batch_ids: Optional[list[str]] = None, *, failed_only: bool = False,
            store: Optional[Store] = None, drop_inconsistent: bool = False) -> list[dict]:
    """
    Re-parse and re-stage not-yet-promoted batches from their cached source file (e.g. after a
    parser fix, or once more subject credits are known so a small sheet's credits can come from
    the catalog). Uses the batch's stored source item; replaces the batch in place.
    Returns [{batch_id, before_ok, after_ok, rows, error?}].
    """
    store = store or Store(college)
    adapter = get_adapter(college)
    credits_mod, validate_mod = _credits_mod(), _validate_mod()
    query: dict[str, Any] = {"college": college, "status": "staged"}
    if batch_ids:
        query["_id"] = {"$in": batch_ids}
    if failed_only:
        query["validation.ok"] = False
    out: list[dict] = []
    for b in list(store.sdb.pipeline_batches.find(query)):
        res: dict[str, Any] = {"batch_id": b["_id"], "before_ok": (b.get("validation") or {}).get("ok")}
        try:
            src = b.get("source") or {}
            item = SourceItem(**{k: v for k, v in src.items() if k in SourceItem.__dataclass_fields__})
            doc = adapter.parse(Path(b["file_path"]), item)
            resolve_with_prod(adapter, doc, store)
            catalog = store.subject_catalog()
            credits_mod.apply_catalog(doc, catalog)
            credit_report = credits_mod.infer_credits(doc, catalog)
            dropped: dict = {}
            if drop_inconsistent:
                # leave out only the students whose own printed data contradicts itself
                dropped = validate_mod.inconsistent_rows(doc)
                if dropped:
                    doc.students = [st for st in doc.students if (st.roll_no, st.semester) not in dropped]
                    doc.warnings.append(
                        f"left out {len(dropped)} student-semester(s) whose printed data contradicts itself: "
                        + "; ".join(f"{r} sem {sem} ({', '.join(why)})" for (r, sem), why in list(dropped.items())[:40]))
            report = validate_mod.validate(doc, store.validation_context(doc))
            new_id = store.stage(doc, report, credit_report, replace=True)
            res.update(after_ok=report.ok, rows=len(doc.students), batch_id=new_id,
                       dropped=[f"{r} sem {sem}: {', '.join(why)}" for (r, sem), why in dropped.items()])
        except Exception as e:  # noqa: BLE001 — one bad batch must not stop the rest
            logger.exception("restage %s failed", b["_id"])
            res["error"] = f"{type(e).__name__}: {e}"
        out.append(res)
    return out
