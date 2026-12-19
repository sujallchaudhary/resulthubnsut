"""
Tests for resultpipe.ocr. Modal is never called here unless RESULTPIPE_LIVE_MODAL=1 (paid);
the Modal path is exercised with a fake `run_chunks` that echoes its input.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pdfplumber
import pytest

from resultpipe import config, modal_ocr, ocr

DTU_SAMPLE = config.PIPELINE_DIR / "data" / "raw" / "dtu" / "samples" / "023_BTECH_IT_2_1733.pdf"
NSUT_SCANNED = Path("/Volumes/DDrive/codes/resulthubnsutpipeline/original-data/2024-2025/odd/"
                    "Gazette Report B Tech 5th Sem 2024-25.pdf")


@pytest.fixture
def text_pdf():
    if not DTU_SAMPLE.exists():
        pytest.skip("DTU sample PDF not downloaded")
    return DTU_SAMPLE


@pytest.fixture
def blank_pdf(tmp_path):
    """A 3-page PDF with no text (what a scan looks like to pdfplumber)."""
    from pypdf import PdfWriter

    w = PdfWriter()
    for _ in range(3):
        w.add_blank_page(width=595, height=842)
    p = tmp_path / "scan.pdf"
    with open(p, "wb") as f:
        w.write(f)
    return p


@pytest.fixture
def ocr_dir(tmp_path, monkeypatch):
    d = tmp_path / "ocr"
    monkeypatch.setattr(ocr, "OCR_DIR", d)
    return d


def test_sample_indexes():
    assert ocr._sample_indexes(2, 3) == [0, 1]
    assert ocr._sample_indexes(129, 3) == [0, 64, 128]


def test_has_text_layer(text_pdf, blank_pdf):
    assert ocr.has_text_layer(text_pdf) is True
    assert ocr.has_text_layer(blank_pdf) is False


def test_has_text_layer_on_real_scan():
    if not NSUT_SCANNED.exists():
        pytest.skip("NSUT scanned gazette not available (DDrive not mounted)")
    # the 2024-25 gazettes are vector outlines: ~26 chars on the cover page, 0 elsewhere
    assert ocr.has_text_layer(NSUT_SCANNED) is False


def test_ensure_text_layer_passthrough(text_pdf, ocr_dir):
    assert ocr.ensure_text_layer(text_pdf) == text_pdf
    assert not ocr_dir.exists()


def test_split_and_merge_roundtrip(text_pdf, tmp_path):
    chunks = ocr.split_pdf(text_pdf, 5)
    assert len(chunks) == 4  # 17 pages → 5+5+5+2
    out = tmp_path / "merged.pdf"
    ocr.merge_pdfs(chunks, out)
    with pdfplumber.open(text_pdf) as a, pdfplumber.open(out) as b:
        assert len(b.pages) == 17
        assert a.pages[9].extract_text() == b.pages[9].extract_text()
    # page slice
    (two,) = ocr.split_pdf(text_pdf, 8, [1, 2])
    tmp = tmp_path / "two.pdf"
    tmp.write_bytes(two)
    with pdfplumber.open(tmp) as p:
        assert len(p.pages) == 2


def test_unavailable_when_off(blank_pdf, ocr_dir, monkeypatch):
    monkeypatch.setenv("PIPELINE_OCR", "off")
    assert ocr.backend() is None
    with pytest.raises(ocr.OcrUnavailable, match="PIPELINE_OCR=off"):
        ocr.ensure_text_layer(blank_pdf)


def test_unavailable_without_modal_or_local(blank_pdf, ocr_dir, monkeypatch):
    monkeypatch.setenv("PIPELINE_OCR", "modal")
    monkeypatch.setattr(ocr, "modal_available", lambda: (False, "Modal is not authenticated"))
    monkeypatch.setattr(ocr, "local_ocrmypdf", lambda: None)
    with pytest.raises(ocr.OcrUnavailable, match="not authenticated.*ocrmypdf not on PATH"):
        ocr.ensure_text_layer(blank_pdf)


def test_modal_path_chunks_caches_and_merges(text_pdf, ocr_dir, monkeypatch):
    """Fake Modal: echo chunks. Checks chunking, per-chunk cache, merge and the final cache hit."""
    monkeypatch.setenv("PIPELINE_OCR", "modal")
    monkeypatch.setenv("PIPELINE_OCR_CHUNK_PAGES", "6")
    monkeypatch.setattr(ocr, "modal_available", lambda: (True, "ok"))
    calls: list[int] = []

    def fake_run_chunks(chunks, options=None, **_):
        calls.append(len(chunks))
        assert options["psm"] == 6 and options["mode"] == "force"
        yield from chunks

    monkeypatch.setattr(modal_ocr, "run_chunks", fake_run_chunks)
    out = ocr.ensure_text_layer(text_pdf, force=True)
    assert calls == [3]  # 17 pages / 6 → 3 chunks in ONE parallel map call
    assert out.parent == ocr_dir and out.name.startswith(ocr._sha256(text_pdf))
    with pdfplumber.open(out) as p:
        assert len(p.pages) == 17
    assert not list(ocr_dir.glob("*.parts"))  # chunk cache cleaned after merge
    assert ocr.ensure_text_layer(text_pdf, force=True) == out and calls == [3]  # cache hit, no new call


def test_modal_resumes_from_cached_chunks(text_pdf, ocr_dir, monkeypatch):
    """An interrupted run keeps finished chunks; the rerun only sends the missing ones."""
    monkeypatch.setenv("PIPELINE_OCR", "modal")
    monkeypatch.setenv("PIPELINE_OCR_CHUNK_PAGES", "6")
    monkeypatch.setattr(ocr, "modal_available", lambda: (True, "ok"))

    def failing(chunks, options=None, **_):
        yield chunks[0]
        raise RuntimeError("container died")

    monkeypatch.setattr(modal_ocr, "run_chunks", failing)
    with pytest.raises(RuntimeError):
        ocr.ensure_text_layer(text_pdf, force=True)
    sent: list[int] = []

    def ok(chunks, options=None, **_):
        sent.append(len(chunks))
        yield from chunks

    monkeypatch.setattr(modal_ocr, "run_chunks", ok)
    ocr.ensure_text_layer(text_pdf, force=True)
    assert sent == [2]


def test_modal_ocr_module_is_self_contained():
    """The Modal container only has stdlib + modal: the module must not import pipeline deps."""
    src = Path(modal_ocr.__file__).read_text()
    top_imports = re.findall(r"^(?:from|import) (\S+)", src, re.M)
    assert set(top_imports) <= {"__future__", "logging", "typing", "modal"}


ROLL = re.compile(r"20\d\dU[A-Z]{2}\d{4}", re.I)


def _cached_nsut_slice() -> Path:
    if not NSUT_SCANNED.exists():
        pytest.skip("NSUT scanned gazette not available")
    p = ocr.cached_ocr_path(NSUT_SCANNED, [1, 2])
    if not p.exists():
        pytest.skip("no cached Modal OCR slice (run: python -m resultpipe.ocr '<gazette>' --pages 2-3)")
    return p


def test_cached_modal_ocr_slice_has_rolls_and_sgpa():
    """Result of the real 2-page Modal run (psm 6): every roll number and the SGPA column are readable."""
    p = _cached_nsut_slice()
    rolls, sgpas = 0, 0
    with pdfplumber.open(p) as pdf:
        for page in pdf.pages:
            for line in (page.extract_text() or "").splitlines():
                if ROLL.search(line):
                    rolls += 1
                    sgpas += bool(re.search(r"\b\d\.\d\d\b", line))
    assert rolls == 36 and sgpas >= 34


@pytest.mark.skipif(os.getenv("RESULTPIPE_LIVE_MODAL") != "1", reason="live Modal run is paid; set RESULTPIPE_LIVE_MODAL=1")
def test_live_modal_two_pages(tmp_path, monkeypatch):  # pragma: no cover
    monkeypatch.setattr(ocr, "OCR_DIR", tmp_path)
    monkeypatch.setenv("PIPELINE_OCR", "modal")
    if not NSUT_SCANNED.exists():
        pytest.skip("NSUT scanned gazette not available")
    out = ocr.ensure_text_layer(NSUT_SCANNED, pages=[1, 2])
    with pdfplumber.open(out) as pdf:
        assert sum(len(ROLL.findall(pg.extract_text() or "")) for pg in pdf.pages) >= 30
