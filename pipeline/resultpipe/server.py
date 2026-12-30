"""
Local "Pipeline API" for the ResultHub admin dashboard: `python -m resultpipe serve [--port 8787]`.

Spec: docs/ADMIN_API.md ("Conventions" + "Pipeline API"). In short:

* Binds to a loopback address only (default 127.0.0.1:8787). Every route under /api needs
  `Authorization: Bearer <token>` except `GET /api/health`. The token is env PIPELINE_ADMIN_TOKEN,
  else one generated once into pipeline/data/admin_token (chmod 600) and printed by `serve`.
* Every response is the envelope {"success": bool, "data": any, "message": str}.
* CORS: origins from PIPELINE_ADMIN_ORIGINS (comma-separated; default: the deployed dashboard +
  http://localhost:3000). Preflights also get `Access-Control-Allow-Private-Network: true`, so the
  deployed (public) dashboard can reach this loopback server from Chrome.
* Reads (batches, rows, runs, sources, DTU inbox/todo) come from the LOCAL staging MongoDB.
  Only an approve / approve-all job writes production, exactly like the CLI's `approve`.
* Long operations (approve, approve-all, restage, watch, backfill) are **jobs**: one worker thread
  runs them one at a time (the rest queue), each holding the pipeline lock (data/pipeline.lock),
  so a job never overlaps the scheduled 30-minute `watch`. A lock conflict fails the job with a
  clear message. Log lines are captured per job (GET /api/jobs/<id>?since=n), the last ~50 jobs
  are kept in memory and a summary of each is persisted to the local `resultpipe_admin.pipeline_jobs`.
* The DTU "todo" list is computed from a results page the owner saved in their own browser
  (data/raw/dtu/result_page_*.html, refreshed by POST /api/dtu/results-page). The pipeline never
  requests exam.dtu.ac.in.
"""

from __future__ import annotations

import hmac
import html.parser
import io
import logging
import math
import os
import queue
import re
import secrets
import sys
import tempfile
import threading
import traceback
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional
from urllib.parse import unquote, urljoin

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders, UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__, cli, config, runner
from .store import ApprovalOrderError, BatchStateError, Store, StoreError, ValidationFailedError

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8787
DEFAULT_ORIGINS = "https://www.resulthubnsut.com,https://resulthubnsut.com,http://localhost:3000"
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
TOKEN_PATH = config.DATA_DIR / "admin_token"
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # per file
MAX_UPLOAD_FILES = 200
MAX_PAGE_BYTES = 10 * 1024 * 1024  # saved result.htm
UPLOAD_SUFFIXES = (".pdf", ".zip")
JOBS_IN_MEMORY = 50
JOB_LOG_MAX_LINES = 20_000
JOB_LOG_PERSIST_LINES = 500
DIFF_KEYS = ("new_students", "new_student_semesters", "changed_grades", "pass_to_fail_grades", "changed_sgpas")
JOB_TYPES = ("approve", "approve-all", "restage", "watch", "backfill")
_CHUNK = 1 << 20


# --------------------------------------------------------------------------------------------
# helpers: token, JSON, envelope
# --------------------------------------------------------------------------------------------


def load_or_create_token(path: Optional[Path] = None) -> tuple[str, str]:
    """(token, where): env PIPELINE_ADMIN_TOKEN, else data/admin_token (created once, mode 600)."""
    env = os.getenv("PIPELINE_ADMIN_TOKEN", "").strip()
    if env:
        return env, "env PIPELINE_ADMIN_TOKEN"
    path = Path(path or TOKEN_PATH)
    if path.exists():
        tok = path.read_text().strip()
        if tok:
            os.chmod(path, 0o600)
            return tok, str(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    os.chmod(path, 0o600)
    return tok, str(path)


def iso(v: Any) -> Optional[str]:
    """ISO-8601 UTC ("…Z") for datetimes (Mongo returns naive UTC); dates as YYYY-MM-DD."""
    if isinstance(v, datetime):
        v = v if v.tzinfo is not None else v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(v, date):
        return v.isoformat()
    return v


def jsonable(o: Any) -> Any:
    """Anything from Mongo / the pipeline → plain JSON (ISO timestamps, no NaN, str ObjectIds)."""
    if isinstance(o, dict):
        return {str(k): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set, frozenset)):
        return [jsonable(v) for v in (sorted(o, key=str) if isinstance(o, (set, frozenset)) else o)]
    if isinstance(o, (datetime, date)):
        return iso(o)
    if isinstance(o, float):
        return None if math.isnan(o) or math.isinf(o) else o
    if o is None or isinstance(o, (str, int, bool)):
        return o
    if isinstance(o, Path):
        return str(o)
    if hasattr(o, "to_dict"):
        return jsonable(o.to_dict())
    return str(o)


def envelope(data: Any = None, message: str = "", status: int = 200, success: Optional[bool] = None) -> JSONResponse:
    ok = status < 400 if success is None else success
    return JSONResponse({"success": ok, "data": jsonable(data), "message": message}, status_code=status)


class ApiError(StarletteHTTPException):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(status_code=status, detail=message)


def _college(value: Any, *, required: bool = False) -> Optional[str]:
    if value in (None, ""):
        if required:
            raise ApiError(400, f"college is required (one of {', '.join(config.COLLEGES)})")
        return None
    if value not in config.COLLEGES:
        raise ApiError(400, f"college must be one of {', '.join(config.COLLEGES)}")
    return str(value)


