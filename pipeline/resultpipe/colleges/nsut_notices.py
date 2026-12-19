"""
NSUT notice board + Google Drive listing (private helper of nsut.py).

* `fetch_notices()`   – POST https://www.imsnsit.org/imsnsit/notifications.php (EXAMINATION SECTION,
                        optionally also the archive form) and return `Notice` rows.
* `classify_notice()` – decide whether a notice is a B.Tech result and what kind it is.
* `resolve_link()`    – follow `plum_url.php?…` links (they are session-bound: the encrypted query
                        only works inside the session that listed the notices) to a Drive folder,
                        a Drive file or a direct PDF.
* `list_drive_folder()` – list a public Drive folder with gdown (no download).

All HTTP to imsnsit.org goes through `PoliteSession`, which keeps requests sequential and at
least `config.REQUEST_DELAY_S` apart.
"""

from __future__ import annotations

import logging
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Iterator, Optional
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

from .. import config

logger = logging.getLogger(__name__)

NOTICES_URL = "https://www.imsnsit.org/imsnsit/notifications.php"
EXAM_BRANCH = "EXAMINATION SECTION"
ARCHIVE_BUTTON = "Archive: Click to View Old Notices / Circulars"
IST = ZoneInfo("Asia/Kolkata")

DRIVE_FOLDER_RE = re.compile(r"drive\.google\.com/drive/(?:u/\d+/)?folders/([-\w]{10,})")
DRIVE_FILE_RE = re.compile(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:export=\w+&)?id=)([-\w]{10,})")


# --------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------


class PoliteSession:
    """requests.Session wrapper: sequential, ≥ REQUEST_DELAY_S between requests, shared cookies."""

    def __init__(self, delay_s: Optional[float] = None, timeout: float = 90.0) -> None:
        self.delay_s = config.REQUEST_DELAY_S if delay_s is None else delay_s
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["User-Agent"] = config.USER_AGENT
        self._last = 0.0

    def _wait(self) -> None:
        gap = time.monotonic() - self._last
        if gap < self.delay_s:
            time.sleep(self.delay_s - gap)

    def request(self, method: str, url: str, **kw) -> requests.Response:
        self._wait()
        kw.setdefault("timeout", self.timeout)
        try:
            resp = self.session.request(method, url, **kw)
        finally:
            self._last = time.monotonic()
        logger.debug("%s %s -> %s", method, url[:100], resp.status_code)
        return resp

    @contextmanager
    def paced(self) -> Iterator[None]:
        """Space out a non-requests call (e.g. a gdown Drive listing) like a normal request."""
        self._wait()
        try:
            yield
        finally:
            self._last = time.monotonic()

    def close(self) -> None:
        self.session.close()


# --------------------------------------------------------------------------------------
# Notice list
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Notice:
    date: datetime  # notice date, midnight IST
    title: str
    href: str
    published_by: str = ""

    @property
    def key(self) -> str:
        return f"{self.date:%d-%m-%Y}|{self.title}"


