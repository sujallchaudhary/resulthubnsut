"""
Tests for the NSUT adapter (resultpipe/colleges/nsut*.py).

* Layout parser on a synthetic page built from the real gazette geometry (fast, always runs).
* Notice classification / Drive-path helpers on real notice titles.
* discover() / fetch() with the network replaced by fakes.
* parse() on the real 2025-26 gazettes (skipped when the reference PDFs are not mounted).

No test touches the network or any MongoDB.
"""

from __future__ import annotations

import sys
import types
from datetime import datetime
from pathlib import Path

import pytest

from resultpipe.colleges import nsut
from resultpipe.colleges import nsut_gazette as gz
from resultpipe.colleges import nsut_notices as nt
from resultpipe.models import SourceItem

# --------------------------------------------------------------------------------------
# Synthetic gazette page (coordinates copied from "Gazette Report B Tech Sem 3 2025-26.pdf")
# --------------------------------------------------------------------------------------

CHAR_W = 4.24  # average glyph width of the gazette font (pt)
SUB_X = [221.2, 339.3, 457.4]  # "Sub" / subject-code / "Cr" column centres
GR_X = [258.1, 376.2, 494.3]
GP_X = [277.3, 395.4, 513.5]
CRP_X = [299.4, 417.5, 535.6]
TOT_CR_X, TOT_CRP_X, SGPA_X, CS_X = 577.0, 620.0, 660.0, 690.0


def w(text: str, cx: float, top: float, left: bool = False) -> dict:
    """A pdfplumber-like word; centred on cx unless left=True (then cx is x0)."""
    width = CHAR_W * len(text)
    x0 = cx if left else cx - width / 2
    return {"text": text, "x0": x0, "x1": x0 + width, "top": top, "bottom": top + 7}


def words_line(text: str, x0: float, top: float) -> list[dict]:
    out, x = [], x0
    for t in text.split():
        out.append(w(t, x, top, left=True))
        x += CHAR_W * (len(t) + 1)
    return out


def header(top: float = 138.0) -> list[dict]:
    ws = words_line(
        "The Result of the following candidates of B.Tech. - Semester: 3 - BIOLOGICAL SCIENCES AND "
        "ENGINEERING - BIO TECHNOLOGY examination held in - NOV - DEC - 2025 is shown here under:-",
        30,
        top,
    )
    y_sub, y_hdr, y_cr = top + 13.6, top + 17.7, top + 21.8
    ws += [w("Name", 146.8, y_sub)] + [w("Sub", x, y_sub) for x in SUB_X]
    ws += [w("Sl", 38.4, y_hdr), w("Roll", 67.5, y_hdr), w("No", 84.4, y_hdr)]
    for i in range(3):
        ws += [w("GR", GR_X[i], y_hdr), w("GP", GP_X[i], y_hdr), w("CRP", CRP_X[i], y_hdr)]
    ws += [w("TOT", TOT_CR_X - 8, y_hdr), w("CR", TOT_CR_X + 9, y_hdr)]
    ws += [w("TOT", TOT_CRP_X - 10, y_hdr), w("CRP", TOT_CRP_X + 9, y_hdr)]
    ws += [w("SGPA", SGPA_X, y_hdr), w("CS", CS_X, y_hdr)]
    ws += words_line("Father's Name", 119.3, y_cr) + [w("Cr", x, y_cr) for x in SUB_X]
    return ws