def _clamp(v: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        raise ApiError(400, f"not a number: {v!r}") from None
    return max(lo, min(hi, n))


def _bool(v: Any, name: str) -> bool:
    if isinstance(v, bool):
        return v
    if v in (None, ""):
        return False
    if isinstance(v, str) and v.lower() in ("true", "1", "yes"):
        return True
    if isinstance(v, str) and v.lower() in ("false", "0", "no"):
        return False
    raise ApiError(400, f"{name} must be true or false")


async def _json_body(request: Request) -> dict:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        import json

        body = json.loads(raw)
    except ValueError:
        raise ApiError(400, "request body is not valid JSON") from None
    if not isinstance(body, dict):
        raise ApiError(400, "request body must be a JSON object")
    return body


# --------------------------------------------------------------------------------------------
# batch / run / source views
# --------------------------------------------------------------------------------------------

_LIST_PROJECTION = {"credit_report": 0, "validation.checks.data": 0, "diff.changed_grades_sample": 0,
                    "diff.changed_sgpas_sample": 0, "diff.changed_credits_sample": 0, "warnings": 0,
                    "promotion": 0, "diff_at_approve": 0}


def _failed_checks(b: dict) -> list[str]:
    return [c.get("name") for c in (b.get("validation") or {}).get("checks") or []
            if not c.get("ok") and c.get("severity") == "error"]


def batch_summary(b: dict) -> dict:
    counts = b.get("counts") or {}
    diff = b.get("diff") or {}
    return {
        "batch_id": b["_id"], "college": b.get("college"), "status": b.get("status"), "kind": b.get("kind"),
        "title": b.get("title"), "semesters": list(b.get("semesters") or []), "years": list(b.get("years") or []),
        "students": counts.get("students") or 0, "student_semesters": counts.get("student_semesters") or 0,
        "valid": bool(b.get("validation_ok", (b.get("validation") or {}).get("ok", False))),
        "failed_checks": _failed_checks(b),
        "diff": {k: int(diff.get(k) or 0) for k in DIFF_KEYS},
        "published_at": (b.get("source") or {}).get("published_at"),
        "created_at": b.get("created_at"), "promoted_at": b.get("promoted_at"),
        "exam_session": b.get("exam_session"), "branches": list(b.get("branches") or []),
    }


def batch_detail(store: Store, b: dict) -> dict:
    out = batch_summary(b)
    v = b.get("validation") or {}
    cr = b.get("credit_report") or {}
    groups = cr.get("groups") or []
    weak = sorted({w for g in groups if isinstance(g, dict) for w in (g.get("weak_subjects") or [])})
    live_diff: Optional[dict] = None
    live_err: Optional[str] = None
    if b.get("status") in ("staged", "approved"):
        try:  # read-only, against the CURRENT production state
            check = store.approval_check(b)
            live_diff = {**check["diff"], "blocking_reasons": list(check.get("blocking") or []),
                         "newer_promoted": check.get("newer_promoted") or []}
        except Exception as e:  # noqa: BLE001 — production unreachable must not break the page
            logger.warning("approval_check(%s) failed: %s", b["_id"], e)
            live_err = f"could not compare with production: {type(e).__name__}: {e}"
    src = b.get("source") or {}
    promotion = dict(b.get("promotion") or {})
    out.update({
        "validation": {"ok": bool(v.get("ok", b.get("validation_ok", False))),
                       "checks": [{"name": c.get("name"), "ok": bool(c.get("ok")), "severity": c.get("severity"),
                                   "detail": c.get("detail") or ""} for c in v.get("checks") or []]},
        "credits": {"groups": groups, "unresolved": cr.get("unresolved") or [], "weak_subjects": weak},
        "live_diff": live_diff, "live_diff_error": live_err,
        "stored_diff": {k: v for k, v in (b.get("diff") or {}).items()},
        "warnings": list(b.get("warnings") or []),
        "source": {"title": src.get("title"), "url": src.get("url"), "published_at": src.get("published_at"),
                   "kind": src.get("kind"), "meta": src.get("meta") or {}},
        "file_path": b.get("file_path"), "file_sha256": b.get("file_sha256"),
        "counts": b.get("counts") or {}, "staged_rows": b.get("staged_rows"),
        "status_history": b.get("status_history") or [], "reason": b.get("reason"),
        "promotion": promotion or None,
    })
    return out


def staged_row_view(r: dict) -> dict:
    extra = r.get("extra") or {}
    diff = r.get("diff") or {}
    return {
        "roll_no": r.get("roll_no"), "name": r.get("name"), "branch_code": r.get("branch_code"),
        "year_of_study": r.get("year_of_study"), "semester": r.get("semester"), "sgpa": r.get("sgpa"),
        "credits_registered": r.get("credits_registered"), "credits_secured": r.get("credits_secured"),
        "is_lateral": bool(r.get("is_lateral")), "partial": bool(extra.get("partial") or diff.get("partial")),
        "subjects": [{"subject_code": s.get("subject_code"), "grade": s.get("grade"), "marks": s.get("marks"),
                      "credits": s.get("credits"), "credits_source": s.get("credits_source")}
                     for s in r.get("subjects") or []],
        "diff": diff,
    }


def run_view(r: dict) -> dict:
    return {"run_id": r["_id"], "college": r.get("college"), "kind": r.get("kind"), "status": r.get("status"),
            "started_at": r.get("started_at"), "finished_at": r.get("finished_at"),
            "duration_s": r.get("duration_s"), "summary": r.get("summary") or {}}


def source_view(d: dict, college: str) -> dict:
    meta = d.get("meta") or {}
    return {"source_id": d.get("source_id"), "college": d.get("college") or college, "title": d.get("title"),
            "kind": d.get("kind"), "semester": d.get("semester"), "status": d.get("status"),
            "attempts": d.get("attempts") or 0, "last_error": d.get("error") or d.get("reason"),
            "published_at": d.get("published_at"), "updated_at": d.get("updated_at"),
            "batch_id": d.get("batch_id"), "url": d.get("url"), "filename": meta.get("filename")}


# --------------------------------------------------------------------------------------------
# DTU: results page → todo list
# --------------------------------------------------------------------------------------------

# B.Tech result files on exam.dtu.ac.in: <session>_[RE_|REV_]BTECH_<sem/branch/...>_<notification>.pdf
# (O25 = odd sem 2025, E26 = even sem 2026, SUM26 = summer 2026, S24 …). Consolidated (E26_CON_BTECH…),
# notices (Result_Notice_BTECH…) and other programmes don't match.
_BTECH_FILE_RE = re.compile(r"^(?P<session>(?:SUM|O|E|S)\d{2})_(?:(?P<kind>REV|RE)_)?BTECH_(?P<rest>.+)\.pdf$", re.I)
_FOLDER_RE = re.compile(r"result_(\d{4})/", re.I)
_ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8}
RESULTS_PAGE_GLOB = "result_page_*.htm*"


def _dtu_branches() -> set[str]:
    from .colleges.dtu_classify import BTECH_BRANCHES

    return set(BTECH_BRANCHES)


