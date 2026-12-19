"""
Per-subject credit inference and subject-catalog application.

Some result documents (IGDTUW, DTU) print only grades + SGPA, never per-subject credits. Credits
matter downstream (CGPA weighting, `credits_completed`, subject analytics), so we recover them
from the printed SGPAs:

    SGPA = round(Σ gp_i · c_i / Σ c_i, 2)            (Σ over the student's subjects)

Each student gives one (nearly) homogeneous linear equation Σ (gp_i − SGPA·d_i)·c_i ≈ 0 in the
unknown credits c, where d_i = 1 when subject i counts in the denominator. Failed subjects do
at NSUT ("TOT CR" includes them; verified on the 2025-26 gazettes) and at IGDTUW (verified on
prod data); we still fit both policies per semester and keep the better one. With tens of
students sharing a subject set the solution space collapses to one direction — SGPA is
invariant to scaling all credits — found with ridge-regularised least squares, rounded at
every scale and hill-climbed (±1 / transfer moves) to maximise the number of students whose
printed SGPA is reproduced exactly (|exact − printed| ≤ 0.005).

Electives: students are grouped by their set of unknown subjects; groups sharing a subject form
a connected component (a subject has one credit value). Within a component the largest
multi-subject group is solved first and only yields credit *ratios*. For each whole-number
scale of those ratios, the remaining groups are solved anchored on it (exhaustive search when
1–2 subjects are new, LS + local search otherwise, half-credit retry if nothing fits) and the
whole component is polished jointly. The scale is then chosen on the full component:
  1. most SGPAs reproduced (scales within 0.5% count as tied), then
  2. agreement with printed per-student totals (`credits_registered`, DTU/NSUT "TOT CR"),
  3. priors: whole credits; the usual credit value (mode of known credits, default 4) being
     the most common one among the subjects; median student total in [18, 28]; no subject
     above 6; total near 22.
Subjects with known credits (printed / catalog) anchor the scale exactly and skip all that.
Under-determined subjects (a handful of students) fall back to priors: the modal credit of
known subjects sharing the longest code prefix (VANH0311 → VANH0301 = 0), else the usual value.
Ambiguity is spelled out in `scale_note`, `alternatives`, `weak_subjects` and `confidence`.

Benchmarks (2026-12): NSUT 2025-26 text gazettes, 18,363 students / 160 (semester, branch)
cohorts with printed credits hidden → 2,090/2,095 subject credits exact, 100% SGPAs
reproduced; IGDTUW prod, 112 cohorts → 12,685/12,686 SGPAs reproduced.

Public API (see CONTRACTS.md):
    apply_catalog(doc, catalog) -> int
    infer_credits(doc, catalog=None) -> dict
Helpers other modules may use: subject_grade_points, is_fail, recompute_sgpa, sgpa_matches,
fill_totals, is_partial_scope.

Partial rows: re-appear / supplementary sheets (DTU, IGDTUW) list only the re-taken subjects
while the printed SGPA (and DTU's TC) cover the whole semester. Adapters flag such rows with
`StudentSemesterResult.extra["partial"] = True` (plus `extra["sgpa_scope"] = "semester"` for the
store). Their SGPA cannot be reproduced from the listed subjects, so they are never used as
inference evidence and their totals are never derived from the listed subjects.
"""

from __future__ import annotations

import itertools
import logging
import math
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Optional, Sequence

from . import grades
from .models import ParsedDocument, StudentSemesterResult, SubjectResult

logger = logging.getLogger(__name__)

# --- tunables ------------------------------------------------------------------------------
# |computed − printed| tolerance. 0.005 accepts round-half-up and round-half-even of the exact
# value; the epsilon absorbs float noise.
SGPA_TOLERANCE = 0.005 + 1e-6
MAX_SEARCH_CREDIT = 12  # hard upper bound for one subject's credits during search
TYPICAL_MAX_CREDIT = 6  # prior: a single subject rarely exceeds this
TYPICAL_TOTAL = (18, 28)  # prior: B.Tech semester credit totals
PREFERRED_TOTAL = 22
DEFAULT_PRIOR_CREDIT = 4.0  # ridge target for under-determined subjects when nothing is known
GOOD_MATCH_RATE = 0.97  # below this a component is reported with low confidence
WEAK_EVIDENCE_ROWS = 3  # subjects seen in fewer evidence rows are flagged
SCALE_MATCH_SLACK = 0.005  # scales within this share of the best #matches count as tied
BRUTE_FORCE_MAX = 6000  # exhaustive search when (bound+1)^n_unknowns is at most this
LOCAL_SEARCH_SEEDS = 4
LOCAL_SEARCH_MAX_ITER = 60
RIDGE = 1e-4  # relative ridge strength (× mean diagonal of the normal matrix)


# --- catalog -------------------------------------------------------------------------------


def _code_key(code: str) -> str:
    """Space/case-insensitive key: the IGDTUW DB has both 'BAS 102' and 'BAS102'."""
    return "".join(code.split()).upper()


def apply_catalog(doc: ParsedDocument, catalog: dict[str, float]) -> int:
    """Fill missing `SubjectResult.credits` from the subject catalog. Returns #rows filled.

    Lookup is exact first, then space/case-insensitive. Credits already present (printed) are
    never overwritten.
    """
    if not catalog:
        return 0
    loose = {_code_key(k): v for k, v in catalog.items() if v is not None}
    filled = 0
    for st in doc.students:
        for sub in st.subjects:
            if sub.credits is not None:
                continue
            cr = catalog.get(sub.subject_code)
            if cr is None:
                cr = loose.get(_code_key(sub.subject_code))
            if cr is None:
                continue
            sub.credits = float(cr)
            sub.credits_source = "catalog"
            filled += 1
    if filled:
        logger.info("apply_catalog: filled credits on %d subject rows from the catalog", filled)
    return filled


