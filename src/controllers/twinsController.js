const { normalizeGrade, isFailGrade, isResultGrade, recordMarks } = require('../utils/grades');

/* ── constants ── */

// Fallback only — used when a record has no numeric marks. Letter scales differ per
// college (e.g. IGDTUW tops out at A+), so marks are preferred whenever present.
const GRADE_TO_NUMERIC = {
  O: 10, 'A+': 9, A: 8, 'B+': 7, B: 6, 'C+': 5.5, C: 5, D: 4, P: 4, F: 0, FD: 0, AB: 0,
};
const GRADE_LIST = ['O', 'A+', 'A', 'B+', 'B', 'C+', 'C', 'D', 'P', 'F', 'FD', 'AB'];

const DEFAULT_LIMIT = 10;
const MAX_LIMIT = 20;
const CGPA_SEARCH_RANGE = 2.5;
const CANDIDATE_CAP_SAME_DEPT = 600;
const CANDIDATE_CAP_OTHER_DEPT = 400;
const PHASE1_SHORTLIST = 120;
const DIVERSITY_RATIO = 0.3;

/* ── weight presets ── */

const WEIGHTS = {
  full:      { sgpa: 0.25, subject: 0.30, cgpa: 0.15, overlap: 0.15, gradeDist: 0.15 },
  noSubject: { sgpa: 0.40, subject: 0,    cgpa: 0.30, overlap: 0,    gradeDist: 0.30 },
  noSgpa:    { sgpa: 0,    subject: 0.45, cgpa: 0.20, overlap: 0.15, gradeDist: 0.20 },
  cgpaOnly:  { sgpa: 0,    subject: 0,    cgpa: 0.50, overlap: 0,    gradeDist: 0.50 },
};

/* ── helpers ── */

function gradeNumeric(grade) {
  return GRADE_TO_NUMERIC[normalizeGrade(grade)] ?? 0;
}

function buildGradeDistribution(scores) {
  const dist = {};
  if (!scores || scores.length === 0) return dist;
  for (const s of scores) {
    const g = normalizeGrade(s.grade);
    dist[g] = (dist[g] || 0) + 1;
  }
  const total = scores.length;
  for (const g of Object.keys(dist)) dist[g] /= total;
  return dist;
}

function computeGradeDistSimilarity(targetDist, candDist) {
  let dotProduct = 0, magTarget = 0, magCand = 0;
  for (const g of GRADE_LIST) {
    const a = targetDist[g] || 0;
    const b = candDist[g] || 0;
    dotProduct += a * b;
    magTarget += a * a;
    magCand += b * b;
  }
  magTarget = Math.sqrt(magTarget);
  magCand = Math.sqrt(magCand);
  if (magTarget === 0 || magCand === 0) return { score: 0 };
  return { score: (dotProduct / (magTarget * magCand)) * 100 };
}

function buildSemesterGradeDists(scores) {
  const bySem = {};
  for (const s of scores) {
    if (!bySem[s.semester]) bySem[s.semester] = [];
    bySem[s.semester].push(s);
  }
  const dists = {};
  for (const sem of Object.keys(bySem)) dists[sem] = buildGradeDistribution(bySem[sem]);
  return dists;
}

function computeSgpaSimilarity(targetMap, candMap) {
  const common = Object.keys(targetMap).filter((s) => candMap[s] != null);
  if (common.length === 0) return { score: 0, count: 0 };
  const totalDiff = common.reduce((sum, s) => sum + Math.abs(targetMap[s] - candMap[s]), 0);
  return { score: Math.max(0, 1 - totalDiff / common.length / 3) * 100, count: common.length };
}

function computeSubjectSimilarity(targetScores, candScores) {
  const targetCodes = Object.keys(targetScores);
  const common = targetCodes.filter((s) => candScores[s] != null);
  if (common.length === 0) return { score: 0, count: 0, overlapRatio: 0 };
  const totalDiff = common.reduce((sum, code) => {
    const tgt = targetScores[code], cnd = candScores[code];
    const tm = recordMarks(tgt.grade, tgt.marks), cm = recordMarks(cnd.grade, cnd.marks);
    // Both sides on the same 0–10 scale, so a full-scale gap = 1.0 penalty.
    if (tm !== null && cm !== null) return sum + Math.min(1, Math.abs(tm - cm) / 10);
    return sum + Math.min(1, Math.abs(gradeNumeric(tgt.grade) - gradeNumeric(cnd.grade)) / 10);
  }, 0);
  return {
    score: Math.max(0, 1 - totalDiff / common.length) * 100,
    count: common.length,
    overlapRatio: common.length / targetCodes.length,
  };
}

