"""
College adapter registry.

Each adapter module (nsut.py, igdtuw.py, dtu.py) MUST expose:

    def discover(seen_ids: set[str]) -> list[SourceItem]
        Poll the portal (or inbox) and return B.Tech result sources not in `seen_ids`.
        Must be cheap and polite (one listing pass, honours config.REQUEST_DELAY_S).

    def fetch(item: SourceItem, dest_dir: Path) -> Path
        Download the source file(s) for `item` into dest_dir and return the local path.
        Idempotent: if already downloaded (same name), return it without re-downloading.

    def parse(path: Path, item: SourceItem) -> ParsedDocument
        Parse the file into StudentSemesterResult rows. Must not touch the network or DB.
        Students outside config.BATCH_YEARS are dropped (recorded in doc.warnings).

Adapters must never write to MongoDB — persistence is store.py's job.
"""

from __future__ import annotations

import importlib
from types import ModuleType

ADAPTERS = {"nsut": "resultpipe.colleges.nsut", "igdtuw": "resultpipe.colleges.igdtuw", "dtu": "resultpipe.colleges.dtu"}


def get_adapter(college: str) -> ModuleType:
    return importlib.import_module(ADAPTERS[college])
