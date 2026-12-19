"""
Text layers for scanned result PDFs.

    has_text_layer(path)     → does pdfplumber find real text on a few sample pages?
    ensure_text_layer(path)  → `path` itself if it has text, else a cached OCR'd copy
                               data/ocr/<sha256 of the source>.pdf

OCR backends, tried in order:
1. **Modal** (PIPELINE_OCR=modal, the default) — resultpipe/modal_ocr.py runs ocrmypdf in a
   Debian container. Big PDFs (NSUT gazettes: 60–80 MB, ~130 pages) are split into chunks of
   PIPELINE_OCR_CHUNK_PAGES pages (default 8) that run in parallel (`.map`) and are merged
   with pypdf. Every finished chunk is cached under data/ocr/<sha>.parts/ so an interrupted run
   only redoes the missing chunks (Modal is paid — never OCR the same pages twice).
2. **local ocrmypdf** if it is on PATH (PIPELINE_OCR=local forces it; `brew install ocrmypdf`).
3. otherwise `OcrUnavailable` is raised (PIPELINE_OCR=off disables OCR explicitly).

Command line (debug): `python -m resultpipe.ocr <file.pdf> [--pages 1-2]` prints the backend
used and the path of the text-layer PDF.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

from . import config

logger = logging.getLogger(__name__)

OCR_DIR = config.DATA_DIR / "ocr"
MIN_CHARS_PER_PAGE = 200  # a result page with a real text layer has thousands of characters


class OcrUnavailable(RuntimeError):
    """No OCR backend could be used (Modal not installed/authenticated and no local ocrmypdf)."""


# ------------------------------------------------------------------------------------------
# detection
# ------------------------------------------------------------------------------------------


def _sample_indexes(n: int, k: int) -> list[int]:
    """Up to k page indexes spread over the document (first, middle, last, ...)."""
    if n <= k:
        return list(range(n))
    if k <= 1:
        return [0]
    return sorted({round(i * (n - 1) / (k - 1)) for i in range(k)})


def has_text_layer(path: Path, sample_pages: int = 3, min_chars_per_page: int = MIN_CHARS_PER_PAGE) -> bool:
    """
    True if the sampled pages carry a usable text layer. A page counts as text if pdfplumber
    sees ≥ `min_chars_per_page` characters; the document counts as text if most sampled pages do
    (scans sometimes have a small digital header/footer, which must not fool us).
    """
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        n = len(pdf.pages)
        if n == 0:
            return False
        idx = _sample_indexes(n, sample_pages)
        texty = sum(1 for i in idx if len(pdf.pages[i].chars) >= min_chars_per_page)
    return texty * 2 > len(idx)


# ------------------------------------------------------------------------------------------
# backends
# ------------------------------------------------------------------------------------------


def _mode() -> str:
    return os.getenv("PIPELINE_OCR", "modal").strip().lower()


def _chunk_pages() -> int:
    return max(1, int(os.getenv("PIPELINE_OCR_CHUNK_PAGES", "8")))


def ocr_options() -> dict[str, Any]:
    """ocrmypdf options shared by both backends (env overridable)."""
    # psm 6 ("one uniform block") was the clear winner on NSUT gazette pages (2-page Modal test,
    # Dec 2026): 36/36 roll numbers and 34/36 SGPAs exact vs 2/36 SGPAs with Tesseract's default.
    psm = os.getenv("PIPELINE_OCR_PSM", "6")
    dpi = os.getenv("PIPELINE_OCR_RASTER_DPI")
    return {
        "language": os.getenv("PIPELINE_OCR_LANG", "eng"),
        "mode": os.getenv("PIPELINE_OCR_MODE", "force"),
        "psm": int(psm) if psm not in ("", "default") else None,
        "raster_dpi": int(dpi) if dpi else None,
    }


def modal_available() -> tuple[bool, str]:
    """(usable?, reason). Checks the package is importable and a token is configured."""
    try:
        import modal  # noqa: F401
        from modal.config import config as modal_config
    except Exception as e:  # noqa: BLE001
        return False, f"modal not importable: {e}"
    if os.getenv("MODAL_TOKEN_ID") or modal_config.get("token_id"):
        return True, "ok"
    return False, "Modal is not authenticated (run `.venv/bin/modal token new`)"


def local_ocrmypdf() -> Optional[str]:
    return shutil.which("ocrmypdf")


def backend() -> Optional[str]:
    """The backend ensure_text_layer would use right now: "modal" | "local" | None."""
    mode = _mode()
    if mode in ("off", "none", "0", "false"):
        return None
    if mode == "modal" and modal_available()[0]:
        return "modal"
    if mode in ("modal", "local") and local_ocrmypdf():
        return "local"
    return None


# ------------------------------------------------------------------------------------------
# PDF split / merge (pypdf)
# ------------------------------------------------------------------------------------------


def split_pdf(path: Path, chunk_pages: int, pages: Optional[list[int]] = None) -> list[bytes]:
    """Split into PDFs of ≤ chunk_pages pages each (optionally only the given 0-based pages)."""
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(str(path))
    idx = pages if pages is not None else list(range(len(reader.pages)))
    out: list[bytes] = []
    for start in range(0, len(idx), chunk_pages):
        w = PdfWriter()
        for i in idx[start:start + chunk_pages]:
            w.add_page(reader.pages[i])
        buf = io.BytesIO()
        w.write(buf)
        out.append(buf.getvalue())
    return out


def merge_pdfs(parts: list[bytes], dest: Path) -> None:
    from pypdf import PdfReader, PdfWriter

    w = PdfWriter()
    for b in parts:
        w.append(PdfReader(io.BytesIO(b)))
    _atomic_write(dest, w)


def _atomic_write(dest: Path, writer: Any) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.stem}.", suffix=".pdf")
    with os.fdopen(fd, "wb") as f:
        if isinstance(writer, (bytes, bytearray)):
            f.write(writer)
        else:
            writer.write(f)
    os.replace(tmp, dest)


def _ocr_modal(src: Path, dest: Path, sha: str, pages: Optional[list[int]] = None) -> None:
    from . import modal_ocr

    chunks = split_pdf(src, _chunk_pages(), pages)
    parts_dir = OCR_DIR / f"{sha}.parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    opts = ocr_options()
    tag = hashlib.sha256(repr(sorted(opts.items())).encode()).hexdigest()[:8]
    part_paths = [parts_dir / f"{tag}-{_chunk_pages()}-{i:04d}.pdf" for i in range(len(chunks))]
    todo = [i for i, p in enumerate(part_paths) if not p.exists()]
    logger.info("Modal OCR %s: %d chunk(s) of ≤%d pages, %d cached, %d to run",
                src.name, len(chunks), _chunk_pages(), len(chunks) - len(todo), len(todo))
    if todo:
        results = modal_ocr.run_chunks([chunks[i] for i in todo], opts)
        # enumerate (not zip) so the Modal result generator is drained and closes cleanly
        for k, data in enumerate(results):
            i = todo[k]
            _atomic_write(part_paths[i], data)
            logger.info("Modal OCR %s: chunk %d/%d done", src.name, i + 1, len(chunks))
    merge_pdfs([p.read_bytes() for p in part_paths], dest)
    shutil.rmtree(parts_dir, ignore_errors=True)


def _ocr_local(src: Path, dest: Path, pages: Optional[list[int]] = None) -> None:
    exe = local_ocrmypdf()
    if not exe:
        raise OcrUnavailable("ocrmypdf not found on PATH")
    opts = ocr_options()
    with tempfile.TemporaryDirectory() as td:
        inp = src
        if pages is not None:
            inp = Path(td) / "slice.pdf"
            inp.write_bytes(split_pdf(src, len(pages), pages)[0])
        out = Path(td) / "out.pdf"
        cmd = [exe, "-l", opts["language"], "--output-type", "pdf", "--optimize", "0",
               "--jobs", str(os.cpu_count() or 2),
               f"--{opts['mode']}-ocr" if opts["mode"] != "skip" else "--skip-text"]
        if opts.get("psm") is not None:
            cmd += ["--tesseract-pagesegmode", str(opts["psm"])]
        proc = subprocess.run(cmd + [str(inp), str(out)], capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"ocrmypdf exited {proc.returncode}: {proc.stderr[-2000:]}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(out), str(dest))


# ------------------------------------------------------------------------------------------
# public API
# ------------------------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _dest_for(sha: str, pages: Optional[list[int]]) -> Path:
    suffix = "" if pages is None else "-p" + "_".join(str(p + 1) for p in pages)
    return OCR_DIR / f"{sha}{suffix}.pdf"


def cached_ocr_path(path: Path, pages: Optional[list[int]] = None) -> Path:
    """Where ensure_text_layer stores (or would store) the OCR'd copy of `path`."""
    return _dest_for(_sha256(Path(path)), pages)


