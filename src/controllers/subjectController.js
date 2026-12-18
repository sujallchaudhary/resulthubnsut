const { normalizeGrade, normalizeGradeExpr, isFailGrade, isResultGrade, recordMarks, FAIL_GRADES, NON_RESULT_GRADES } = require('../utils/grades');

// Letter-grade fallback for "low" outcomes when a record has no trustworthy marks.
const LOW_GRADES = ['C', 'D', 'P', 'F', 'FD', 'AB'];
// Marks are grade points (0–10) in every college, so "C or below" is <= 5 regardless of
// each college's letter scale (IGDTUW has C+, DTU has P, etc.).
const LOW_MARKS_THRESHOLD = 5;
const KILLER_THRESHOLD = 0.2;
const MIN_FILTERED_SAMPLE = 5;

/**
 * Classify a subject's difficulty based on average marks (0–10 scale).
 *   avg >= 8  → "Easy"
 *   avg >= 6  → "Medium"
 *   avg <  6  → "Hard"
 */
const classifyDifficulty = (avg) => {
  if (avg >= 8) return 'Easy';
  if (avg >= 6) return 'Medium';
  return 'Hard';
};

/**
 * GET /api/:college/subjects/codes
 * Returns every distinct subject code on record, for autocomplete/typeahead.
 */
const getSubjectCodes = async (req, res, next) => {
  try {
    const { Score } = req.models;
    const raw = await Score.distinct('subject_code');
    // Analytics lookups are case-insensitive, so collapse case-only duplicates.
    const byUpper = new Map();
    for (const c of raw) {
      if (typeof c !== 'string' || !c.trim()) continue;
      const key = c.trim().toUpperCase();
      if (!byUpper.has(key)) byUpper.set(key, c.trim());
    }
    const codes = [...byUpper.values()].sort();

    return res.json({
      success: true,
      data: codes,
      message: 'Subject codes retrieved successfully',
    });
  } catch (err) {
    next(err);
  }
};

const MARKS_BUCKETS = [
  { range: '0-2', min: 0, max: 2 },
  { range: '2-4', min: 2, max: 4 },
  { range: '4-6', min: 4, max: 6 },
  { range: '6-8', min: 6, max: 8 },
  { range: '8-10', min: 8, max: 10.01 },
];

const CGPA_BANDS = [
  { band: '<6', min: 0, max: 6 },
  { band: '6-7', min: 6, max: 7 },
  { band: '7-8', min: 7, max: 8 },
  { band: '8-9', min: 8, max: 9 },
  { band: '9+', min: 9, max: 10.01 },
];

const escapeRegex = (str) => str.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');


const round2 = (n) => parseFloat(n.toFixed(2));
const avg = (nums) => (nums.length ? nums.reduce((a, b) => a + b, 0) / nums.length : 0);

const median = (sortedNums) => {
  const n = sortedNums.length;
  if (n === 0) return 0;
  const mid = Math.floor(n / 2);
  return n % 2 === 0 ? (sortedNums[mid - 1] + sortedNums[mid]) / 2 : sortedNums[mid];
};

const stdDev = (nums, mean) => {
  if (nums.length === 0) return 0;
  const variance = nums.reduce((sum, n) => sum + (n - mean) ** 2, 0) / nums.length;
  return Math.sqrt(variance);
};

const mode = (items) => {
  const counts = {};
  let best = null;
  for (const it of items) {
    counts[it] = (counts[it] || 0) + 1;
    if (best === null || counts[it] > counts[best]) best = it;
  }
  return best;
};

const isLow = (s) => (s._marks !== undefined ? s._marks <= LOW_MARKS_THRESHOLD : LOW_GRADES.includes(s._grade));
const isFail = (s) => isFailGrade(s._grade);

