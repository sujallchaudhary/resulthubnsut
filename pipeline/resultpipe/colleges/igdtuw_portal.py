"""
IGDTUW portal access (private helper of the IGDTUW adapter).

The IGDTUW website is a React app whose data API (`/igdtuw-api-1/api/v1/`) only answers once the
page has obtained a guest session (`POST auth/public-token`, gated by an invisible reCAPTCHA v3
that the page runs itself). We therefore drive a normal headless Chromium:

1. open the public "Exam Results" page like any visitor and wait until the page's own client has
   established its guest session (we observe its `exams/list` request succeed);
2. issue further *read-only* GET requests to the same API **from inside the page** with
   `fetch(..., {credentials: "include"})` — exactly what the site's own client does when a visitor
   changes the date filter or clicks "Load More" on the results / archive pages.

We never mint, copy or replay tokens outside the browser. Requests are sequential and spaced by
`config.REQUEST_DELAY_S`.

Listing endpoint: `exams/list/<type>/<search|none>/<startEpoch>/<endEpoch>/<offset>`, type 2 =
Result, 30 rows per page, filtered on `se_start_date`. Offset paging is *unstable* (rows sharing a
timestamp shuffle between pages), so `list_results()` splits the date window in halves until every
window fits on one page, and only pages by offset when a single day holds more than 30 rows.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime
from typing import Any, Optional

from .. import config

logger = logging.getLogger(__name__)

SITE = "https://www.igdtuw.ac.in"
RESULTS_PAGE = f"{SITE}/examinations/exam-results"
API_BASE = f"{SITE}/igdtuw-api-1/api/v1/"
UPLOADS_BASE = f"{SITE}/IGDTUW/uploads/"
DETAIL_PAGE = f"{SITE}/exam/details/"

PAGE_SIZE = 30
RESULT_TYPE = 2  # examType et_id 2 = "Result"
_MIN_SPLIT_S = 86_400  # stop bisecting below one day and fall back to offset paging
_NAV_TIMEOUT_MS = 60_000

# --------------------------------------------------------------------------------------------
# Politeness: one shared throttle for every request we make to www.igdtuw.ac.in (API calls from
# the browser and plain-HTTP PDF downloads alike).
# --------------------------------------------------------------------------------------------
_throttle_lock = threading.Lock()
_last_request_at = 0.0


def throttle() -> None:
    """Block until at least config.REQUEST_DELAY_S has passed since the previous portal request."""
    global _last_request_at
    with _throttle_lock:
        wait = _last_request_at + config.REQUEST_DELAY_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request_at = time.monotonic()


class PortalError(RuntimeError):
    """The portal could not be reached or returned something unexpected."""


_FETCH_JS = """
async (url) => {
  const r = await fetch(url, {credentials: "include", headers: {"Accept": "application/json"}});
  return [r.status, await r.text()];
}
"""


class IgdtuwPortal:
    """
    A headless-browser session on the IGDTUW website. Use as a context manager::

        with IgdtuwPortal() as portal:
            rows = portal.list_results(start_ts, end_ts)
            files = portal.exam_files(se_id)
    """

    def __init__(self, headless: bool = True) -> None:
        self.headless = headless
        self._pw = None
        self._browser = None
        self._page = None

    # ---------------------------------------------------------------- lifecycle
    def __enter__(self) -> "IgdtuwPortal":
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def open(self) -> None:
        """Start Chromium and load the results page until the site has its own guest session."""
        if self._page is not None:
            return
        from playwright.sync_api import sync_playwright  # imported lazily: parse() never needs it

        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(headless=self.headless)
            self._page = self._browser.new_page()
            self._load_results_page()
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        for obj, meth in ((self._browser, "close"), (self._pw, "stop")):
            if obj is not None:
                try:
                    getattr(obj, meth)()
                except Exception:  # pragma: no cover - best effort cleanup
                    logger.debug("error closing playwright %s", meth, exc_info=True)
        self._pw = self._browser = self._page = None

    def _load_results_page(self) -> None:
        """Navigate to the public results page and wait for its first successful list response."""
        assert self._page is not None
        throttle()
        logger.info("IGDTUW: opening %s", RESULTS_PAGE)

        def _is_list_ok(resp: Any) -> bool:
            return "/exams/list/" in resp.url and resp.status == 200

        try:
            with self._page.expect_response(_is_list_ok, timeout=_NAV_TIMEOUT_MS):
                self._page.goto(RESULTS_PAGE, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT_MS)
        except Exception as e:  # playwright TimeoutError and navigation errors
            raise PortalError(f"IGDTUW results page did not load its result list: {e}") from e

    # ---------------------------------------------------------------- raw API access
    def api_get(self, path: str, *, _retry: bool = True) -> Any:
        """GET `API_BASE + path` from inside the page; returns parsed JSON."""
        if self._page is None:
            self.open()
        assert self._page is not None
        throttle()
        url = API_BASE + path.lstrip("/")
        status, text = self._page.evaluate(_FETCH_JS, url)
        if status == 401 and _retry:
            # Guest sessions expire (~30 min). Reload the page so the site re-establishes its own.
            logger.info("IGDTUW: guest session expired, reloading results page")
            self._load_results_page()
            return self.api_get(path, _retry=False)
        if status != 200:
            raise PortalError(f"IGDTUW API {path} -> HTTP {status}: {text[:200]}")
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise PortalError(f"IGDTUW API {path} returned non-JSON: {text[:200]}") from e

    def list_page(self, start_ts: int, end_ts: int, offset: int = 0) -> list[dict]:
        """One page (≤30 rows) of results whose se_start_date lies in [start_ts, end_ts]."""
        rows = self.api_get(f"exams/list/{RESULT_TYPE}/none/{int(start_ts)}/{int(end_ts)}/{int(offset)}")
        if not isinstance(rows, list):
            raise PortalError(f"unexpected list payload: {str(rows)[:200]}")
        return rows

    # ---------------------------------------------------------------- high level
    def list_results(self, start_ts: int, end_ts: int) -> list[dict]:
        """
        All result rows with se_start_date in [start_ts, end_ts], de-duplicated by se_id.

        Windows that fill a whole page are bisected (stable) instead of paged by offset (unstable).
        """
        found: dict[int, dict] = {}
        self._collect(int(start_ts), int(end_ts), found)
        logger.info(
            "IGDTUW: %d result rows between %s and %s",
            len(found),
            datetime.fromtimestamp(start_ts).date(),
            datetime.fromtimestamp(end_ts).date(),
        )
        return sorted(found.values(), key=lambda r: (-(r.get("se_start_date") or 0), -r["se_id"]))

    def _collect(self, start_ts: int, end_ts: int, found: dict[int, dict]) -> None:
        rows = self.list_page(start_ts, end_ts, 0)
        for r in rows:
            found[r["se_id"]] = r
        if len(rows) < PAGE_SIZE:
            return
        if end_ts - start_ts > _MIN_SPLIT_S:
            mid = start_ts + (end_ts - start_ts) // 2
            self._collect(start_ts, mid, found)
            self._collect(mid + 1, end_ts, found)
            return
        # A single day with ≥30 rows: page by offset. Ordering among equal timestamps is not
        # stable, so walk the pages twice and union the results.
        for _pass in range(2):
            offset = PAGE_SIZE
            while True:
                page = self.list_page(start_ts, end_ts, offset)
                for r in page:
                    found[r["se_id"]] = r
                if len(page) < PAGE_SIZE:
                    break
                offset += PAGE_SIZE

    def exam_files(self, se_id: int | str) -> list[dict]:
        """Uploaded files of a result entry (what the detail page links as "PDF (English)")."""
        files = self.api_get(f"upload/details/0/{int(se_id)}/examFile")
        return files if isinstance(files, list) else []


def file_url(upload: dict) -> str:
    """Public download URL of an `upload/details` row: uploads/<up_fname><up_ext>."""
    ext = upload.get("up_ext") or ".pdf"
    if not ext.startswith("."):
        ext = "." + ext
    return f"{UPLOADS_BASE}{upload['up_fname']}{ext}"


# A lazily-opened portal shared by successive fetch() calls in one process.
_shared: Optional[IgdtuwPortal] = None


def shared_portal() -> IgdtuwPortal:
    global _shared
    if _shared is None:
        import atexit

        _shared = IgdtuwPortal()
        _shared.open()
        atexit.register(close_shared_portal)
    return _shared


def close_shared_portal() -> None:
    global _shared
    if _shared is not None:
        _shared.close()
        _shared = None