function computeCgpaSimilarity(a, b) {
  return Math.max(0, 1 - Math.abs(a - b) / 3) * 100;
}

function selectWeights(hasSubjects, hasSgpa) {
  if (hasSubjects && hasSgpa) return WEIGHTS.full;
  if (!hasSubjects && hasSgpa) return WEIGHTS.noSubject;
  if (hasSubjects && !hasSgpa) return WEIGHTS.noSgpa;
  return WEIGHTS.cgpaOnly;
}

function identifyStrongWeak(scores, n = 3) {
  const points = (s) => recordMarks(s.grade, s.marks) ?? gradeNumeric(s.grade);
  const valid = scores.filter((s) => isResultGrade(s.grade) && !isFailGrade(s.grade));
  const sorted = [...valid].sort((a, b) => points(b) - points(a));
  return {
    strong: sorted.slice(0, n).map((s) => s.subject_code),
    weak: sorted.slice(-n).map((s) => s.subject_code),
  };
}

/* ── main handler ── */

/**
 * GET /api/:college/students/:rollNo/twins?limit=10
 *
 * Queries the database directly for each request.
 */
const getAcademicTwins = async (req, res, next) => {
  try {
    const { rollNo } = req.params;
    const college = req.college;
    const { Student, SGPA, Score } = req.models;
    const limit = Math.min(
      Math.max(parseInt(req.query.limit, 10) || DEFAULT_LIMIT, 1),
      MAX_LIMIT,
    );

    /* ── 1. Target student ── */

    const student = await Student.findOne({ rollNo }, 'rollNo name branch_code year_of_study cgpa').lean();
    if (!student) {
      return res.status(404).json({
        success: false,
        data: null,
        message: `Student with roll number '${rollNo}' not found`,
      });
    }

    const [targetSgpaRecords, targetScoreRecordsRaw] = await Promise.all([
      SGPA.find({ roll_no: rollNo }, 'roll_no semester sgpa').lean(),
      Score.find({ roll_no: rollNo }, 'roll_no subject_code grade marks semester').lean(),
    ]);
    // RL / blank-grade rows are placeholders, not results.
    const targetScoreRecords = targetScoreRecordsRaw.filter((r) => isResultGrade(r.grade));

    const targetSgpaMap = {};
    for (const r of targetSgpaRecords) targetSgpaMap[r.semester] = r.sgpa;

    const targetSubjectMap = {};
    for (const r of targetScoreRecords) {
      targetSubjectMap[r.subject_code] = { marks: r.marks, grade: r.grade };
    }

    const targetHasSubjects = targetScoreRecords.length > 0;
    const targetHasSgpa = targetSgpaRecords.length > 0;
    const targetSW = identifyStrongWeak(targetScoreRecords);
    const targetGradeDist = buildGradeDistribution(targetScoreRecords);
    const targetSemGradeDists = buildSemesterGradeDists(targetScoreRecords);

    /* ── 2. Candidates from DB ── */

    const cgpaLow = student.cgpa - CGPA_SEARCH_RANGE;
    const cgpaHigh = student.cgpa + CGPA_SEARCH_RANGE;
    const targetCgpa = student.cgpa;

    const [sameDeptCandidates, otherDeptCandidates] = await Promise.all([
      Student.find(
        { rollNo: { $ne: rollNo }, branch_code: student.branch_code, cgpa: { $gte: cgpaLow, $lte: cgpaHigh } },
        'rollNo name branch_code year_of_study cgpa',
      ).sort({ cgpa: -1 }).limit(CANDIDATE_CAP_SAME_DEPT).lean(),
      Student.find(
        { rollNo: { $ne: rollNo }, branch_code: { $ne: student.branch_code }, cgpa: { $gte: cgpaLow, $lte: cgpaHigh } },
        'rollNo name branch_code year_of_study cgpa',
      ).sort({ cgpa: -1 }).limit(CANDIDATE_CAP_OTHER_DEPT).lean(),
    ]);

    // Sort by CGPA proximity
    const byCgpaProx = (a, b) => Math.abs(a.cgpa - targetCgpa) - Math.abs(b.cgpa - targetCgpa);
    sameDeptCandidates.sort(byCgpaProx);
    otherDeptCandidates.sort(byCgpaProx);

    const allCandidates = [...sameDeptCandidates, ...otherDeptCandidates];

    if (allCandidates.length === 0) {
      return res.json({
        success: true,
        data: {
          student: { rollNo, name: student.name, branch_code: student.branch_code, year_of_study: student.year_of_study, cgpa: student.cgpa },
          twins: [],
          poolStats: { totalCompared: 0, sameDepartment: 0, otherDepartment: 0, sameYear: 0, differentYear: 0 },
        },
        message: 'No academic twins found',
      });
    }

    /* ═══════════════════════════════════════════════════════════
     *  PHASE 1 — cheap SGPA + CGPA ranking (fetch SGPA for candidates)
     * ═══════════════════════════════════════════════════════════ */

    const candidateRollNos = allCandidates.map((c) => c.rollNo);
    const candidateSgpaRecords = await SGPA.find(
      { roll_no: { $in: candidateRollNos } },
      'roll_no semester sgpa',
    ).lean();

    // Build SGPA map per candidate
    const candSgpaByRoll = {};
    for (const r of candidateSgpaRecords) {
      if (!candSgpaByRoll[r.roll_no]) candSgpaByRoll[r.roll_no] = {};
      candSgpaByRoll[r.roll_no][r.semester] = r.sgpa;
    }

    const phase1Scored = allCandidates.map((cand) => {
      const cSgpa = candSgpaByRoll[cand.rollNo] || {};
      const sgpa = computeSgpaSimilarity(targetSgpaMap, cSgpa);
      const cgpaSim = computeCgpaSimilarity(targetCgpa, cand.cgpa);
      const quickScore = sgpa.count > 0 ? sgpa.score * 0.6 + cgpaSim * 0.4 : cgpaSim;
      const sameDepartment = cand.branch_code === student.branch_code;
      const sameYear = cand.year_of_study === student.year_of_study;
      return { ...cand, quickScore, sameDepartment, sameYear, _sgpa: sgpa, _cgpaSim: cgpaSim };
    });

    phase1Scored.sort((a, b) => b.quickScore - a.quickScore);

    const p1SameYear = phase1Scored.filter((c) => c.sameYear).slice(0, PHASE1_SHORTLIST);
    const p1DiffYear = phase1Scored.filter((c) => !c.sameYear).slice(0, PHASE1_SHORTLIST);
    const shortlist = [...p1SameYear, ...p1DiffYear];

    /* ═══════════════════════════════════════════════════════════
     *  PHASE 2 — full 5-dimension scoring (fetch scores for shortlist)
     * ═══════════════════════════════════════════════════════════ */

    const shortlistRollNos = shortlist.map((c) => c.rollNo);
    const shortlistScoreRecords = (await Score.find(
      { roll_no: { $in: shortlistRollNos } },
      'roll_no subject_code grade marks semester',
    ).lean()).filter((r) => isResultGrade(r.grade));

    // Build per-candidate score maps
    const candScoresRawByRoll = {};
    const candScoresIdxByRoll = {};
    for (const r of shortlistScoreRecords) {
      if (!candScoresRawByRoll[r.roll_no]) candScoresRawByRoll[r.roll_no] = [];
      candScoresRawByRoll[r.roll_no].push(r);
      if (!candScoresIdxByRoll[r.roll_no]) candScoresIdxByRoll[r.roll_no] = {};
      candScoresIdxByRoll[r.roll_no][r.subject_code] = { marks: r.marks, grade: r.grade };
    }

    const scored = shortlist.map((cand) => {
      const cScores = candScoresIdxByRoll[cand.rollNo] || {};
      const cRawScores = candScoresRawByRoll[cand.rollNo] || [];

      const sgpa = cand._sgpa;
      const cgpaSim = cand._cgpaSim;
      const subj = computeSubjectSimilarity(targetSubjectMap, cScores);

      const candGradeDist = buildGradeDistribution(cRawScores);
      const gradeDist = computeGradeDistSimilarity(targetGradeDist, candGradeDist);

      const candSemDists = buildSemesterGradeDists(cRawScores);
      const commonSems = Object.keys(targetSemGradeDists).filter((s) => candSemDists[s] != null);
      if (commonSems.length > 0) {
        const semAvg = commonSems.reduce(
          (sum, s) => sum + computeGradeDistSimilarity(targetSemGradeDists[s], candSemDists[s]).score,
          0,
        ) / commonSems.length;
        gradeDist.score = (gradeDist.score + semAvg) / 2;
      }

      // Weights follow what the *target* has, not what the pair shares — otherwise a
      // candidate with no common subjects/semesters drops those dimensions entirely and
      // scores ~100% on CGPA alone (e.g. a 1st-year "twin" of a final-year student).
      const w = selectWeights(targetHasSubjects, targetHasSgpa);
      const overlapScore = subj.overlapRatio * 100;

      let matchPct =
        sgpa.score * w.sgpa +
        subj.score * w.subject +
        cgpaSim * w.cgpa +
        overlapScore * w.overlap +
        gradeDist.score * w.gradeDist;

      if (cand.sameDepartment) matchPct = Math.min(100, matchPct + 2);

      return {
        rollNo: cand.rollNo,
        name: cand.name,
        branch_code: cand.branch_code,
        year_of_study: cand.year_of_study,
        cgpa: cand.cgpa,
        matchPercentage: parseFloat(matchPct.toFixed(1)),
        sameDepartment: cand.sameDepartment,
        sameYear: cand.sameYear,
        commonSubjectsCount: subj.count,
        commonSemestersCount: sgpa.count,
        similarity: {
          sgpa: parseFloat(sgpa.score.toFixed(1)),
          subjects: parseFloat(subj.score.toFixed(1)),
          cgpa: parseFloat(cgpaSim.toFixed(1)),
          subjectOverlap: parseFloat((subj.overlapRatio * 100).toFixed(1)),
          gradeDistribution: parseFloat(gradeDist.score.toFixed(1)),
        },
      };
    });

    scored.sort((a, b) => {
      const diff = b.matchPercentage - a.matchPercentage;
      if (Math.abs(diff) < 0.5 && a.sameDepartment !== b.sameDepartment) return a.sameDepartment ? -1 : 1;
      return diff;
    });

    /* ── Diversity-aware selection ── */

    const diversitySlots = Math.ceil(limit * DIVERSITY_RATIO);
    const mainSlots = limit - diversitySlots;
    const sameYearPool = scored.filter((c) => c.sameYear);
    const diffYearPool = scored.filter((c) => !c.sameYear);
    const diffYearPicks = diffYearPool.slice(0, diversitySlots);
    const sameYearPicks = sameYearPool.slice(0, mainSlots);

    const remaining = limit - sameYearPicks.length - diffYearPicks.length;
    let extraPicks = [];
    if (remaining > 0) {
      extraPicks = sameYearPicks.length < mainSlots
        ? diffYearPool.slice(diffYearPicks.length, diffYearPicks.length + remaining)
        : sameYearPool.slice(sameYearPicks.length, sameYearPicks.length + remaining);
    }

    const topTwins = [...sameYearPicks, ...diffYearPicks, ...extraPicks].sort(
      (a, b) => b.matchPercentage - a.matchPercentage,
    );

    /* ── Enrich top twins ── */

    for (const twin of topTwins) {
      const scores = candScoresRawByRoll[twin.rollNo] || [];
      const sw = identifyStrongWeak(scores);
      twin.sharedStrongSubjects = targetSW.strong.filter((s) => sw.strong.includes(s));
      twin.sharedWeakSubjects = targetSW.weak.filter((s) => sw.weak.includes(s));

      const cSgpa = candSgpaByRoll[twin.rollNo] || {};
      twin.sgpaTrend = Object.entries(cSgpa)
        .sort(([a], [b]) => Number(a) - Number(b))
        .map(([, val]) => val);
    }

    /* ── Pool stats ── */

    const sameYearCount = allCandidates.filter((c) => c.year_of_study === student.year_of_study).length;

    const response = {
      success: true,
      data: {
        student: { rollNo, name: student.name, branch_code: student.branch_code, year_of_study: student.year_of_study, cgpa: student.cgpa },
        twins: topTwins,
        poolStats: {
          totalCompared: allCandidates.length,
          sameDepartment: sameDeptCandidates.length,
          otherDepartment: otherDeptCandidates.length,
          sameYear: sameYearCount,
          differentYear: allCandidates.length - sameYearCount,
        },
      },
      message: 'Academic twins found successfully',
    };

    return res.json(response);
  } catch (err) {
    next(err);
  }
};

module.exports = { getAcademicTwins };