const buildVerdict = ({ isKiller, lowGradePct, avgMarks, relativeDelta }) => {
  if (isKiller || lowGradePct > 30) {
    return { label: 'Risky Pick', reason: `Over ${lowGradePct.toFixed(0)}% of students scored C or below. Go in prepared or with a backup plan.` };
  }
  if (relativeDelta !== null && relativeDelta <= -0.75) {
    return { label: 'Moderate Pick', reason: `Students typically score ${Math.abs(relativeDelta).toFixed(1)} grade points below their own CGPA here.` };
  }
  if (avgMarks >= 8 && lowGradePct < 10) {
    return { label: 'Safe Pick', reason: `Strong average grades and less than ${Math.ceil(lowGradePct)}% low scorers historically.` };
  }
  return { label: 'Moderate Pick', reason: 'Performance has been mixed — outcomes depend a lot on preparation and faculty.' };
};

/**
 * Relative difficulty: how students score in this subject vs. their own CGPA.
 * Raw averages are biased by *who* takes a subject (an elective full of 9-pointers looks
 * "easy"); comparing against each student's own baseline removes that bias.
 */
const classifyRelative = (delta) => {
  if (delta >= 0.5) return 'Scoring';
  if (delta <= -0.5) return 'Tougher than usual';
  return 'On par';
};

const ANALYTICS_CACHE_TTL_MS = 24 * 60 * 60 * 1000; // 24h — refreshed lazily on next request after expiry
const SUBJECT_AVERAGES_CACHE_KEY = 'subjectAveragesV2';

/**
 * Average marks of every subject (for the "harder than X% of subjects" comparison).
 * This aggregates the entire scores collection, so it is cached once for all subjects
 * instead of being recomputed on every subject's cache miss.
 */
const getAllSubjectAverages = async ({ Score, CachedStats }) => {
  const cached = await CachedStats.findOne({ key: SUBJECT_AVERAGES_CACHE_KEY }).lean();
  if (cached && Date.now() - new Date(cached.updatedAt).getTime() < ANALYTICS_CACHE_TTL_MS) return cached.data;

  const averages = await Score.aggregate([
    {
      $addFields: {
        _marksNum: { $convert: { input: '$marks', to: 'double', onError: null, onNull: null } },
      },
    },
    { $addFields: { _grade: normalizeGradeExpr('$grade') } },
    // Same exclusions as recordMarks(): placeholder rows, and passing grades imported with marks 0.
    {
      $match: {
        _marksNum: { $ne: null },
        _grade: { $nin: NON_RESULT_GRADES },
        $or: [{ _marksNum: { $ne: 0 } }, { _grade: { $in: FAIL_GRADES } }],
      },
    },
    { $group: { _id: { $toUpper: '$subject_code' }, avg_marks: { $avg: '$_marksNum' } } },
  ]);
  const data = averages.map((a) => a.avg_marks);
  await CachedStats.findOneAndUpdate({ key: SUBJECT_AVERAGES_CACHE_KEY }, { data }, { upsert: true });
  return data;
};

/**
 * Computes the full analytics payload for a subject code from scratch.
 * Optional `scope` narrows it to one batch (`year`) and/or branch.
 * Returns null if there are no matching records.
 */
