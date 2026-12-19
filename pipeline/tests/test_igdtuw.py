"""
Tests for the IGDTUW adapter (resultpipe/colleges/igdtuw*.py).

* Title classification runs over ~1,000 real titles captured from the portal
  (tests/fixtures/igdtuw_list_rows.json) plus hand-labelled cases.
* Listing / fetch logic is tested with a fake portal and a fake `requests.get` (no network).
* The x-coordinate table parser is tested on synthetic word boxes, and on real PDFs cached under
  data/raw/igdtuw/ when they are available (skipped otherwise).
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from resultpipe import config
from resultpipe.colleges import igdtuw, igdtuw_portal
from resultpipe.colleges.igdtuw_pdf import Column, _PageLayout, _parse_rows
from resultpipe.colleges.igdtuw_titles import branch_from_programme, classify_title, find_branches
from resultpipe.models import SourceItem

FIXTURES = Path(__file__).parent / "fixtures"
LIST_ROWS = json.loads((FIXTURES / "igdtuw_list_rows.json").read_text())
RAW = config.RAW_DIR / "igdtuw"
DB_BRANCHES = {"AIML", "CSE", "CSE-AI", "DMAM", "ECE", "ECE-AI", "IT", "MAE", "MC"}


# =============================================================================================
# Title classification
# =============================================================================================
# (title, is_btech, kind, semester, branch, lateral)
LABELLED = [
    ("B.Tech CSE 5th Semester Result December 2025", True, "regular", 5, "CSE", False),
    ("B.Tech Mathematics and Computing 1st Semester Result December 2025", True, "regular", 1, "MC", False),
    ("B. Tech - M&C 2nd Sem 2026", True, "regular", 2, "MC", False),
    ("B. Tech - CSE_AI 2nd Sem 2026", True, "regular", 2, "CSE-AI", False),
    ("B.Tech_CSEAI_4th sem_May 2026.pdf", True, "regular", 4, "CSE-AI", False),
    ("B.Tech_ECEAI_4th sem_May 2026.pdf", True, "regular", 4, "ECE-AI", False),
    ("B.Tech LE ECE & AI 4th Semester  Result May 2025", True, "lateral", 4, "ECE-AI", True),
    ("B.Tech_LE_CSE_4th sem_May 2026.pdf", True, "lateral", 4, "CSE", True),
    ("B.Tech. ECE-AI-LE 6th Semester Result May 2025", True, "lateral", 6, "ECE-AI", True),
    ("B.Tech. IT-LE 6th Semester Result May 2025", True, "lateral", 6, "IT", True),
    ("B.Tech IT Lateral Entry 4th Semester Result", True, "lateral", 4, "IT", True),
    ("Result of LE BTech DMAM 3rd Semester", True, "lateral", 3, "DMAM", True),
    ("B.Tech AI ML LE 5th Semester Result December 2025", True, "lateral", 5, "AIML", True),
    ("LE_B. Tech MAE 8th sem (2023-2026), May 2026.", True, "lateral", 8, "MAE", True),
    ("B. Tech CSE_AI 8th sem (2022-2026), May 2026.", True, "regular", 8, "CSE-AI", False),
    ("v1_B.Tech_CSE_AI_6th sem_may 2026.pdf", True, "regular", 6, "CSE-AI", False),
    ("Result of BTech  AI &amp; ML 1st Semester DEC 2023", True, "regular", 1, "AIML", False),
    ("B.Tech AI&Ml 2nd semester reappear result May 2024", True, "reappear", 2, "AIML", False),
    ("LE_B.Tech_DMAM_4th_RE_May 2026", True, "reappear", 4, "DMAM", True),
    ("B.Tech_2nd_ECE_AI_RE_MAY 2026.pdf", True, "reappear", 2, "ECE-AI", False),
    ("B.Tech. CSE 2nd, 4th and 6th Semester Re- Appear Result May 2025", True, "reappear", None, "CSE", False),
    ("B.Tech IT 3rd Semester Reappear_dec 2022", True, "reappear", 3, "IT", False),
    ("END TERM REAPPEAR RESULT B.TECH( IT)3rd SEMESTER, Sep-Dec 2022", True, "reappear", 3, "IT", False),
    ("B.Tech MAE-AI 8th Semester Suppltmentary Exam Result August 2025", True, "supplementary", 8, "MAE", False),
    ("BTech CSE AI 3rd Semester Supplementary June 2024", True, "supplementary", 3, "CSE-AI", False),
    ("Lateral Entry BTech DMAM AI 3rd Semester Supplementary June 2024", True, "supplementary", 3, "DMAM", True),
    ("Supplementary Result January 2023, B.Tech ECE AI 2nd Sem", True, "supplementary", 2, "ECE-AI", False),
    ("B.Tech_CSE_2nd_Revised_May_2026.pdf", True, "revised", 2, "CSE", False),
    ("Revised Result of BTech ECE AI 3rd Semester DEC 2023", True, "revised", 3, "ECE-AI", False),
    ("Regular Result of B. Tech ECE 6th semester, May 2023", True, "regular", 6, "ECE", False),
    # generic multi-programme documents: B.Tech sections filtered in parse()
    ("Supplementary RESULT July 2026 Part 1", True, "supplementary", None, None, False),
    ("Reappear Result December 2025", True, "reappear", None, None, False),
    ("REVISED RESULT December 2025", True, "revised", None, None, False),
    ("Revision of Result, December 2024 Examination", True, "revised", None, None, False),
    ("Additional Supplementary Examination Result, July 2023", True, "supplementary", None, None, False),
    # individual students: included only when clearly B.Tech; merged as "revised"
    ("Bhavika_B.Tech_CSE_4th_May_2026.pdf", True, "revised", 4, "CSE", False),
    ("Sakshi Raj  RL BTech DMAM 7th Semester Dec 2023 Result", True, "revised", 7, "DMAM", False),
    ("Supplementary Result of Tapashya", False, None, None, None, False),
    ("REVISED RESULT OF MS. TOSMI GOEL(02601042022).", False, None, None, None, False),
    ("Nimrah Khan – 1st Semester Result (May 2025)", False, None, None, None, False),
    ("8th semester REGULAR result of Ms. Shagun Gupta", False, None, None, None, False),
    # other programmes / not a semester result
    ("M.Tech CSE_4th sem_result(July 2026)", False, None, None, None, False),
    ("Direct_Ph.D (Summer) M.Tech IT 2ND sem (2025-2027), May 2026.", False, None, None, None, False),
    ("CSE Ph.D. CW May 2026 Result", False, None, None, None, False),
    ("Result B. Arch 8th sem(2022-2027), May 2026", False, None, None, None, False),
    ("Result B. Sc (Physics) 2nd  sem(2025-2028), May 2026", False, None, None, None, False),
    ("Result M. Plan 4th  sem( 2024-2026), May 2026", False, None, None, None, False),
    ("BBA 2nd Semester Result May 2025", False, None, None, None, False),
    ("M.B.A. MGMT  3th Sem Result December 2022", False, None, None, None, False),
    ("M.C.A. IT 1th Sem Result December 2022", False, None, None, None, False),
    ("MCA 1st Semester Result December 2024", False, None, None, None, False),
    ("Mid-Term Result B.Tech CSE 8th semester February 2023", False, None, None, None, False),
    ("Declaration of Results - NCC Enrolment 2025", False, None, None, None, False),
]


@pytest.mark.parametrize("title,is_btech,kind,semester,branch,lateral", LABELLED)
def test_classify_labelled_titles(title, is_btech, kind, semester, branch, lateral):
    info = classify_title(title)
    assert info.is_btech is is_btech, info.reason
    if is_btech:
        assert info.kind == kind
        assert info.semester == semester
        assert info.branch == branch
        assert info.lateral is lateral


def test_multi_semester_and_multi_branch_titles():
    info = classify_title("B.Tech. DMAM 2nd, 4th, 6th and 8th Semester Re- Appear Result May 2025")
    assert info.semesters == [2, 4, 6, 8] and info.semester is None
    info = classify_title(
        "Results of Reappear Exam, May 2023 for B. Tech ECE/CSE/CSE-AI/MAE/DMAM/IT, 4th semester"
    )
    assert info.is_btech and not info.individual
    assert info.branches == ["ECE", "CSE", "CSE-AI", "MAE", "DMAM", "IT"] and info.branch is None
    assert classify_title("B. Tech MAE 8th sem (2022-2026), May 2026.").batch_range == (2022, 2026)
    info = classify_title("Reappear Result of B.Tech/BBA/B.Arch 2nd Semester, July 2023 Examination")
    assert info.is_btech and info.mixed and info.semester == 2


def test_month_names_are_not_programmes():
    # "Result March 2023" must not read as "M.Arch"
    info = classify_title("B.Tech CSE_1st sem  Result March 2023")
    assert info.is_btech and not info.mixed and info.kind == "regular"


def test_find_branches_does_not_double_count_compound_branches():
    assert find_branches("CSE AI") == ["CSE-AI"]
    assert find_branches("ECE-AI-LE") == ["ECE-AI"]
    assert find_branches("ECE & AI") == ["ECE-AI"]
    assert find_branches("Mathematics and Computing") == ["MC"]
    assert find_branches("Result of Ritika") == []


@pytest.mark.parametrize(
    "programme,branch",
    [
        ("B.TECH CSE*", "CSE"),
        ("B.TECH CSE-AI*", "CSE-AI"),
        ("B.TECH ECE-AI*", "ECE-AI"),
        ("B.Tech (LE) CSE*", "CSE"),
        ("B.TECH Mathematics and Computing", "MC"),
        ("B.TECH AI & ML", "AIML"),
        ("B.TECH IT*", "IT"),
        ("B.Arch. AP*", None),
    ],
)
def test_branch_from_programme(programme, branch):
    assert branch_from_programme(programme) == branch


def test_fixture_titles_invariants():
    """Over every captured portal title: no other programme slips in, branches are DB codes."""
    excluded = re.compile(r"M\.?\s?Tech|Ph\.?\s?D|\bMBA\b|M\.B\.A|\bMCA\b|M\.C\.A|B\.?\s?Arch|\bBBA\b|B\.?\s?Sc\b|M\.?\s?Plan", re.I)
    btech = re.compile(r"\bB\s*\.?\s*Tech", re.I)
    n_btech = 0
    for row in LIST_ROWS:
        title = row["se_name"]
        info = classify_title(title)
        if excluded.search(title) and not btech.search(title):
            assert not info.is_btech, title
        if info.is_btech:
            n_btech += 1
            assert set(info.branches) <= DB_BRANCHES, title
            assert info.kind in {"regular", "lateral", "reappear", "supplementary", "revised"}, title
            assert all(1 <= s <= 8 for s in info.semesters), title
        elif btech.search(title) and "mid" not in title.lower():
            pytest.fail(f"B.Tech title rejected: {title!r} ({info.reason})")
    # 1,027 captured rows (Jan 2022 – Nov 2026); about half are B.Tech
    assert 450 <= n_btech <= 600


def test_row_to_item_fields():
    row = {
        "se_id": 2016,
        "se_name": "B.Tech CSE 5th Semester Result December 2025",
        "se_htaccess": "btech-cse-5th-semester-result-december-2025",
        "se_date": 1769771453,
        "se_start_date": 1769731200,
    }
    item = igdtuw.row_to_item(row)
    assert item is not None
    assert item.college == "igdtuw" and item.source_id == "2016" and item.program == "btech"
    assert item.url == "https://www.igdtuw.ac.in/exam/details/btech-cse-5th-semester-result-december-2025"
    assert item.published_at == datetime.fromtimestamp(1769771453, tz=timezone.utc)
    assert (item.kind, item.semester, item.branch_hint) == ("regular", 5, "CSE")
    # se_date 0 (seen on the portal) falls back to se_start_date
    item = igdtuw.row_to_item({**row, "se_date": 0})
    assert item.published_at == datetime.fromtimestamp(1769731200, tz=timezone.utc)
    assert igdtuw.row_to_item({**row, "se_name": "MBA 4th Semester Result"}) is None


# =============================================================================================
# Listing with a fake portal
# =============================================================================================
class FakePortal(igdtuw_portal.IgdtuwPortal):
    """Serves list pages from in-memory rows; mimics 30-row pages and shuffled equal timestamps."""

    def __init__(self, rows: list[dict], files: dict[int, list[dict]] | None = None):
        super().__init__()
        self.rows = rows
        self.files = files or {}
        self.calls: list[tuple] = []

    def open(self) -> None:  # no browser
        pass

    def close(self) -> None:
        pass

    def list_page(self, start_ts, end_ts, offset=0):
        self.calls.append(("list", start_ts, end_ts, offset))
        sel = [r for r in self.rows if start_ts <= r["se_start_date"] <= end_ts]
        sel.sort(key=lambda r: -r["se_start_date"])
        return sel[offset : offset + igdtuw_portal.PAGE_SIZE]

    def exam_files(self, se_id):
        self.calls.append(("files", int(se_id)))
        return self.files.get(int(se_id), [])


def _rows(n: int, start_ts: int, step: int, title: str = "B.Tech CSE 1st Semester Result") -> list[dict]:
    return [
        {"se_id": i, "se_name": f"{title} {i}", "se_htaccess": f"s{i}", "se_date": start_ts + i * step,
         "se_start_date": start_ts + i * step}
        for i in range(n)
    ]


def test_list_results_bisects_full_windows():
    base = 1_767_225_600  # 2026-01-01
    rows = _rows(95, base, 3_600 * 7)  # spread over ~4 weeks → needs bisection
    p = FakePortal(rows)
    got = p.list_results(base, base + 40 * 86_400)
    assert {r["se_id"] for r in got} == set(range(95))
    # bisection, not offset paging, for multi-day windows
    assert all(c[3] == 0 for c in p.calls)


def test_list_results_pages_within_a_single_busy_day():
    base = 1_767_225_600
    rows = _rows(70, base, 1)  # 70 rows within one minute
    p = FakePortal(rows)
    got = p.list_results(base, base + 3_600)
    assert len(got) == 70
    assert any(c[3] > 0 for c in p.calls)


def test_discover_filters_seen_and_non_btech():
    today = date(2026, 12, 18)
    ts = int(datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp())
    rows = [
        {"se_id": 1, "se_name": "B.Tech CSE 7th Semester Result December 2026", "se_htaccess": "a", "se_date": ts, "se_start_date": ts},
        {"se_id": 2, "se_name": "M.Tech CSE 1st Semester Result", "se_htaccess": "b", "se_date": ts, "se_start_date": ts},
        {"se_id": 3, "se_name": "B.Tech IT 7th Semester Result December 2026", "se_htaccess": "c", "se_date": ts, "se_start_date": ts},
        {"se_id": 4, "se_name": "B.Tech IT 7th Semester Result 2025", "se_htaccess": "d", "se_date": ts - 400 * 86_400, "se_start_date": ts - 400 * 86_400},
    ]
    items = igdtuw.discover({"3"}, portal=FakePortal(rows), today=today)
    assert [i.source_id for i in items] == ["1"]


def test_list_all_month_windows_are_contiguous():
    w = igdtuw._month_windows(date(2022, 12, 1), date(2023, 3, 15))
    assert len(w) == 4
    assert all(b[0] == a[1] + 1 for a, b in zip(w, w[1:]))
    assert w[0][0] == igdtuw._ts(date(2022, 12, 1)) and w[-1][1] == igdtuw._ts(date(2023, 3, 15), True)
    rows = [r for r in LIST_ROWS if r["se_start_date"] >= igdtuw._ts(date(2026, 1, 1))]
    items = igdtuw.list_all(date(2026, 1, 1), date(2026, 12, 31), portal=FakePortal(rows))
    assert items and all(i.program == "btech" for i in items)
    assert len({i.source_id for i in items}) == len(items)


# =============================================================================================
# Fetch (no network)
# =============================================================================================
class _Resp:
    def __init__(self, content: bytes, status: int = 200):
        self.content = content
        self.status_code = status
        self.headers = {"content-type": "application/pdf"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def _item(sid: str = "2016") -> SourceItem:
    return SourceItem(college="igdtuw", source_id=sid, title="B.Tech CSE 5th Semester Result December 2025")


def test_fetch_downloads_and_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REQUEST_DELAY_S", 0)
    got: list[str] = []
    monkeypatch.setattr(igdtuw.requests, "get", lambda url, **kw: got.append(url) or _Resp(b"%PDF-1.4 test"))
    portal = FakePortal([], files={2016: [
        {"up_fname": "1792727174", "up_ext": ".pdf"},
        {"up_fname": "99", "up_ext": ".pdf"},
    ]})
    path = igdtuw.fetch(_item(), tmp_path, portal=portal)
    assert path == tmp_path / "2016.pdf" and path.read_bytes().startswith(b"%PDF")
    assert (tmp_path / "2016__2.pdf").exists()
    assert igdtuw.extra_parts(path) == [tmp_path / "2016__2.pdf"]
    assert got == ["https://www.igdtuw.ac.in/IGDTUW/uploads/99.pdf",
                   "https://www.igdtuw.ac.in/IGDTUW/uploads/1792727174.pdf"]

    def boom(*a, **k):
        raise AssertionError("network used for a cached file")

    monkeypatch.setattr(igdtuw.requests, "get", boom)
    assert igdtuw.fetch(_item(), tmp_path, portal=FakePortal([])) == path


def test_fetch_rejects_non_pdf_and_missing_files(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REQUEST_DELAY_S", 0)
    monkeypatch.setattr(igdtuw.requests, "get", lambda url, **kw: _Resp(b"<html>"))
    portal = FakePortal([], files={1: [{"up_fname": "1", "up_ext": ".pdf"}]})
    with pytest.raises(igdtuw_portal.PortalError):
        igdtuw.fetch(_item("1"), tmp_path, portal=portal)
    assert not (tmp_path / "1.pdf").exists()
    with pytest.raises(igdtuw_portal.PortalError):
        igdtuw.fetch(_item("2"), tmp_path, portal=FakePortal([]))


# =============================================================================================
# x-coordinate row parser on synthetic word boxes
# =============================================================================================
def _w(text: str, x0: float, top: float, width: float | None = None) -> dict:
    width = width if width is not None else 5.0 * len(text)
    return {"text": text, "x0": x0, "x1": x0 + width, "top": top, "bottom": top + 8}


def test_parse_rows_aligns_sparse_grades_by_x():
    cols = [Column("BAS 109", 276.3, 308.7), Column("BAS 107", 321.3, 353.7), Column("BAI 110", 367.8, 397.2)]
    layout = _PageLayout(
        programme="B.TECH CSE-AI*", examination="December 2024", semester=1, declared="10-03-2025",
        header_bottom=173.4, enroll_x0=50.0, name_x0=115.0, sgpa_word=_w("SGPA", 235.0, 165.4, 22.7), columns=cols,
    )
    words = [
        # row 1: grade only in the 2nd column
        _w("1", 30.3, 192.9), _w("00601172023", 50.0, 192.9, 48.9), _w("ADEEBA", 115.0, 192.0), _w("KHAN", 158.4, 192.0),
        _w("5.83", 235.0, 192.0, 19.5), _w("B+", 332.5, 192.9, 10.0),
        # row 2: 1st and 3rd column, name wraps to a second line inside the row band
        _w("2", 30.3, 217.9), _w("03301172023", 50.0, 217.9, 48.9), _w("Bhavika", 115.0, 217.0), _w("Rolan", 160.0, 217.0),
        _w("Kumari", 115.0, 226.0), _w("4.52", 235.0, 217.0, 19.5), _w("D", 289.6, 217.9, 5.8), _w("F", 380.0, 217.9, 4.8),
        # footer
        _w("Page", 380.0, 560.0), _w("1", 405.0, 560.0), _w("of", 412.0, 560.0), _w("1", 425.0, 560.0),
    ]
    warnings: list[str] = []
    rows = _parse_rows(words, layout, 1, warnings)
    assert [r.roll_no for r in rows] == ["00601172023", "03301172023"]
    assert rows[0].grades == {"BAS 107": "B+"} and rows[0].name == "ADEEBA KHAN" and rows[0].sgpa_raw == "5.83"
    assert rows[1].grades == {"BAS 109": "D", "BAI 110": "F"}
    assert rows[1].name == "Bhavika Rolan Kumari" and rows[1].sr_no == "2"
    assert warnings == []


# =============================================================================================
# Real PDFs (cached by fetch under data/raw/igdtuw/; skipped when absent)
# =============================================================================================
def _real(sid: int, title: str) -> tuple[Path, SourceItem]:
    path = RAW / f"{sid}.pdf"
    if not path.exists():
        pytest.skip(f"IGDTUW PDF {path} not downloaded")
    row = next((r for r in LIST_ROWS if r["se_id"] == sid), None)
    item = igdtuw.row_to_item(row) if row else None
    return path, item or SourceItem(college="igdtuw", source_id=str(sid), title=title)


def test_real_regular_cse_sem5():
    path, item = _real(2016, "B.Tech CSE 5th Semester Result December 2025")
    doc = igdtuw.parse(path, item)
    assert len(doc.students) == 229 and doc.semesters == {5} and doc.warnings == []
    assert doc.exam_session == "December 2025"
    s = doc.students[0]
    assert (s.roll_no, s.name, s.branch_code, s.year_of_study, s.sgpa) == (
        "00101012023", "AABHA BHANDARI", "CSE", "2023", 7.59)
    assert [(x.subject_code, x.grade, x.grade_points) for x in s.subjects] == [
        ("BIT 301", "B+", 8), ("BAS 301", "B", 7), ("BCS 303", "B+", 8), ("HMC 301", "A", 9),
        ("BCS 353", "B+", 8), ("GEC 301", "C+", 6), ("BCS 301", "B", 7)]
    assert all(len(st.subjects) == 7 and st.sgpa is not None for st in doc.students)
    assert all(x.credits is None for st in doc.students for x in st.subjects)
    # credits 4,4,4,3,1,2,4 reproduce every printed SGPA (credits.py infers these)
    cr = {"BIT 301": 4, "BAS 301": 4, "BCS 303": 4, "HMC 301": 3, "BCS 353": 1, "GEC 301": 2, "BCS 301": 4}
    for st in doc.students:
        tot = sum(cr[x.subject_code] for x in st.subjects)
        assert abs(sum(x.grade_points * cr[x.subject_code] for x in st.subjects) / tot - st.sgpa) < 0.011


def test_real_lateral_entry():
    path, item = _real(2024, "B.Tech CSE LE 5th Semester Result December 2025")
    doc = igdtuw.parse(path, item)
    assert len(doc.students) == 11
    # LE "…2024" enrolments study (and are ranked) with the 2023 batch
    assert all(s.is_lateral and s.year_of_study == "2023" and s.extra["enrollment_year"] == "2024" for s in doc.students)
    assert doc.students[0].name == "Aanchal Rana"  # mixed case kept as printed


def test_real_reappear_multi_section():
    path, item = _real(1672, "B.Tech CSE AI 1st, 3rd, 5th, 7th Semester Reappear Result Dec 2024")
    doc = igdtuw.parse(path, item)
    assert item.kind == "reappear"
    by = {(s.roll_no, s.semester): s for s in doc.students}
    assert {g.subject_code: g.grade for g in by[("00601172023", 1)].subjects} == {"BAS 109": "B+"}
    assert {g.subject_code: g.grade for g in by[("03301172023", 1)].subjects} == {"BAS 109": "D", "BAS 107": "F"}
    assert by[("10301172022", 1)].year_of_study == "2022"
    assert any("outside BATCH_YEARS" in w for w in doc.warnings)  # 2020/2021 rows dropped


def test_real_supplementary_mixed_programmes():
    path, item = _real(2268, "Supplementary RESULT July 2026 Part 1")
    doc = igdtuw.parse(path, item)
    assert item.meta["mixed"] and item.kind == "supplementary"
    assert any("B.Arch" in w for w in doc.warnings)
    assert {s.branch_code for s in doc.students} == {"AIML", "CSE"}
    assert all(s.extra["programme"].upper().startswith("B.TECH") for s in doc.students)


def test_real_subject_codes_kept_as_printed():
    path, item = _real(1246, "Result of B.Tech CSE 2nd Semester, July 2023")
    doc = igdtuw.parse(path, item)
    codes = {x.subject_code for s in doc.students for x in s.subjects}
    assert codes == {"BAS102", "BAS104", "BMA110", "BAS106", "HMC110", "BMA120"}  # no space, like prod


def test_real_withheld_row_skipped():
    path, item = _real(1839, "B.Tech. CSE Supplementary Exam Result April 2025")
    doc = igdtuw.parse(path, item)
    # sem 1 row has SGPA "NA" and no grades; the same student's sem 3 row is still parsed
    assert ("15401012023", 1) not in {(s.roll_no, s.semester) for s in doc.students}
    assert any("15401012023 sem 1" in w and "no gradable" in w for w in doc.warnings)
