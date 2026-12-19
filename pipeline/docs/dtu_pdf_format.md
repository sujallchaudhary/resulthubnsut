# DTU result PDF format (analysed 2026-12-18 from 4 real files)

Samples (in `data/inbox/dtu/`): `E26_BTECH_II_CS_1970.pdf` (32 pp, regular sem 2),
`E26_BTECH_II_AE_1970.pdf` (12 pp, regular sem 2), `E26_REV_BTECH_EC_II_1985.pdf` (23 pp, revised
sem 2), `E26_RE_BTECH_BT_4_1966.pdf` (1 p, reappear sem 4).

## Text layer
All four are **text PDFs** (A4 landscape 842×595, one logo image). No OCR needed.

## Page header (every page)
```
Delhi Technological University (Formerly Delhi College of Engineering)
THE RESULT OF THE CANDIDATE WHO APPEARED IN THE FOLLOWING EXAMINATION HELD IN MAY 2026 IS DECLARED AS UNDER:-
Bachelor of Technology(Computer Science and Engineering), II-SEMESTER
Result Declaration Date : 17-Aug-2026            Notification No: 1970
```
- Program + branch name in parentheses (space before "(" is optional), semester as roman numeral.
- Exam session from "HELD IN <MONTH> <YEAR>"; declaration date; notification number (also the
  last number in the filename).
- Footer: "OIC (Results) Controller of Examination", a discrepancy note, "n / N" page counter.

## Body: repeated *subject-set blocks*
Students are grouped by the exact set of subjects they appear in. Each block:
1. **Legend line(s)**: `AM102 : Mathematics-II   CS104 : Data Structures …` — code order = column
   order. Long legends **wrap onto the next line** (e.g. `… VAC5n : Emotional` / `Intelligence`,
   `BT210n :` / `BIOCHEMISTRY VAC15n : NSS`).
2. **Code line**: the codes again, positioned over their columns — but often **concatenated into
   one token** (`AM102nCS104n`, `AM102nVAC29n`). Don't rely on it for x positions.
3. **Column header**: `Sr.No Roll No. Name of Student … SGPA TC Failed Courses` (often glued as
   `SGPATCFailed`).
4. **Credits line**: one `d.dd` per subject (`4.00 4.00 2.00`) — **per-subject credits are
   printed**. Their x-centres are the reliable subject column positions.
5. **Student rows**: `Sr.No  Roll  Name  <grade per subject column>  SGPA  TC  [failed codes, comma-sep]`.

Blocks continue across page breaks: a page can start with student rows belonging to the previous
page's block (e.g. page 6 starts with row 62 under the previous page's columns) — carry the
current block's columns/codes across pages.

## Student rows — gotchas
- **Roll glued to the name**: `23/CS/035AKASH` → split with `^((?:2K)?\d{2}/[A-Z]+\d*/\d+)(.*)$`.
- **Multi-line names, vertically centred**: the row's Sr.No/roll/grades sit on the middle line
  and the name wraps **above and below** it (`ZAEEM AHMAD` / `1 2K22/BT/64 … grades` /
  `MANSOORI`). Attach alpha-only lines in the name x-range to the nearest student row by y.
- **Partial rows**: a row has a grade only for the block's subjects. Backlog / repeat students
  appear in small blocks with just their re-taken subjects, and their **SGPA is the whole
  semester's SGPA** (e.g. `24/CS/086`: A+, B+ on 2×4 credits but SGPA 3.20, TC 8 → denominator is
  the full 20-credit semester). Only check `SGPA == Σgp·cr/Σcr` when the row's credits sum to the
  full semester load. Verified exact for a full row: `25/A01/020` O,O,A+,A,A+,A on 4,4,4,4,2,2 →
  182/20 = 9.10 ✓.
- **TC** = credits earned this semester (failed subjects excluded): 20 for an all-pass row,
  16 when one 4-credit subject is F, 0 when all F.
- **Failed Courses** lists codes with F (comma-separated, may wrap).
- Grades seen: O, A+, A, B+, B, C, P, F (all in grades.py's DTU scale).

## Roll numbers — mapping required
| Seen in PDF | Meaning | Production DB |
|---|---|---|
| `23/CS/035`, `24/CS/086`, `2K22/BT/64` | branch roll | same format (`2K22/BT/01` style for 2022 — no zero padding check needed, but `2K22` rolls in prod mix 2- and 3-digit serials) |
| `25/A01/020`, `25/A02/004` | **first-year section roll** (2025 batch, sem 1–2) | stored under the **branch roll** (`25/CS/022`) |

In `E26_BTECH_II_CS_1970.pdf` 476 of 494 rows use section rolls. Mapping by **name within the
file's branch + batch** works on spot checks (`25/A01/020 AGONTUK GHOSH` → `25/CS/022`,
`25/A01/044 ANKIT SAINI` → `25/CS/047`, `25/A02/004 ATHARVA SHARMA` → `25/CS/082`). The parser
should: resolve section rolls via (batch, branch, normalized name) against prod `students`; on a
unique match use the branch roll and keep `extra.first_year_roll`; on 0/2+ matches keep the
section roll and flag it in validation (error-level for staging review). Persist resolved
mappings so later files reuse them.

`2K22/BT/64 ZAEEM AHMAD MANSOORI` (reappear list) is not in prod under any roll → new student.

## Subject codes
Match prod exactly, including the lowercase scheme suffix: `AM102n`, `CS104n`, `VAC29n`,
`AEC13n` (prod has 73.5k score rows with an `n` suffix; older scheme codes have none: `AM102`,
`CS104`). Backlog students carry old-scheme codes (`AM102`) while the 2024/2025 batches carry
`n` codes for the same course — they are different codes, don't merge them.