def student(
    top: float,
    sl: str,
    roll: str,
    name: str,
    father: str,
    subjects: list[tuple[str, str, str, str, str]],  # (code, GR, GP, CRP, Cr)
    totals: tuple[str, str, str, str],
    name_lines: int = 1,
) -> list[dict]:
    """One student record: name line (top-4.1), roll line (top), father line (top+4.1)."""
    ws: list[dict] = []
    if name_lines == 2:
        first, second = name.split(" ", 1)
        ws += words_line(first, 102.4, top - 8.2) + words_line(second, 102.4, top - 4.1)
    else:
        ws += words_line(name, 102.4, top - 4.1)
    ws += [w(sl, 38.4, top), w(roll, 73.85, top)]
    ws += words_line(father, 102.4, top + 4.1)
    for i, (code, gr, gp, crp, cr) in enumerate(subjects):
        ws += [w(code, SUB_X[i], top - 4.1), w(cr, SUB_X[i], top + 4.1)]
        ws += [w(gr, GR_X[i], top), w(gp, GP_X[i], top), w(crp, CRP_X[i], top - (0.9 if "*" in crp else 0))]
    for x, val in zip((TOT_CR_X, TOT_CRP_X, SGPA_X, CS_X), totals):
        ws.append(w(val, x, top))
    return ws


def synthetic_page() -> list[dict]:
    ws = header()
    # 1: plain passing row
    ws += student(177.4, "1", "2024UBT1002", "PULKIT SINGH", "SHRIPAL SINGH",
                  [("BTBTC301", "C", "5", "20", "4"), ("FCFO0301", "A", "8", "16", "2"), ("VANH0301", "A+", "9", "0", "0")],
                  ("6", "36", "6.00", "6"))
    # 2: failing row (the text-flow "wrapped" case) with a 0-credit F
    ws += student(199.1, "2", "2024UBT1003", "NITIN DANGI", "LOKESH KUMAR",
                  [("BTBTC301", "F", "0", "0*", "4"), ("FCFO0301", "A", "8", "16", "2"), ("VANM0303", "F", "0", "0*", "0")],
                  ("6", "16", "2.67", "2"))
    # 3: name over two lines + very long father's name running into the subject area
    ws += student(225.0, "3", "2024UBT1004", "VIVEK KUMAR PAL", "DHAN SINGH PAL MAHARAJ SINGH CHAUHAN",
                  [("BTBTC301", "O", "10", "40", "4"), ("FCFO0301", "B+", "7", "14", "2"), ("VANH0301", "B", "6", "0", "0")],
                  ("6", "54", "9.00", "6"), name_lines=2)
    # 4: result later for everything
    ws += student(250.0, "4", "2024UBT1005", "ANKITA RANI", "PREM PRASAD",
                  [("BTBTC301", "RL", "RL", "RL", "4"), ("FCFO0301", "RL", "RL", "RL", "2")],
                  ("6", "RL", "RL", "RL"))
    # 5: a 2021 back-paper student (outside BATCH_YEARS)
    ws += student(272.0, "5", "2021UBT1999", "OLD STUDENT", "SOMEONE",
                  [("BTBTC301", "D", "4", "16", "4")], ("4", "16", "4.00", "4"))
    ws += words_line("* - Essential Re-Register, RL - Result Later if Necessary", 31.4, 290.0)
    ws += words_line("Contd...", 1134.4, 300.0)
    return ws


def test_layout_detects_columns_and_header():
    layout, reason = gz.find_layout(synthetic_page(), 1, 842.0)
    assert reason == "" and layout is not None
    assert layout.semester == 3 and layout.program == "B.Tech."
    assert layout.department == "BIOLOGICAL SCIENCES AND ENGINEERING"
    assert layout.branch_name == "BIO TECHNOLOGY"
    assert layout.session == "NOV-DEC-2025"
    assert len(layout.groups) == 3
    assert layout.tot_cr_x == pytest.approx(TOT_CR_X, abs=3)