# --- small shared helpers ------------------------------------------------------------------


def subject_grade_points(college: str, sub: SubjectResult) -> Optional[float]:
    """Grade points of a subject row: printed GP if present, else from the college scale."""
    if sub.grade_points is not None:
        try:
            return float(sub.grade_points)
        except (TypeError, ValueError):
            return None
    return grades.grade_points(college, sub.grade)


def is_fail(grade: str) -> bool:
    return grades.normalize_grade(grade) in grades.FAIL_GRADES


def sgpa_matches(computed: Optional[float], printed: Optional[float]) -> bool:
    """True if an exact SGPA rounds (half-up or half-even) to the printed 2-dp value."""
    if computed is None or printed is None:
        return False
    return abs(computed - printed) <= SGPA_TOLERANCE


def recompute_sgpa(
    college: str,
    st: StudentSemesterResult,
    credits_override: Optional[dict[str, float]] = None,
    fail_in_den: bool = True,
) -> Optional[float]:
    """Exact (unrounded) SGPA from subject rows, or None if not computable.

    Credits come from `credits_override` first, then the row's own credits. Returns None when
    any subject lacks grade points (RL/WH…) or credits.
    """
    num = den = 0.0
    for sub in st.subjects:
        gp = subject_grade_points(college, sub)
        cr = (credits_override or {}).get(sub.subject_code, sub.credits)
        if gp is None or cr is None:
            return None
        num += gp * cr
        if fail_in_den or not is_fail(sub.grade):
            den += cr
    if den <= 0:
        return 0.0 if num == 0 else None
    return num / den


def is_partial_scope(st: StudentSemesterResult) -> bool:
    """True when the row lists only some of the semester's subjects but prints whole-semester
    SGPA/totals (adapter flag `extra["partial"]`): the listed subjects do not explain the SGPA."""
    return bool(st.extra.get("partial"))


def fill_totals(doc: ParsedDocument) -> int:
    """Fill credits_registered (Σcr) and credits_secured (Σcr of passed subjects) when missing.

    Only students whose every subject has credits are touched; partial rows (see
    is_partial_scope) are skipped because their listed subjects are not the whole semester.
    Returns #students changed.
    """
    n = 0
    for st in doc.students:
        if is_partial_scope(st) or not st.subjects or any(sub.credits is None for sub in st.subjects):
            continue
        changed = False
        if st.credits_registered is None:
            st.credits_registered = float(sum(sub.credits for sub in st.subjects))  # type: ignore[misc]
            changed = True
        if st.credits_secured is None:
            st.credits_secured = float(
                sum(
                    sub.credits  # type: ignore[misc]
                    for sub in st.subjects
                    if not is_fail(sub.grade)
                    and grades.normalize_grade(sub.grade) not in grades.NON_RESULT_GRADES
                )
            )
            changed = True
        n += changed
    return n


# --- evidence & problems -------------------------------------------------------------------


@dataclass
class _Evidence:
    """A student usable as SGPA evidence: every subject has grade points, SGPA printed."""

    student_idx: int
    subs: list[tuple[str, float, bool, Optional[float]]]  # (code, gp, failed, known credits)
    sgpa: float
    tot_cr: Optional[float]

    @property
    def unknown(self) -> frozenset[str]:
        return frozenset(c for c, _, _, k in self.subs if k is None)


def _evidence(college: str, students: list[StudentSemesterResult]) -> list[_Evidence]:
    out = []
    for i, st in enumerate(students):
        if st.sgpa is None or not st.subjects or is_partial_scope(st):
            continue
        subs = []
        for sub in st.subjects:
            gp = subject_grade_points(college, sub)
            if gp is None:  # RL / WH / unknown grade → SGPA not reproducible from this row
                break
            subs.append((sub.subject_code, gp, is_fail(sub.grade), sub.credits))
        else:
            out.append(_Evidence(i, subs, float(st.sgpa), st.credits_registered or None))
    return out


@dataclass
class _Row:
    """One student's SGPA equation in the unknowns of a _Problem."""

    ev: _Evidence
    idx: tuple[int, ...]  # problem-local indices of unknown subjects
    gp: tuple[float, ...]
    fail: tuple[bool, ...]
    known_num: float  # Σ gp·c over subjects with known/assumed credits (real units)
    known_den_all: float  # Σ c over those subjects
    known_den_pass: float  # Σ c over those subjects that were passed
    sgpa: float


