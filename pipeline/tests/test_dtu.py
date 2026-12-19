"""
Tests for the DTU inbox adapter (resultpipe/colleges/dtu.py + dtu_classify / dtu_layout / dtu_inbox).

Two kinds of fixtures:
* real DTU result PDFs archived by the Internet Archive (data/raw/dtu/samples/, fetched once
  from web.archive.org — never from exam.dtu.ac.in). Tests skip if they are missing.
* small synthetic PDFs written by `make_pdf` below (raw PDF syntax, Helvetica), mimicking the
  2024 layout, other programmes, notices, broken downloads, zips and duplicates.

No network, no MongoDB, and OCR is disabled (PIPELINE_OCR=off) so nothing can reach Modal.
"""

from __future__ import annotations

import os
import time
import zipfile
from pathlib import Path
from typing import Optional

import pytest

from resultpipe import config
from resultpipe.colleges import dtu, dtu_classify, dtu_inbox, dtu_layout
from resultpipe.models import SourceItem

SAMPLES = config.PIPELINE_DIR / "data" / "raw" / "dtu" / "samples"
SAMPLE_2024 = SAMPLES / "023_BTECH_IT_2_1733.pdf"  # B.Tech IT sem II, May 2024, notification 1733
SAMPLE_2023_REV = SAMPLES / "E23_REV_BTECH_IV_1596.pdf"  # revised B.Tech sem IV, May 2023 (2K21 batch)
SAMPLE_TRUNCATED = SAMPLES / "E24_BTECH_AE_BT_CH_EE_EN_EP_IT_MC_PE_SE_IV_1734.pdf"  # archive capture cut at 1 MiB
# downloaded by the owner from the DTU result page (Dec 2026): "Regular and Re-register" sheet
# with first-year section rolls (25/B13/004) and re-appear rows (23/AE/076, 24/AE/...)
SAMPLE_2026_AE = SAMPLES / "E26_BTECH_II_AE_1970.pdf"
SAMPLE_2026_RE = SAMPLES / "E26_RE_BTECH_BT_4_1966.pdf"


# ------------------------------------------------------------------------------------------
# synthetic PDF factory
# ------------------------------------------------------------------------------------------


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(path: Path, pages: list[list[tuple[float, float, str]]], size: tuple[float, float] = (842, 595),
             trailer_comment: str = "") -> Path:
    """Write a text PDF. Each page is a list of (x, top, text) with top measured from the page top."""
    w, h = size
    objs: list[bytes] = []
    n_pages = len(pages)
    # 1 catalog, 2 pages, 3 font, then (page, content) pairs
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(n_pages))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    for i, items in enumerate(pages):
        stream = "".join(f"BT /F1 9 Tf 1 0 0 1 {x:.1f} {h - top - 8:.1f} Tm ({_esc(t)}) Tj ET\n" for x, top, t in items)
        data = stream.encode("latin-1")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w} {h}] /Resources << /Font << /F1 3 0 R >> >> "
                    f"/Contents {5 + 2 * i} 0 R >>".encode())
        objs.append(b"<< /Length %d >>\nstream\n" % len(data) + data + b"endstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    if trailer_comment:
        out += f"%{trailer_comment}\n".encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))
    return path


FOOTER = [
    (16, 525, "OIC (Results)"), (717, 525, "Controller of Examination"),
    (16, 562, "Note:Any discrepancy in the result should be brought to the notice of OIC B.tech(Eve.) within 15 days"),
]


def btech_pages(header_extra: str = "", program: str = "Bachelor of Technology(Computer Engineering), III-SEMESTER") -> list:
    """Two pages in the 2024 layout: page 1 one block / 3 students, page 2 another block / 1 student."""
    head = [
        (322, 79, "Delhi Technological University"),
        (127, 123, "THE RESULT OF THE CANDIDATE WHO APPEARED IN THE FOLLOWING EXAMINATION HELD IN NOV-DEC 2025 IS DECLARED AS UNDER:-"),
        (252, 149, program),
        (17, 177, "Result Declaration Date : 15-01-2026"), (700, 177, "Notification No: 1999"),
    ]
    if header_extra:
        head.append((600, 100, header_extra))
    p1 = head + [
        (15, 209, "CO201 : Data Structures"), (150, 209, "CO203 : Discrete Maths"), (300, 209, "MOOC1 : Online Course"),
        (165, 222, "CO201"), (215, 222, "CO203"), (265, 222, "MOOC1"),
        (17, 229, "Sr.No"), (47, 229, "Roll No."), (87, 229, "Name of Student"),
        (320, 229, "SGPA"), (360, 229, "TC"), (400, 229, "Failed Courses"),
        (171, 235, "4.00"), (221, 235, "4.00"), (271, 235, "2.00"),
        # O P SINGH: single-letter name parts must not be read as grades
        (27, 248, "1"), (46, 248, "2K22/CO/101"), (110, 248, "O P SINGH"),
        (177, 248, "O"), (225, 248, "A+"), (275, 248, "B"), (322, 248, "8.8"), (362, 248, "10"),
        # failed + detained + result-later
        (27, 259, "2"), (46, 259, "24/CO/015"), (110, 259, "RAHUL"),
        (177, 259, "F"), (225, 259, "DT"), (275, 259, "RL"), (322, 259, "0"), (362, 259, "0"), (400, 259, "CO201,CO203"),
        # 2021 batch → dropped (outside BATCH_YEARS)
        (27, 270, "3"), (46, 270, "2K21/CO/50"), (110, 270, "OLD STUDENT"),
        (177, 270, "A"), (225, 270, "A"), (275, 270, "A"), (322, 270, "8"), (362, 270, "10"),
    ] + FOOTER
    p2 = head[:4] + [
        # continuation page: code row + header + credits, no legend; different subject set
        (200, 210, "CO201"), (260, 210, "CO205a"),
        (29, 217, "Sr.No"), (82, 217, "Roll No."), (144, 217, "Name of Student"),
        (330, 217, "SGPA"), (380, 217, "TC"), (420, 217, "Failed Courses"),
        (205, 223, "4.00"), (265, 223, "3.00"),
        (37, 236, "4"), (83, 236, "23/CO/007"), (131, 236, "ANITA KUMARI"),
        (207, 236, "B+"), (267, 236, "C"), (333, 236, "6.14"), (382, 236, "7"),
    ] + FOOTER
    return [p1, p2]


def other_program_pages() -> list:
    return [[
        (322, 79, "Delhi Technological University"),
        (127, 123, "THE RESULT OF THE CANDIDATE WHO APPEARED IN THE FOLLOWING EXAMINATION HELD IN MAY 2026 IS DECLARED AS UNDER:-"),
        (252, 149, "Master of Business Administration, II-SEMESTER"),
        (165, 222, "DMBA102"), (17, 229, "Sr.No"), (47, 229, "Roll No."), (87, 229, "Name of Student"), (320, 229, "SGPA"),
        (27, 248, "1"), (46, 248, "24/DMBA/04"), (100, 248, "SOMEONE"), (177, 248, "A"), (322, 248, "8"),
    ] + FOOTER]


def notice_pages() -> list:
    return [[
        (322, 79, "Delhi Technological University"),
        (100, 120, "RESULT NOTICE: The result of B.Tech. II Semester (Regular and Re-register 23, 24, 25 batch)"),
        (100, 135, "has been declared and is available on the website. Students may apply for re-evaluation"),
        (100, 150, "within 15 days of the declaration of the result in the prescribed proforma."),
    ]]


def _age(*paths: Path) -> None:
    """Make files look older than the inbox's 'still being written' guard."""
    old = time.time() - 3600
    for p in paths:
        os.utime(p, (old, old))


@pytest.fixture
def inbox_env(tmp_path, monkeypatch):
    inbox = tmp_path / "inbox"
    raw = tmp_path / "raw"
    inbox.mkdir()
    monkeypatch.setattr(config, "DTU_INBOX_DIR", inbox)
    monkeypatch.setattr(config, "RAW_DIR", raw)
    monkeypatch.setenv("PIPELINE_OCR", "off")  # never reach Modal from unit tests
    monkeypatch.setenv("PIPELINE_DTU_STUDENT_INDEX", "off")  # never read the prod DB from unit tests
    return inbox, raw


# ------------------------------------------------------------------------------------------
# header / classification helpers
# ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ("Bachelor of Technology(Information Technology), II-SEMESTER", [2]),
    ("Program : Bachelor of Technology Sem : IV", [4]),
    ("B.Tech 5th Sem result", [5]),
    ("RESULT OF B.TECH VI SEMESTER", [6]),
    ("SEMESTER 7", [7]),
    ("no semester here", []),
])
def test_find_semesters(text, expected):
    assert dtu_classify.find_semesters(text) == expected


