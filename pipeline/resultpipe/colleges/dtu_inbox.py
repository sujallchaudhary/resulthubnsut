"""
DTU inbox handling (private helper of colleges/dtu.py): scanning, unzipping, hashing, the
classification cache and moving processed files away.

Inbox layout (config.DTU_INBOX_DIR, default pipeline/data/inbox/dtu/):

    inbox/                       ← the owner drops anything here (PDFs, .zip, sub-folders)
    inbox/processed/2026-12/     ← staged originals are moved here by move_processed()
    inbox/ignored/2026-12/       ← optional: non-B.Tech files moved away (move_processed(..., category="ignored"))
    inbox/processed/archives/    ← .zip files after they were unpacked

Nothing here touches the network or MongoDB.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Optional

from .. import config

logger = logging.getLogger(__name__)

PROCESSED_DIR = "processed"
IGNORED_DIR = "ignored"
_SKIP_DIRS = {PROCESSED_DIR, IGNORED_DIR, "__MACOSX"}
# Browser partial-download suffixes: the file is still being written.
_PARTIAL_SUFFIXES = {".crdownload", ".part", ".download", ".partial", ".tmp", ".opdownload"}
_MAX_ZIP_DEPTH = 3
_MAX_ZIP_MEMBER_BYTES = 500 * 1024 * 1024


def inbox_dir() -> Path:
    """Resolved at call time so tests (and DTU_INBOX_DIR overrides) take effect."""
    p = Path(config.DTU_INBOX_DIR)
    p.mkdir(parents=True, exist_ok=True)
    return p


def index_path() -> Path:
    return config.RAW_DIR / "dtu" / "inbox_index.json"


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def _is_skipped_dir(rel_parts: tuple[str, ...]) -> bool:
    return any(p in _SKIP_DIRS or p.startswith(".") for p in rel_parts[:-1])


def iter_inbox_files(inbox: Path, *, min_age_s: float = 2.0) -> Iterator[Path]:
    """
    Every candidate file under `inbox` (recursively), oldest-name-first, excluding processed/
    and ignored/ folders, hidden files, partial downloads and files modified in the last
    `min_age_s` seconds (a browser may still be writing them).
    """
    now = time.time()
    for p in sorted(inbox.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(inbox).parts
        if _is_skipped_dir(rel) or p.name.startswith(".") or p.name.startswith("~$"):
            continue
        if p.suffix.lower() in _PARTIAL_SUFFIXES:
            logger.info("DTU inbox: %s is still downloading — skipped", p.name)
            continue
        try:
            if min_age_s and now - p.stat().st_mtime < min_age_s:
                logger.info("DTU inbox: %s was modified just now — will pick it up next pass", p.name)
                continue
        except FileNotFoundError:
            continue
        yield p


# ------------------------------------------------------------------------------------------
# zip archives
# ------------------------------------------------------------------------------------------


def _safe_member_path(name: str) -> Optional[PurePosixPath]:
    """Reject absolute paths / '..' (zip-slip) and macOS resource forks."""
    pp = PurePosixPath(name.replace("\\", "/"))
    if pp.is_absolute() or ".." in pp.parts or not pp.parts:
        return None
    if pp.parts[0] == "__MACOSX" or pp.name.startswith("._") or pp.name.startswith("."):
        return None
    return pp


def extract_archives(inbox: Path) -> list[Path]:
    """
    Unpack every .zip in the inbox into a sibling folder named after the archive, then move the
    archive to processed/archives/. Nested zips are unpacked by the next loop iteration.
    Returns the extracted files. Bad archives are moved to ignored/ with a log line.
    """
    from .dtu_classify import sniff_file_type

    extracted: list[Path] = []
    for _ in range(_MAX_ZIP_DEPTH):
        zips = [p for p in iter_inbox_files(inbox, min_age_s=0) if sniff_file_type(p) == "zip"]
        if not zips:
            break
        for zp in zips:
            target = zp.parent / (zp.stem + "_unzipped")
            try:
                with zipfile.ZipFile(zp) as zf:
                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        rel = _safe_member_path(info.filename)
                        if rel is None:
                            logger.warning("DTU inbox: skipping unsafe zip member %r in %s", info.filename, zp.name)
                            continue
                        if info.file_size > _MAX_ZIP_MEMBER_BYTES:
                            logger.warning("DTU inbox: skipping huge zip member %r in %s", info.filename, zp.name)
                            continue
                        dest = target.joinpath(*rel.parts)
                        if dest.exists() and dest.stat().st_size == info.file_size:
                            continue
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info) as src, open(dest, "wb") as out:
                            shutil.copyfileobj(src, out)
                        # the archive is complete, so its members are too: give them the archive's
                        # mtime so the "still downloading" guard does not delay them a pass
                        zst = zp.stat()
                        os.utime(dest, (zst.st_atime, zst.st_mtime))
                        extracted.append(dest)
                moved = move_processed(zp, category=PROCESSED_DIR, subdir="archives")
                logger.info("DTU inbox: unpacked %s → %s/ (archive moved to %s)", zp.name, target.name, moved)
            except (zipfile.BadZipFile, OSError) as e:
                logger.warning("DTU inbox: could not unpack %s (%s) — moving it to ignored/", zp.name, e)
                move_processed(zp, category=IGNORED_DIR, subdir="bad-archives")
    return extracted


# ------------------------------------------------------------------------------------------
# moving files out of the inbox
# ------------------------------------------------------------------------------------------


def move_processed(path: Path | str, *, category: str = PROCESSED_DIR, subdir: Optional[str] = None,
                   when: Optional[datetime] = None) -> Optional[Path]:
    """
    Move `path` from the inbox to inbox/<category>/<yyyy-mm>/ (or inbox/<category>/<subdir>/).
    Name collisions get a short hash suffix; an identical file already there just removes the
    original. Returns the new path, or None if the source no longer exists.
    """
    src = Path(path)
    if not src.exists():
        return None
    inbox = inbox_dir()
    folder = inbox / category / (subdir or (when or datetime.now()).strftime("%Y-%m"))
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / src.name
    if dest.exists():
        if dest.stat().st_size == src.stat().st_size and sha256_file(dest) == sha256_file(src):
            src.unlink()
            return dest
        dest = folder / f"{src.stem}-{sha256_file(src)[:8]}{src.suffix}"
    shutil.move(str(src), str(dest))
    _prune_empty_dirs(src.parent, inbox)
    return dest


def _prune_empty_dirs(start: Path, stop: Path) -> None:
    """Remove now-empty folders (e.g. an unzipped folder whose files were all processed)."""
    try:
        cur = start.resolve()
        stop = stop.resolve()
        while cur != stop and stop in cur.parents:
            if any(cur.iterdir()):
                break
            cur.rmdir()
            cur = cur.parent
    except OSError:
        pass


# ------------------------------------------------------------------------------------------
# classification cache (sha256 → DtuDocInfo dict)
# ------------------------------------------------------------------------------------------


def load_index() -> dict[str, Any]:
    p = index_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        logger.warning("DTU inbox index %s unreadable — rebuilding", p)
        return {}


def save_index(index: dict[str, Any]) -> None:
    p = index_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".inbox_index.", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(index, f, indent=1, sort_keys=True, default=str)
    os.replace(tmp, p)
