/**
 * Shared grade/marks normalization. Imported data is messy, so every endpoint should
 * read grades and marks through these helpers instead of trusting the raw values:
 *   - "O" (outstanding) was sometimes imported as the digit "0" — which reads as a fail
 *   - casing is inconsistent ("c" vs "C")
 *   - marks are sometimes numeric strings
 *   - some passing grades carry marks 0, and "RL" (result later) rows carry marks 0,
 *     neither of which is a real score of zero
 */

const FAIL_GRADES = ['F', 'FD', 'AB'];
// Placeholder rows that are not an actual result yet.
const NON_RESULT_GRADES = ['', 'RL'];
// Every legitimate letter grade across NSUT / DTU / IGDTUW.
const KNOWN_GRADES = ['O', 'A+', 'A', 'B+', 'B', 'C+', 'C', 'D', 'P', 'F', 'FD', 'AB', 'RL'];

/** Uppercase/trim, and repair the "0" → "O" import error. Returns '' for missing. */
const normalizeGrade = (raw) => {
  const g = (raw ?? '').toString().trim().toUpperCase();
  return g === '0' ? 'O' : g;
};

const isFailGrade = (grade) => FAIL_GRADES.includes(normalizeGrade(grade));
const isResultGrade = (grade) => !NON_RESULT_GRADES.includes(normalizeGrade(grade));

/** Parse marks (grade points, 0–10). Returns null when missing/unparseable. */
const parseMarksRaw = (raw) => {
  const n = typeof raw === 'number' ? raw : parseFloat(raw);
  return Number.isFinite(n) ? n : null;
};

/**
 * Marks for a score record, or null when they can't be trusted:
 *   - not an actual result yet (RL / blank grade)
 *   - a passing letter grade with marks 0 (bad import — would otherwise count as a fail)
 */
const recordMarks = (grade, rawMarks) => {
  const g = normalizeGrade(grade);
  const m = parseMarksRaw(rawMarks);
  if (m === null || !isResultGrade(g)) return null;
  if (m === 0 && KNOWN_GRADES.includes(g) && !FAIL_GRADES.includes(g)) return null;
  return m;
};

/**
 * MongoDB aggregation expression equivalent of normalizeGrade(), for use in pipelines.
 * @param {string} field e.g. '$grade'
 */
const normalizeGradeExpr = (field) => ({
  $let: {
    vars: { g: { $toUpper: { $trim: { input: { $ifNull: [{ $toString: field }, ''] } } } } },
    in: { $cond: [{ $eq: ['$$g', '0'] }, 'O', '$$g'] },
  },
});

module.exports = {
  FAIL_GRADES,
  KNOWN_GRADES,
  NON_RESULT_GRADES,
  normalizeGrade,
  normalizeGradeExpr,
  isFailGrade,
  isResultGrade,
  parseMarksRaw,
  recordMarks,
};
