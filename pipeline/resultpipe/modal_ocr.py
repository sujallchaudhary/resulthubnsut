"""
Modal app that adds a text layer to scanned PDFs with ocrmypdf + Tesseract.

Used by resultpipe.ocr (PIPELINE_OCR=modal, the default). Scanned NSUT gazettes are 60–80 MB
and ~130 pages, so ocr.py splits them into page chunks and calls `ocr_chunk.map(...)`; each
chunk runs in its own container in parallel and the results are merged locally with pypdf.

The module is deliberately self-contained (stdlib + modal only at import time): Modal mounts it
into the container, where the rest of the pipeline (pymongo, pdfplumber, .env) is not present.

Run ad hoc (ephemeral app, nothing to deploy):
    .venv/bin/python -m resultpipe.ocr <scanned.pdf>          # via ocr.ensure_text_layer
Optional — deploy once so runs skip the app-creation step:
    .venv/bin/modal deploy -m resultpipe.modal_ocr
"""

from __future__ import annotations

import logging
from typing import Any, Iterable, Optional

import modal

logger = logging.getLogger(__name__)

APP_NAME = "resultpipe-ocr"

# Debian image with the distro's ocrmypdf + English Tesseract data. `--output-type pdf` (see
# below) avoids the Ghostscript PDF/A conversion step, which is slow and can alter text layout.
image = modal.Image.debian_slim(python_version="3.12").apt_install("ocrmypdf", "tesseract-ocr-eng")

app = modal.App(APP_NAME, image=image)

DEFAULT_OPTIONS: dict[str, Any] = {
    "language": "eng",
    # Pages reach us only when they have no usable text layer, so rasterise + OCR everything.
    "mode": "force",  # "force" | "skip" | "redo"
    "psm": None,  # Tesseract page segmentation mode (None = Tesseract default 3)
    # Pre-rasterise to a grey image PDF at this DPI before OCR (Ghostscript pdfimage8). NSUT's
    # "scans" are vector outlines that ocrmypdf would otherwise rasterise at 600 DPI.
    "raster_dpi": None,
    "jobs": 4,
}


@app.function(cpu=4.0, memory=4096, timeout=20 * 60, retries=1)
def ocr_chunk(pdf_bytes: bytes, options: Optional[dict[str, Any]] = None) -> bytes:
    """OCR one PDF (a chunk of pages) and return the PDF with an invisible text layer."""
    import subprocess
    import tempfile
    from pathlib import Path

    opts = {**DEFAULT_OPTIONS, **(options or {})}
    with tempfile.TemporaryDirectory() as td:
        src, dst = Path(td) / "in.pdf", Path(td) / "out.pdf"
        src.write_bytes(pdf_bytes)
        if opts.get("raster_dpi"):
            raster = Path(td) / "raster.pdf"
            gs = ["gs", "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", "-sDEVICE=pdfimage8",
                  f"-r{int(opts['raster_dpi'])}", f"-sOutputFile={raster}", str(src)]
            proc = subprocess.run(gs, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(f"ghostscript rasterise failed: {proc.stderr[-2000:]}")
            src = raster
        cmd = ["ocrmypdf", "-l", str(opts["language"]), "--output-type", "pdf", "--optimize", "0",
               "--jobs", str(opts["jobs"]), f"--{opts['mode']}-ocr" if opts["mode"] != "skip" else "--skip-text"]
        if opts.get("psm") is not None:
            cmd += ["--tesseract-pagesegmode", str(opts["psm"])]
        cmd += [str(src), str(dst)]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"ocrmypdf exited {proc.returncode}: {proc.stderr[-2000:]}")
        return dst.read_bytes()


def run_chunks(chunks: Iterable[bytes], options: Optional[dict[str, Any]] = None, *,
               show_progress: bool = False) -> Iterable[bytes]:
    """
    OCR chunks in parallel on Modal and yield results in input order (so the caller can cache
    each chunk as soon as it arrives). Uses a deployed app if present, else an ephemeral run.
    """
    chunks = list(chunks)
    if not chunks:
        return
    try:
        fn = modal.Function.from_name(APP_NAME, "ocr_chunk")
        fn.hydrate()
        logger.info("Modal OCR: using deployed app %s for %d chunk(s)", APP_NAME, len(chunks))
        yield from fn.map(chunks, kwargs={"options": options or {}})
        return
    except modal.exception.NotFoundError:
        pass
    logger.info("Modal OCR: ephemeral run of %s for %d chunk(s)", APP_NAME, len(chunks))
    if show_progress:
        with modal.enable_output(), app.run():
            yield from ocr_chunk.map(chunks, kwargs={"options": options or {}})
    else:
        with app.run():
            yield from ocr_chunk.map(chunks, kwargs={"options": options or {}})
