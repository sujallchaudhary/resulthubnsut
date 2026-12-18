/**
 * fix-grades.js — repairs known grade/marks import errors in the `scores` collection
 * of every configured college DB. Supersedes fix-grade-zero.js.
 *
 *   1. grade "0" (digit)        → "O"   (outstanding grade mis-imported as zero → read as a fail)
 *   2. lowercase / padded grade → trimmed uppercase   ("c" → "C")
 *   3. passing grade with marks 0 → the grade's grade points, derived per college from the
 *      median marks of that grade across correctly-imported records (e.g. NSUT A+ → 9)
 *   4. reports (does not touch) unrecognised grades like "36" or "VAPD0101" for manual review
 *
 * Usage:
 *   node scripts/fix-grades.js           # dry-run (no writes)
 *   node scripts/fix-grades.js --apply   # write the fixes
 *
 * Idempotent — safe to run multiple times.
 */

require('dotenv').config({ quiet: true });
const mongoose = require('mongoose');
const { KNOWN_GRADES, FAIL_GRADES } = require('../src/utils/grades');

const DRY_RUN = !process.argv.includes('--apply');

const COLLEGE_URI_MAP = {
  nsut: process.env.MONGODB_URI_NSUT || process.env.MONGODB_URI,
  dtu: process.env.MONGODB_URI_DTU,
  igdtuw: process.env.MONGODB_URI_IGDTUW,
};

const marksNum = { $convert: { input: '$marks', to: 'double', onError: null, onNull: null } };
const gradeNorm = { $toUpper: { $trim: { input: { $ifNull: ['$grade', ''] } } } };

async function fixCollege(college, uri) {
  console.log(`\n── ${college} ──────────────────────────────`);
  const conn = await mongoose.createConnection(uri, { serverSelectionTimeoutMS: 10_000 }).asPromise();
  const scores = conn.db.collection('scores');

  /* 1 + 2: grade text normalization */
  const gradeCounts = await scores
    .aggregate([{ $match: { grade: { $type: 'string' } } }, { $group: { _id: '$grade', n: { $sum: 1 } } }])
    .toArray();
  const gradeRenames = [];
  for (const { _id: raw, n } of gradeCounts) {
    let fixed = raw.trim().toUpperCase();
    if (fixed === '0') fixed = 'O';
    if (fixed !== raw && KNOWN_GRADES.includes(fixed)) gradeRenames.push({ from: raw, to: fixed, n });
  }
  for (const r of gradeRenames) console.log(`  grade "${r.from}" → "${r.to}": ${r.n} doc(s)`);

  /* 3: passing grades with marks 0 → grade points (derived from this college's own data) */
  const medians = await scores
    .aggregate([
      { $addFields: { _m: marksNum, _g: gradeNorm } },
      { $match: { _m: { $gt: 0 } } },
      { $group: { _id: '$_g', marks: { $push: '$_m' } } },
    ])
    .toArray();
  const gradePoints = {};
  for (const { _id: g, marks } of medians) {
    if (!KNOWN_GRADES.includes(g) || FAIL_GRADES.includes(g) || g === 'RL') continue;
    marks.sort((a, b) => a - b);
    gradePoints[g] = marks[Math.floor(marks.length / 2)];
  }
  const zeroMarkFixes = [];
  for (const [g, points] of Object.entries(gradePoints)) {
    const filter = { $expr: { $and: [{ $eq: [gradeNorm, g] }, { $eq: [marksNum, 0] }] } };
    const n = await scores.countDocuments(filter);
    if (n > 0) {
      zeroMarkFixes.push({ grade: g, points, filter, n });
      console.log(`  grade ${g} with marks 0 → ${points}: ${n} doc(s)`);
    }
  }

  /* 4: report unrecognised grades */
  const unknown = gradeCounts.filter(({ _id }) => {
    const g = _id.trim().toUpperCase();
    return g !== '' && g !== '0' && !KNOWN_GRADES.includes(g);
  });
  if (unknown.length) {
    console.log(`  ⚠️  unrecognised grades (left untouched): ${unknown.map((u) => `"${u._id}"×${u.n}`).join(', ')}`);
    const samples = await scores
      .find(
        { grade: { $in: unknown.map((u) => u._id) } },
        { projection: { _id: 0, roll_no: 1, subject_code: 1, semester: 1, grade: 1, marks: 1 } },
      )
      .limit(10)
      .toArray();
    for (const s of samples) console.log(`     ${JSON.stringify(s)}`);
  }

  if (!gradeRenames.length && !zeroMarkFixes.length) {
    console.log('  nothing to fix');
  } else if (DRY_RUN) {
    console.log('  [DRY-RUN] no changes written — re-run with --apply');
  } else {
    for (const r of gradeRenames) {
      const { modifiedCount } = await scores.updateMany({ grade: r.from }, { $set: { grade: r.to } });
      console.log(`  ✅ "${r.from}" → "${r.to}": ${modifiedCount} updated`);
    }
    for (const z of zeroMarkFixes) {
      const { modifiedCount } = await scores.updateMany(z.filter, { $set: { marks: z.points } });
      console.log(`  ✅ ${z.grade} marks 0 → ${z.points}: ${modifiedCount} updated`);
    }
  }

  await conn.close();
}

(async () => {
  console.log(DRY_RUN ? '🔍 DRY-RUN mode' : '✏️  APPLY mode');
  for (const [college, uri] of Object.entries(COLLEGE_URI_MAP)) {
    if (!uri) {
      console.warn(`⚠️  No URI configured for ${college}, skipping.`);
      continue;
    }
    try {
      await fixCollege(college, uri);
    } catch (err) {
      console.error(`❌ ${college}:`, err.message);
    }
  }
  console.log(
    DRY_RUN
      ? '\nDry run complete.'
      : '\nDone. Cached stats refresh on their own within 24h, or call POST /stats/reset to refresh now.',
  );
  process.exit(0);
})();
