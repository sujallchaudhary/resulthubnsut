import itertools
import os
import sys
from pathlib import Path

import pytest

PIPELINE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PIPELINE_DIR))
os.chdir(PIPELINE_DIR)  # pymongo_inmemory reads setup.cfg (arm64 mongod) from the cwd

NSUT_PDF_DIR = Path("/Volumes/DDrive/codes/resulthubnsutpipeline/original-data")
_counter = itertools.count()


@pytest.fixture(scope="session")
def mem_client():
    """One throwaway local mongod for the whole test session. Never points at production."""
    from pymongo_inmemory import MongoClient

    client = MongoClient()
    yield client
    client.close()


@pytest.fixture(autouse=True)
def no_edge_purge(monkeypatch):
    """Tests must never purge the real Cloudflare zone, even when .env has its credentials."""
    from resultpipe import edge  # noqa: F401 — loads config (and .env) before the variables are cleared

    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "")


@pytest.fixture
def mem_db(mem_client):
    """A fresh, empty database per test."""
    name = f"test_{next(_counter)}"
    yield mem_client[name]
    mem_client.drop_database(name)


@pytest.fixture
def nsut_pdf_dir():
    if not NSUT_PDF_DIR.exists():
        pytest.skip("NSUT reference PDFs not available (DDrive not mounted)")
    return NSUT_PDF_DIR