const computeSubjectAnalytics = async (models, code, scope = {}) => {
  const { Score, Student } = models;
  const codeMatch = { subject_code: new RegExp(`^${escapeRegex(code)}$`, 'i') };

  // RL / blank-grade rows are placeholders, not results — leave them out of every statistic.
  const scores = (await Score.find(codeMatch, 'roll_no branch_code grade marks semester').lean())
    .filter((s) => isResultGrade(s.grade));
  if (scores.length === 0) return null;

  const rollNos = [...new Set(scores.map((s) => s.roll_no))];
  const students = await Student.find({ rollNo: { $in: rollNos } }, 'rollNo name branch_code year_of_study cgpa').lean();
  const studentByRoll = {};
  for (const st of students) studentByRoll[st.rollNo] = st;

  // Precompute parsed marks + normalized grade once per record so every breakdown
  // below reads consistent values instead of re-deriving them (and disagreeing).
  let enriched = scores.map((s) => {
    const student = studentByRoll[s.roll_no] || null;
    return {
      ...s,
      // Some imports (all of IGDTUW) left branch_code null on score rows — fall back to the student's.
      branch_code: s.branch_code || student?.branch_code || null,
      _marks: recordMarks(s.grade, s.marks) ?? undefined,
      _grade: normalizeGrade(s.grade),
      _student: student,
    };
  });
  if (scope.year) enriched = enriched.filter((s) => s._student?.year_of_study === scope.year);
  if (scope.branch) enriched = enriched.filter((s) => (s.branch_code || '').toUpperCase() === scope.branch);
  if (enriched.length === 0) return null;

  const numericScores = enriched.filter((s) => s._marks !== undefined);
  const marksArr = numericScores.map((s) => s._marks).sort((a, b) => a - b);

  const totalStudents = enriched.length;
  const avgMarks = avg(marksArr);
  const medianMarks = median(marksArr);
  const highestMarks = marksArr.length ? marksArr[marksArr.length - 1] : 0;
  const lowestMarks = marksArr.length ? marksArr[0] : 0;
  const standardDeviation = stdDev(marksArr, avgMarks);

  /* ── Grade distribution & pass/fail ─────────────────────────────── */
  const gradeDistribution = {};
  const gradeMarks = {};
  let lowCount = 0;
  let failCount = 0;
  for (const s of enriched) {
    gradeDistribution[s._grade] = (gradeDistribution[s._grade] || 0) + 1;
    if (s._marks !== undefined) (gradeMarks[s._grade] ||= []).push(s._marks);
    if (isLow(s)) lowCount += 1;
    if (isFail(s)) failCount += 1;
  }
  const gradeDistributionPct = {};
  for (const [g, count] of Object.entries(gradeDistribution)) {
    gradeDistributionPct[g] = round2((count / totalStudents) * 100);
  }
  // Ordered list (best grade first) — ordering by the grade's grade points keeps it
  // correct for every college's letter scale without hard-coding one.
  const gradeBreakdown = Object.entries(gradeDistribution)
    .map(([grade, count]) => ({
      grade,
      count,
      percentage: gradeDistributionPct[grade],
      grade_points: gradeMarks[grade] ? round2(median([...gradeMarks[grade]].sort((a, b) => a - b))) : null,
    }))
    .sort((a, b) => (b.grade_points ?? -1) - (a.grade_points ?? -1) || b.count - a.count);

  const lowGradePct = (lowCount / totalStudents) * 100;
  const passPct = 100 - (failCount / totalStudents) * 100;

  /* ── Marks histogram ────────────────────────────────────────────── */
  const marksHistogram = MARKS_BUCKETS.map((b) => ({
    range: b.range,
    count: marksArr.filter((m) => m >= b.min && m < b.max).length,
  }));

  /* ── Branch-wise breakdown ──────────────────────────────────────── */
  const byBranch = {};
  for (const s of enriched) {
    const key = s.branch_code || 'Unknown';
    if (!byBranch[key]) byBranch[key] = { marks: [], low: 0, total: 0 };
    byBranch[key].total += 1;
    if (s._marks !== undefined) byBranch[key].marks.push(s._marks);
    if (isLow(s)) byBranch[key].low += 1;
  }
  const branchBreakdown = Object.entries(byBranch)
    .map(([branch_code, v]) => ({
      branch_code,
      total_students: v.total,
      avg_marks: round2(avg(v.marks)),
      low_grade_percentage: round2((v.low / v.total) * 100),
    }))
    .sort((a, b) => b.total_students - a.total_students);

  /* ── Semester-wise breakdown ─────────────────────────────────────── */
  const bySemester = {};
  for (const s of enriched) {
    const key = String(s.semester);
    if (!bySemester[key]) bySemester[key] = { marks: [], total: 0 };
    bySemester[key].total += 1;
    if (s._marks !== undefined) bySemester[key].marks.push(s._marks);
  }
  const semesterBreakdown = Object.entries(bySemester)
    .map(([semester, v]) => ({
      semester: isNaN(Number(semester)) ? semester : Number(semester),
      total_students: v.total,
      avg_marks: round2(avg(v.marks)),
    }))
    .sort((a, b) => Number(a.semester) - Number(b.semester));

  /* ── Year-wise trend ─────────────────────────────────────────────── */
  const byYear = {};
  for (const s of enriched) {
    const year = s._student?.year_of_study;
    if (!year) continue;
    if (!byYear[year]) byYear[year] = { marks: [], low: 0, total: 0, grades: [] };
    byYear[year].total += 1;
    byYear[year].grades.push(s._grade);
    if (s._marks !== undefined) byYear[year].marks.push(s._marks);
    if (isLow(s)) byYear[year].low += 1;
  }
  const yearBreakdown = Object.entries(byYear)
    .map(([year_of_study, v]) => ({
      year_of_study,
      total_students: v.total,
      avg_marks: round2(avg(v.marks)),
      low_grade_percentage: round2((v.low / v.total) * 100),
      most_common_grade: mode(v.grades),
    }))
    .sort((a, b) => a.year_of_study.localeCompare(b.year_of_study));

  /* ── Relative difficulty (subject marks vs. each student's own CGPA) ── */
  const deltas = numericScores
    .filter((s) => typeof s._student?.cgpa === 'number' && s._student.cgpa > 0)
    .map((s) => s._marks - s._student.cgpa);
  const relativeDelta = deltas.length >= MIN_FILTERED_SAMPLE ? avg(deltas) : null;
  const relativeDifficulty = relativeDelta === null
    ? null
    : {
        avg_delta_vs_cgpa: round2(relativeDelta),
        label: classifyRelative(relativeDelta),
        scored_above_own_cgpa_pct: round2((deltas.filter((d) => d > 0).length / deltas.length) * 100),
        sample_size: deltas.length,
      };

  /* ── Expected outcome by CGPA band ("what do students like me get?") ── */
  const cgpaBandBreakdown = CGPA_BANDS.map((b) => {
    const inBand = enriched.filter(
      (s) => typeof s._student?.cgpa === 'number' && s._student.cgpa > 0 && s._student.cgpa >= b.min && s._student.cgpa < b.max,
    );
    const marks = inBand.filter((s) => s._marks !== undefined).map((s) => s._marks);
    return {
      cgpa_band: b.band,
      total_students: inBand.length,
      avg_marks: marks.length ? round2(avg(marks)) : null,
      most_common_grade: inBand.length ? mode(inBand.map((s) => s._grade)) : null,
      low_grade_percentage: inBand.length ? round2((inBand.filter(isLow).length / inBand.length) * 100) : null,
    };
  }).filter((b) => b.total_students > 0);

  /* ── Top scorers ─────────────────────────────────────────────────── */
  const maxScorersCount = marksArr.filter((m) => m === highestMarks).length;
  const topScorers = [...numericScores]
    .sort((a, b) => b._marks - a._marks || (b._student?.cgpa ?? 0) - (a._student?.cgpa ?? 0))
    .slice(0, 5)
    .map((s) => ({
      roll_no: s.roll_no,
      name: s._student?.name ?? null,
      marks: s._marks,
      grade: s._grade,
      branch_code: s.branch_code,
    }));

  /* ── Comparison against the overall subject pool ─────────────────── */
  const allSubjectAverages = await getAllSubjectAverages(models);
  const overallAvgAcrossSubjects = allSubjectAverages.length ? avg(allSubjectAverages) : avgMarks;
  const harderCount = allSubjectAverages.filter((a) => a < avgMarks).length;
  const harderThanPct = allSubjectAverages.length
    ? parseFloat(((harderCount / allSubjectAverages.length) * 100).toFixed(1))
    : 0;

  const difficulty = classifyDifficulty(avgMarks);
  const isKiller = lowGradePct > KILLER_THRESHOLD * 100;

  return {
    // Use the searched code, not scores[0].subject_code — real records occasionally
    // have a null/blank subject_code from bad imports even though they matched the regex.
    subject_code: code,
    scope: { year: scope.year || null, branch: scope.branch || null },
    total_students: totalStudents,
    avg_marks: round2(avgMarks),
    median_marks: round2(medianMarks),
    highest_marks: highestMarks,
    lowest_marks: lowestMarks,
    max_scorers_count: maxScorersCount,
    std_dev: round2(standardDeviation),
    pass_percentage: round2(passPct),
    fail_percentage: round2(100 - passPct),
    difficulty,
    relative_difficulty: relativeDifficulty,
    is_killer: isKiller,
    low_grade_percentage: round2(lowGradePct),
    grade_distribution: gradeDistribution,
    grade_distribution_pct: gradeDistributionPct,
    grade_breakdown: gradeBreakdown,
    marks_histogram: marksHistogram,
    cgpa_band_breakdown: cgpaBandBreakdown,
    branch_breakdown: branchBreakdown,
    semester_breakdown: semesterBreakdown,
    year_breakdown: yearBreakdown,
    top_scorers: topScorers,
    comparison: {
      overall_avg_marks_all_subjects: round2(overallAvgAcrossSubjects),
      difference_from_overall: round2(avgMarks - overallAvgAcrossSubjects),
      harder_than_percentage: harderThanPct,
    },
    verdict: buildVerdict({ isKiller, lowGradePct, avgMarks, relativeDelta }),
  };
};

