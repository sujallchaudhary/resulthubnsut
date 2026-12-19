"""
Pipeline configuration. Reads the backend's ../.env (MONGODB_URI_NSUT / _DTU / _IGDTUW) plus
optional pipeline/.env overrides.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PIPELINE_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = PIPELINE_DIR.parent

load_dotenv(REPO_DIR / ".env")
load_dotenv(PIPELINE_DIR / ".env", override=True)

COLLEGES = ("nsut", "dtu", "igdtuw")

# Admission batches we ingest. New batches are added here (2026 batch's first results arrive Jan 2027).
BATCH_YEARS: tuple[str, ...] = tuple(
    y.strip() for y in os.getenv("PIPELINE_BATCH_YEARS", "2022,2023,2024,2025,2026").split(",") if y.strip()
)

DATA_DIR = Path(os.getenv("PIPELINE_DATA_DIR", PIPELINE_DIR / "data"))
RAW_DIR = DATA_DIR / "raw"  # downloaded source files: raw/<college>/<source_id>.<ext>
DTU_INBOX_DIR = Path(os.getenv("DTU_INBOX_DIR", DATA_DIR / "inbox" / "dtu"))  # drop DTU PDFs here
LOG_DIR = DATA_DIR / "logs"

USER_AGENT = os.getenv(
    "PIPELINE_USER_AGENT",
    "ResultHubPipeline/1.0 (+results aggregator; polite polling)",
)
# Minimum seconds between requests to the same portal host.
REQUEST_DELAY_S = float(os.getenv("PIPELINE_REQUEST_DELAY_S", "2"))


def mongo_uri(college: str) -> str:
    """Mongo URI for a college. PIPELINE_MONGO_URI_<COLLEGE> overrides (used by tests to point at a local DB)."""
    key = college.upper()
    uri = os.getenv(f"PIPELINE_MONGO_URI_{key}") or os.getenv(f"MONGODB_URI_{key}")
    if college == "nsut":
        uri = uri or os.getenv("MONGODB_URI")
    if not uri:
        raise RuntimeError(f"No Mongo URI configured for {college}")
    return uri


@dataclass(frozen=True)
class Paths:
    college: str

    @property
    def raw(self) -> Path:
        p = RAW_DIR / self.college
        p.mkdir(parents=True, exist_ok=True)
        return p


for _d in (RAW_DIR, DTU_INBOX_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)