def test_parse_page_extracts_every_field():
    rows, reason = gz.parse_page(synthetic_page(), 1, 842.0)
    assert reason == ""
    assert [r.roll_no for r in rows] == ["2024UBT1002", "2024UBT1003", "2024UBT1004", "2024UBT1005", "2021UBT1999"]
    assert all(not r.issues for r in rows), [r.issues for r in rows]
    r1 = rows[0]
    assert r1.name == "PULKIT SINGH" and r1.sl == "1"
    assert [(s.code, s.grade, s.gp, s.crp, s.cr) for s in r1.subjects] == [
        ("BTBTC301", "C", "5", "20", "4"),
        ("FCFO0301", "A", "8", "16", "2"),
        ("VANH0301", "A+", "9", "0", "0"),
    ]
    assert (r1.tot_cr, r1.tot_crp, r1.sgpa, r1.cs) == ("6", "36", "6.00", "6")
    assert rows[1].subjects[0].crp == "0*"
    assert rows[2].name == "VIVEK KUMAR PAL"  # two-line name joined, father's name ignored


def test_parse_converts_validates_and_filters(tmp_path, monkeypatch):
    pdf = tmp_path / "fake.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(nsut, "_text_chars", lambda p, sample_pages=3: 10_000)
    monkeypatch.setattr(gz, "iter_page_words", lambda path: iter([(1, synthetic_page(), 842.0)]))
    item = SourceItem(college="nsut", source_id="x", title="t", semester=3, kind="regular",
                      meta={"academic_year": "2025-26"})
    doc = nsut.parse(pdf, item)

    assert [s.roll_no for s in doc.students] == ["2024UBT1002", "2024UBT1003", "2024UBT1004"]
    assert doc.exam_session == "NOV-DEC-2025"
    s1, s2, s3 = doc.students
    assert (s1.branch_code, s1.year_of_study, s1.semester) == ("UBT", "2024", 3)
    assert (s1.sgpa, s1.credits_registered, s1.credits_secured, s1.total_credit_points) == (6.0, 6.0, 6.0, 36.0)
    assert [(x.subject_code, x.grade, x.grade_points, x.credits, x.credits_source) for x in s1.subjects] == [
        ("BTBTC301", "C", 5.0, 4.0, "printed"),
        ("FCFO0301", "A", 8.0, 2.0, "printed"),
        ("VANH0301", "A+", 9.0, 0.0, "printed"),  # 0-credit value-added course kept
    ]
    for s in doc.students:
        assert all(s.extra["checks"].values()), (s.roll_no, s.extra)
        assert s.extra["row_type"] == "regular"
    assert s2.subjects[0].extra["failed"] is True and s2.subjects[2].extra["failed"] is True
    assert s2.credits_secured == 2.0
    # RL row skipped and out-of-batch row dropped, both recorded
    assert any("result-later" in w and "2024UBT1005" in w for w in doc.warnings)
    assert any("outside BATCH_YEARS" in w and "2021×1" in w for w in doc.warnings)


def test_parse_flags_arithmetic_mismatch(tmp_path, monkeypatch):
    page = header() + student(
        177.4, "1", "2024UBT1002", "PULKIT SINGH", "SHRIPAL SINGH",
        [("BTBTC301", "C", "5", "20", "4")], ("4", "24", "5.00", "4"),  # TOT CRP should be 20; 24/4 != 5.00
    ) + words_line("* - Essential Re-Register", 31.4, 290.0)
    pdf = tmp_path / "fake.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(nsut, "_text_chars", lambda p, sample_pages=3: 10_000)
    monkeypatch.setattr(gz, "iter_page_words", lambda path: iter([(1, page, 842.0)]))
    doc = nsut.parse(pdf, SourceItem(college="nsut", source_id="x", title="t", semester=3))
    checks = doc.students[0].extra["checks"]
    assert checks["crp_sum"] is False and checks["sgpa"] is False and checks["tot_cr"] is True
    assert any(w.startswith("2024UBT1002") and "TOT CRP" in w for w in doc.warnings)