## Branch from filename / header
Filename: `<SESSION>_[RE_|REV_]BTECH_<SEM roman|digit>_<BR>_<notif>.pdf` (order of SEM/BR varies,
optional `_R<n>` re-issue marker). Sessions: `O25` odd 2025, `E26` even 2026, `SUM26` summer.
Branch codes in filenames match prod `branch_code` (AE, BT, CE, CH, CO, CS, CY, DA, EC, EE, EN,
EP, IT, MC, ME, PE, SE, VL). Header branch name is the fallback.

## Prototype numbers (rough parser, for scale)
| File | Rows | Rows with every grade aligned (rough) | Section-roll rows | Wrapped-name lines |
|---|---|---|---|---|
| II CS | 494 | 251 | 476 | 1 |
| II AE | 84 | 80 | 0 | 4 |
| REV EC II | 219 | 217 | 189 | 4 |
| RE BT IV | 1 | 1 | 0 | 2 |

The rough prototype loses blocks whose legend wraps (column/code count mismatch) — the real
parser must take codes from the legend (joined across wrapped lines) and positions from the
credits line, and assert `len(codes) == len(credits)` per block.

## 2025-26 sheets (analysed 2026-12-19 from 58 files that used to be skipped)

- **Programme detection uses only the programme line** ("Bachelor of Technology(…), V-SEMESTER" or
  "Program : Bachelor of Technology"), never the subject legend or code row: open electives carry
  codes such as `MBA-104` / `MBASC220`, and course titles say "LINEAR INTEGRATED CIRCUITS",
  "COMPUTER INTEGRATED DESIGN", "Summer Training". Kind and semester are read from the title block
  above the first legend line (`CODE : title`). Hyphenated codes (`MBA-104`) are normal subjects.
- **Branch** comes from the programme line's name (`dtu_classify.BRANCH_NAMES`, e.g.
  "Bio-Technology" → BT, "Information Technology (Cyber Security)" → CY, "Computer Science and
  Engineering (Data Science and Analytics)" → DA, "Electronics Engineering (VLSI Design and
  Technology)" → VL, "Mathematics & Computing" → MC, "… in Civil Engineering" → CE), then from the
  file name's single branch code (`E26_BTECH_II_CY_1970.pdf`), then from branch rolls. Codes are
  prod's `branch_code` vocabulary (AE BT CE CH CO CS CY DA EC EE EN EP IT MC ME PE SE VL).
- **First-year sheets** (sem 1/2 of the 2025 batch, and the CY/DA/VL sheets) can consist almost
  entirely of section rolls (`25/A10/025`, `25/B19/064`); those count as B.Tech rolls.
- **Printed SGPA over unlisted credits**: some rows omit a course of the semester (no result) while
  the printed SGPA divides by the full load (`25/A10/025`: 182 credit points, 20 listed credits,
  printed 7.58 = 182/24). Such rows are partial (`sgpa_scope="semester"`, evidence "printed SGPA =
  listed credit points / 24 credits").
- **Summer sheets** (`SUM26_*`, "EXAMINATION HELD IN JULY 2026"): same blocks but the table header
  is `Sr.No Roll No. Name of Student Failed Courses` — no SGPA/TC columns; credits row printed.
  Every page carries its own programme line and semester (one file covers sem I–VI), and a page
  can be "Bachelor of Technology (Continuing Education) in Civil Engineering" (skipped). Parsed as
  kind `supplementary` (kind_from `layout`): every row `extra.partial=True`,
  `extra.row_type="summer"`, `sgpa`/`credits_registered`/`credits_secured` None, credits
  `printed`, **no** `sgpa_scope` — store.py keeps the better grade (BEST_GRADE_ROW_TYPES) and
  recomputes the semester SGPA. A student's courses of one semester spread over several blocks are
  merged into one row. `SUM26_BTECH_2122_*` hold 2K21/2K22 rolls; 2K21 is outside BATCH_YEARS.

## DTU totals that contradict printed grades (analysed 2026-12-19, May 2026 sem-6 sheets)

- **AE324m outside the AE branch**: in `E26_BTECH_VI_{CS,ME,EC,SE,MC}_1957` every student who passed the
  open elective AE324m (Production Planning & Inventory Control) has printed SGPA = (Σgp·cr − AE324m's
  points) / all listed credits and TC = listed credits − 4, although a passing grade is printed and
  AE324m is not under "Failed Courses" (`23/CS/019`: O,O,A+,O,A+,O,O on 4,4,4,4,4,3,4 = 262/27 = 9.70;
  printed 8.22 = 222/27, TC 23). In the AE sheet itself AE324m counts normally (54 of its 55 rows reproduce; the other is an ordinary re-appear row).
  The parser reads the grades correctly. `dtu._split_zeroed_course_rows` flags such rows
  (`extra.dtu_inconsistent`, sheet warning "… reproduce their printed SGPA and TC only if AE324m counts
  0 grade points …") when one course explains ≥3 mismatching rows and ≥80% of the sheet's rows passing
  it; they stay SGPA mismatches (never inferred partial), so `validate.inconsistent_rows` leaves them
  out of a merge.
- **Small branches with many re-register rows**: `E26_BTECH_II_PE_1970` prints 27 older-batch rows
  (2023/2024, re-taken subjects only, whole-semester SGPA/TC) before 76 regular 2025-batch rows. All are
  parsed correctly; 27/103 = 26% inferred-partial rows trips validate's 25% `partial_rows` guard.