@dataclass
class _Problem:
    """Unknown subjects + the rows constraining them. Search vectors are integers in 1/unit."""

    codes: list[str]
    rows: list[_Row]
    fail_in_den: bool = True
    unit: int = 1
    hi: int = 0  # search upper bound (search units); default MAX_SEARCH_CREDIT·unit
    by_subject: list[list[int]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.hi:
            self.hi = MAX_SEARCH_CREDIT * self.unit
        self.by_subject = [[] for _ in self.codes]
        for ri, r in enumerate(self.rows):
            for j in r.idx:
                self.by_subject[j].append(ri)

    @property
    def anchored(self) -> bool:
        """True when some row includes known credits, which pins the absolute scale."""
        return any(r.known_den_all > 0 for r in self.rows)


def _build_problem(
    evidence: list[_Evidence],
    codes: Sequence[str],
    assumed: dict[str, float],
    fail_in_den: bool,
    unit: int,
    hi: int = 0,
) -> _Problem:
    """Rows = evidence students whose not-yet-known subjects all lie in `codes` (≥ 1 of them)."""
    pos = {c: i for i, c in enumerate(codes)}
    rows: list[_Row] = []
    for ev in evidence:
        idx, gp, fl = [], [], []
        kn = ka = kp = 0.0
        usable = True
        for code, g, f, known in ev.subs:
            cr = known if known is not None else assumed.get(code)
            if cr is not None:
                kn += g * cr
                ka += cr
                if not f:
                    kp += cr
            elif code in pos:
                idx.append(pos[code])
                gp.append(g)
                fl.append(f)
            else:
                usable = False
                break
        if usable and idx:
            rows.append(_Row(ev, tuple(idx), tuple(gp), tuple(fl), kn, ka, kp, ev.sgpa))
    return _Problem(list(codes), rows, fail_in_den, unit, hi)


def _row_sums(p: _Problem, r: _Row, c: Sequence[float]) -> tuple[float, float]:
    """(numerator, denominator) of the row's SGPA for search vector c, both × unit."""
    u = p.unit
    num = r.known_num * u
    den = (r.known_den_all if p.fail_in_den else r.known_den_pass) * u
    for j, g, f in zip(r.idx, r.gp, r.fail):
        num += g * c[j]
        if p.fail_in_den or not f:
            den += c[j]
    return num, den


def _match(num: float, den: float, sgpa: float) -> bool:
    if den <= 0:
        # Nothing counted: only an all-zero SGPA is consistent.
        return num == 0 and abs(sgpa) <= SGPA_TOLERANCE
    return abs(num / den - sgpa) <= SGPA_TOLERANCE


def _count_matches(p: _Problem, c: Sequence[float]) -> int:
    return sum(_match(*_row_sums(p, r, c), r.sgpa) for r in p.rows)


class _Evaluator:
    """Incremental match counting for local search: per-row num/den cached for vector c."""

    def __init__(self, p: _Problem, c: Sequence[int]):
        self.p = p
        self.c = list(c)
        self.num: list[float] = []
        self.den: list[float] = []
        self.ok: list[bool] = []
        for r in p.rows:
            n, d = _row_sums(p, r, self.c)
            self.num.append(n)
            self.den.append(d)
            self.ok.append(_match(n, d, r.sgpa))
        self.matches = sum(self.ok)

    def _deltas(self, ri: int, moves: dict[int, int]) -> tuple[float, float]:
        r = self.p.rows[ri]
        dn = dd = 0.0
        for j, g, f in zip(r.idx, r.gp, r.fail):
            m = moves.get(j)
            if m:
                dn += g * m
                if self.p.fail_in_den or not f:
                    dd += m
        return dn, dd

    def _affected(self, moves: dict[int, int]) -> set[int]:
        out: set[int] = set()
        for j in moves:
            out.update(self.p.by_subject[j])
        return out

    def gain(self, moves: dict[int, int]) -> int:
        """Change in #matches if `moves` (subject index → delta) were applied."""
        g = 0
        for ri in self._affected(moves):
            dn, dd = self._deltas(ri, moves)
            g += int(_match(self.num[ri] + dn, self.den[ri] + dd, self.p.rows[ri].sgpa)) - int(self.ok[ri])
        return g

    def apply(self, moves: dict[int, int]) -> None:
        for ri in self._affected(moves):
            dn, dd = self._deltas(ri, moves)
            self.num[ri] += dn
            self.den[ri] += dd
            ok = _match(self.num[ri], self.den[ri], self.p.rows[ri].sgpa)
            self.matches += int(ok) - int(self.ok[ri])
            self.ok[ri] = ok
        for j, m in moves.items():
            self.c[j] += m


# --- least squares -------------------------------------------------------------------------


def _solve_linear(a: list[list[float]], b: list[float]) -> Optional[list[float]]:
    """Gaussian elimination with partial pivoting (n = number of subjects, tiny)."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda i: abs(m[i][col]))
        if abs(m[piv][col]) < 1e-12:
            return None
        m[col], m[piv] = m[piv], m[col]
        pv = m[col][col]
        for i in range(col + 1, n):
            f = m[i][col] / pv
            if f:
                for k in range(col, n + 1):
                    m[i][k] -= f * m[col][k]
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        x[i] = (m[i][n] - sum(m[i][k] * x[k] for k in range(i + 1, n))) / m[i][i]
    return x


# --- priors --------------------------------------------------------------------------------


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(_code_key(a), _code_key(b)):
        if x != y:
            break
        n += 1
    return n


def _modes(values: Sequence[float]) -> list[float]:
    if not values:
        return []
    cnt = Counter(values)
    top = max(cnt.values())
    return sorted(v for v, c in cnt.items() if c == top)


class _Priors:
    """Prior credit values for subjects the data can't pin down (and the scale reference).

    `ref` is the typical credit value (mode of known non-zero credits, default 4). A subject's
    own prior is the modal credit of known subjects sharing its longest code prefix (≥ 3
    chars) — e.g. NSUT value-added courses VANH0311 → VANH0301 = 0 — else `ref`.
    """

    MIN_PREFIX = 3

    def __init__(self, known: dict[str, float], ref: Optional[float] = None):
        self.known = dict(known)
        nz = [v for v in known.values() if v > 0]
        self.ref = ref if ref is not None else (max(_modes(nz)) if nz else DEFAULT_PRIOR_CREDIT)
        self._cache: dict[str, float] = {}

    def copy(self) -> "_Priors":
        return _Priors(self.known, self.ref)

    def add(self, credits: dict[str, float]) -> None:
        self.known.update(credits)
        self._cache.clear()

    def for_code(self, code: str) -> float:
        if code not in self._cache:
            self._cache[code] = self._lookup(code)
        return self._cache[code]

    def _lookup(self, code: str) -> float:
        best, vals = 0, []
        for k, v in self.known.items():
            if k == code:
                return v
            n = _common_prefix(code, k)
            if n > best:
                best, vals = n, [v]
            elif n == best and n:
                vals.append(v)
        if best >= self.MIN_PREFIX and vals:
            m = _modes(vals)
            return self.ref if self.ref in m else m[0]
        return self.ref


# --- least squares -------------------------------------------------------------------------


def _least_squares(p: _Problem, rows: Sequence[_Row], target: Sequence[float]) -> Optional[list[float]]:
    """Ridge LS in search units: min Σ_rows (a·c − b)² + μ‖c − target‖².

    Homogeneous rows (b = 0) give c ≈ (projection of the target onto the null direction), i.e.
    the right *direction* with a prior-ish scale; directions the data don't determine (tiny
    elective groups) fall back to the prior instead of blowing up.
    """
    n = len(p.codes)
    mat = [[0.0] * n for _ in range(n)]
    rhs = [0.0] * n
    u = p.unit
    for r in rows:
        coef: dict[int, float] = {}
        for j, g, f in zip(r.idx, r.gp, r.fail):
            d = 1.0 if (p.fail_in_den or not f) else 0.0
            coef[j] = coef.get(j, 0.0) + g - r.sgpa * d
        known_den = r.known_den_all if p.fail_in_den else r.known_den_pass
        b = -(r.known_num - r.sgpa * known_den) * u
        items = list(coef.items())
        for j, cj in items:
            rhs[j] += cj * b
            for k, ck in items:
                mat[j][k] += cj * ck
    mu = RIDGE * max(1e-9, sum(mat[i][i] for i in range(n)) / max(n, 1))
    for i in range(n):
        mat[i][i] += mu
        rhs[i] += mu * target[i]
    return _solve_linear(mat, rhs)


def _row_residual(p: _Problem, r: _Row, c: Sequence[float]) -> float:
    num, den = _row_sums(p, r, c)
    return abs(num / den - r.sgpa) if den > 0 else math.inf


# --- integer search ------------------------------------------------------------------------


def _local_search(p: _Problem, start: Sequence[int]) -> _Evaluator:
    """Greedy best-improvement hill climbing over ±1 and transfer (+1/−1) moves."""
    ev = _Evaluator(p, start)
    n = len(p.codes)
    hi = p.hi
    for _ in range(LOCAL_SEARCH_MAX_ITER):
        if ev.matches == len(p.rows):
            break
        best_gain, best_move = 0, None
        for j in range(n):
            for d in (1, -1):
                if 0 <= ev.c[j] + d <= hi:
                    g = ev.gain({j: d})
                    if g > best_gain:
                        best_gain, best_move = g, {j: d}
        for j in range(n):
            if ev.c[j] + 1 > hi:
                continue
            for k in range(n):
                if k != j and ev.c[k] >= 1:
                    g = ev.gain({j: 1, k: -1})
                    if g > best_gain:
                        best_gain, best_move = g, {j: 1, k: -1}
        if best_move is None:
            break
        ev.apply(best_move)
    return ev


def _pull_to_prior(ev: _Evaluator, target: Sequence[int]) -> None:
    """Move each subject towards its prior while that never loses a match.

    Among equally good solutions this prefers prior-like values (e.g. a weakly observed
    elective whose SGPA evidence fits both 4 and 5 credits gets the cohort's usual 4).
    """
    for _ in range(3):
        changed = False
        for j, t in enumerate(target):
            while ev.c[j] != t:
                step = 1 if t > ev.c[j] else -1
                if ev.gain({j: step}) < 0:
                    break
                ev.apply({j: step})
                changed = True
        if not changed:
            break


def _brute_force(p: _Problem, target: Sequence[int]) -> _Evaluator:
    """Exhaustive search for tiny anchored problems; ties go to the vector nearest the prior."""
    hi = p.hi
    best_key: Optional[tuple[int, int]] = None
    best_c: list[int] = list(target)
    for c in itertools.product(range(hi + 1), repeat=len(p.codes)):
        key = (_count_matches(p, c), -sum(abs(a - b) for a, b in zip(c, target)))
        if best_key is None or key > best_key:
            best_key, best_c = key, list(c)
    return _Evaluator(p, best_c)


def _seeds(p: _Problem, x: Sequence[float]) -> list[list[int]]:
    """Integer candidates from a real-valued LS solution."""
    hi = p.hi
    out: list[list[int]] = []
    base = [max(0.0, v) for v in x]
    if p.anchored:
        out.append([min(hi, round(v)) for v in base])
        out.append([min(hi, math.floor(v)) for v in base])
        out.append([min(hi, math.ceil(v)) for v in base])
    else:
        # Scale-free: try every scale whose largest entry is s (all-zero is meaningless here).
        top = max(base)
        if top > 0:
            for s in range(1, hi + 1):
                out.append([min(hi, round(v / top * s)) for v in base])
        out = [c for c in out if any(c)]
    uniq: list[list[int]] = []
    for c in out:
        if c not in uniq:
            uniq.append(c)
    return uniq


def _primitive(c: Sequence[int]) -> list[int]:
    g = 0
    for v in c:
        g = math.gcd(g, int(v))
    return [int(v) // (g or 1) for v in c]


def _scale_score(rows: Sequence[_Row], codes: Sequence[str], credits: dict[str, float], ref: float) -> tuple:
    """How credit-like a full absolute solution looks (higher is better), judged over `rows`.

    Criteria in priority order: agreement with printed per-student totals (when printed),
    whole credits, the usual credit value (`ref`) being the most common one among the
    subjects, the median student total in the typical semester range, no subject above
    TYPICAL_MAX_CREDIT, the largest subject equal to `ref`, median total close to 22.
    """
    cr = [credits[c] for c in codes]
    tot_rows = [r for r in rows if r.ev.tot_cr]
    tot_hits = sum(
        1 for r in tot_rows if abs(sum(cr[j] for j in set(r.idx)) + r.known_den_all - (r.ev.tot_cr or 0.0)) < 1e-6
    )
    # Distinct subjects, not student-weighted: a compulsory 8-credit project taken by every
    # student must not outvote eight 4-credit electives.
    used = {j for r in rows for j in r.idx}
    modes = set(_modes([cr[j] for j in used if cr[j]]))
    totals = [sum(cr[j] for j in set(r.idx)) + r.known_den_all for r in rows]
    med = statistics.median(totals) if totals else 0.0
    return (
        tot_hits / len(tot_rows) if tot_rows else 0.0,
        all(v == int(v) for v in cr),
        ref in modes,
        TYPICAL_TOTAL[0] <= med <= TYPICAL_TOTAL[1],
        max(cr, default=0) <= TYPICAL_MAX_CREDIT,
        max(cr, default=0) == ref,
        -abs(med - PREFERRED_TOTAL),
    )


@dataclass
class _StepResult:
    credits: list[float]  # absolute credits aligned with the problem codes (prim for ratio-only)
    matches: int
    rows: int
    note: str
    alternatives: list[list[float]]  # other non-proportional primitive vectors (homogeneous)


def _solve_problem(p: _Problem, priors: _Priors) -> _StepResult:
    """Solve one (sub)problem: LS seeds → local search (or brute force when tiny).

    Anchored problems come out in absolute credits. A homogeneous problem has no scale: it
    returns the primitive (gcd-reduced) integer ratios; the caller picks the scale.
    """
    u = p.unit
    target = [priors.for_code(c) * u for c in p.codes]
    target_int = [min(p.hi, max(0, round(t))) for t in target]

    if not p.anchored and len(p.codes) == 1:
        # Only students whose sole unknown subject is this one: SGPA = its grade points for
        # any positive credit value, so the data only tell zero (printed SGPA 0 with a pass
        # grade) from non-zero. Use the prior for the value.
        positive = target_int[0] or round(priors.ref * u)
        cands = [[target_int[0]]] + ([[0]] if target_int[0] else [[positive]])
        ev = max((_Evaluator(p, c) for c in cands), key=lambda e: e.matches)
        return _StepResult(
            [v / u for v in ev.c], ev.matches, len(p.rows),
            "uninformative (students took only this subject): credits from prior", [],
        )

    if p.anchored and (p.hi + 1) ** len(p.codes) <= BRUTE_FORCE_MAX:
        ev = _brute_force(p, target_int)
        return _StepResult([v / u for v in ev.c], ev.matches, len(p.rows), "anchored", [])

    x = _least_squares(p, p.rows, target)
    seeds: list[list[int]] = []
    if x is not None:
        # Robust re-fit without rows far off the first fit (misprints, data-entry errors).
        if p.anchored:
            probe = x
        else:
            top = max(x) or 1.0
            probe = [v / top * priors.ref for v in x]
        keep = [r for r in p.rows if _row_residual(p, r, probe) < 0.05]
        if 0 < len(keep) < len(p.rows):
            x2 = _least_squares(p, keep, target)
            if x2 is not None:
                seeds += _seeds(p, x2)
        seeds += [s for s in _seeds(p, x) if s not in seeds]
    if not seeds:
        seeds = [target_int]
    seeds.sort(key=lambda c: _count_matches(p, c), reverse=True)

    best: Optional[_Evaluator] = None
    finals: dict[tuple[int, ...], int] = {}
    for s in seeds[:LOCAL_SEARCH_SEEDS]:
        ev = _local_search(p, s)
        finals[tuple(ev.c)] = ev.matches
        if best is None or ev.matches > best.matches:
            best = ev
    assert best is not None

    if p.anchored:
        _pull_to_prior(best, target_int)
        return _StepResult([v / u for v in best.c], best.matches, len(p.rows), "anchored", [])

    # Homogeneous: distinct primitive vectors among the best = genuine (non-scale) ambiguity.
    prims: list[list[int]] = []
    for c, m in finals.items():
        q = _primitive(c)
        if m == best.matches and any(q) and q not in prims:
            prims.append(q)
    if not prims:
        prims = [[1] * len(p.codes)]
    # Most credit-like first: judge each at its own best scale.
    def plausibility(q: list[int]) -> tuple:
        return max(
            _scale_score(p.rows, p.codes, {c: float(v * k) for c, v in zip(p.codes, q)}, priors.ref)
            for k in range(1, MAX_SEARCH_CREDIT // max(q) + 1)
        ) if max(q) <= MAX_SEARCH_CREDIT else (0.0, False)
    prims.sort(key=plausibility, reverse=True)
    return _StepResult(
        [float(v) for v in prims[0]], best.matches, len(p.rows), "ratios", [[float(v) for v in q] for q in prims[1:]]
    )


# --- components ----------------------------------------------------------------------------


def _components(sets: list[frozenset[str]]) -> list[set[str]]:
    """Connected components of subjects that co-occur in some student's unknown set."""
    parent: dict[str, str] = {}

    def find(a: str) -> str:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for s in sets:
        items = sorted(s)
        for code in items:
            parent.setdefault(code, code)
        for code in items[1:]:
            ra, rb = find(items[0]), find(code)
            if ra != rb:
                parent[rb] = ra
    comps: dict[str, set[str]] = defaultdict(set)
    for code in parent:
        comps[find(code)].add(code)
    return list(comps.values())


@dataclass
class _ComponentResult:
    credits: dict[str, float]
    matches: int
    rows: int
    scale_note: str
    confidence: str
    alternatives: list[dict[str, float]]
    weak_subjects: list[str]
    steps: list[dict[str, Any]]


def _scale_to_priors(codes: Sequence[str], ratios: Sequence[float], priors: _Priors) -> list[float]:
    """Whole multiple k·ratios closest (L1) to the subjects' prior credits."""
    target = [priors.for_code(c) for c in codes]
    top = max(ratios) or 1.0
    ks = range(1, int(MAX_SEARCH_CREDIT // top) + 1) or [1]
    k = min(ks, key=lambda k: (sum(abs(k * r - t) for r, t in zip(ratios, target)), k))
    return [float(k * r) for r in ratios]


@dataclass
class _Extension:
    credits: dict[str, float]
    matches: int
    rows: int
    steps: list[dict[str, Any]]
    priors: _Priors


def _extend(
    comp_ev: list[_Evidence],
    order: list[frozenset[str]],
    fixed: dict[str, float],
    fail_in_den: bool,
    priors: _Priors,
    steps: list[dict[str, Any]],
) -> _Extension:
    """Solve the remaining groups anchored on `fixed`, then polish the whole component."""
    fixed = dict(fixed)
    steps = [dict(s) for s in steps]
    priors.add(fixed)
    for g in order:
        todo = sorted(g - fixed.keys())
        if not todo:
            continue
        unit = 2 if any(v != int(v) for v in fixed.values()) else 1
        p = _build_problem(comp_ev, todo, fixed, fail_in_den, unit)
        if not p.rows:
            continue
        res = _solve_problem(p, priors)
        if res.note == "ratios":
            # Only zero-credit anchors in these rows, so the data fix ratios, not scale:
            # take the multiple closest to the priors (e.g. old-scheme backlog subjects).
            res.credits = _scale_to_priors(todo, res.credits, priors)
        elif unit == 1 and res.matches < GOOD_MATCH_RATE * res.rows:
            # The anchored scale may need half credits: retry in half units.
            res2 = _solve_problem(_build_problem(comp_ev, todo, fixed, fail_in_den, 2), priors)
            if res2.matches > res.matches:
                res = res2
        fixed.update(zip(todo, res.credits))
        priors.add(dict(zip(todo, res.credits)))
        steps.append({"subjects": todo, "credits": res.credits, "rows": res.rows, "matched": res.matches})

    # Joint polish over the whole component (fixes small inconsistencies between steps).
    codes = sorted(fixed)
    unit = 2 if any(v != int(v) for v in fixed.values()) else 1
    full = _build_problem(comp_ev, codes, {}, fail_in_den, unit)
    ev = _local_search(full, [round(fixed[c] * unit) for c in codes])
    credits = {c: v / unit for c, v in zip(codes, ev.c)}
    priors.add(credits)
    return _Extension(credits, ev.matches, len(full.rows), steps, priors)


def _solve_component(
    evidence: list[_Evidence], comp: set[str], fail_in_den: bool, priors: _Priors
) -> Optional[_ComponentResult]:
    """Solve one component of co-occurring unknown subjects.

    Groups (distinct unknown-subject sets) are solved largest first. If the first group is
    anchored by known credits, everything is absolute and solved in one pass. Otherwise the
    first group only yields credit *ratios*; for every plausible scale of those ratios the
    remaining groups are solved anchored on it, and the scale whose full-component solution
    reproduces the most SGPAs (ties → most credit-like by `_scale_score`) wins. A scale must
    be chosen on the full component: e.g. NSUT 8th-semester students take an 8-credit project
    plus a varying number of 4-credit electives, so the largest group alone (project + one
    elective, ratio 2:1) cannot tell 8:4 from 4:2.
    """
    comp_ev = [e for e in evidence if e.unknown and e.unknown <= comp]
    if not comp_ev:
        return None
    group_sizes = Counter(e.unknown for e in comp_ev)
    # Largest group first, but a group of one subject is uninformative (its students' SGPA
    # equals that subject's grade points whatever the credits), so it never goes first
    # unless the component has nothing else.
    order = sorted(group_sizes, key=lambda g: (len(g) == 1, -group_sizes[g], -len(g), sorted(g)))
    first_codes = sorted(order[0])
    p0 = _build_problem(comp_ev, first_codes, {}, fail_in_den, 1)
    first = _solve_problem(p0, priors)
    step0 = {"subjects": first_codes, "rows": first.rows, "matched": first.matches}

    if first.note != "ratios":
        # Anchored (absolute) or uninformative single subject: one pass.
        ext = _extend(comp_ev, order, dict(zip(first_codes, first.credits)), fail_in_den, priors,
                      [dict(step0, credits=first.credits)])
        note = (
            first.note if first.note.startswith("uninformative")
            else "scale fixed by subjects with known credits (printed/catalog)"
        )
        ambiguous = first.note.startswith("uninformative")
        candidates = [(None, ext)]
    else:
        prim = first.credits
        ks = [Fraction(k) for k in range(1, int(MAX_SEARCH_CREDIT // max(prim)) + 1)] or [Fraction(1)]
        candidates = []
        for k in ks:
            fixed0 = {c: float(v * k) for c, v in zip(first_codes, prim)}
            ext = _extend(comp_ev, order, fixed0, fail_in_den, priors.copy(), [dict(step0, credits=list(fixed0.values()))])
            candidates.append((k, ext))
        best_m = max(e.matches for _, e in candidates)
        if best_m < GOOD_MATCH_RATE * candidates[0][1].rows:
            # Whole credits don't fit at any scale: allow half-credit scales too.
            for k2 in range(1, 2 * int(MAX_SEARCH_CREDIT // max(prim)) + 1, 2):
                k = Fraction(k2, 2)
                fixed0 = {c: float(v * k) for c, v in zip(first_codes, prim)}
                ext = _extend(comp_ev, order, fixed0, fail_in_den, priors.copy(), [dict(step0, credits=list(fixed0.values()))])
                candidates.append((k, ext))
        note, ambiguous = "", False

    rows_full = _build_problem(comp_ev, sorted(comp), {}, fail_in_den, 1).rows
    codes = sorted(comp)
    best_m = max(e.matches for _, e in candidates)
    slack = max(1, int(SCALE_MATCH_SLACK * candidates[0][1].rows))
    near = [(k, e) for k, e in candidates if e.matches >= best_m - slack]
    scored = sorted(
        near, key=lambda ke: (_scale_score(rows_full, codes, ke[1].credits, priors.ref), ke[1].matches), reverse=True
    )
    k_best, ext = scored[0]
    if k_best is not None:
        sc = _scale_score(rows_full, codes, ext.credits, priors.ref)
        good = lambda s: s[1] and s[3]  # noqa: E731 - whole credits and a typical semester total
        alts = [
            (k, e) for k, e in scored[1:]
            if e.matches >= ext.matches - slack and good(_scale_score(rows_full, codes, e.credits, priors.ref))
        ]
        if sc[0] > 0.5:
            note = f"scale from printed credit totals ({sc[0]:.0%} of students agree)"
        elif not good(sc):
            note = (
                f"weak scale: chose ×{k_best} of ratios {[int(v) for v in first.credits]} as the most "
                f"typical (usual credit {priors.ref:g}, semester total {TYPICAL_TOTAL[0]}-{TYPICAL_TOTAL[1]})"
            )
            ambiguous = True
        elif alts:
            note = (
                f"scale ambiguous: chose ×{k_best} of ratios {[int(v) for v in first.credits]} "
                f"(usual credit {priors.ref:g}); also plausible: "
                + ", ".join(f"×{k}" for k, _ in alts)
            )
            ambiguous = True
        else:
            note = f"scale ×{k_best} of ratios {[int(v) for v in first.credits]} is the only plausible one"
        if first.alternatives:
            note += f"; {len(first.alternatives) + 1} non-proportional ratio vectors fit the first group equally well"
    priors.add(ext.priors.known)  # later components of the semester see these credits

    rate = ext.matches / ext.rows if ext.rows else 0.0
    if rate < GOOD_MATCH_RATE or note.startswith("uninformative"):
        confidence = "low"
    elif ambiguous or first.alternatives:
        confidence = "medium"
    else:
        confidence = "high"
    seen = Counter(c for e in comp_ev for c in e.unknown)
    weak = sorted(c for c in comp if seen[c] < WEAK_EVIDENCE_ROWS)
    alternatives = [dict(zip(first_codes, alt)) for alt in first.alternatives]
    return _ComponentResult(ext.credits, ext.matches, ext.rows, note, confidence, alternatives, weak, ext.steps)


# --- public --------------------------------------------------------------------------------


def infer_credits(doc: ParsedDocument, catalog: dict[str, float] | None = None) -> dict:
    """Infer missing per-subject credits from printed SGPAs and fill them into `doc`.

    Applies `catalog` first (if given). Subjects whose credits are already set (printed or
    catalog) are anchors and are never changed. Fills `credits`/`credits_source="inferred"` on
    subject rows and `credits_registered`/`credits_secured` on students when missing.

    Returns::

        {"groups": [{"semester", "subjects": [...], "credits": [...aligned...], "students",
                     "evidence", "matched", "match_rate", "total_credits", "scale_note",
                     "confidence", "mismatched_rolls"}],          # one per distinct subject set
         "components": [{"semester", "subjects", "credits": {code: cr}, "evidence", "matched",
                         "match_rate", "scale_note", "confidence", "fail_policy",
                         "alternatives", "weak_subjects", "steps"}],
         "fail_policy": {"<semester>": "counted" | "excluded"},   # str keys (BSON-safe)
         "unresolved": [{"subject_code", "semester", "reason"}],
         "subjects": {code: {"credits", "source", "students"}},
         "filled_subject_rows": n, "filled_totals": n, "catalog_filled": n}
    """
    college = doc.source.college
    report: dict[str, Any] = {
        "groups": [],
        "components": [],
        "fail_policy": {},
        "unresolved": [],
        "subjects": {},
        "filled_subject_rows": 0,
        "filled_totals": 0,
        "catalog_filled": apply_catalog(doc, catalog) if catalog else 0,
    }
    doc_known: dict[str, float] = {}
    for st in doc.students:
        for sub in st.subjects:
            if sub.credits is not None:
                doc_known.setdefault(sub.subject_code, float(sub.credits))
    if catalog:
        known_with_catalog = {k: float(v) for k, v in catalog.items() if v is not None}
        known_with_catalog.update(doc_known)
    else:
        known_with_catalog = dict(doc_known)

    # Subject codes belong to one semester's scheme → solve each semester separately.
    by_sem: dict[int, list[StudentSemesterResult]] = defaultdict(list)
    for st in doc.students:
        by_sem[st.semester].append(st)

    solved: dict[tuple[int, str], float] = {}
    for sem, students in sorted(by_sem.items()):
        missing = {sub.subject_code for st in students for sub in st.subjects if sub.credits is None}
        if not missing:
            continue
        evidence = _evidence(college, students)
        comps = _components([e.unknown for e in evidence if e.unknown])
        size = Counter(c for e in evidence for c in e.unknown)
        # Biggest components first: their (well-determined) credits inform the priors of the
        # small ones (e.g. backlog-only students).
        comps.sort(key=lambda c: (-sum(size[x] for x in c), sorted(c)))
        has_fail = any(f for e in evidence for _, _, f, k in e.subs if k is None)

        # Whether failed credits count in the denominator is a property of the college, so
        # pick it per semester (summed over components) rather than per component.
        best: Optional[tuple[int, bool, list[tuple[set[str], _ComponentResult]]]] = None
        for fail_in_den in (True, False) if has_fail else (True,):
            priors = _Priors(known_with_catalog)
            results = []
            total = 0
            for comp in comps:
                r = _solve_component(evidence, comp, fail_in_den, priors)
                if r is not None:
                    results.append((comp, r))
                    total += r.matches
            if best is None or total > best[0]:
                best = (total, fail_in_den, results)
        assert best is not None
        _, fail_in_den, results = best
        policy = "counted" if fail_in_den else "excluded"
        report["fail_policy"][str(sem)] = policy  # str keys: the report is stored in MongoDB

        comp_of: dict[str, dict[str, Any]] = {}
        for comp, r in results:
            for code, cr in r.credits.items():
                solved[(sem, code)] = cr
            entry = {
                "semester": sem,
                "subjects": sorted(comp),
                "credits": r.credits,
                "evidence": r.rows,
                "matched": r.matches,
                "match_rate": round(r.matches / r.rows, 4) if r.rows else None,
                "scale_note": r.scale_note,
                "confidence": r.confidence,
                "fail_policy": f"failed credits {policy} in the denominator",
                "alternatives": r.alternatives,
                "weak_subjects": r.weak_subjects,
                "steps": r.steps,
            }
            report["components"].append(entry)
            for code in comp:
                comp_of[code] = entry
            logger.info(
                "infer_credits %s sem %s: %d subjects, %d/%d students reproduced (%s) - %s",
                college, sem, len(comp), r.matches, r.rows, r.confidence, r.scale_note,
            )
        sem_credits = {code: cr for (s, code), cr in solved.items() if s == sem}
        report["groups"].extend(_group_reports(college, students, sem_credits, fail_in_den, comp_of))
        for code in sorted(missing - sem_credits.keys()):
            report["unresolved"].append(
                {"subject_code": code, "semester": sem, "reason": "no student with a usable SGPA took it"}
            )

    # Fill the document.
    filled = 0
    for st in doc.students:
        for sub in st.subjects:
            if sub.credits is None and (st.semester, sub.subject_code) in solved:
                sub.credits = solved[(st.semester, sub.subject_code)]
                sub.credits_source = "inferred"
                filled += 1
    report["filled_subject_rows"] = filled
    report["filled_totals"] = fill_totals(doc)

    counts: Counter[str] = Counter()
    info: dict[str, dict[str, Any]] = {}
    for st in doc.students:
        for sub in st.subjects:
            counts[sub.subject_code] += 1
            if sub.credits is not None:
                info.setdefault(sub.subject_code, {"credits": sub.credits, "source": sub.credits_source})
    for code, d in info.items():
        d["students"] = counts[code]
    report["subjects"] = info
    return report


def _group_reports(
    college: str,
    students: list[StudentSemesterResult],
    inferred: dict[str, float],
    fail_in_den: bool,
    comp_of: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """One summary per distinct subject set (electives form separate groups)."""
    groups: dict[tuple[str, ...], list[StudentSemesterResult]] = defaultdict(list)
    for st in students:
        if is_partial_scope(st):  # listed subjects don't explain the printed SGPA
            continue
        groups[tuple(sorted(sub.subject_code for sub in st.subjects))].append(st)
    out = []
    for codes, members in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if not any(c in inferred for c in codes):
            continue
        used = matched = 0
        bad: list[str] = []
        for st in members:
            v = recompute_sgpa(college, st, credits_override=inferred, fail_in_den=fail_in_den)
            if v is None or st.sgpa is None:
                continue
            used += 1
            if sgpa_matches(v, st.sgpa):
                matched += 1
            else:
                bad.append(st.roll_no)
        cr: list[Optional[float]] = []
        for c in codes:
            if c in inferred:
                cr.append(inferred[c])
            else:
                cr.append(next((s.credits for m in members for s in m.subjects if s.subject_code == c), None))
        comps = [comp_of[c] for c in codes if c in comp_of]
        confs = [c["confidence"] for c in comps]
        conf = "low" if "low" in confs else "medium" if "medium" in confs else "high"
        notes = list(dict.fromkeys(c["scale_note"] for c in comps))
        out.append(
            {
                "semester": members[0].semester,
                "subjects": list(codes),
                "credits": cr,
                "students": len(members),
                "evidence": used,
                "matched": matched,
                "match_rate": round(matched / used, 4) if used else None,
                "total_credits": sum(v for v in cr if v is not None),
                "scale_note": "; ".join(notes),
                "confidence": conf,
                "mismatched_rolls": bad[:25],
            }
        )
    return out
