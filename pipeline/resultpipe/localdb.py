"""
Local MongoDB for staging.

Staged results, batches, sources and run history live in a MongoDB on this machine — never in
the production Atlas cluster. That cluster is a shared 512 MB free tier; staging ~33k rows there
pushed it over quota on 2026-12-18 and Atlas blocked writes for every app on it.

By default the pipeline runs its own `mongod` (the arm64 binary pymongo_inmemory already
downloaded into the venv) on 127.0.0.1:27918 with data in pipeline/data/mongo, starting it on
demand. Set PIPELINE_STAGING_URI to use another server instead — the Docker deployment points it
at the Atlas cluster (resultpipe_* databases). That is safe for the quota only because promoted
batches' rows are compacted to key stubs (Store.compact_promoted): staging is ~20 MB, not ~85 MB.
"""

from __future__ import annotations

import glob
import logging
import os
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from pymongo import MongoClient
from pymongo.errors import PyMongoError

from . import config

logger = logging.getLogger(__name__)

DEFAULT_PORT = int(os.getenv("PIPELINE_STAGING_PORT", "27918"))
DEFAULT_URI = f"mongodb://127.0.0.1:{DEFAULT_PORT}"
DATA_PATH = config.DATA_DIR / "mongo"

_client: MongoClient | None = None


def staging_uri() -> str:
    return os.getenv("PIPELINE_STAGING_URI", DEFAULT_URI)


def safe_staging_uri() -> str:
    """staging_uri() without credentials or query string — safe to show (e.g. /api/health)."""
    import re

    uri = re.sub(r"//[^@/]*@", "//", staging_uri())
    return uri.split("?", 1)[0]


def _find_mongod() -> str:
    """Prefer a mongod on PATH, else the binary pymongo_inmemory downloaded into the venv."""
    found = shutil.which("mongod")
    if found:
        return found
    arch = "aarch64" if platform.machine() in ("arm64", "aarch64") else "x86_64"
    cands = glob.glob(str(config.PIPELINE_DIR / ".venv/lib/python*/site-packages/.cache/extract/*"
                          f"/mongodb-macos-{arch}-*/bin/mongod"))
    if not cands:
        raise RuntimeError(
            "No local mongod found. Install MongoDB (brew install mongodb-community) or run the test "
            "suite once (it downloads one), or set PIPELINE_STAGING_URI to a MongoDB you control."
        )
    return sorted(cands)[-1]


def _reachable(uri: str, timeout_ms: int = 800) -> bool:
    try:
        MongoClient(uri, serverSelectionTimeoutMS=timeout_ms).admin.command("ping")
        return True
    except PyMongoError:
        return False


def ensure_running() -> None:
    """Start the pipeline's own mongod if the default local URI isn't answering."""
    uri = staging_uri()
    if _reachable(uri):
        return
    if uri != DEFAULT_URI:
        raise RuntimeError(f"Staging MongoDB at PIPELINE_STAGING_URI is not reachable: {uri}")
    DATA_PATH.mkdir(parents=True, exist_ok=True)
    log = config.LOG_DIR / "mongod.log"
    cmd = [_find_mongod(), "--dbpath", str(DATA_PATH), "--port", str(DEFAULT_PORT),
           "--bind_ip", "127.0.0.1", "--logpath", str(log), "--logappend"]
    logger.info("starting local staging mongod: %s", " ".join(cmd))
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)  # outlives this process; cron runs reuse it
    for _ in range(60):
        if _reachable(uri, 500):
            return
        time.sleep(0.5)
    raise RuntimeError(f"local staging mongod did not start — see {log}")


def staging_db(college: str) -> Any:
    """The staging database for a college (pipeline_* collections)."""
    global _client
    if _client is None:
        ensure_running()
        _client = MongoClient(staging_uri(), serverSelectionTimeoutMS=5000, appname="resultpipe-staging")
    return _client[f"resultpipe_{college}"]