@pytest.mark.parametrize("header,expected", [
    ("Program : Bachelor of Technology", "btech"),
    ("Bachelor of Technology(Information Technology), II-SEMESTER", "btech"),
    ("Master of Technology (Software Engineering)", "mtech"),
    ("B.Tech.(Cont. Education) CE IV Sem", "btech-continuing-education"),
    ("Bachelor of Technology (Evening)", "btech-continuing-education"),
    ("Master of Business Administration", "mba"),
    ("BBA IV Sem", "bba"),
    ("Integrated M.Sc. Physics", "msc"),
    ("Ph.D. Course Work", "phd"),
    ("random", "unknown"),
])
def test_detect_program(header, expected):
    assert dtu_classify.detect_program(header) == expected


@pytest.mark.parametrize("header,filename,expected", [
    ("Regular Result Notification Revised", "", ("revised", "content")),
    ("Result of Re-registered students", "", ("reappear", "content")),
    ("Summer Semester Result", "", ("supplementary", "content")),
    ("Make-up Examination result", "", ("reappear", "content")),
    ("THE RESULT OF THE CANDIDATE WHO APPEARED", "E26_RE_BTECH_II_BT_1970.pdf", ("reappear", "filename")),
    ("THE RESULT OF THE CANDIDATE WHO APPEARED", "SUM26_BTECH_CS_1977.pdf", ("supplementary", "filename")),
    ("THE RESULT OF THE CANDIDATE WHO APPEARED", "E26_REV_BTECH_VI_1973.pdf", ("revised", "filename")),
    ("THE RESULT OF THE CANDIDATE WHO APPEARED", "Result (3).pdf", ("regular", "default")),
])
def test_detect_kind(header, filename, expected):
    assert dtu_classify.detect_kind(header, filename) == expected


def test_detect_dates():
    assert dtu_classify.detect_dates("Result Declaration Date : 17-Aug-2026 Notification No: 1970") == "2026-08-17"
    assert dtu_classify.detect_dates("Result Declaration Date : 23-09-2024") == "2024-09-23"
    assert dtu_classify.detect_dates("Date : 09/08/2023 Page 1 of 36") == "2023-08-09"


def test_detect_session_and_roll():
    assert dtu_classify.detect_session("EXAMINATION HELD IN MAY , 2023 IS DECLARED") == "MAY 2023"
    assert dtu_classify.detect_session("EXAMINATION HELD IN NOV-DEC 2025 IS DECLARED") == "NOV-DEC 2025"
    assert dtu_classify.parse_roll("2K22/IT/114") == ("2022", "IT", "114")
    assert dtu_classify.parse_roll("25/CE/015") == ("2025", "CE", "015")
    assert dtu_classify.parse_roll("23/IT") is None
    assert dtu_classify.parse_roll("25/A12/024") == ("2025", "A12", "024")  # first-year section roll


def test_grade_info():
    assert dtu_layout.grade_info("A+") == ("A+", 9, False, None)
    assert dtu_layout.grade_info("0") == ("O", 10, False, None)  # OCR/import "0" → "O"
    assert dtu_layout.grade_info("F")[2] is True
    g, gp, failed, note = dtu_layout.grade_info("DT")
    assert (g, gp, failed) == ("F", 0.0, True) and "detained" in note
    assert dtu_layout.grade_info("RL")[0] is None  # withheld → never staged as a grade


def test_infer_semester_from_codes():
    assert dtu._infer_semester_from_codes(["IT102", "IT104", "AM102", "VAC22"]) == 2
    assert dtu._infer_semester_from_codes(["CO252", "BT202", "BT204", "FEC18"]) == 4
    assert dtu._infer_semester_from_codes(["FEC18", "AEC1"]) is None


# ------------------------------------------------------------------------------------------
# real archived DTU PDFs
# ------------------------------------------------------------------------------------------


def _item_for(path: Path) -> SourceItem:
    info = dtu.classify_file(path)
    return dtu._make_item(path, dtu_inbox.sha256_file(path), info)


@pytest.fixture
def real_sample():
    if not SAMPLE_2024.exists():
        pytest.skip("DTU sample PDFs not downloaded (data/raw/dtu/samples/)")
    return SAMPLE_2024


def test_real_2024_layout_classify_and_parse(real_sample, monkeypatch):
    monkeypatch.setattr(config, "BATCH_YEARS", ("2022", "2023", "2024", "2025", "2026"))
    item = _item_for(real_sample)
    assert item.kind == "regular" and item.semester == 2 and item.program == "btech"
    assert item.meta["exam_session"] == "MAY 2024" and item.meta["notification_no"] == "1733"
    assert item.published_at.date().isoformat() == "2024-09-23"

    doc = dtu.parse(real_sample, item)
    assert len(doc.students) == 193 and doc.semesters == {2}
    by_roll = {s.roll_no: s for s in doc.students}

    s = by_roll["23/IT/120"]  # per-student block with an elective (AEC1)
    assert s.name == "PRATHAM VIVEK" and s.branch_code == "IT" and s.year_of_study == "2023"
    assert [(x.subject_code, x.grade, x.credits) for x in s.subjects] == [
        ("AEC1", "B", 2.0), ("AM102", "C", 4.0), ("AP102a", "P", 4.0), ("IT102", "P", 4.0), ("IT104", "B", 4.0), ("IT106", "A", 2.0)]
    assert s.sgpa == 5.2 and s.credits_registered == 20 and s.credits_secured == 20 and s.total_credit_points == 104
    assert all(x.credits_source == "printed" for x in s.subjects)

    f = by_roll["23/IT/085"]  # all failed; failed-course list starts left of the header word
    assert f.sgpa == 0 and f.credits_secured == 0 and f.credits_registered == 18
    assert sorted(f.extra["failed_courses"]) == ["AM102", "AP102a", "IT102", "IT104", "IT106"]

    # branch-changed student listed in the IT result keeps the branch from the roll number
    assert by_roll["23/CS/541"].branch_code == "CS"
    # self-consistency: SGPA recompute matches printed for all but one source quirk (23/IT/204)
    sgpa_warning = next(w for w in doc.warnings if w.startswith("SGPA recompute"))
    assert sgpa_warning.startswith("SGPA recompute matched 192/193")


def test_real_2023_revised_layout(monkeypatch):
    if not SAMPLE_2023_REV.exists():
        pytest.skip("DTU sample PDFs not downloaded")
    item = _item_for(SAMPLE_2023_REV)
    assert item.kind == "revised" and item.meta["kind_from"] == "content" and item.semester == 4
    assert item.meta["layout"] == "v2023"

    # BATCH_YEARS 2022+ → the 114 2K21 rows are dropped with a clear warning, 8 2K22 rows stay
    monkeypatch.setattr(config, "BATCH_YEARS", ("2022", "2023", "2024", "2025", "2026"))
    doc = dtu.parse(SAMPLE_2023_REV, item)
    assert len(doc.students) == 8 and {s.year_of_study for s in doc.students} == {"2022"}
    assert any("outside BATCH_YEARS: 2021: 114" in w for w in doc.warnings)

    monkeypatch.setattr(config, "BATCH_YEARS", ("2021", "2022"))
    doc = dtu.parse(SAMPLE_2023_REV, item)
    by_roll = {s.roll_no: s for s in doc.students}
    assert len(by_roll) == 122
    k = by_roll["2K21/BT/17"]  # name printed before roll; failed papers on the line above the row
    assert k.name == "KRISH KUMAR" and k.sgpa == 4.91 and k.credits_secured == 16 and k.credits_registered == 22
    assert k.extra["failed_courses"] == ["FEC18", "BT202"]
    assert by_roll["2K21/CE/52"].name == "GAURAV SINGH DESHWAR"


def test_real_truncated_download_is_ignored_not_failed():
    if not SAMPLE_TRUNCATED.exists():
        pytest.skip("DTU sample PDFs not downloaded")
    info = dtu.classify_file(SAMPLE_TRUNCATED)
    assert not info.readable and "damaged or incomplete" in info.ignored_reason


# ------------------------------------------------------------------------------------------
# synthetic documents: parse details
# ------------------------------------------------------------------------------------------