class _ResultsPageParser(html.parser.HTMLParser):
    """Collects <a href> links with the row's session cell and the text label in front of them.
    Commented-out links (<!-- … -->, e.g. withdrawn results) are never seen by the parser."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[dict] = []
        self._row_label = ""
        self._cell = 0
        self._first_cell: list[str] = []
        self._line: list[str] = []
        self._href: Optional[str] = None
        self._a_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "tr":
            self._row_label, self._cell, self._first_cell, self._line = "", 0, [], []
        elif tag == "td":
            self._cell += 1
            self._line = []
        elif tag == "br":
            self._line = []
        elif tag == "a":
            self._href = (dict(attrs).get("href") or "").strip()
            self._a_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._cell == 1:
            self._row_label = " ".join(" ".join(self._first_cell).split())
        elif tag == "a" and self._href is not None:
            self.links.append({"href": self._href, "text": " ".join(" ".join(self._a_text).split()),
                               "label": " ".join(" ".join(self._line).split()), "row": self._row_label})
            self._href = None

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._a_text.append(data)
            return
        if self._cell == 1:
            self._first_cell.append(data)
        self._line.append(data)


def parse_results_page(html_text: str, *, base_url: Optional[str] = None, all_sessions: bool = False) -> list[dict]:
    """
    B.Tech result PDFs listed on a saved DTU result.htm, in page order, de-duplicated by file name:
    [{filename, url, session, kind, semester, branch, group, batches}]. By default only the newest
    result folder (result_<year>/ = the current academic year: e.g. O25, E26, SUM26) is listed;
    all_sessions=True lists the older folders too.
    """
    from .colleges.dtu import RESULTS_URL

    base = base_url or RESULTS_URL
    p = _ResultsPageParser()
    p.feed(html_text)
    p.close()
    branches = _dtu_branches()
    found: list[dict] = []
    seen: set[str] = set()
    for link in p.links:
        href = link["href"]
        name = unquote(href.split("?")[0].rstrip("/").rsplit("/", 1)[-1]).strip()
        m = _BTECH_FILE_RE.match(name)
        if not m or name.lower() in seen:
            continue
        seen.add(name.lower())
        session = m.group("session").upper()
        tag = (m.group("kind") or "").upper()
        kind = {"RE": "reappear", "REV": "revised"}.get(tag) or ("supplementary" if session.startswith("SUM")
                                                                  else "regular")
        tokens = [t for t in m.group("rest").upper().split("_") if t]
        if len(tokens) > 1 and tokens[-1].isdigit() and len(tokens[-1]) >= 3:
            tokens = tokens[:-1]  # notification number
        semester = branch = batches = None
        for t in tokens:
            if semester is None and t in _ROMAN:
                semester = _ROMAN[t]
            elif semester is None and t.isdigit() and len(t) == 1 and 1 <= int(t) <= 8:
                semester = int(t)
            elif branch is None and t in branches:
                branch = t
            elif batches is None and re.fullmatch(r"\d{4}", t):
                batches = [f"20{t[:2]}", f"20{t[2:]}"]  # SUM26_BTECH_2122_… = 2K21/2K22 batches
        label = link["label"].rstrip(" :").strip() or link["text"]
        row_label = link["row"] if re.search(r"[A-Za-z0-9]", link["row"]) else ""  # "------" rows
        group = " — ".join(x for x in (row_label, label) if x) or session
        folder = _FOLDER_RE.search(href)
        found.append({"filename": name, "url": urljoin(base, href), "session": session, "kind": kind,
                      "semester": semester, "branch": branch, "group": group, "batches": batches,
                      "_folder": int(folder.group(1)) if folder else None})
    if found and not all_sessions:
        newest = max((f["_folder"] for f in found if f["_folder"] is not None), default=None)
        if newest is not None:
            found = [f for f in found if f["_folder"] == newest]
    for f in found:
        f.pop("_folder", None)
    return found


def results_page_dir() -> Path:
    return config.RAW_DIR / "dtu"


def latest_results_page() -> Optional[Path]:
    pages = [p for p in results_page_dir().glob(RESULTS_PAGE_GLOB) if p.is_file()]
    return max(pages, key=lambda p: (p.stat().st_mtime, p.name)) if pages else None


def known_dtu_filenames(sdb: Any) -> set[str]:
    """Lower-cased file names the pipeline already has: recorded sources (and every name their sha
    was seen under), plus anything in the inbox — pending, processed/ or ignored/."""
    from .colleges import dtu_inbox

    names: set[str] = set()
    shas: set[str] = set()
    for d in sdb.pipeline_sources.find({"college": "dtu"}, {"source_id": 1, "meta.filename": 1,
                                                            "meta.duplicates": 1, "meta.original_path": 1}):
        shas.add(d.get("source_id"))
        meta = d.get("meta") or {}
        for n in [meta.get("filename"), meta.get("original_path"), *(meta.get("duplicates") or [])]:
            if n:
                names.add(Path(str(n)).name.lower())
    for sha, e in dtu_inbox.load_index().items():
        if sha in shas:
            names.update(str(n).lower() for n in (e.get("names") or []))
    inbox = Path(config.DTU_INBOX_DIR)
    if inbox.exists():
        names.update(p.name.lower() for p in inbox.rglob("*") if p.is_file())
    return names


def dtu_todo(sdb: Any, *, all_sessions: bool = False) -> dict:
    page = latest_results_page()
    if page is None:
        return {"page_saved_at": None, "page_file": None, "items": [], "listed": 0, "ingested": 0}
    listed = parse_results_page(page.read_text(encoding="utf-8", errors="replace"), all_sessions=all_sessions)
    known = known_dtu_filenames(sdb)
    items = [i for i in listed if i["filename"].lower() not in known]
    saved = datetime.fromtimestamp(page.stat().st_mtime, tz=timezone.utc)
    return {"page_saved_at": saved, "page_file": page.name, "items": items, "listed": len(listed),
            "ingested": len(listed) - len(items)}


# --------------------------------------------------------------------------------------------
# uploads
# --------------------------------------------------------------------------------------------

_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._()\[\]+\- ]")


def safe_upload_name(raw: Optional[str]) -> str:
    """A plain file name for the inbox. Path components / traversal are rejected, odd characters
    replaced; only .pdf and .zip are accepted."""
    name = (raw or "").strip()
    if not name:
        raise ApiError(400, "a file has no name")
    if "/" in name or "\\" in name or "\x00" in name or name in (".", "..") or name.startswith(".."):
        raise ApiError(400, f"invalid file name {raw!r} (no paths allowed)")
    name = _UNSAFE_CHARS.sub("_", name).lstrip(". ")
    stem, dot, suffix = name.rpartition(".")
    if not dot or f".{suffix.lower()}" not in UPLOAD_SUFFIXES or not stem.strip("._ "):
        raise ApiError(400, f"{raw!r}: only .pdf and .zip files are accepted")
    return f"{stem[:150]}.{suffix.lower()}"


async def _spool(upload: UploadFile, folder: Path, limit: int) -> tuple[Path, str, int]:
    """Copy an upload into a hidden temp file in `folder` (the inbox ignores dot-files), enforcing
    `limit`. Returns (temp path, sha256, size)."""
    import hashlib

    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".upload-", suffix=".part")
    h, size = hashlib.sha256(), 0
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = await upload.read(_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise ApiError(413, f"{upload.filename}: larger than {limit // (1024 * 1024)} MB")
                h.update(chunk)
                out.write(chunk)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Path(tmp), h.hexdigest(), size


def _place(tmp: Path, folder: Path, name: str, sha: str) -> str:
    """Atomically move a spooled upload to folder/name; an identical file there is kept, a different
    one makes the new file name-<sha8>.ext. Returns the final file name."""
    from .colleges.dtu_inbox import sha256_file

    dest = folder / name
    if dest.exists():
        if dest.is_file() and sha256_file(dest) == sha:
            tmp.unlink(missing_ok=True)
            return name
        stem, _, suffix = name.rpartition(".")
        dest = folder / f"{stem}-{sha[:8]}.{suffix}"
    os.replace(tmp, dest)
    return dest.name


# --------------------------------------------------------------------------------------------
# jobs
# --------------------------------------------------------------------------------------------


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class JobRefused(Exception):
    """A job ended because the pipeline refused the operation; `result` says why (structured)."""

    def __init__(self, message: str, result: dict) -> None:
        super().__init__(message)
        self.result = result


LOCKED_MESSAGE = ("Another pipeline run holds the lock ({detail}) — probably the scheduled 30-minute "
                  "`watch` or a CLI command. Nothing was done; try again when it has finished.")


@dataclass
class Job:
    id: str
    type: str
    params: dict
    status: str = "queued"
    created_at: datetime = field(default_factory=utcnow)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    result: Any = None
    error: Optional[str] = None
    progress: Optional[dict] = None
    log: list[str] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add_log(self, line: str) -> None:
        with self._lock:
            if len(self.log) < JOB_LOG_MAX_LINES:
                self.log.append(line)
            elif len(self.log) == JOB_LOG_MAX_LINES:
                self.log.append("… log truncated")

    def say(self, msg: str) -> None:
        """A job-level line (what the CLI would print)."""
        self.add_log(f"{datetime.now():%H:%M:%S} {msg}")
        logger.info("job %s: %s", self.id, msg)

    def set_progress(self, done: int, total: Optional[int]) -> None:
        self.progress = {"done": int(done), "total": None if total is None else int(total)}

    def public(self) -> dict:
        return {"id": self.id, "type": self.type, "params": self.params, "status": self.status,
                "created_at": self.created_at, "started_at": self.started_at, "finished_at": self.finished_at,
                "result": self.result, "error": self.error, "progress": self.progress, "log_lines": len(self.log)}

    def with_log(self, since: int) -> dict:
        with self._lock:
            lines = self.log[since:]
        return {**self.public(), "log": lines, "log_next": since + len(lines)}

    def persisted(self) -> dict:
        with self._lock:
            tail = self.log[-JOB_LOG_PERSIST_LINES:]
            n = len(self.log)
        doc = {k: v for k, v in self.public().items() if k != "id"}
        doc.update(_id=self.id, result=jsonable(self.result), log_tail=tail, log_offset=n - len(tail))
        return doc


class _JobLogHandler(logging.Handler):
    """Copies log records of the job's worker thread into the job; derives watch/backfill progress
    from runner's per-item log lines."""

    def __init__(self, job: Job, thread_id: int) -> None:
        super().__init__(logging.INFO)
        self.job, self.thread_id = job, thread_id
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))
        self._done = 0
        self._total: Optional[int] = None

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self.thread_id or record.name == __name__:
            return
        try:
            self.job.add_log(self.format(record))
            if record.name == "resultpipe.runner" and self.job.type in ("watch", "backfill"):
                self._progress(record)
        except Exception:  # noqa: BLE001 — logging must never break the job
            self.handleError(record)

    # Coupled to the messages in runner._watch_college / runner.backfill / runner._process_items.
    def _progress(self, record: logging.LogRecord) -> None:
        msg, args = record.msg, record.args if isinstance(record.args, tuple) else ()
        if msg == "%s: %d new item(s)%s" and len(args) == 3:
            m = re.search(r"processing (\d+)", str(args[2]))
            self._total = (self._total or 0) + (int(m.group(1)) if m else int(args[1]))
        elif isinstance(msg, str) and msg.startswith("backfill %s: %d listed") and len(args) == 4:
            self._total = (self._total or 0) + int(args[3])
        elif msg == "%s %s → %s %s":
            self._done += 1
        else:
            return
        self.job.set_progress(self._done, self._total)