/**
 * GET /api/:college/subjects/:code/analytics?year=2023&branch=UCS
 * `year` (batch) and `branch` are optional scope filters.
 */
const getSubjectAnalytics = async (req, res, next) => {
  try {
    const { CachedStats } = req.models;
    const code = req.params.code.trim().toUpperCase();
    const scope = {
      year: req.query.year ? String(req.query.year).trim() : undefined,
      branch: req.query.branch ? String(req.query.branch).trim().toUpperCase() : undefined,
    };
    // v4: shared grade normalization ("0"→O, RL excluded, bad zero marks ignored).
    // v3: grade-point-based low/fail classification, relative difficulty, CGPA bands, scope filters.
    const cacheKey = `subjectAnalyticsV4:${code}:${scope.year || '*'}:${scope.branch || '*'}`;

    const cached = await CachedStats.findOne({ key: cacheKey }).lean();
    const isFresh = cached && Date.now() - new Date(cached.updatedAt).getTime() < ANALYTICS_CACHE_TTL_MS;

    if (isFresh) {
      return res.json({
        success: true,
        data: cached.data,
        cachedAt: cached.updatedAt,
        message: 'Subject analytics retrieved successfully (cached)',
      });
    }

    const data = await computeSubjectAnalytics(req.models, code, scope);

    if (!data) {
      if (cached) {
        // Stale cache but no records found on recompute (e.g. code was renamed) — serve stale rather than 404.
        return res.json({
          success: true,
          data: cached.data,
          cachedAt: cached.updatedAt,
          message: 'Subject analytics retrieved successfully (stale cache)',
        });
      }
      return res.status(404).json({
        success: false,
        data: null,
        message: `No records found for subject '${code}'${scope.year || scope.branch ? ' with the given filters' : ''}`,
      });
    }

    const doc = await CachedStats.findOneAndUpdate(
      { key: cacheKey },
      { data },
      { upsert: true, new: true },
    );

    return res.json({
      success: true,
      data,
      cachedAt: doc.updatedAt,
      message: 'Subject analytics retrieved successfully',
    });
  } catch (err) {
    next(err);
  }
};

module.exports = { getSubjectAnalytics, getSubjectCodes };