def ensure_text_layer(path: Path, *, pages: Optional[list[int]] = None, force: bool = False) -> Path:
    """
    Return a PDF with a text layer for `path`: the file itself if it already has one, else the
    cached OCR'd copy (creating it with Modal or local ocrmypdf). `pages` (0-based) OCRs only a
    slice — used for cheap experiments; the cache key then includes the page list.
    Raises OcrUnavailable if OCR is needed but no backend is usable.
    """
    path = Path(path)
    if not force and pages is None and has_text_layer(path):
        return path
    sha = _sha256(path)
    dest = _dest_for(sha, pages)
    if dest.exists() and dest.stat().st_size > 0:
        logger.info("OCR cache hit for %s → %s", path.name, dest.name)
        return dest

    mode = _mode()
    errors: list[str] = []
    if mode in ("off", "none", "0", "false"):
        raise OcrUnavailable(f"{path.name} needs OCR but PIPELINE_OCR={mode}")
    if mode == "modal":
        ok, why = modal_available()
        if ok:
            logger.info("OCR %s via Modal", path.name)
            _ocr_modal(path, dest, sha, pages)
            return dest
        errors.append(why)
    if mode in ("modal", "local"):
        if local_ocrmypdf():
            logger.info("OCR %s via local ocrmypdf", path.name)
            _ocr_local(path, dest, pages)
            return dest
        errors.append("ocrmypdf not on PATH (brew install ocrmypdf)")
    else:
        errors.append(f"unknown PIPELINE_OCR={mode!r} (use modal | local | off)")
    raise OcrUnavailable(f"{path.name} is a scanned PDF and needs OCR, but: " + "; ".join(errors))


def _parse_pages(spec: str) -> list[int]:
    """'1-2,5' → [0, 1, 4]"""
    out: list[int] = []
    for part in spec.split(","):
        a, _, b = part.partition("-")
        out.extend(range(int(a) - 1, int(b or a)))
    return out


if __name__ == "__main__":  # pragma: no cover — manual debugging aid
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description="Add a text layer to a scanned PDF (Modal / local ocrmypdf).")
    ap.add_argument("pdf", type=Path)
    ap.add_argument("--pages", help="only OCR these 1-based pages, e.g. 1-2 (cheap test)")
    ap.add_argument("--force", action="store_true", help="OCR even if a text layer exists")
    a = ap.parse_args()
    print("text layer:", has_text_layer(a.pdf), "| backend:", backend())
    print(ensure_text_layer(a.pdf, pages=_parse_pages(a.pages) if a.pages else None, force=a.force))