class _ThreadStdout(io.TextIOBase):
    """sys.stdout replacement while a job runs: lines printed by the job's thread also go to its log."""

    def __init__(self, orig: Any, job: Job, thread_id: int) -> None:
        self.orig, self.job, self.thread_id = orig, job, thread_id
        self._buf = ""

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        if threading.get_ident() == self.thread_id:
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                if line.strip():
                    self.job.add_log(line)
        return self.orig.write(s)

    def flush(self) -> None:
        self.orig.flush()


class JobManager:
    """Runs jobs one at a time on a worker thread; queued jobs wait. Keeps the last N in memory and
    persists a summary of each to `pipeline_jobs` (local staging MongoDB)."""

    def __init__(self, ops: dict[str, Callable[[Job], Any]], jobs_db: Callable[[], Any], *,
                 keep: int = JOBS_IN_MEMORY) -> None:
        self.ops = ops
        self._jobs_db_factory = jobs_db
        self._jobs_db: Any = None
        self.keep = keep
        self.jobs: "OrderedDict[str, Job]" = OrderedDict()
        self.queue: "queue.Queue[Optional[Job]]" = queue.Queue()
        self.current: Optional[Job] = None
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    # ---- persistence ---------------------------------------------------------------------------

    def _coll(self) -> Any:
        if self._jobs_db is None:
            self._jobs_db = self._jobs_db_factory()
        return self._jobs_db.pipeline_jobs

    def _persist(self, job: Job) -> None:
        try:
            self._coll().replace_one({"_id": job.id}, job.persisted(), upsert=True)
        except Exception as e:  # noqa: BLE001 — history is best-effort
            logger.warning("could not persist job %s: %s", job.id, e)

    def mark_interrupted(self) -> int:
        """Jobs a previous server process left queued/running can never finish: mark them failed."""
        try:
            r = self._coll().update_many({"status": {"$in": ["queued", "running"]}}, {"$set": {
                "status": "failed", "finished_at": utcnow(),
                "error": "interrupted: the pipeline server stopped before this job finished"}})
            return r.modified_count
        except Exception as e:  # noqa: BLE001
            logger.warning("could not check for interrupted jobs: %s", e)
            return 0

    # ---- API -----------------------------------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._worker, name="resultpipe-jobs", daemon=True)
                self._thread.start()

    def stop(self) -> None:
        self.queue.put(None)

    def submit(self, type_: str, params: dict) -> Job:
        if type_ not in self.ops:
            raise ValueError(f"unknown job type {type_!r}")
        job = Job(id=f"job-{utcnow():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}", type=type_, params=params)
        with self._lock:
            self.jobs[job.id] = job
            self._trim()
        self._persist(job)
        self.queue.put(job)
        self.start()
        return job

    def _trim(self) -> None:
        while len(self.jobs) > self.keep:
            victim = next((j for j in self.jobs.values() if j.status in ("done", "failed")), None)
            if victim is None:
                break
            del self.jobs[victim.id]

    def get(self, job_id: str) -> Optional[Job]:
        return self.jobs.get(job_id)

    def get_persisted(self, job_id: str) -> Optional[dict]:
        try:
            return self._coll().find_one({"_id": job_id})
        except Exception:  # noqa: BLE001
            return None

    def list(self, limit: int) -> list[dict]:
        with self._lock:
            mem = [j.public() for j in reversed(self.jobs.values())]
        out = mem[:limit]
        if len(out) < limit:
            try:
                ids = {j["id"] for j in mem}
                for d in self._coll().find({"_id": {"$nin": list(ids)}}, {"log_tail": 0}).sort(
                        "created_at", -1).limit(limit - len(out)):
                    d["id"] = d.pop("_id")
                    d.pop("log_offset", None)
                    out.append(d)
            except Exception as e:  # noqa: BLE001
                logger.warning("could not read job history: %s", e)
        return out

    @property
    def busy(self) -> bool:
        return self.current is not None

    # ---- worker --------------------------------------------------------------------------------

    def _worker(self) -> None:
        while True:
            job = self.queue.get()
            if job is None:
                return
            try:
                self._run(job)
            except Exception:  # noqa: BLE001 — the worker must survive anything
                logger.exception("job worker crashed on %s", job.id)

    def _run(self, job: Job) -> None:
        tid = threading.get_ident()
        handler = _JobLogHandler(job, tid)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        if root.level > logging.INFO or root.level == logging.NOTSET:
            root.setLevel(logging.INFO)
        orig_stdout = sys.stdout
        tee = _ThreadStdout(orig_stdout, job, tid)
        sys.stdout = tee
        self.current = job
        job.status, job.started_at = "running", utcnow()
        self._persist(job)
        job.say(f"started {job.type} {jsonable(job.params)}")
        try:
            job.result = jsonable(self.ops[job.type](job))
            job.status = "done"
            job.say("done")
        except JobRefused as e:
            job.status, job.error, job.result = "failed", str(e), jsonable(e.result)
            job.say(f"refused: {e}")
        except runner.RunLocked as e:
            job.status, job.error = "failed", LOCKED_MESSAGE.format(detail=e)
            job.say(job.error)
        except Exception as e:  # noqa: BLE001
            job.status, job.error = "failed", f"{type(e).__name__}: {e}"
            for line in traceback.format_exc().rstrip().splitlines():
                job.add_log(line)
            job.say(f"failed: {job.error}")
        finally:
            job.finished_at = utcnow()
            root.removeHandler(handler)
            root.setLevel(old_level)
            if sys.stdout is tee:
                sys.stdout = orig_stdout
            self.current = None
            self._persist(job)
            with self._lock:
                self._trim()