def test_backlog_rows_are_marked(tmp_path, monkeypatch):
    page = header() + student(
        177.4, "1", "2023UBT1050", "OLDER STUDENT", "X", [("BTBTC301", "D", "4", "16", "4")], ("4", "16", "4.00", "4"),
    ) + words_line("* - Essential Re-Register", 31.4, 290.0)
    pdf = tmp_path / "fake.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(nsut, "_text_chars", lambda p, sample_pages=3: 10_000)
    monkeypatch.setattr(gz, "iter_page_words", lambda path: iter([(1, page, 842.0)]))
    doc = nsut.parse(pdf, SourceItem(college="nsut", source_id="x", title="t", semester=3,
                                     meta={"academic_year": "2025-26"}))
    st = doc.students[0]
    assert st.extra["row_type"] == "backlog" and st.extra["expected_batch"] == "2024"


def test_scanned_pdf_without_ocr_module_raises(tmp_path, monkeypatch):
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(nsut, "_text_chars", lambda p, sample_pages=3: 0)
    monkeypatch.setitem(sys.modules, "resultpipe.ocr", None)  # import → ImportError
    with pytest.raises(nsut.NsutParseError, match="scanned PDF"):
        nsut.parse(pdf, SourceItem(college="nsut", source_id="x", title="t"))


def test_scanned_pdf_ocr_failure_raises(tmp_path, monkeypatch):
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(nsut, "_text_chars", lambda p, sample_pages=3: 0)
    fake = types.ModuleType("resultpipe.ocr")

    def boom(path):
        raise RuntimeError("no backend")

    fake.ensure_text_layer = boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "resultpipe.ocr", fake)
    import resultpipe

    monkeypatch.setattr(resultpipe, "ocr", fake, raising=False)
    with pytest.raises(nsut.NsutParseError, match="OCR failed"):
        nsut.parse(pdf, SourceItem(college="nsut", source_id="x", title="t"))


# --------------------------------------------------------------------------------------
# Notice classification / helpers (real titles from the NSUT notice board)
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title, kind, ay, parity, sems, lateral",
    [
        ("Gazette Reports for Result of 2025-26 ODD Sem: B Tech (1st, 3rd, 5th, and 7th Sem)", "regular", "2025-26", "odd", [1, 3, 5, 7], None),
        ("Gazette Reports for Result of 2025-26 ODD Sem: B Tech - Lateral (1st, and 3rd Sem)", "lateral", "2025-26", "odd", [1, 3], True),
        ("Gazette Report for Results of 2025-26 EVEN Sem: All Degree - All Semester", "regular", "2025-26", "even", [], None),
        ("Gazette Report for Results of 2025-26 EVEN Sem: B Tech 8th; M Tech 2nd; MA 2nd, 4th; MBA 2nd, 4th; M Sc 2nd, 4th; Ph D 2nd, 4th, 6th Sem", "regular", "2025-26", "even", [8], None),
        ("Gazette Reports for Result of 2024-25 ODD Sem: BBA (5th Sem) ; B Des (1st Sem, 3rd Sem, 5th Sem, 7th Sem) ; B Tech (3rd Sem, 5th Sem, 7th Sem)", "regular", "2024-25", "odd", [3, 5, 7], None),
        ("Gazette Reports for Result of 2024-25 ODD Sem: B Tech (1st Sem); BBA - HONOURS (1st Sem), BBA Backlog (1st Sem and 3rd Sem)", "regular", "2024-25", "odd", [1], None),
        ("Gazette Report for Result of 2024-25 EVEN Sem: B Tech, B Tech (Lateral), B Des, B Arch, BBA (2nd, 4th Sem Backlog)", "regular", "2024-25", "even", [], None),
        ("Gazette Report for result of B Tech 2nd Semester Year 2022-23", "regular", "2022-23", None, [2], None),
        ("Result (Phase - 2) of Make-up Examination 2025-26", "reappear", "2025-26", None, [], None),
        ("Result Phase - 4 (Final) of Summer Semester Year 2025-26", "supplementary", "2025-26", None, [], None),
        ("Rectified Result of Summer Semester Year 2022-23", "revised", "2022-23", None, [], None),
        ("Gazette Reports for Result of 2023-34 EVEN Sem: B Tech (2nd Sem)", "regular", "2023-24", "even", [2], None),
    ],
)
def test_classify_btech_notices(title, kind, ay, parity, sems, lateral):
    info = nt.classify_notice(title)
    assert info is not None
    assert (info.kind, info.academic_year, info.parity, info.semesters, info.lateral) == (kind, ay, parity, sems, lateral)