def parse_notices_html(html: str, base_url: str = NOTICES_URL) -> list[Notice]:
    """Extract (date, title, href) rows from a notifications.php page."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[Notice] = []
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 2:
            continue
        m = re.match(r"\s*(\d{2})-(\d{2})-(\d{4})", tds[0].get_text(" ", strip=True))
        if not m:
            continue
        a = tds[1].find("a")
        if a is None or not a.get("href"):
            continue
        d, mth, y = (int(g) for g in m.groups())
        try:
            date = datetime(y, mth, d, tzinfo=IST)
        except ValueError:
            continue
        pub = tds[1].find("b")
        out.append(
            Notice(
                date=date,
                title=" ".join(a.get_text(" ", strip=True).split()),
                href=urljoin(base_url, a["href"].strip()),
                published_by=" ".join(pub.get_text(" ", strip=True).split()) if pub else "",
            )
        )
    return out


def fetch_notices(sess: PoliteSession, include_archive: bool = False) -> list[Notice]:
    """POST the EXAMINATION SECTION notice list (and the archive form) and return de-duplicated rows."""
    pages: list[str] = []
    r = sess.request("POST", NOTICES_URL, data={"branch": EXAM_BRANCH, "submit": "Submit"})
    r.raise_for_status()
    pages.append(r.text)
    if include_archive:
        r = sess.request("POST", NOTICES_URL, data={"branch": EXAM_BRANCH, "olddata": ARCHIVE_BUTTON})
        r.raise_for_status()
        pages.append(r.text)
    seen: set[tuple[str, str]] = set()
    out: list[Notice] = []
    for html in pages:
        for n in parse_notices_html(html):
            k = (n.key, n.href)
            if k not in seen:
                seen.add(k)
                out.append(n)
    logger.info("NSUT notices: %d rows (archive=%s)", len(out), include_archive)
    return out


# --------------------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------------------

_RESULT_RE = re.compile(r"\b(gazette|results?)\b", re.I)
_EXCLUDE_RE = re.compile(
    r"viva|grievance|last\s+date|date[\s-]*sheet|seating|invigilation|\bufm\b|unfair|"
    r"time[\s-]*table|schedule|registration|scholarship|nptel|consolidate",
    re.I,
)
_BTECH_RE = re.compile(r"\bB\.?\s*Tech\b|\bBTech\b|all\s+degree", re.I)
_OTHER_PROGRAM_RE = re.compile(
    r"\bM\.?\s*Tech\b|\bMBA\b|\bM\.?\s*Sc\b|\bM\.?\s*A\b|\bB\.?\s*Arch\b|\bBBA\b|\bB\.?\s*Des\b|\bB\.?\s*E\.|\bPh\.?\s*D\b",
    re.I,
)
_GENERIC_RESULT_RE = re.compile(r"summer|make[\s-]*up|supplementary|re-?appear|rectifi|revised|re-?evaluation", re.I)
_ROLL_IN_TITLE_RE = re.compile(r"\b(\d{4})([A-Z]{2,5})\d{3,5}\b")
_ORD = r"\b(\d{1,2})\s*(?:st|nd|rd|th)?"


@dataclass
class NoticeInfo:
    kind: str  # SourceKind
    academic_year: Optional[str]  # "2025-26"
    parity: Optional[str]  # "odd" / "even"
    semesters: list[int] = field(default_factory=list)  # semesters mentioned for B.Tech (empty = all/unknown)
    lateral: Optional[bool] = None  # True if the title is specifically about lateral entry


def normalize_academic_year(text: str) -> Optional[str]:
    """Find an academic year like "2025-26" / "2025-2026" / typo "2023-34" → "2025-26"."""
    m = re.search(r"\b(20\d\d)\s*[-–/]\s*(\d{2,4})\b", text)
    if not m:
        return None
    start = int(m.group(1))
    return f"{start}-{(start + 1) % 100:02d}"


def kind_from_text(text: str) -> str:
    """Map free text (title / file name) to a SourceKind."""
    t = text.lower()
    if re.search(r"rectifi|revised|re-?evaluation|corrigendum", t):
        return "revised"
    if re.search(r"make[\s-]*up|re-?appear|re-?exam|backlog", t):
        return "reappear"
    if re.search(r"summer|supplementary", t):
        return "supplementary"
    if "lateral" in t:
        return "lateral"
    return "regular"


_SEGMENT_SPLIT_RE = re.compile(
    r";|\bM\.?\s*Tech\b|\bMBA\b|\bB\.?\s*Arch\b|\bBBA\b|\bB\.?\s*Des\b|\bM\.?\s*Sc\b|\bPh\.?\s*D\b|\bMA\b|"
    r"\bIntegrated\b"
)


def btech_segment(title: str) -> str:
    """The part of a multi-programme title that talks about B Tech.

    "…ODD Sem: BBA (5th Sem) ; B Des (…) ; B Tech (3rd Sem, 5th Sem, 7th Sem)" → "B Tech (3rd Sem, 5th Sem, 7th Sem)".
    """
    m = _BTECH_RE.search(title)
    if not m:
        return ""
    return title[m.start(): m.end()] + _SEGMENT_SPLIT_RE.split(title[m.end():])[0]


def btech_semesters_in_title(title: str) -> list[int]:
    """Semesters mentioned for B Tech in a title, e.g. "B Tech (1st, 3rd, 5th, and 7th Sem)" → [1,3,5,7]."""
    seg = btech_segment(title)
    sems = [int(x) for x in re.findall(_ORD + r"(?=[\s,)]|and|$|\s*Sem)", seg)]
    return sorted({s for s in sems if 1 <= s <= 8})


def classify_notice(title: str) -> Optional[NoticeInfo]:
    """Return NoticeInfo for B.Tech result notices, None for everything else."""
    if not _RESULT_RE.search(title) or _EXCLUDE_RE.search(title):
        return None
    has_btech = bool(_BTECH_RE.search(title))
    if not has_btech:
        # Generic result notices (summer / make-up / rectified) without a named programme may
        # still contain B.Tech pages; anything naming only other programmes is skipped.
        if _OTHER_PROGRAM_RE.search(title) or not _GENERIC_RESULT_RE.search(title):
            return None
    rolls = _ROLL_IN_TITLE_RE.findall(title)
    if rolls and not any(y in config.BATCH_YEARS and letters.startswith("U") for y, letters in rolls):
        # Individual rectified results: only B.Tech (U…) rolls of batches we track matter,
        # e.g. skip "… ROLL NO 2017UEC2170" and the M.Tech roll "2022PME6716".
        return None
    parity = None
    if re.search(r"\bODD\b", title, re.I):
        parity = "odd"
    elif re.search(r"\bEVEN\b", title, re.I):
        parity = "even"
    seg = btech_segment(title)
    # Whole-notice qualifiers (rectified / make-up / summer) apply to every programme; "backlog"
    # or "lateral" only count when they are part of the B Tech segment.
    kind = kind_from_text(title)
    if kind in ("reappear", "lateral") or (kind == "regular" and seg):
        whole = kind_from_text(re.sub(r"backlog|lateral", "", title, flags=re.I))
        kind = whole if whole != "regular" else kind_from_text(seg) if seg else kind
    lateral = True if re.search(r"lateral", seg, re.I) and not re.search(r"B\.?\s*Tech\s*,", seg, re.I) else None
    if kind == "lateral" and not lateral:
        kind = "regular"  # mixed notice ("B Tech, B Tech (Lateral), …"): decided per file by folder
    return NoticeInfo(
        kind=kind,
        academic_year=normalize_academic_year(title),
        parity=parity,
        semesters=btech_semesters_in_title(title),
        lateral=lateral,
    )


def semester_from_name(name: str) -> Optional[int]:
    """"Gazette Report B Tech Sem 3 2025-26.pdf" → 3, "B Tech 2nd Semester" → 2."""
    m = re.search(r"\bSem(?:ester)?\.?\s*[-:]?\s*(\d{1,2})\b", name, re.I) or re.search(
        r"\b(\d{1,2})\s*(?:st|nd|rd|th)\s*Sem", name, re.I
    )
    if m:
        s = int(m.group(1))
        return s if 1 <= s <= 10 else None
    roman = re.search(r"\bSem(?:ester)?\s+(VIII|VII|VI|IV|V|III|II|I)\b", name, re.I)
    if roman:
        return ["I", "II", "III", "IV", "V", "VI", "VII", "VIII"].index(roman.group(1).upper()) + 1
    return None


BTECH_FOLDER_RE = re.compile(r"^b\.?\s*tech\.?(\s*[-(]?\s*(lateral|le)\s*\)?)?$", re.I)


def btech_folder(path: str) -> Optional[str]:
    """Return "B Tech" / "B Tech Lateral" when a Drive path lies in a B.Tech folder, else None."""
    parts = [p.strip() for p in path.replace("\\", "/").split("/") if p.strip()]
    for comp in parts[:-1]:
        if BTECH_FOLDER_RE.match(comp):
            return "B Tech Lateral" if re.search(r"lateral|\ble\b", comp, re.I) else "B Tech"
    # Files at the folder root: decide by the file name itself.
    if len(parts) == 1 and re.search(r"\bB\.?\s*Tech\b", parts[0], re.I):
        return "B Tech Lateral" if re.search(r"lateral", parts[0], re.I) else "B Tech"
    return None


# --------------------------------------------------------------------------------------
# Links
# --------------------------------------------------------------------------------------


@dataclass
class ResolvedLink:
    type: str  # "drive_folder" | "drive_file" | "pdf" | "unknown"
    id: Optional[str] = None  # Drive id
    url: Optional[str] = None
    filename: Optional[str] = None


def classify_url(url: str) -> ResolvedLink:
    if m := DRIVE_FOLDER_RE.search(url):
        return ResolvedLink("drive_folder", id=m.group(1), url=f"https://drive.google.com/drive/folders/{m.group(1)}")
    if m := DRIVE_FILE_RE.search(url):
        return ResolvedLink("drive_file", id=m.group(1), url=f"https://drive.google.com/file/d/{m.group(1)}/view")
    if re.search(r"\.pdf(\?|$)", url, re.I):
        return ResolvedLink("pdf", url=url)
    return ResolvedLink("unknown", url=url)


def resolve_link(sess: PoliteSession, notice: Notice) -> ResolvedLink:
    """Resolve a notice href. plum_url.php links are followed (headers only) inside `sess`."""
    link = classify_url(notice.href)
    if link.type != "unknown" or "plum_url.php" not in notice.href:
        return link
    resp = sess.request("GET", notice.href, stream=True, allow_redirects=True, headers={"Referer": NOTICES_URL})
    try:
        final = resp.url
        ctype = resp.headers.get("Content-Type", "")
        cdisp = resp.headers.get("Content-Disposition", "")
        if final != notice.href:
            redirected = classify_url(final)
            if redirected.type != "unknown":
                return redirected
        if "pdf" in ctype.lower():
            m = re.search(r'filename="?([^";]+)', cdisp)
            return ResolvedLink("pdf", url=notice.href, filename=m.group(1) if m else None)
        if "html" in ctype.lower():
            head = resp.raw.read(20000, decode_content=True).decode("utf-8", "replace")
            m = re.search(r"""(?:location(?:\.href)?\s*=|url=)\s*['"]?([^'";> ]+)""", head, re.I)
            if m:
                return classify_url(urljoin(notice.href, m.group(1)))
        return ResolvedLink("unknown", url=final)
    finally:
        resp.close()