# --------------------------------------------------------------------------------------------
# job operations
# --------------------------------------------------------------------------------------------


def _refusal(e: StoreError, store: Store, batch_id: str, **extra: Any) -> JobRefused:
    if isinstance(e, ApprovalOrderError):
        check = e.check or {}
        result = {"refused": True, "reason_type": "order", "blocking_reasons": list(check.get("blocking") or []),
                  "batch_id": batch_id,
                  "pass_to_fail_grades": (check.get("diff") or {}).get("pass_to_fail_grades", 0),
                  "newer_promoted": check.get("newer_promoted") or []}
    elif isinstance(e, ValidationFailedError):
        try:
            b = store.get_batch(batch_id)
            reasons = [f"{c.get('name')}: {c.get('detail')}" if c.get("detail") else str(c.get("name"))
                       for c in (b.get("validation") or {}).get("checks") or []
                       if not c.get("ok") and c.get("severity") == "error"]
        except KeyError:
            reasons = []
        result = {"refused": True, "reason_type": "validation", "blocking_reasons": reasons or [str(e)],
                  "batch_id": batch_id}
    else:
        result = {"refused": True, "reason_type": "state", "blocking_reasons": [str(e)], "batch_id": batch_id}
    result.update(extra)
    return JobRefused(str(e), result)


class Operations:
    """The job bodies. `store_for(college)` gives the Store (tests inject an in-memory one)."""

    def __init__(self, store_for: Callable[[str], Store], db_factory: Optional[Callable[[str], Any]] = None) -> None:
        self.store_for = store_for
        self.db_factory = db_factory

    def as_dict(self) -> dict[str, Callable[[Job], Any]]:
        return {"approve": self.approve, "approve-all": self.approve_all, "restage": self.restage,
                "watch": self.watch, "backfill": self.backfill}

    def approve(self, job: Job) -> dict:
        p = job.params
        store = self.store_for(p["college"])
        with runner.run_lock():
            try:
                summary = store.approve(p["batch_id"], allow_failed_validation=bool(p.get("force")),
                                        allow_regression=bool(p.get("allow_regression")),
                                        older_raise_only=bool(p.get("older_raise_only")))
            except (ValidationFailedError, ApprovalOrderError, BatchStateError) as e:
                raise _refusal(e, store, p["batch_id"]) from e
        job.say(f"promoted {p['batch_id']}: sgpas {summary.get('sgpas')}, scores {summary.get('scores')}, "
                f"new students {summary.get('new_students')}")
        return {"batch_id": p["batch_id"], "promotion": summary}

    def approve_all(self, job: Job) -> dict:
        college = job.params["college"]
        store = self.store_for(college)
        with runner.run_lock():
            plan = cli.approval_plan(store)
            failed = store.sdb.pipeline_batches.count_documents({"college": college, "status": "staged",
                                                                 "validation.ok": False})
            job.say(f"{college}: {len(plan)} validated batch(es) to promote, oldest first"
                    + (f" ({failed} failed validation and are not included)" if failed else ""))
            job.set_progress(0, len(plan))
            done: list[str] = []
            for b in plan:
                try:
                    summary = store.approve(b["_id"], older_raise_only=bool(job.params.get("older_raise_only")))
                except (ValidationFailedError, ApprovalOrderError, BatchStateError) as e:
                    raise _refusal(e, store, b["_id"], promoted=done, remaining=len(plan) - len(done),
                                   title=b.get("title")) from e
                done.append(b["_id"])
                job.set_progress(len(done), len(plan))
                job.say(f"[{len(done)}/{len(plan)}] {b['_id']} promoted (sgpas {summary.get('sgpas')}, "
                        f"scores {summary.get('scores')}, new students {summary.get('new_students')})")
        return {"college": college, "promoted": done, "count": len(done), "failed_validation": failed}

    def restage(self, job: Job) -> dict:
        p = job.params
        college = p["college"]
        store = self.store_for(college)
        with runner.run_lock():
            query: dict[str, Any] = {"college": college, "status": "staged"}
            if p.get("batch_ids"):
                query["_id"] = {"$in": list(p["batch_ids"])}
            if p.get("failed_only"):
                query["validation.ok"] = False
            ids = [b["_id"] for b in store.sdb.pipeline_batches.find(query, {"_id": 1}).sort("created_at", 1)]
            job.say(f"{college}: {len(ids)} batch(es) to re-stage")
            job.set_progress(0, len(ids))
            rows: list[dict] = []
            for i, bid in enumerate(ids, 1):
                res = runner.restage(college, [bid], failed_only=bool(p.get("failed_only")), store=store)
                rows += res
                job.set_progress(i, len(ids))
                for r in res:
                    job.say(f"[{i}/{len(ids)}] {r.get('batch_id')}: valid {r.get('before_ok')} → {r.get('after_ok')}"
                            + (f" — {r['error']}" if r.get("error") else ""))
        return {"college": college, "batches": rows, "errors": sum(1 for r in rows if r.get("error"))}

    def watch(self, job: Job) -> dict:
        p = job.params
        colleges = [p["college"]] if p.get("college") else None
        summary = runner.run_once(colleges, dry_run=bool(p.get("dry_run")), db_factory=self.db_factory)
        if summary.get("status") == "locked":
            raise runner.RunLocked(summary.get("error") or "pipeline.lock")
        for college, s in (summary.get("colleges") or {}).items():
            job.say(f"{college}: {s.get('discovered', 0)} new item(s), staged {len(s.get('staged') or [])}, "
                    f"skipped {s.get('skipped', 0)}, failed {s.get('failed', 0)}"
                    + (f" — {s['error']}" if s.get("error") else ""))
        return summary

    def backfill(self, job: Job) -> dict:
        p = job.params
        items = cli.backfill_items(p["college"], since=p.get("since"), until=p.get("until"),
                                   archive=bool(p.get("archive")))
        job.say(f"{p['college']}: {len(items)} item(s) listed")
        summary = runner.backfill(p["college"], items, dry_run=bool(p.get("dry_run")), max_items=p.get("max_items"),
                                  db_factory=self.db_factory)
        job.say(f"staged {len(summary.get('staged') or [])}, skipped {summary.get('skipped', 0)}, "
                f"failed {summary.get('failed', 0)}, already seen {summary.get('already_seen', 0)}")
        return summary


# --------------------------------------------------------------------------------------------
# middleware
# --------------------------------------------------------------------------------------------