@pytest.mark.parametrize(
    "title",
    [
        "Ph.D. Viva-Voce Defence Result Notification of Ms. Divya Gupta",
        "Rectified Result M Tech Sem IV 2022-23",
        "Gazette Report for result of BBA 2nd Semester Year 2022-23",
        "Gazette Reports for Result of 2025-26 ODD Sem: B Arch (1st, 3rd, 5th, 7th and 9th Sem) ; MA (1st, 3rd Sem)",
        "Rectified Result of Santosh Sahani (2022PME6716) Sem 1 Academic Year 2023-24",
        "REVISED RESULT OF AYUSH MEENA ROLL NO 2017UEC2170 7TH SEMESTER EXAMINATION NOV-DEC 2021",
        "Revised Consolidate Result of B.E. ICE, IT, ECE Examination held in March 2023 of NSIT Students",
        "Last Date for submitting grievance related to results of 2022-23, 2nd Sem (B Tech, B Arch and BBA)",
        "Main Campus - Seating Plan (End Sem) Theory Examination | 09-12-2026 | Shift: 2",
        "REVISED DATE-SHEET FOR THE SUMMER SEMESTER (MID SEM) THEORY EXAMINATION – JUNE, 2023 NSUT",
    ],
)
def test_classify_rejects_non_btech_results(title):
    assert nt.classify_notice(title) is None


def test_name_and_path_helpers():
    assert nt.semester_from_name("Gazette Report B Tech Sem 3 2025-26.pdf") == 3
    assert nt.semester_from_name("Gazette Report Result B Tech 2nd Sem 2023-24.pdf") == 2
    assert nt.semester_from_name("Gazette Report B Tech 3th Sem 2024-25.pdf") == 3
    assert nt.semester_from_name("Gazette Report B Tech Lateral 1st  Sem 2024-25.pdf") == 1
    assert nt.btech_folder("B Tech/Gazette Report B Tech Sem 3 2025-26.pdf") == "B Tech"
    assert nt.btech_folder("B Tech Lateral/Gazette Report B Tech Lateral Sem 3 2025-26.pdf") == "B Tech Lateral"
    assert nt.btech_folder("M Tech/Gazette Report M Tech Sem 1 2025-26.pdf") is None
    assert nt.btech_folder("B Arch/B Arch 2nd Sem Result 2025-26.pdf") is None
    assert nt.normalize_academic_year("Gazette Report B Tech Sem 3 2025-26.pdf") == "2025-26"


NOTICES_HTML = """
<table>
<tr class=plum_head><td><b>Date</b></td><td colspan=2><b>Subject</b></td></tr>
<tr><td nowrap><font size=3>20-01-2026 </font></td><td colspan=2><a href="https://drive.google.com/drive/folders/FOLDERodd2025abc" target=_BLANK><font size=3>Gazette Reports for Result of 2025-26 ODD Sem: B Tech - Lateral (1st, and 3rd Sem)</font></a><br><font size=1><b>Published By: X, EXAMINATION SECTION</b></font></td></tr>
<tr><td colspan=3><hr></td></tr>
<tr><td nowrap><font size=3>14-01-2026 </font></td><td colspan=2><a href="https://drive.google.com/drive/folders/FOLDERodd2025abc"><font size=3>Gazette Reports for Result of 2025-26 ODD Sem: B Tech (1st, 3rd, 5th, and 7th Sem)</font></a></td></tr>
<tr><td nowrap><font size=3>31-07-2026 </font></td><td colspan=2><a href="https://drive.google.com/file/d/FILEmakeup1234567/view?usp=sharing"><font size=3>Result (Phase - I) of Make-up Examination 2025-26</font></a></td></tr>
<tr><td nowrap><font size=3>11-12-2026 </font></td><td colspan=2><a href="https://www.imsnsit.org/imsnsit/plum_url.php?abc"><font size=3>Ph.D. Viva-Voce Defence Result Notification of Ms. X</font></a></td></tr>
</table>
"""