FOLDER_MIME = "application/vnd.google-apps.folder"


def list_drive_folder(
    folder_id: str,
    *,
    descend: Optional[Callable[[str], bool]] = None,
    delay_s: Optional[float] = None,
    max_depth: int = 3,
) -> list[tuple[str, str]]:
    """List files in a public Drive folder → [(file_id, "Sub/Folder/name.pdf")] without downloading.

    Gazette folders hold one sub-folder per programme; by default only sub-folders that look
    like B.Tech (`descend`) are entered, with `delay_s` between listings, so a poll costs a
    handful of requests instead of one per programme.  Uses gdown's folder-view parser; if
    that private helper is unavailable (gdown API change) it falls back to the public
    `gdown.download_folder(skip_download=True)`, which walks every sub-folder.
    """
    import gdown

    descend = descend or (lambda name: bool(BTECH_FOLDER_RE.match(name.strip())))
    delay_s = config.REQUEST_DELAY_S if delay_s is None else delay_s
    try:
        from gdown.download_folder import _parse_embedded_folder_view  # type: ignore[attr-defined]
    except ImportError:  # pragma: no cover - depends on the installed gdown
        logger.info("gdown folder-view helper unavailable; listing %s with download_folder", folder_id)
        files = gdown.download_folder(id=folder_id, skip_download=True, quiet=True, use_cookies=False)
        return [(f.id, f.path) for f in files or []]

    sess = requests.Session()
    sess.headers["User-Agent"] = config.USER_AGENT
    out: list[tuple[str, str]] = []
    first = True

    def walk(fid: str, prefix: str, depth: int) -> None:
        nonlocal first
        if not first:
            time.sleep(delay_s)
        first = False
        _name, children = _parse_embedded_folder_view(sess=sess, folder_id=fid, verify=True, timeout=60)
        for child_id, child_name, child_type in children:
            path = f"{prefix}{child_name}"
            if child_type == FOLDER_MIME:
                if depth < max_depth and (descend(child_name) or bool(prefix)):
                    walk(child_id, path + "/", depth + 1)
            elif not child_type.startswith("application/vnd.google-apps."):
                out.append((child_id, path))

    try:
        walk(folder_id, "", 0)
    finally:
        sess.close()
    return out