def test_synthetic_parse_grades_names_withheld(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_OCR", "off")
    pdf = make_pdf(tmp_path / "r.pdf", btech_pages())
    item = _item_for(pdf)
    assert (item.kind, item.semester, item.branch_hint) == ("regular", 3, "CO")
    assert item.meta["exam_session"] == "NOV-DEC 2025"
    doc = dtu.parse(pdf, item)
    by_roll = {s.roll_no: s for s in doc.students}
    assert set(by_roll) == {"2K22/CO/101", "24/CO/015", "23/CO/007"}  # 2K21 dropped
    assert any("2021: 1" in w for w in doc.warnings)

    a = by_roll["2K22/CO/101"]
    assert a.name == "O P SINGH"
    assert [(x.subject_code, x.grade, x.grade_points) for x in a.subjects] == [("CO201", "O", 10), ("CO203", "A+", 9), ("MOOC1", "B", 6)]
    assert a.sgpa == 8.8 and a.credits_registered == 10 and a.semester == 3

    r = by_roll["24/CO/015"]
    assert [(x.subject_code, x.grade) for x in r.subjects] == [("CO201", "F"), ("CO203", "F")]
    assert r.subjects[1].extra["printed_grade"] == "DT"
    assert r.extra["withheld"] == ["MOOC1:RL"]
    assert r.credits_registered == 8 and r.credits_secured == 0

    c = by_roll["23/CO/007"]  # page-2 block with a different subject set
    assert [(x.subject_code, x.credits) for x in c.subjects] == [("CO201", 4.0), ("CO205a", 3.0)]
    assert c.sgpa == 6.14 and c.credits_secured == 7


def test_unknown_layout_raises_actionable_error(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_OCR", "off")
    pages = btech_pages()
    # remove the subject-code row → no columns → rows unreadable
    pages = [[t for t in p if not dtu_layout.CODE_RE.match(t[2])] for p in pages]
    pdf = make_pdf(tmp_path / "weird.pdf", pages)
    item = _item_for(pdf)
    with pytest.raises(dtu.DtuLayoutError, match="resultpipe.colleges.dtu inspect"):
        dtu.parse(pdf, item)
    assert "block @y=" in dtu.inspect(pdf)


# ------------------------------------------------------------------------------------------
# the inbox flow: messy downloads → discover → fetch → parse → move_processed
# ------------------------------------------------------------------------------------------


def test_inbox_end_to_end(inbox_env, tmp_path):
    inbox, raw = inbox_env
    btech = make_pdf(inbox / "Result (1).pdf", btech_pages())
    dup = inbox / "download.pdf"
    dup.write_bytes(btech.read_bytes())
    make_pdf(inbox / "E26_BTECH_II_CS_1970.pdf", other_program_pages())  # misleading name, MBA content
    make_pdf(inbox / "Result_Notice_1969.pdf", notice_pages())
    html = inbox / "E26_BTECH_IV_IT_1963.pdf"
    html.write_text("<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>cf</body></html>")
    partial = inbox / "E26_BTECH_VI_IT_1957.pdf.crdownload"
    partial.write_bytes(b"%PDF-1.4 partial")
    # a zip holding another copy of the B.Tech PDF plus a revised version (different bytes)
    stage = tmp_path / "zipsrc"
    rev = make_pdf(stage / "rev.pdf", btech_pages(header_extra="Regular Result Notification Revised"))
    with zipfile.ZipFile(inbox / "results.zip", "w") as zf:
        zf.write(btech, "nested/copy.pdf")
        zf.write(rev, "rev.pdf")
        zf.writestr("../evil.pdf", b"%PDF-1.4 zip-slip")  # must not escape the inbox
        zf.writestr("__MACOSX/._rev.pdf", b"junk")
    _age(*[p for p in inbox.rglob("*") if p.is_file()])

    items = dtu.discover(set())
    by_name = {i.meta["filename"]: i for i in items}
    assert not (tmp_path / "evil.pdf").exists()
    assert (inbox / "processed" / "archives" / "results.zip").exists()  # archive moved away after unpacking
    assert "E26_BTECH_VI_IT_1957.pdf.crdownload" not in by_name  # still downloading

    main = by_name.get("Result (1).pdf") or by_name.get("download.pdf")
    assert main.kind == "regular" and main.semester == 3 and main.source_id == dtu_inbox.sha256_file(btech)
    assert len(main.meta["duplicates"]) == 2  # download.pdf + unzipped nested/copy.pdf collapse by sha
    assert by_name["rev.pdf"].kind == "revised"
    assert by_name["E26_BTECH_II_CS_1970.pdf"].kind == "unknown"
    assert "programme: mba" in by_name["E26_BTECH_II_CS_1970.pdf"].meta["ignored_reason"]
    assert "no result table" in by_name["Result_Notice_1969.pdf"].meta["ignored_reason"]
    assert "web page" in by_name["E26_BTECH_IV_IT_1963.pdf"].meta["ignored_reason"]
    # B.Tech results are listed before the files that will be skipped
    assert [bool(i.meta["ignored_reason"]) for i in items] == sorted(bool(i.meta["ignored_reason"]) for i in items)

    # fetch: copy to raw/<sha>.pdf, idempotent
    dest = dtu.fetch(main, raw / "dtu")
    assert dest.name == f"{main.source_id}.pdf" and dest.read_bytes() == btech.read_bytes()
    assert dtu.fetch(main, raw / "dtu") == dest

    # ignored items parse to an empty document with the reason (runner → "skipped")
    ign = by_name["E26_BTECH_II_CS_1970.pdf"]
    doc = dtu.parse(dtu.fetch(ign, raw / "dtu"), ign)
    assert doc.students == [] and doc.warnings[0].startswith("ignored: not a B.Tech result")
    html_item = by_name["E26_BTECH_IV_IT_1963.pdf"]
    doc = dtu.parse(dtu.fetch(html_item, raw / "dtu"), html_item)
    assert doc.students == [] and "web page" in doc.warnings[0]

    doc = dtu.parse(dest, main)
    assert len(doc.students) == 3

    # status before moving: every file has a row; duplicates are marked
    status = dtu.inbox_status({main.source_id: "staged"})
    states = {Path(r["file"]).name: r["state"] for r in status}
    assert states[main.meta["filename"]] == "staged"
    assert sum(1 for s in states.values() if s.startswith("duplicate of")) == 2
    assert states["E26_BTECH_VI_IT_1957.pdf.crdownload"] == "still downloading"
    assert "will be ingested" in states["rev.pdf"]
    assert "will be skipped" in states["Result_Notice_1969.pdf"]
    assert "Result_Notice_1969.pdf" in dtu.format_status(status)

    # after staging: move the original + its duplicates out of the inbox
    moved = dtu.move_processed(main)
    month = time.strftime("%Y-%m")
    assert moved.parent == inbox / "processed" / month and moved.exists()
    assert not btech.exists() and not dup.exists() and not (inbox / "results_unzipped" / "nested").exists()

    # a later pass only returns files whose sha the store has not seen yet
    seen = {i.source_id for i in items if i is not by_name["rev.pdf"]}
    again = dtu.discover(seen)
    assert [i.meta["filename"] for i in again] == ["rev.pdf"]

    # ignored files can be filed away too
    assert dtu.move_processed(Path(ign.meta["path"]), category="ignored").parent == inbox / "ignored" / month
    # files outside the inbox are never moved
    outside = make_pdf(tmp_path / "elsewhere.pdf", notice_pages())
    assert dtu.move_processed(outside) is None and outside.exists()


def test_content_duplicate_with_different_bytes(inbox_env):
    inbox, _ = inbox_env
    a = make_pdf(inbox / "a.pdf", btech_pages())
    _age(a)
    first = dtu.discover(set())
    assert len(first) == 1 and first[0].kind == "regular"
    # same content re-downloaded later with different bytes (e.g. an appended comment)
    b = make_pdf(inbox / "a (2).pdf", btech_pages(), trailer_comment="re-download")
    _age(b)
    assert dtu_inbox.sha256_file(a) != dtu_inbox.sha256_file(b)
    later = dtu.discover({first[0].source_id})
    assert len(later) == 1
    assert later[0].kind == "unknown" and "same content" in later[0].meta["ignored_reason"]


def test_fresh_file_waits_for_next_pass(inbox_env):
    inbox, _ = inbox_env
    make_pdf(inbox / "just-now.pdf", btech_pages())  # mtime = now → may still be downloading
    assert dtu.discover(set()) == []


def test_fetch_falls_back_to_inbox_search(inbox_env, tmp_path):
    inbox, raw = inbox_env
    p = make_pdf(inbox / "x.pdf", btech_pages())
    _age(p)
    (item,) = dtu.discover(set())
    moved = inbox / "sub" / "x.pdf"
    moved.parent.mkdir()
    p.rename(moved)  # owner reorganised the folder between discover and fetch
    assert dtu.fetch(item, raw / "dtu").read_bytes() == moved.read_bytes()


def test_open_portal_makes_no_request(monkeypatch, inbox_env):
    opened: list[str] = []
    monkeypatch.setattr(dtu.webbrowser, "open", lambda url: opened.append(url))
    info = dtu.open_portal(open_folder=False)
    assert opened == [dtu.RESULTS_URL] and "dtu status" in info["instructions"]


# ------------------------------------------------------------------------------------------
# integration with runner + store (in-memory MongoDB only)
# ------------------------------------------------------------------------------------------


def test_runner_stages_real_sample_from_inbox(inbox_env, mem_db, monkeypatch):
    """Owner drops a real result + junk into the inbox → one watch pass stages it, skips the junk."""
    if not SAMPLE_2024.exists():
        pytest.skip("DTU sample PDFs not downloaded")
    for mod in ("resultpipe.validate", "resultpipe.credits", "resultpipe.store", "resultpipe.runner"):
        pytest.importorskip(mod, reason=f"{mod} not available yet")
    from resultpipe import runner

    inbox, raw = inbox_env
    monkeypatch.setattr(config, "BATCH_YEARS", ("2022", "2023", "2024", "2025", "2026"))
    real = inbox / "Downloads copy" / "result(2).pdf"
    real.parent.mkdir()
    real.write_bytes(SAMPLE_2024.read_bytes())
    notice = make_pdf(inbox / "Result_Notice_1969.pdf", notice_pages())
    _age(real, notice)

    out = runner.run_once(["dtu"], db_factory=lambda college: mem_db, use_lock=False)
    summary = out["colleges"]["dtu"]
    by_status = {r["status"]: r for r in summary["items"]}
    assert summary["failed"] == 0 and summary["skipped"] == 1 and len(summary["staged"]) == 1, summary
    assert by_status["staged"]["students"] == 193 and by_status["staged"]["semesters"] == [2]

    staged = list(mem_db.pipeline_staged.find({}))
    assert len(staged) == 193
    # originals are filed away: staged → processed/, skipped → (runner decides; at least gone from the top level)
    assert not real.exists()
    assert list((inbox / "processed").rglob("result(2).pdf"))
    # a second pass finds nothing new
    again = runner.run_once(["dtu"], db_factory=lambda college: mem_db, use_lock=False)
    assert again["colleges"]["dtu"]["items"] == []


# ------------------------------------------------------------------------------------------
# 2026 sheets: re-appear rows (partial) and first-year section roll numbers
# ------------------------------------------------------------------------------------------


def reappear_pages() -> list:
    """2024 layout; rows list only the re-taken subject, SGPA/TC printed for the whole semester."""
    head = btech_pages()[0][:5]
    p = head + [
        (165, 222, "CO201"), (17, 229, "Sr.No"), (47, 229, "Roll No."), (87, 229, "Name of Student"),
        (320, 229, "SGPA"), (360, 229, "TC"), (400, 229, "Failed Courses"), (171, 235, "4.00"),
        (20, 248, "101"), (46, 248, "24/CO/015"), (110, 248, "RAHUL"), (177, 248, "P"), (322, 248, "5.2"), (362, 248, "20"),
        (20, 259, "102"), (46, 259, "24/CO/016"), (110, 259, "SITA RAM"), (177, 259, "F"), (322, 259, "4.1"), (362, 259, "16"),
        (400, 259, "CO201"),
    ] + FOOTER
    return [p]


def test_partial_reappear_rows_and_kind_inference(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_OCR", "off")
    pdf = make_pdf(tmp_path / "E26_BTECH_III_CO.pdf", reappear_pages())
    item = _item_for(pdf)
    assert item.kind == "regular"  # header and file name say nothing
    doc = dtu.parse(pdf, item)
    assert doc.source.kind == "reappear" and doc.source.meta["kind_from"] == "rows"
    by_roll = {s.roll_no: s for s in doc.students}
    r = by_roll["24/CO/015"]
    assert r.extra["partial"] is True and r.extra["sr_no"] == 101 and r.name == "RAHUL"
    assert r.sgpa == 5.2 and r.credits_secured == 20  # whole-semester values as printed
    assert r.credits_registered is None and r.total_credit_points is None  # unknown for the semester
    assert [(x.subject_code, x.grade) for x in r.subjects] == [("CO201", "P")]
    assert by_roll["24/CO/016"].extra["failed_courses"] == ["CO201"]


def test_explicit_content_kind_is_not_overridden(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_OCR", "off")
    pages = reappear_pages()
    pages[0].append((600, 100, "Regular Result Notification Revised"))
    pdf = make_pdf(tmp_path / "rev.pdf", pages)
    doc = dtu.parse(pdf, _item_for(pdf))
    assert doc.source.kind == "revised"


def _section_doc(students: list) -> "dtu.ParsedDocument":
    from resultpipe.models import ParsedDocument, StudentSemesterResult

    item = SourceItem(college="dtu", source_id="x", title="t")
    doc = ParsedDocument(source=item, file_path="f", file_sha256="x")
    for roll, name, branch in students:
        st = StudentSemesterResult(roll_no=roll, name=name, branch_code=branch, year_of_study="2025", semester=2)
        if "/A" in roll or "/B" in roll:
            st.extra.update(section_roll=roll, needs_roll_mapping=True)
        doc.students.append(st)
    return doc


def test_resolve_section_rolls_unique_only():
    known = [
        {"rollNo": "25/CS/010", "name": "ANITA KUMARI", "branch_code": "CS", "year_of_study": "2025"},
        {"rollNo": "25/CS/011", "name": "HIMANSHU", "branch_code": "CS", "year_of_study": "2025"},
        {"rollNo": "25/CS/012", "name": "HIMANSHU", "branch_code": "CS", "year_of_study": "2025"},
        {"rollNo": "25/EC/001", "name": "RAVI", "branch_code": "EC", "year_of_study": "2025"},
        {"rollNo": "24/CS/001", "name": "ALREADY THERE", "branch_code": "CS", "year_of_study": "2025"},
    ]
    doc = _section_doc([
        ("25/A01/001", "Ms. Anita  Kumari", "CS"),  # honorific + spacing normalised → unique match
        ("25/A01/002", "HIMANSHU", "CS"),  # two students with that name → ambiguous, dropped
        ("25/A01/003", "RAVI", "CS"),  # RAVI exists only in EC → unmatched, dropped
        ("24/CS/001", "ALREADY THERE", "CS"),  # normal roll untouched
    ])
    rep = dtu.resolve_section_rolls(doc, known, roll_map={})  # name matching only
    assert rep["mapped"] == 1 and len(rep["ambiguous"]) == 1 and len(rep["unmatched"]) == 1
    assert sorted(s.roll_no for s in doc.students) == ["24/CS/001", "25/CS/010"]
    mapped = next(s for s in doc.students if s.roll_no == "25/CS/010")
    assert mapped.extra["section_roll"] == "25/A01/001" and "needs_roll_mapping" not in mapped.extra
    assert "mapped 1/3" in doc.warnings[-1]


def test_section_rolls_dropped_without_index(tmp_path, monkeypatch):
    if not SAMPLE_2026_AE.exists():
        pytest.skip("2026 DTU sample not available")
    monkeypatch.setattr(config, "RAW_DIR", tmp_path)  # no student_index.json here
    monkeypatch.setattr(dtu, "_FIRST_YEAR_MAP", {})  # and no first-year roll map
    monkeypatch.setattr(config, "BATCH_YEARS", ("2022", "2023", "2024", "2025", "2026"))
    doc = dtu.parse(SAMPLE_2026_AE, _item_for(SAMPLE_2026_AE))
    assert all("/B1" not in s.roll_no and "/B0" not in s.roll_no for s in doc.students)
    assert len(doc.students) == 10  # only the re-appear rows with branch rolls
    assert any("refresh-index" in w for w in doc.warnings)


def test_real_2026_sheet_with_index(monkeypatch):
    """Real 'Regular and Re-register' sheet + the read-only student snapshot (if it was built)."""
    if not SAMPLE_2026_AE.exists() or not dtu.student_index_path().exists():
        pytest.skip("2026 sample or data/raw/dtu/student_index.json missing (python -m resultpipe.colleges.dtu refresh-index)")
    monkeypatch.setattr(config, "BATCH_YEARS", ("2022", "2023", "2024", "2025", "2026"))
    item = _item_for(SAMPLE_2026_AE)
    assert item.published_at.date().isoformat() == "2026-08-17" and item.semester == 2
    doc = dtu.parse(SAMPLE_2026_AE, item)
    assert doc.source.kind == "regular"  # mostly complete 2025-batch rows → stays regular
    rows = {s.roll_no: s for s in doc.students}
    partial = [s for s in doc.students if s.extra.get("partial")]
    mapped = [s for s in doc.students if s.extra.get("section_roll")]
    assert len(partial) == 10 and len(mapped) >= 75
    assert all(s.roll_no.startswith("25/AE/") and s.branch_code == "AE" for s in mapped)
    assert all(not s.name[:1].isdigit() for s in doc.students)  # 3-digit Sr.No never leaks into names
    # every complete row reproduces its printed SGPA
    assert next(w for w in doc.warnings if w.startswith("SGPA recompute")).startswith("SGPA recompute matched 81/91")
    assert rows["24/AE/011"].extra["partial"] and [x.grade for x in rows["24/AE/011"].subjects] == ["C"]


def test_real_2026_reappear_file():
    if not SAMPLE_2026_RE.exists():
        pytest.skip("2026 DTU sample not available")
    item = _item_for(SAMPLE_2026_RE)
    assert item.kind == "reappear" and item.meta["kind_from"] == "filename" and item.semester == 4
    doc = dtu.parse(SAMPLE_2026_RE, item)
    (st,) = doc.students
    assert st.roll_no == "2K22/BT/64" and st.sgpa == 4.79 and st.extra["partial"] is True
    assert [x.subject_code for x in st.subjects] == ["BT202n", "BT204n", "BT206n", "BT208n", "BT210n", "VAC15n"]


# ------------------------------------------------------------------------------------------
# SGPA mismatches: re-appear evidence vs layout mis-parse (regression for the review finding
# "any mismatching DTU row became partial, disabling the SGPA cross-check")
# ------------------------------------------------------------------------------------------

_GRADE_X = (177, 225, 275)  # CO201 (4 cr), CO203 (4 cr), MOOC1 (2 cr)
_NAMES = ["RAVI", "SITA", "MOHIT", "NEHA", "AMAN"]  # short: long names spill into the CO201 column


def regular_sheet(rows: list[tuple[str, str, list[str], str, str]]) -> list:
    """One 2024-layout page; rows = (roll, name, grades for the 3 columns ('' = blank), SGPA, TC)."""
    head = btech_pages()[0][:5]
    p = head + [
        (165, 222, "CO201"), (215, 222, "CO203"), (265, 222, "MOOC1"),
        (17, 229, "Sr.No"), (47, 229, "Roll No."), (87, 229, "Name of Student"),
        (320, 229, "SGPA"), (360, 229, "TC"), (400, 229, "Failed Courses"),
        (171, 235, "4.00"), (221, 235, "4.00"), (271, 235, "2.00"),
    ]
    for i, (roll, name, grades_, sgpa, tc) in enumerate(rows):
        y = 248 + 11 * i
        p += [(27, y, str(i + 1)), (46, y, roll), (110, y, name)]
        p += [(x, y, g) for x, g in zip(_GRADE_X, grades_) if g]
        p += [(322, y, sgpa), (362, y, tc)]
    return [p + FOOTER]


def test_misparsed_regular_sheet_keeps_sgpa_mismatches(tmp_path, monkeypatch):
    """Every row lists all subjects and TC matches, but SGPAs disagree (e.g. grades shifted a column):
    no re-appear evidence → rows stay SGPA mismatches, kind stays regular, validation fails."""
    from resultpipe import validate

    monkeypatch.setenv("PIPELINE_OCR", "off")
    rows = [(f"24/CO/0{10 + i}", _NAMES[i], ["A", "A", "A"], "7.0", "10") for i in range(5)]
    pdf = make_pdf(tmp_path / "E26_BTECH_III_CO.pdf", regular_sheet(rows))
    doc = dtu.parse(pdf, _item_for(pdf))
    assert len(doc.students) == 5
    assert not any(s.extra.get("partial") for s in doc.students)
    assert all(s.credits_registered == 10 for s in doc.students)  # computed totals kept
    assert doc.source.kind == "regular"
    assert any("no re-appear evidence" in w for w in doc.warnings)
    rep = validate.validate(doc)
    sg = next(c for c in rep.checks if c.name == "sgpa_recompute")
    assert not sg.ok and sg.data["checked"] == 5
    assert not rep.ok


def test_backlog_row_in_regular_sheet_is_partial_with_evidence(tmp_path, monkeypatch):
    """An older-batch row listing one re-taken subject under a whole-semester SGPA/TC is partial;
    the regular rows still reproduce their SGPA and the document stays regular and valid."""
    from resultpipe import validate

    monkeypatch.setenv("PIPELINE_OCR", "off")
    rows = [(f"24/CO/0{10 + i}", _NAMES[i], ["A", "A", "A"], "8.0", "10") for i in range(5)]
    rows.append(("23/CO/007", "BACK PAPER", ["B", "", ""], "6.9", "20"))
    pdf = make_pdf(tmp_path / "E26_BTECH_III_CO.pdf", regular_sheet(rows))
    doc = dtu.parse(pdf, _item_for(pdf))
    by_roll = {s.roll_no: s for s in doc.students}
    back = by_roll["23/CO/007"]
    assert back.extra["partial"] is True and back.extra["sgpa_scope"] == "semester" and back.extra["partial_inferred"]
    ev = " | ".join(back.extra["partial_evidence"])
    assert "older batch 2023" in ev and "lists 1 subjects vs 3" in ev and "TC 20" in ev
    assert back.credits_registered is None and back.sgpa == 6.9 and back.credits_secured == 20
    assert doc.source.kind == "regular"
    rep = validate.validate(doc)
    pr = next(c for c in rep.checks if c.name == "partial_rows")
    assert pr.ok and pr.data["inferred_partial_rows"] == 1 and pr.data["partial_rows"] == 1
    assert next(c for c in rep.checks if c.name == "sgpa_recompute").ok


def test_rows_relabelled_reappear_still_needs_human_review(tmp_path, monkeypatch):
    """A sheet relabelled reappear only from its rows (header/file name say nothing) fails the
    partial_rows check, so `approve` needs --force after a look at the PDF."""
    from resultpipe import validate

    monkeypatch.setenv("PIPELINE_OCR", "off")
    pdf = make_pdf(tmp_path / "E26_BTECH_III_CO.pdf", reappear_pages())
    doc = dtu.parse(pdf, _item_for(pdf))
    assert doc.source.kind == "reappear" and doc.source.meta["kind_detected"] == "regular"
    rep = validate.validate(doc)
    pr = next(c for c in rep.checks if c.name == "partial_rows")
    assert not pr.ok and pr.severity == "error" and pr.data["header_kind"] == "regular"
    assert pr.data["inferred_partial_rows"] == 2


def test_lost_column_misparse_is_caught_by_partial_rows(tmp_path, monkeypatch):
    """A mis-parse that loses one subject column on every row looks like a re-appear sheet
    (blank column, TC > listed credits). It may be relabelled, but validation must fail."""
    from resultpipe import validate

    monkeypatch.setenv("PIPELINE_OCR", "off")
    rows = [(f"24/CO/0{10 + i}", _NAMES[i], ["", "A", "A"], "7.2", "10") for i in range(5)]
    pdf = make_pdf(tmp_path / "E26_BTECH_III_CO.pdf", regular_sheet(rows))
    doc = dtu.parse(pdf, _item_for(pdf))
    assert all(s.extra.get("partial_inferred") for s in doc.students)
    rep = validate.validate(doc)
    pr = next(c for c in rep.checks if c.name == "partial_rows")
    assert not pr.ok and pr.data["inferred_partial_rows"] == 5
    assert not rep.ok


def test_reappear_kind_from_filename_needs_no_other_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_OCR", "off")
    from resultpipe import validate

    pdf = make_pdf(tmp_path / "E26_RE_BTECH_III_CO.pdf", reappear_pages())
    item = _item_for(pdf)
    assert item.kind == "reappear"
    doc = dtu.parse(pdf, item)
    assert all(s.extra.get("partial") for s in doc.students)
    assert all("document kind reappear" in s.extra["partial_evidence"] for s in doc.students)
    pr = next(c for c in validate.validate(doc).checks if c.name == "partial_rows")
    assert pr.ok



def test_first_year_map_resolves_namesakes():
    """The exact first-year map separates students that name matching can't (same name, same branch)."""
    known = [
        {"rollNo": "25/CS/011", "name": "HIMANSHU", "branch_code": "CS", "year_of_study": "2025"},
        {"rollNo": "25/CS/012", "name": "HIMANSHU", "branch_code": "CS", "year_of_study": "2025"},
    ]
    doc = _section_doc([("25/A01/002", "HIMANSHU", "CS"), ("25/A01/003", "HIMANSHU", "CS"), ("25/A09/001", "X", "CS")])
    roll_map = {"25/A01/002": "25/CS/012", "25/A01/003": "25/CS/011", "25/A09/001": "25/EC/001"}
    rep = dtu.resolve_section_rolls(doc, known, roll_map=roll_map)
    assert rep["mapped_exact"] == 2  # the EC mapping contradicts the CS document → not trusted
    assert sorted(s.roll_no for s in doc.students) == ["25/CS/011", "25/CS/012"]
    assert all(s.extra["roll_mapped_by"] == "first_year_map" for s in doc.students)


def test_packaged_first_year_map_loads():
    m = dtu.first_year_roll_map()
    assert len(m) > 7000 and m.get("25/A01/020") == "25/CS/022"


# ------------------------------------------------------------------------------------------
# 2025-26 sheets that used to be skipped (data/raw/dtu/hold/): programme line vs course codes,
# branch names / file-name hints, first-year section rolls, summer-semester sheets
# ------------------------------------------------------------------------------------------

HOLD = config.PIPELINE_DIR / "data" / "raw" / "dtu" / "hold"

_MC_HEADER = """Delhi Technological University
THE RESULT OF THE CANDIDATE WHO APPEARED IN THE FOLLOWING EXAMINATION HELD IN MAY 2026 IS DECLARED AS UNDER:-
Bachelor of Technology(Mathematics & Computing), VI-SEMESTER
Result Declaration Date : 14-Jul-2026 Notification No: 1957
HU302a : Engineering Economics MBA-104 : BUSINESS RESEARCH METHODS EC303 : LINEAR INTEGRATED CIRCUITS
IT399 : Summer Training MOOC306 : MOOC COURSE
Name of HU302a MBA-104 MBASC220 MC302m Failed"""


def test_programme_comes_from_the_programme_line_not_course_codes():
    """Open-elective codes (MBA-104) and course titles ("LINEAR INTEGRATED CIRCUITS", "Summer
    Training") in the subject legend must not change programme or kind."""
    assert dtu_classify.detect_program(_MC_HEADER) == "mba"  # the old whole-header behaviour
    prog = dtu_classify.programme_text(_MC_HEADER)
    assert prog == "Bachelor of Technology(Mathematics & Computing), VI-SEMESTER"
    assert dtu_classify.detect_program(prog) == "btech"
    assert dtu_classify.detect_kind(dtu_classify.pre_legend_text(_MC_HEADER)) == ("regular", "default")
    assert dtu_classify.find_semesters(dtu_classify.pre_legend_text(_MC_HEADER)) == [6]
    # v2023 header: "Program :" line, semester on its own line above the legend
    v2023 = "Regular Result Notification Revised\nProgram : Bachelor of Technology\nSem : IV\nFEC18 : FINANCIAL STATEMENTS"
    assert dtu_classify.detect_program(dtu_classify.programme_text(v2023)) == "btech"
    assert dtu_classify.find_semesters(dtu_classify.pre_legend_text(v2023)) == [4]


@pytest.mark.parametrize("line,code", [
    ("Bachelor of Technology(Bio-Technology), II-SEMESTER", "BT"),
    ("Bachelor of Technology(Bio Technology), III-SEMESTER", "BT"),
    ("Bachelor of Technology(Information Technology (Cyber Security)), II-SEMESTER", "CY"),
    ("Bachelor of Technology(Computer Science and Engineering (Data Science and Analytics)), I-SEMESTER", "DA"),
    ("Bachelor of Technology(Electronics Engineering (VLSI Design and Technology)), II-SEMESTER", "VL"),
    ("Bachelor of Technology(Environmental Engineering), II-SEMESTER", "EN"),
    ("Bachelor of Technology(Software Engineering), II-SEMESTER", "SE"),
    ("Bachelor of Technology(Mathematics & Computing), VI-SEMESTER", "MC"),
    ("Bachelor of Technology(Mechanical Engineering With Specialization in Automotive Engineering), I-SEMESTER", "AE"),
    ("Bachelor of Technology in Mechanical Engineering with specialization in Automotive Engineering, V-SEMESTER", "AE"),
    ("Bachelor of Technology in Civil Engineering, IV-SEMESTER", "CE"),
    ("Bachelor of Technology (Electronics & Communication Engineering), V-SEMESTER", "EC"),
    ("Bachelor of Technology(Production & Industrial Engineering), VII-SEMESTER", "PE"),
    ("Bachelor of Technology(Computer Engineering), III-SEMESTER", "CO"),
    ("Bachelor of Technology(Computer Science and Engineering), III-SEMESTER", "CS"),
    ("Bachelor of Technology(Information Technology), I-SEMESTER", "IT"),
    ("Bachelor of Technology(Engineering Physics), I-SEMESTER", "EP"),
    ("Bachelor of Technology(Electrical Engineering), I-SEMESTER", "EE"),
    ("Bachelor of Technology(Chemical Engineering), I-SEMESTER", "CH"),
    ("Bachelor of Technology(Mechanical Engineering), I-SEMESTER", "ME"),
    ("Program : Bachelor of Technology", None),
])
def test_branch_from_programme_line(line, code):
    got = dtu_classify.branch_from_name(line)
    assert got == code and (got is None or got in dtu_classify.PROD_BRANCHES)


@pytest.mark.parametrize("name,code", [
    ("E26_BTECH_II_CY_1970.pdf", "CY"), ("O25_BTECH_BT_V_R1_1936.pdf", "BT"), ("SUM26_BTECH_2122_VL_1977.pdf", "VL"),
    ("O25_REV_BTECH_ME_I_1985.pdf", "ME"), ("E24_BTECH_AE_BT_CH_EE_EN_EP_IT_MC_PE_SE_IV_1734.pdf", None),
    ("Result (3).pdf", None), ("E26_RE_BTECH_BT_4_1966.pdf", "BT"),
])
def test_branch_from_filename(name, code):
    assert dtu_classify.branch_from_filename(name) == code


def _section_sheet(roll_prefix: str = "25/A10/") -> list:
    """A sem-1 page whose rows only carry first-year section rolls (CY/DA/VL sheets look like this)."""
    head = btech_pages(program="Bachelor of Technology(Information Technology (Cyber Security)), I-SEMESTER")[0][:5]
    p = head + [
        (15, 209, "AM101n : Mathematics-I"), (150, 209, "CY101n : Intro"), (300, 209, "VAC9 : Biology"),
        (165, 222, "AM101n"), (215, 222, "CY101n"), (265, 222, "VAC9"),
        (17, 229, "Sr.No"), (47, 229, "Roll No."), (87, 229, "Name of Student"),
        (320, 229, "SGPA"), (360, 229, "TC"), (400, 229, "Failed Courses"),
        (171, 235, "4.00"), (221, 235, "4.00"), (271, 235, "2.00"),
    ]
    for i, nm in enumerate(["RAVI", "SITA", "MOHIT"]):
        y = 248 + 11 * i
        p += [(27, y, str(i + 1)), (46, y, f"{roll_prefix}00{i + 1}"), (110, y, nm),
              (177, y, "A"), (225, y, "A"), (275, y, "A"), (322, y, "8.0"), (362, y, "10")]
    return [p + FOOTER]


def test_sheet_of_section_rolls_is_a_btech_result(tmp_path, monkeypatch):
    """25/A10/001-style rolls are B.Tech first-year rolls: the sheet is not 'unrecognised', and its
    branch comes from the programme line (rolls carry no branch)."""
    monkeypatch.setenv("PIPELINE_OCR", "off")
    pdf = make_pdf(tmp_path / "Result.pdf", _section_sheet())
    info = dtu.classify_file(pdf)
    assert info.is_btech_result and info.semester == 1 and info.branch_hint == "CY" and info.header_branch == "CY"
    known = [{"rollNo": f"25/CY/0{10 + i}", "name": nm, "branch_code": "CY", "year_of_study": "2025"}
             for i, nm in enumerate(["RAVI", "SITA", "MOHIT"])]
    monkeypatch.setattr(dtu, "load_student_index", lambda: known)
    monkeypatch.setattr(dtu, "_FIRST_YEAR_MAP", {})
    doc = dtu.parse(pdf, _item_for(pdf))
    assert sorted(s.roll_no for s in doc.students) == ["25/CY/010", "25/CY/011", "25/CY/012"]
    assert all(s.branch_code == "CY" and s.semester == 1 for s in doc.students)


def test_sgpa_over_unlisted_credits_is_partial_evidence(tmp_path, monkeypatch):
    """A row whose printed SGPA is Σgp·cr over MORE credits than it lists (DTU omits a course without
    a result) is a whole-semester SGPA: partial with evidence, not a mis-parse."""
    from resultpipe import validate

    monkeypatch.setenv("PIPELINE_OCR", "off")
    rows = [(f"24/CO/0{10 + i}", _NAMES[i], ["A", "A", "A"], "8.0", "10") for i in range(4)]
    rows.append(("24/CO/099", "AMAN", ["A", "A", "A"], "5.71", "10"))  # 80 / 14 = 5.71
    pdf = make_pdf(tmp_path / "E26_BTECH_III_CO.pdf", regular_sheet(rows))
    doc = dtu.parse(pdf, _item_for(pdf))
    odd = next(s for s in doc.students if s.roll_no == "24/CO/099")
    assert odd.extra["partial"] and odd.extra["sgpa_scope"] == "semester"
    assert any("/ 14 credits" in e for e in odd.extra["partial_evidence"])
    assert dtu._implied_semester_credits(7.0, 80.0, 10.0) is None  # no whole number of credits fits
    assert next(c for c in validate.validate(doc).checks if c.name == "sgpa_recompute").ok


def summer_pages() -> list:
    """Two summer-sheet pages (no SGPA/TC): sem III with two blocks (one student in both, a 2K21
    roll, a failed course) and sem I with a first-year section roll."""
    def head(sem: str) -> list:
        return [
            (322, 79, "Delhi Technological University"),
            (125, 123, "THE RESULT OF THE CANDIDATE WHO APPEARED IN THE FOLLOWING EXAMINATION HELD IN JULY 2026 IS DECLARED AS UNDER:-"),
            (219, 149, f"Bachelor of Technology(Computer Science and Engineering), {sem}-SEMESTER"),
            (45, 177, "Result Declaration Date : 16-Sep-2026"), (708, 177, "Notification No: 1977"),
        ]
    p1 = head("III") + [
        (44, 210, "CS201m : Digital Logic Design"), (170, 210, "CS205m : Algorithms"),
        (251, 223, "CS201m"), (305, 223, "CS205m"),
        (52, 230, "Sr.No"), (95, 230, "Roll No."), (154, 230, "Name of Student"), (412, 230, "Failed Courses"),
        (260, 237, "4.00"), (314, 237, "4.00"),
        (62, 250, "1"), (94, 250, "23/CS/114"), (140, 250, "CHRISTOPHER"), (266, 250, "P"), (320, 250, "F"),
        (412, 250, "CS205m"),
        (62, 261, "2"), (94, 261, "2K21/CS/50"), (150, 261, "OLD"), (266, 261, "C"), (320, 261, "B"),
        (44, 290, "CS209m : Software Engineering"),
        (184, 303, "CS209m"),
        (44, 310, "Sr.No"), (72, 310, "Roll No."), (109, 310, "Name of Student"), (222, 310, "Failed Courses"),
        (193, 317, "3.00"),
        (54, 330, "3"), (71, 330, "23/CS/114"), (120, 330, "CHRISTOPHER"), (199, 330, "B+"),
    ] + FOOTER
    p2 = head("I") + [
        (44, 210, "AM101n : Mathematics-I"),
        (189, 223, "AM101n"),
        (44, 230, "Sr.No"), (74, 230, "Roll No."), (114, 230, "Name of Student"), (221, 230, "Failed Courses"),
        (195, 237, "4.00"),
        (54, 250, "4"), (71, 250, "25/A02/006"), (124, 250, "ATULYA"), (200, 250, "A"),
    ] + FOOTER
    return [p1, p2]


def test_summer_sheet_rows_are_partial_best_grade_rows(tmp_path, monkeypatch):
    from resultpipe import credits, validate

    monkeypatch.setenv("PIPELINE_OCR", "off")
    monkeypatch.setattr(config, "BATCH_YEARS", ("2022", "2023", "2024", "2025", "2026"))
    monkeypatch.setattr(dtu, "_FIRST_YEAR_MAP", {"25/A02/006": "25/CS/085"})
    monkeypatch.setattr(dtu, "load_student_index", lambda: [])
    pdf = make_pdf(tmp_path / "Result (7).pdf", summer_pages())  # no hint in the file name
    info = dtu.classify_file(pdf)
    assert info.is_btech_result and info.layout == "summer"
    assert (info.kind, info.kind_from) == ("supplementary", "layout")
    assert info.semesters == [3, 1] and info.semester is None and info.branch_hint == "CS"
    doc = dtu.parse(pdf, _item_for(pdf))
    assert doc.source.kind == "supplementary"
    rows = {(s.roll_no, s.semester): s for s in doc.students}
    assert set(rows) == {("23/CS/114", 3), ("25/CS/085", 1)}  # 2K21 dropped, two blocks merged
    st = rows[("23/CS/114", 3)]
    assert [(x.subject_code, x.grade, x.credits, x.credits_source) for x in st.subjects] == [
        ("CS201m", "P", 4.0, "printed"), ("CS205m", "F", 4.0, "printed"), ("CS209m", "B+", 3.0, "printed")]
    for s in doc.students:
        assert s.extra["partial"] is True and s.extra["row_type"] == "summer" and "sgpa_scope" not in s.extra
        assert s.sgpa is None and s.credits_registered is None and s.credits_secured is None
    assert rows[("25/CS/085", 1)].extra["section_roll"] == "25/A02/006"
    assert any("2021: 1" in w for w in doc.warnings)
    credits.infer_credits(doc, {})
    rep = validate.validate(doc)
    assert rep.ok, [(c.name, c.detail) for c in rep.checks if not c.ok]
    assert all(s.sgpa is None and s.credits_registered is None for s in doc.students)  # not filled in


# Every held file: (semester or None for multi-semester summer sheets, branch, kind).
_HOLD_EXPECTED: dict[str, tuple[Optional[int], str, str]] = {
    **{f"E26_BTECH_II_{b}_1970.pdf": (2, b, "regular") for b in ("BT", "CY", "DA", "EN", "SE", "VL")},
    "E26_BTECH_VI_MC_1957.pdf": (6, "MC", "regular"),
    "O25_BTECH_BT_V_R1_1936.pdf": (5, "BT", "regular"),
    "O25_BTECH_EC_V_R2_1936.pdf": (5, "EC", "regular"),
    "O25_BTECH_EN_V_R1_1936.pdf": (5, "EN", "regular"),
    **{f"O25_BTECH_I_{b}_R2_1932.pdf": (1, b, "regular")
       for b in ("AE", "BT", "CE", "CH", "CY", "DA", "EC", "EE", "EN", "EP", "IT", "ME", "SE", "VL")},
    "O25_BTECH_MC_R2_1932.pdf": (1, "MC", "regular"),
    "O25_BTECH_VII_R3_PE_1932.pdf": (7, "PE", "regular"),
    "O25_REV_BTECH_ME_I_1985.pdf": (1, "ME", "revised"),
    "SUM26_BTECH_2122_AE_1977.pdf": (5, "AE", "supplementary"),
    **{f"SUM26_BTECH_2122_{b}_1977.pdf": (None, b, "supplementary")
       for b in ("BT", "CE", "CH", "CO", "EC", "EE", "EN", "EP", "IT", "MC", "ME", "PE", "SE")},
    **{f"SUM26_BTECH_{b}_1977.pdf": (None, b, "supplementary")
       for b in ("AE", "BT", "CE", "CH", "CS", "CY", "DA", "EC", "EE", "EN", "EP", "IT", "MC", "ME", "PE", "VL")},
    "SUM26_BTECH_SE_R1_1977.pdf": (None, "SE", "supplementary"),
}


def _hold(name: str) -> Path:
    p = HOLD / name
    if not p.exists():
        pytest.skip(f"held DTU file {name} not available (data/raw/dtu/hold/)")
    return p


def test_hold_expectations_cover_58_files():
    assert len(_HOLD_EXPECTED) == 58


@pytest.mark.parametrize("name", sorted(_HOLD_EXPECTED))
def test_real_held_file_classifies_as_btech(name):
    info = dtu_classify.classify_pdf(_hold(name))
    sem, branch, kind = _HOLD_EXPECTED[name]
    assert info.is_btech_result, info.ignored_reason
    assert (info.program, info.semester, info.branch_hint, info.kind) == ("btech", sem, branch, kind)
    if sem is None:
        assert len(info.semesters) > 1
    assert info.branch_note is None


def _parse_hold(name: str, monkeypatch):
    monkeypatch.setenv("PIPELINE_OCR", "off")
    monkeypatch.setattr(config, "BATCH_YEARS", ("2022", "2023", "2024", "2025", "2026"))
    path = _hold(name)
    return dtu.parse(path, _item_for(path))


def test_real_cy_sheet_of_section_rolls(monkeypatch):
    from resultpipe import validate

    doc = _parse_hold("E26_BTECH_II_CY_1970.pdf", monkeypatch)
    assert len(doc.students) == 63 and doc.source.kind == "regular"
    assert all(s.roll_no.startswith("25/CY/") and s.branch_code == "CY" and s.semester == 2 for s in doc.students)
    rows = {s.roll_no: s for s in doc.students}
    # 182 credit points over 20 listed credits, printed 7.58 = 182/24 → whole-semester SGPA
    assert rows["25/CY/025"].extra["partial"] and rows["25/CY/025"].sgpa == 7.58
    complete = [s for s in doc.students if not s.extra.get("partial")]
    assert len(complete) == 60
    assert all(abs(s.total_credit_points / s.credits_registered - s.sgpa) <= 0.051 for s in complete)
    assert validate.validate(doc).ok


def test_real_mba_course_column_in_btech_sheet(monkeypatch):
    doc = _parse_hold("E26_BTECH_VI_MC_1957.pdf", monkeypatch)
    assert doc.source.program == "btech" and doc.semesters == {6}
    st = next(s for s in doc.students if s.roll_no == "23/MC/177")
    assert [(x.subject_code, x.grade, x.credits) for x in st.subjects][:2] == [("HU302a", "A", 3.0), ("MBA-104", "A", 4.0)]
    assert st.sgpa == 7.85 and not st.extra.get("partial")


def test_real_first_semester_sheet_maps_section_rolls(monkeypatch):
    from resultpipe import validate

    doc = _parse_hold("O25_BTECH_I_VL_R2_1932.pdf", monkeypatch)
    assert len(doc.students) == 64 and doc.semesters == {1}
    assert all(s.roll_no.startswith("25/VL/") and s.extra.get("roll_mapped_by") for s in doc.students)
    assert validate.validate(doc).ok


def test_real_summer_sheet_2122(monkeypatch):
    from resultpipe import validate

    doc = _parse_hold("SUM26_BTECH_2122_CO_1977.pdf", monkeypatch)
    assert doc.source.kind == "supplementary" and len(doc.students) == 9
    assert {s.year_of_study for s in doc.students} == {"2022"}  # 2K21 dropped, 2K22 kept
    assert any("2021: 4" in w for w in doc.warnings)
    assert all(s.extra["row_type"] == "summer" and s.extra["partial"] and s.sgpa is None
               and "sgpa_scope" not in s.extra for s in doc.students)
    assert all(x.credits_source == "printed" and x.credits for s in doc.students for x in s.subjects)
    assert validate.validate(doc).ok


def test_real_summer_sheet_multi_semester(monkeypatch):
    doc = _parse_hold("SUM26_BTECH_CS_1977.pdf", monkeypatch)
    assert doc.source.kind == "supplementary" and doc.semesters == {1, 2, 3, 4, 5, 6}
    rows = {(s.roll_no, s.semester): s for s in doc.students}
    st = rows[("23/CS/416", 3)]
    assert [(x.subject_code, x.grade) for x in st.subjects] == [("CS201m", "F"), ("CS203m", "F"), ("CS205m", "C")]
    assert st.extra["failed_courses"] == ["CS201m", "CS203m"]
    assert rows[("25/CS/085", 1)].extra["section_roll"] == "25/A02/006"
    assert len(rows) == len(doc.students)  # one row per (student, semester)


def test_real_summer_sheet_skips_continuing_education_page(monkeypatch):
    doc = _parse_hold("SUM26_BTECH_2122_CE_1977.pdf", monkeypatch)
    assert any("btech-continuing-education: 1" in w for w in doc.warnings)
    assert all(s.branch_code == "CE" for s in doc.students)


# ------------------------------------------------------------------------------------------
# A course DTU's SGPA/TC count as 0 points / not earned although a pass grade is printed
# (May 2026 sem-6 sheets: AE324m taken by non-AE students)
# ------------------------------------------------------------------------------------------


def test_course_zeroed_by_dtu_totals_is_not_mistaken_for_reappear_rows(tmp_path, monkeypatch):
    """Rows whose printed SGPA/TC reproduce only if one course counts 0 grade points and 0 earned
    credits are DTU contradictions: flagged extra.dtu_inconsistent and kept as SGPA mismatches — not
    marked partial on a coincidental "/ 17 credits" fit (68 / 17 = 4.00 for B, B+, A below)."""
    from resultpipe import validate

    monkeypatch.setenv("PIPELINE_OCR", "off")
    rows = [(f"24/CO/0{10 + i}", _NAMES[i], ["A", "A", "A"], "4.80", "6") for i in range(3)]  # (80 − 32) / 10
    rows.append(("24/CO/013", _NAMES[3], ["B", "B+", "A"], "4.00", "6"))  # (68 − 28) / 10; also 68 / 17
    rows.append(("24/CO/014", _NAMES[4], ["A", "A", "A"], "8.00", "10"))  # consistent
    pdf = make_pdf(tmp_path / "E26_BTECH_III_CO.pdf", regular_sheet(rows))
    doc = dtu.parse(pdf, _item_for(pdf))
    by_roll = {s.roll_no: s for s in doc.students}
    zeroed = {r for r, s in by_roll.items() if s.extra.get("dtu_inconsistent")}
    assert zeroed == {"24/CO/010", "24/CO/011", "24/CO/012", "24/CO/013"}
    assert all(by_roll[r].extra["dtu_inconsistent"]["zeroed_course"] == "CO203" for r in zeroed)
    assert not any(s.extra.get("partial") for s in doc.students)
    assert by_roll["24/CO/013"].credits_registered == 10  # computed totals kept, not cleared as partial
    assert any("4/5 row(s) passing CO203" in w for w in doc.warnings)
    # owner's decision: DTU's printed totals are accepted for zeroed-course rows (not left out)
    assert set(validate.inconsistent_rows(doc)) == set()
    assert any(c.name == "official_totals_accepted" for c in validate.validate(doc).checks)


def test_course_zeroed_in_too_few_rows_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_OCR", "off")
    rows = [(f"24/CO/0{10 + i}", _NAMES[i], ["A", "A", "A"], "4.80", "6") for i in range(2)]
    rows += [(f"24/CO/0{12 + i}", _NAMES[2 + i], ["A", "A", "A"], "8.00", "10") for i in range(3)]
    pdf = make_pdf(tmp_path / "E26_BTECH_III_CO.pdf", regular_sheet(rows))
    doc = dtu.parse(pdf, _item_for(pdf))
    assert not any(s.extra.get("dtu_inconsistent") for s in doc.students)


RAW_DTU = config.PIPELINE_DIR / "data" / "raw" / "dtu"
_RAW_VI_CS = "0c2472e062b08b78aa7198c29f55b0621c1ab40f82ad94aa8a55c7d041d1157f.pdf"  # E26_BTECH_VI_CS_1957.pdf
_RAW_VI_ME = "e09db00d4fd53b404ae29a4e82665213468962a5da90493462f24eea81f4410e.pdf"  # E26_BTECH_VI_ME_1957.pdf
_RAW_II_PE = "905f78cdba28c0b60072d56be7cecbdf80d8e8107e01f6624f307ecf0ba88111.pdf"  # E26_BTECH_II_PE_1970.pdf


def _parse_raw(sha_name: str, monkeypatch):
    path = RAW_DTU / sha_name
    if not path.exists():
        pytest.skip(f"cached DTU file {sha_name[:12]} not available (data/raw/dtu/)")
    monkeypatch.setenv("PIPELINE_OCR", "off")
    monkeypatch.setattr(config, "BATCH_YEARS", ("2022", "2023", "2024", "2025", "2026"))
    monkeypatch.setattr(dtu, "load_student_index", lambda: [])
    return dtu.parse(path, _item_for(path))


@pytest.mark.parametrize("sha_name,n_students,n_zeroed,other_inconsistent,checked", [
    (_RAW_VI_CS, 517, 59, set(), 513),
    (_RAW_VI_ME, 302, 15, {"23/ME/230"}, 300),  # lone row: 7 pass grades on 27 credits, TC 23, SGPA 8.37 = 226/27
])
def test_real_sem6_sheets_ae324m_zeroed_by_dtu(sha_name, n_students, n_zeroed, other_inconsistent, checked,
                                               monkeypatch):
    """Every non-AE student passing AE324m has printed SGPA = (Σgp·cr − AE324m's points) / all credits
    and TC = credits − 4 (23/CS/019: O,O,A+,O,A+,O,O → 262/27 = 9.70, printed 8.22 = 222/27, TC 23).
    The grades are parsed correctly; the rows are DTU contradictions, never re-appear rows."""
    from resultpipe import validate

    doc = _parse_raw(sha_name, monkeypatch)
    assert len(doc.students) == n_students
    with_ae = [s for s in doc.students if any(x.subject_code == "AE324m" for x in s.subjects)]
    assert len(with_ae) == n_zeroed
    assert all(s.extra.get("dtu_inconsistent", {}).get("zeroed_course") == "AE324m" for s in with_ae)
    assert not any(s.extra.get("partial") for s in with_ae)
    bad = validate.inconsistent_rows(doc)
    # zeroed-course rows keep DTU's official totals (owner's decision) — only real one-offs remain
    assert {r for r, _ in bad} == other_inconsistent
    rep = validate.validate(doc)
    sg = next(c for c in rep.checks if c.name == "sgpa_recompute")
    assert sg.data["checked"] == checked - n_zeroed
    assert round((1 - sg.data["match_rate"]) * (checked - n_zeroed)) == len(other_inconsistent)
    acc = next(c for c in rep.checks if c.name == "official_totals_accepted")
    assert acc.data["courses"] == {"AE324m": n_zeroed}
    if sha_name == _RAW_VI_CS:
        st = next(s for s in doc.students if s.roll_no == "23/CS/019")
        assert [(x.subject_code, x.grade, x.credits) for x in st.subjects] == [
            ("AE324m", "O", 4.0), ("CE202n", "O", 4.0), ("CS302", "A+", 4.0), ("CS304", "O", 4.0),
            ("CS326", "A+", 4.0), ("MG302", "O", 3.0), ("MOOC306", "O", 4.0)]
        assert (st.sgpa, st.credits_secured) == (8.22, 23.0)


def test_real_sem2_pe_sheet_backlog_rows_are_genuine(monkeypatch):
    """E26_BTECH_II_PE_1970: Sr.No 1–27 are 2023/2024-batch re-register rows, each listing only the
    re-taken subjects (23/PE/002: AM102 P on 4 credits, SGPA 5.70, TC 20); every 2025-batch row
    reproduces its SGPA. 27/103 = 26% inferred-partial rows trips validate's 25% partial_rows guard
    by design (approve with --force after review) — it is not a layout mis-parse."""
    from resultpipe import validate

    doc = _parse_raw(_RAW_II_PE, monkeypatch)
    assert len(doc.students) == 103 and doc.source.kind == "regular"
    partial = [s for s in doc.students if s.extra.get("partial")]
    assert len(partial) == 27 and {s.year_of_study for s in partial} == {"2023", "2024"}
    assert all(s.extra.get("partial_inferred") for s in partial)
    st = next(s for s in partial if s.roll_no == "23/PE/002")
    assert [(x.subject_code, x.grade, x.credits) for x in st.subjects] == [("AM102", "P", 4.0)]
    assert (st.sgpa, st.credits_secured) == (5.7, 20.0)
    regular = [s for s in doc.students if s.year_of_study == "2025"]
    assert len(regular) == 76 and not any(s.extra.get("partial") for s in regular)
    assert validate.inconsistent_rows(doc) == {}
    rep = validate.validate(doc)
    assert next(c for c in rep.checks if c.name == "sgpa_recompute").ok
    assert not next(c for c in rep.checks if c.name == "partial_rows").ok