def test_parse_notices_html():
    rows = nt.parse_notices_html(NOTICES_HTML)
    assert len(rows) == 4
    assert rows[0].date == datetime(2026, 1, 20, tzinfo=nt.IST)
    assert rows[0].title.startswith("Gazette Reports for Result of 2025-26 ODD Sem: B Tech - Lateral")
    assert rows[0].href == "https://drive.google.com/drive/folders/FOLDERodd2025abc"
    assert "EXAMINATION SECTION" in rows[0].published_by


def test_discover_emits_one_item_per_btech_pdf(monkeypatch):
    monkeypatch.setattr(nt, "fetch_notices", lambda sess, include_archive=False: nt.parse_notices_html(NOTICES_HTML))
    listed: list[str] = []

    def lister(folder_id: str) -> list[tuple[str, str]]:
        listed.append(folder_id)
        return [
            ("id-sem1", "B Tech/Gazette Report B Tech Sem 1 2025-26.pdf"),
            ("id-sem3", "B Tech/Gazette Report B Tech Sem 3 2025-26.pdf"),
            ("id-lat3", "B Tech Lateral/Gazette Report B Tech Lateral Sem 3 2025-26.pdf"),
            ("id-mtech", "M Tech/Gazette Report M Tech Sem 1 2025-26.pdf"),
            ("id-barch", "B Arch/Gazette Report BARCH Sem 1 2025-26.pdf"),
        ]

    sess = nt.PoliteSession(delay_s=0)
    items = nsut.discover({"id-sem1"}, session=sess, folder_lister=lister)
    by_id = {i.source_id: i for i in items}
    assert listed == ["FOLDERodd2025abc"]  # shared folder listed once
    assert set(by_id) == {"id-sem3", "id-lat3", "FILEmakeup1234567"}  # seen id + non-B.Tech skipped

    sem3 = by_id["id-sem3"]
    assert (sem3.kind, sem3.semester, sem3.college) == ("regular", 3, "nsut")
    assert sem3.published_at == datetime(2026, 1, 14, tzinfo=nt.IST)
    assert sem3.meta["academic_year"] == "2025-26" and sem3.meta["parity"] == "odd"
    assert sem3.meta["drive_path"] == "B Tech/Gazette Report B Tech Sem 3 2025-26.pdf"
    assert sem3.meta["folder_url"].endswith("FOLDERodd2025abc")

    lat = by_id["id-lat3"]
    assert lat.kind == "lateral" and lat.semester == 3
    assert lat.published_at == datetime(2026, 1, 20, tzinfo=nt.IST)  # the lateral notice, not the regular one

    mk = by_id["FILEmakeup1234567"]
    assert mk.kind == "reappear" and mk.meta["link_type"] == "drive_file"


def test_fetch_is_idempotent_and_validates_pdf(tmp_path, monkeypatch):
    import gdown

    calls: list[str] = []

    def fake_download(id: str, output: str, quiet: bool, use_cookies: bool):
        calls.append(id)
        Path(output).write_bytes(b"%PDF-1.7\n...")
        return output

    monkeypatch.setattr(gdown, "download", fake_download)
    item = SourceItem(college="nsut", source_id="1AbCdEf", title="t", meta={"link_type": "drive_folder_file"})
    p1 = nsut.fetch(item, tmp_path)
    p2 = nsut.fetch(item, tmp_path)
    assert p1 == p2 == tmp_path / "1AbCdEf.pdf" and calls == ["1AbCdEf"]
    assert not list(tmp_path.glob("*.part"))

    def html_download(id: str, output: str, quiet: bool, use_cookies: bool):
        Path(output).write_bytes(b"<html>quota exceeded</html>")
        return output

    monkeypatch.setattr(gdown, "download", html_download)
    with pytest.raises(RuntimeError, match="not a PDF"):
        nsut.fetch(SourceItem(college="nsut", source_id="2Bad", title="t"), tmp_path)
    assert not (tmp_path / "2Bad.pdf").exists()