class PrivateNetworkAccess:
    """Adds `Access-Control-Allow-Private-Network: true` to CORS preflight responses (Chrome asks
    before a public https page may call a loopback server)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("method") != "OPTIONS" or \
                "access-control-request-method" not in Headers(scope=scope):
            await self.app(scope, receive, send)
            return

        async def send_with_pna(message: dict) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Access-Control-Allow-Private-Network"] = "true"
            await send(message)

        await self.app(scope, receive, send_with_pna)


def allowed_origins() -> list[str]:
    raw = os.getenv("PIPELINE_ADMIN_ORIGINS") or DEFAULT_ORIGINS
    return [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]


# --------------------------------------------------------------------------------------------
# app
# --------------------------------------------------------------------------------------------


def _default_jobs_db() -> Any:
    from . import localdb

    return localdb.staging_db("dtu").client["resultpipe_admin"]


DTU_AUTOWATCH_INTERVAL_S = 60
DTU_AUTOWATCH_QUIET_S = 90


def dtu_inbox_ready(inbox: Path, now: Optional[float] = None, quiet_s: float = DTU_AUTOWATCH_QUIET_S) -> bool:
    """
    True when the DTU inbox root has PDF/ZIP files waiting and nothing has been written for
    `quiet_s` seconds (a browser download burst has finished). processed/ and ignored/ and hidden
    temp files (.upload-*.part, .crdownload) don't count.
    """
    import time as _time

    now = _time.time() if now is None else now
    newest, waiting = 0.0, False
    if not inbox.exists():
        return False
    for f in inbox.iterdir():
        if not f.is_file() or f.name.startswith("."):
            continue
        newest = max(newest, f.stat().st_mtime)
        if f.suffix.lower() in (".pdf", ".zip"):
            waiting = True
    return waiting and now - newest >= quiet_s


class DtuInboxWatcher:
    """
    Stages DTU drops automatically: once a minute, when new files sit in the inbox and the
    download burst is over, queue one `watch` job for DTU (staging only — never approves).
    Disable with PIPELINE_DTU_AUTOWATCH=off.
    """

    def __init__(self, jobs: "JobManager", inbox: Path, interval_s: float = DTU_AUTOWATCH_INTERVAL_S) -> None:
        self.jobs, self.inbox, self.interval_s = jobs, inbox, interval_s
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _watch_pending(self) -> bool:
        return any(j.type == "watch" and j.params.get("college") in ("dtu", None) and j.status in ("queued", "running")
                   for j in list(self.jobs.jobs.values()))

    def tick(self) -> Optional["Job"]:
        if dtu_inbox_ready(self.inbox) and not self._watch_pending():
            logger.info("DTU inbox has new files — queueing a watch (auto)")
            return self.jobs.submit("watch", {"college": "dtu", "dry_run": False, "auto": True})
        return None

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 — never kill the server over this
                logger.warning("DTU auto-watch check failed: %s", e)

    def start(self) -> None:
        if os.getenv("PIPELINE_DTU_AUTOWATCH", "on").lower() in ("off", "0", "false", "no"):
            logger.info("DTU auto-watch disabled (PIPELINE_DTU_AUTOWATCH=off)")
            return
        self._thread = threading.Thread(target=self._run, name="resultpipe-dtu-autowatch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


class WatchScheduler:
    """
    Periodic portal polling inside the server (replaces launchd/cron when the pipeline runs in a
    container): every PIPELINE_WATCH_EVERY_MIN minutes, queue one `watch` job for all colleges
    unless a watch is already queued or running. Staging only — never approves. 0/unset = off.
    """

    def __init__(self, jobs: "JobManager", every_min: float) -> None:
        self.jobs, self.interval_s = jobs, max(1.0, float(every_min)) * 60
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _watch_pending(self) -> bool:
        return any(j.type == "watch" and j.status in ("queued", "running") for j in list(self.jobs.jobs.values()))

    def tick(self) -> Optional["Job"]:
        if self._watch_pending():
            return None
        logger.info("scheduled watch (every %d min)", self.interval_s // 60)
        return self.jobs.submit("watch", {"college": None, "dry_run": False, "auto": True})

    def _run(self) -> None:
        # first pass shortly after start, then every interval
        if self._stop.wait(30):
            return
        while True:
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 — never kill the server over this
                logger.warning("scheduled watch failed to queue: %s", e)
            if self._stop.wait(self.interval_s):
                return

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="resultpipe-watch-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


def watch_every_min() -> float:
    try:
        return max(0.0, float(os.getenv("PIPELINE_WATCH_EVERY_MIN", "0") or 0))
    except ValueError:
        return 0.0


def env_allowed_hosts() -> list[str]:
    """Loopback names plus PIPELINE_ALLOWED_HOSTS (comma-separated), for a reverse-proxied domain."""
    extra = [h.strip() for h in os.getenv("PIPELINE_ALLOWED_HOSTS", "").split(",") if h.strip()]
    return ["127.0.0.1", "localhost", "::1", "[::1]", *extra]


def create_app(*, token: str, store_factory: Optional[Callable[[str], Store]] = None,
               db_factory: Optional[Callable[[str], Any]] = None, jobs_db: Any = None,
               origins: Optional[list[str]] = None,
               allowed_hosts: Optional[list[str]] = None, autowatch_dtu: bool = False,
               watch_every_min: float = 0) -> FastAPI:
    """
    The Pipeline API app. `store_factory(college)` defaults to Store(college) (production DB +
    local staging); `db_factory` is passed to runner.run_once/backfill (tests); `jobs_db` is the
    database for pipeline_jobs (default: resultpipe_admin on the local staging MongoDB).
    """
    if not token or len(token) < 16:
        raise ValueError("admin token must be at least 16 characters")
    token_bytes = token.encode()
    stores: dict[str, Store] = {}
    stores_lock = threading.Lock()

    def store_for(college: str) -> Store:
        with stores_lock:
            if college not in stores:
                stores[college] = store_factory(college) if store_factory else Store(college)
            return stores[college]

    ops = Operations(store_for, db_factory)
    jobs = JobManager(ops.as_dict(), (lambda: jobs_db) if jobs_db is not None else _default_jobs_db)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        n = await run_in_threadpool(jobs.mark_interrupted)
        if n:
            logger.warning("%d job(s) from a previous server run were marked failed (interrupted)", n)
        jobs.start()
        autowatch = DtuInboxWatcher(jobs, config.DTU_INBOX_DIR) if autowatch_dtu else None
        if autowatch:
            autowatch.start()
        scheduler = WatchScheduler(jobs, watch_every_min) if watch_every_min > 0 else None
        if scheduler:
            scheduler.start()
        yield
        if scheduler:
            scheduler.stop()
        if autowatch:
            autowatch.stop()
        jobs.stop()

    app = FastAPI(title="ResultHub Pipeline API", version=__version__, docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.state.jobs = jobs
    app.state.store_for = store_for

    # ---- errors → envelope -----------------------------------------------------------------

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        msg = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        resp = envelope(None, msg, exc.status_code)
        if exc.status_code == 401:
            resp.headers["WWW-Authenticate"] = "Bearer"
        return resp

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        errs = "; ".join(f"{'.'.join(str(x) for x in e.get('loc', []))}: {e.get('msg')}" for e in exc.errors())
        return envelope(None, f"invalid request: {errs}", 400)

    @app.exception_handler(Exception)
    async def _server_error(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled error on %s %s", request.method, request.url.path)
        return envelope(None, f"internal error: {type(exc).__name__}: {exc}", 500)

    # ---- auth ------------------------------------------------------------------------------

    def require_token(request: Request) -> None:
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), token_bytes):
            raise ApiError(401, "Unauthorized")

    auth = [Depends(require_token)]

    # ---- health ----------------------------------------------------------------------------

    @app.get("/api/health")
    def health() -> JSONResponse:
        from . import localdb

        cur = jobs.current
        return envelope({"ok": True, "version": __version__, "staging_uri": localdb.safe_staging_uri(),
                         "colleges": list(config.COLLEGES), "busy": cur is not None,
                         "current_job": cur.id if cur else None, "queued": jobs.queue.qsize()})

    # ---- batches ---------------------------------------------------------------------------

    def find_batch(batch_id: str) -> tuple[Store, dict]:
        cands = [c for c in config.COLLEGES if batch_id.startswith(c + "-")] or list(config.COLLEGES)
        for c in cands:
            try:
                b = store_for(c).get_batch(batch_id)
            except KeyError as e:
                if "ambiguous" in str(e):
                    raise ApiError(400, str(e).strip("'\"")) from None
                continue
            return store_for(b.get("college") or c), b
        raise ApiError(404, f"no batch {batch_id!r}")

    @app.get("/api/batches", dependencies=auth)
    def list_batches(college: Optional[str] = None, status: Optional[str] = None, valid: Optional[str] = None,
                     q: Optional[str] = None) -> JSONResponse:
        college = _college(college)
        if status and status not in ("staged", "approved", "promoted", "rejected"):
            raise ApiError(400, "status must be staged, approved, promoted or rejected")
        out: list[dict] = []
        for c in [college] if college else config.COLLEGES:
            query: dict[str, Any] = {"college": c}
            if status:
                query["status"] = status
            if valid not in (None, ""):
                query["validation_ok"] = _bool(valid, "valid")
            if q:
                rx = {"$regex": re.escape(q.strip()), "$options": "i"}
                query["$or"] = [{"_id": rx}, {"title": rx}, {"source.meta.filename": rx}]
            out += [batch_summary(b) for b in store_for(c).sdb.pipeline_batches.find(query, _LIST_PROJECTION)]
        out.sort(key=lambda b: iso(b["created_at"]) or "", reverse=True)
        return envelope(out)

    @app.get("/api/batches/{batch_id}", dependencies=auth)
    def get_batch(batch_id: str) -> JSONResponse:
        store, b = find_batch(batch_id)
        return envelope(batch_detail(store, b))

    @app.get("/api/batches/{batch_id}/rows", dependencies=auth)
    def batch_rows(batch_id: str, limit: Optional[str] = None, offset: Optional[str] = None, q: Optional[str] = None) -> JSONResponse:
        store, b = find_batch(batch_id)
        limit, offset = _clamp(limit, 50, 1, 500), _clamp(offset, 0, 0, 10_000_000)
        query: dict[str, Any] = {"batch_id": b["_id"]}
        if q:
            rx = {"$regex": re.escape(q.strip()), "$options": "i"}
            query["$or"] = [{"roll_no": rx}, {"name": rx}]
        coll = store.sdb.pipeline_staged
        total = coll.count_documents(query)
        rows = [staged_row_view(r) for r in coll.find(query, {"_id": 0}).sort([("roll_no", 1), ("semester", 1)])
                .skip(offset).limit(limit)]
        return envelope({"total": total, "rows": rows, "limit": limit, "offset": offset})

    @app.post("/api/batches/{batch_id}/approve", dependencies=auth)
    async def approve(batch_id: str, request: Request) -> JSONResponse:
        body = await _json_body(request)
        force = _bool(body.get("force"), "force")
        allow_regression = _bool(body.get("allow_regression"), "allow_regression")
        older_raise_only = _bool(body.get("older_raise_only"), "older_raise_only")
        _, b = await run_in_threadpool(find_batch, batch_id)
        job = jobs.submit("approve", {"batch_id": b["_id"], "college": b["college"], "force": force,
                                      "allow_regression": allow_regression, "older_raise_only": older_raise_only})
        return envelope(job.public(), f"approve job {job.status}")

    @app.post("/api/batches/{batch_id}/reject", dependencies=auth)
    async def reject(batch_id: str, request: Request) -> JSONResponse:
        body = await _json_body(request)
        reason = body.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ApiError(400, "reason is required")
        store, b = await run_in_threadpool(find_batch, batch_id)
        try:
            await run_in_threadpool(store.reject, b["_id"], reason.strip())
        except BatchStateError as e:
            raise ApiError(409, str(e)) from None
        return envelope({"batch_id": b["_id"], "status": "rejected"}, f"rejected {b['_id']}")

    @app.get("/api/approve-all/plan", dependencies=auth)
    def approve_all_plan(college: Optional[str] = None) -> JSONResponse:
        college = _college(college, required=True)
        store = store_for(college)
        plan = cli.approval_plan(store)
        failed = store.sdb.pipeline_batches.count_documents({"college": college, "status": "staged",
                                                             "validation.ok": False})
        return envelope({"batches": [batch_summary(b) for b in plan], "failed_validation": failed})

    @app.post("/api/approve-all", dependencies=auth)
    async def approve_all(request: Request) -> JSONResponse:
        body = await _json_body(request)
        college = _college(body.get("college"), required=True)
        params = {"college": college}
        if _bool(body.get("older_raise_only"), "older_raise_only"):
            params["older_raise_only"] = True
        job = jobs.submit("approve-all", params)
        return envelope(job.public(), f"approve-all job {job.status}")

    @app.post("/api/restage", dependencies=auth)
    async def restage(request: Request) -> JSONResponse:
        body = await _json_body(request)
        college = _college(body.get("college"), required=True)
        ids = body.get("batch_ids") or []
        if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
            raise ApiError(400, "batch_ids must be a list of batch ids")
        job = jobs.submit("restage", {"college": college, "batch_ids": ids,
                                      "failed_only": _bool(body.get("failed_only"), "failed_only")})
        return envelope(job.public(), f"restage job {job.status}")

    # ---- runs & sources --------------------------------------------------------------------

    @app.post("/api/watch", dependencies=auth)
    async def watch(request: Request) -> JSONResponse:
        body = await _json_body(request)
        college = _college(body.get("college"))
        job = jobs.submit("watch", {"college": college, "dry_run": _bool(body.get("dry_run"), "dry_run")})
        return envelope(job.public(), f"watch job {job.status}")

    @app.post("/api/backfill", dependencies=auth)
    async def backfill(request: Request) -> JSONResponse:
        body = await _json_body(request)
        college = _college(body.get("college"), required=True)
        params: dict[str, Any] = {"college": college, "dry_run": _bool(body.get("dry_run"), "dry_run")}
        if body.get("max_items") not in (None, ""):
            params["max_items"] = _clamp(body["max_items"], 0, 1, 10_000)
        if college == "igdtuw":
            for k in ("since", "until"):
                v = body.get(k)
                if v in (None, "") and k == "until":
                    continue
                try:
                    datetime.strptime(str(v), "%Y-%m-%d")
                except ValueError:
                    raise ApiError(400, f"{k} must be a date YYYY-MM-DD") from None
                params[k] = str(v)
        elif college == "nsut":
            if not _bool(body.get("archive"), "archive"):
                raise ApiError(400, "backfill nsut needs archive: true")
            params["archive"] = True
        else:
            raise ApiError(400, "DTU has no portal backfill — upload the PDFs to the DTU inbox instead")
        job = jobs.submit("backfill", params)
        return envelope(job.public(), f"backfill job {job.status}")

    @app.get("/api/runs", dependencies=auth)
    def runs(college: Optional[str] = None, limit: Optional[str] = None) -> JSONResponse:
        college = _college(college)
        limit = _clamp(limit, 20, 1, 500)
        rows: list[dict] = []
        for c in [college] if college else config.COLLEGES:
            rows += [run_view(r) for r in store_for(c).list_runs(limit)]
        rows.sort(key=lambda r: iso(r["started_at"]) or "", reverse=True)
        return envelope(rows[:limit])

    @app.get("/api/sources", dependencies=auth)
    def sources(college: Optional[str] = None, status: Optional[str] = None, limit: Optional[str] = None) -> JSONResponse:
        college = _college(college)
        limit = _clamp(limit, 100, 1, 1000)
        rows: list[dict] = []
        for c in [college] if college else config.COLLEGES:
            rows += [source_view(d, c) for d in store_for(c).list_sources(status or None, limit=limit)]
        rows.sort(key=lambda r: iso(r["updated_at"]) or "", reverse=True)
        return envelope(rows[:limit])

    # ---- DTU drop folder -------------------------------------------------------------------

    def inbox_rows() -> list[dict]:
        from .colleges import dtu

        try:
            known: Any = store_for("dtu").source_statuses()
        except Exception as e:  # noqa: BLE001 — the inbox listing works without the DB
            logger.warning("DTU inbox without pipeline state (%s)", e)
            known = None
        out = []
        for r in dtu.inbox_status(known):
            row = {k: r.get(k) for k in ("file", "sha", "program", "semester", "branch", "kind", "exam_session",
                                         "batches", "state", "ignored_reason")}
            row["batches"] = [b for b in str(r.get("batches") or "").split(",") if b]
            row["size_kb"] = r.get("size_kb")
            row["notification"] = r.get("notification")
            out.append(row)
        return out

    @app.get("/api/dtu/inbox", dependencies=auth)
    def dtu_inbox_view() -> JSONResponse:
        return envelope(inbox_rows())

    @app.post("/api/dtu/upload", dependencies=auth)
    async def dtu_upload(request: Request) -> JSONResponse:
        try:
            form = await request.form(max_files=MAX_UPLOAD_FILES, max_fields=50)
        except Exception as e:  # noqa: BLE001 — malformed multipart
            raise ApiError(400, f"expected multipart/form-data with files[]: {e}") from None
        files = [f for key in ("files[]", "files", "file") for f in form.getlist(key) if isinstance(f, UploadFile)]
        if not files:
            raise ApiError(400, "no files: send multipart/form-data with one or more files[] parts")
        names = [safe_upload_name(f.filename) for f in files]  # validate all before writing anything
        inbox = Path(config.DTU_INBOX_DIR)
        inbox.mkdir(parents=True, exist_ok=True)
        spooled: list[tuple[Path, str]] = []
        try:
            for f in files:
                tmp, sha, _ = await _spool(f, inbox, MAX_UPLOAD_BYTES)
                spooled.append((tmp, sha))
        except BaseException:
            for tmp, _ in spooled:
                tmp.unlink(missing_ok=True)
            raise
        finally:
            await form.close()
        saved = [_place(tmp, inbox, name, sha) for (tmp, sha), name in zip(spooled, names)]
        logger.info("DTU upload: saved %s", saved)
        return envelope({"saved": saved, "inbox": await run_in_threadpool(inbox_rows)},
                        f"saved {len(saved)} file(s) to the DTU inbox")

    @app.get("/api/dtu/todo", dependencies=auth)
    def dtu_todo_view(all: Optional[str] = None) -> JSONResponse:  # noqa: A002 — query parameter name
        data = dtu_todo(store_for("dtu").sdb, all_sessions=_bool(all, "all"))
        msg = "" if data["page_file"] else "No saved DTU results page yet — upload result.htm (POST /dtu/results-page)."
        return envelope(data, msg)

    @app.post("/api/dtu/results-page", dependencies=auth)
    async def dtu_results_page(request: Request) -> JSONResponse:
        try:
            form = await request.form(max_files=1, max_fields=10)
        except Exception as e:  # noqa: BLE001
            raise ApiError(400, f"expected multipart/form-data with a file part: {e}") from None
        f = form.get("file")
        if not isinstance(f, UploadFile):
            await form.close()
            raise ApiError(400, "no file: send the saved result.htm as multipart field 'file'")
        raw = await f.read(MAX_PAGE_BYTES + 1)
        await form.close()
        if len(raw) > MAX_PAGE_BYTES:
            raise ApiError(413, f"page larger than {MAX_PAGE_BYTES // (1024 * 1024)} MB")
        text = raw.decode("utf-8", errors="replace")
        if not parse_results_page(text, all_sessions=True):
            raise ApiError(400, "this doesn't look like the DTU results page (no B.Tech result links found) — "
                                "save https://exam.dtu.ac.in/result.htm from your browser and upload that")
        folder = results_page_dir()
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"result_page_{utcnow():%Y-%m-%d}.html"
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".result_page-", suffix=".part")
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
        os.replace(tmp, dest)
        data = await run_in_threadpool(dtu_todo, store_for("dtu").sdb)
        return envelope(data, f"saved {dest.name}: {len(data['items'])} B.Tech file(s) not ingested yet")

    # ---- jobs ------------------------------------------------------------------------------

    @app.get("/api/jobs", dependencies=auth)
    def list_jobs(limit: Optional[str] = None) -> JSONResponse:
        return envelope(jobs.list(_clamp(limit, 20, 1, 200)))

    @app.get("/api/jobs/{job_id}", dependencies=auth)
    def get_job(job_id: str, since: Optional[str] = None) -> JSONResponse:
        since = _clamp(since, 0, 0, 10_000_000)
        job = jobs.get(job_id)
        if job is not None:
            return envelope(job.with_log(since))
        d = jobs.get_persisted(job_id)
        if d is None:
            raise ApiError(404, f"no job {job_id!r}")
        tail, offset = d.pop("log_tail", []) or [], int(d.pop("log_offset", 0) or 0)
        lines = tail[max(0, since - offset):]
        d["id"] = d.pop("_id")
        d.update(log=lines, log_next=max(since, offset) + len(lines))
        return envelope(d)

    # ---- middleware (last added = outermost) ----------------------------------------------

    hosts = allowed_hosts if allowed_hosts is not None else env_allowed_hosts()
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    app.add_middleware(CORSMiddleware, allow_origins=origins if origins is not None else allowed_origins(),
                       allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["Authorization", "Content-Type"],
                       allow_credentials=False, allow_private_network=True, max_age=600)
    app.add_middleware(PrivateNetworkAccess)
    return app


# --------------------------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------------------------


def serve(host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> int:
    """`python -m resultpipe serve`: run the API with uvicorn on a loopback address."""
    import uvicorn

    in_container = os.getenv("PIPELINE_BIND_ANY", "").lower() in ("1", "true", "yes", "on")
    if host not in LOOPBACK_HOSTS and not in_container:
        print(f"Refusing to bind {host}: the pipeline API only listens on 127.0.0.1 / ::1 / localhost. "
              "(Inside a container, set PIPELINE_BIND_ANY=1 and publish the port on the host's loopback only.)")
        return 2
    token, where = load_or_create_token()
    runner.setup_logging(console=True)
    every = watch_every_min()
    app = create_app(token=token, autowatch_dtu=True, watch_every_min=every)
    print(f"ResultHub Pipeline API {__version__} on http://{host}:{port}/api")
    print(f"  allowed origins: {', '.join(allowed_origins())}")
    print(f"  allowed hosts: {', '.join(env_allowed_hosts())}")
    print(f"  scheduled watch: {f'every {every:g} min' if every else 'off (PIPELINE_WATCH_EVERY_MIN)'}")
    if where.startswith("env"):
        print("  token: from PIPELINE_ADMIN_TOKEN")
    else:
        print(f"  token (paste into the dashboard login; stored in {where}):\n\n    {token}\n")
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)
    return 0


__all__ = ["create_app", "serve", "WatchScheduler", "load_or_create_token", "parse_results_page", "dtu_todo", "JobManager",
           "Operations", "safe_upload_name"]