# --------------------------------------------------------------------------------------
# Real gazettes (2025-26 text PDFs)
# --------------------------------------------------------------------------------------


def _real(nsut_pdf_dir: Path, rel: str) -> Path:
    p = nsut_pdf_dir / rel
    if not p.exists():
        pytest.skip(f"{p} not available")
    return p


def test_real_sem3_gazette(nsut_pdf_dir):
    pdf = _real(nsut_pdf_dir, "2025-2026/odd/Gazette Report B Tech Sem 3 2025-26.pdf")
    item = SourceItem(college="nsut", source_id="1pzcrK3QigwxFTt9hkEzlDq2GDv3-1bSy", title="sem3",
                      semester=3, meta={"academic_year": "2025-26"})
    doc = nsut.parse(pdf, item)
    assert len(doc.students) == 2511
    assert doc.exam_session == "NOV-DEC-2025"
    assert all(all(s.extra["checks"].values()) for s in doc.students)
    assert sum(s.extra["row_type"] == "backlog" for s in doc.students) == 469
    by_roll = {s.roll_no: s for s in doc.students}
    s = by_roll["2024UBT1003"]  # failing row in the wrapped layout, with a 0-credit F
    assert (s.name, s.sgpa, s.credits_registered, s.credits_secured, s.total_credit_points) == (
        "NITIN DANGI", 7.27, 22.0, 22.0, 160.0)
    assert {x.subject_code: (x.grade, x.credits) for x in s.subjects} == {
        "BTBTC301": ("A", 4.0), "BTBTC302": ("C", 4.0), "BTBTC303": ("A", 4.0), "BTBTC304": ("B+", 4.0),
        "BTITC305": ("A", 4.0), "FCFO0301": ("A", 2.0), "VANM0303": ("F", 0.0)}
    assert all(s.year_of_study in ("2022", "2023", "2024", "2025", "2026") for s in doc.students)


def test_real_sem8_gazette_eight_credit_projects(nsut_pdf_dir):
    pdf = _real(nsut_pdf_dir, "2025-2026/even/Gazette Report B Tech Sem 8 2025-26.pdf")
    doc = nsut.parse(pdf, SourceItem(college="nsut", source_id="sem8", title="sem8", semester=8,
                                     meta={"academic_year": "2025-26"}))
    assert len(doc.students) == 1943
    assert all(all(s.extra["checks"].values()) for s in doc.students)
    s = {x.roll_no: x for x in doc.students}["2022UMV7651"]
    assert {x.subject_code: (x.grade, x.credits) for x in s.subjects} == {
        "EONH007": ("A+", 4.0), "MVMWC23": ("A", 8.0), "MVMWE53": ("C", 4.0)}
    assert s.sgpa == 7.5


def test_real_lateral_gazette_uses_programme_semester():
    pdf = Path(__file__).resolve().parent.parent / "data/raw/nsut/18T4AzONlWr-yG-q7QCL0XnFcTslQ0AY2.pdf"
    if not pdf.exists():
        pytest.skip("lateral sample not downloaded")
    item = SourceItem(college="nsut", source_id=pdf.stem, title="B Tech Lateral Sem 3 2025-26", kind="lateral",
                      semester=3, meta={"academic_year": "2025-26", "program_folder": "B Tech Lateral"})
    doc = nsut.parse(pdf, item)
    assert len(doc.students) == 33
    assert {(s.semester, s.extra["printed_semester"], s.is_lateral, s.extra["row_type"]) for s in doc.students} == {
        (5, 3, True, "regular")}
    assert all(all(s.extra["checks"].values()) for s in doc.students)
