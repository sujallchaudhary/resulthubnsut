const { getConnection, getActiveColleges } = require('../db');
const { getModels } = require('../models');
const { recomputeStats } = require('./statsController');
const { purgeEdge } = require('../utils/cloudflare');

const ATLAS_QUOTA_MB = Number(process.env.ATLAS_QUOTA_MB || 512);
const OVERVIEW_TTL_MS = 60 * 1000;
const PAGE_SIZE = 25;
const SYSTEM_DBS = new Set(['admin', 'local', 'config']);

const ok = (res, data, message = 'OK') => res.json({ success: true, data, message });
const fail = (res, status, message) => res.status(status).json({ success: false, data: null, message });
const mb = (bytes) => Math.round((bytes / 1e6) * 10) / 10;
const escapeRegex = (str) => str.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/** Cache key patterns per clear scope (must match the keys the controllers write). */
const CACHE_SCOPES = {
  stats: [/^yearWiseStats/],
  subjects: [/^subjectAnalytics/, /^subjectAverages/],
  wrapped: [/^wrapped:/],
  battle: [/^battle:/],
};

const modelsFor = (college) => {
  const conn = getConnection(college);
  return conn ? getModels(conn, college) : null;
};

/** Validates :college and attaches req.models (admin routes are mounted outside collegeContext). */
const withCollege = (req, res, next) => {
  const college = String(req.params.college || '').toLowerCase();
  if (!getActiveColleges().includes(college)) {
    return fail(res, 400, `Invalid college '${college}'. Available: ${getActiveColleges().join(', ')}`);
  }
  req.college = college;
  req.models = modelsFor(college);
  return next();
};

/** Rolls may contain slashes (DTU: 24/CS/108) — rebuilt from the wildcard like the public API. */
const extractRollNo = (req, _res, next) => {
  const wild = req.params.wildcard;
  req.params.rollNo = Array.isArray(wild) ? wild.join('/') : wild;
  next();
};

/* ── GET /api/admin/session ─────────────────────────────────────────── */
const session = (_req, res) => ok(res, { colleges: getActiveColleges() });

/* ── GET /api/admin/overview ────────────────────────────────────────── */
let overviewCache = null;

const clusterStorage = async () => {
  // All databases on the Atlas cluster count toward its quota, not just ResultHub's.
  const client = getConnection(getActiveColleges()[0]).getClient();
  const { databases } = await client.db('admin').admin().listDatabases();
  const resultDbs = new Set(getActiveColleges().map((c) => getConnection(c).name));
  const rows = [];
  for (const d of databases) {
    if (SYSTEM_DBS.has(d.name)) continue;
    const s = await client.db(d.name).command({ dbStats: 1 });
    rows.push({
      name: d.name,
      data_mb: mb(s.dataSize),
      index_mb: mb(s.indexSize),
      total_mb: mb(s.dataSize + s.indexSize),
      is_result_db: resultDbs.has(d.name),
    });
  }
  rows.sort((a, b) => b.total_mb - a.total_mb);
  const used = Math.round(rows.reduce((t, r) => t + r.total_mb, 0) * 10) / 10;
  const pct = Math.round((used / ATLAS_QUOTA_MB) * 1000) / 10;
  return {
    used_mb: used,
    quota_mb: ATLAS_QUOTA_MB,
    pct,
    level: pct >= 92 ? 'critical' : pct >= 80 ? 'warn' : 'ok',
    databases: rows,
  };
};

const collegeOverview = async (college) => {
  const { Student, SGPA, Score, Subject, CachedStats } = modelsFor(college);
  const [students, sgpas, scores, withCredits, subjects, cachedstats, views, perYear, coverage, latest] =
    await Promise.all([
      Student.estimatedDocumentCount(),
      SGPA.estimatedDocumentCount(),
      Score.estimatedDocumentCount(),
      Score.countDocuments({ credits: { $ne: null } }),
      Subject.estimatedDocumentCount(),
      CachedStats.estimatedDocumentCount(),
      Student.aggregate([{ $group: { _id: null, total: { $sum: { $ifNull: ['$profile_views', 0] } } } }]),
      Student.aggregate([{ $group: { _id: '$year_of_study', n: { $sum: 1 } } }]),
      SGPA.aggregate([
        { $lookup: { from: 'students', localField: 'roll_no', foreignField: 'rollNo', as: 's',
                     pipeline: [{ $project: { _id: 0, year_of_study: 1 } }] } },
        { $unwind: '$s' },
        { $group: { _id: { year: '$s.year_of_study', sem: { $toString: '$semester' } }, n: { $sum: 1 } } },
      ]),
      SGPA.findOne({}, { updatedAt: 1 }).sort({ _id: -1 }).lean(), // newest inserted row
    ]);

  const batches = perYear
    .filter((y) => y._id)
    .map((y) => ({
      year: String(y._id),
      students: y.n,
      semesters: Object.fromEntries(
        coverage
          .filter((c) => String(c._id.year) === String(y._id))
          .sort((a, b) => Number(a._id.sem) - Number(b._id.sem))
          .map((c) => [c._id.sem, c.n]),
      ),
    }))
    .sort((a, b) => a.year.localeCompare(b.year));

  return {
    college,
    students,
    sgpas,
    scores,
    scores_with_credits: withCredits,
    subjects,
    cachedstats,
    profile_views_total: views[0]?.total || 0,
    batches,
    // Pipeline upserts don't set mongoose timestamps, so fall back to the newest row's ObjectId time.
    last_result_update: latest ? (latest.updatedAt || latest._id.getTimestamp()) : null,
  };
};

const overview = async (req, res, next) => {
  try {
    const fresh = overviewCache && Date.now() - overviewCache.at < OVERVIEW_TTL_MS && req.query.refresh !== '1';
    if (!fresh) {
      const [storage, colleges] = await Promise.all([
        clusterStorage(),
        Promise.all(getActiveColleges().map(collegeOverview)),
      ]);
      overviewCache = { at: Date.now(), data: { storage, colleges } };
    }
    return ok(res, { ...overviewCache.data, generated_at: new Date(overviewCache.at).toISOString() });
  } catch (err) {
    return next(err);
  }
};

/* ── POST /api/admin/:college/cache/clear ───────────────────────────── */
const clearCache = async (req, res, next) => {
  try {
    const scope = String(req.body?.scope || '');
    const patterns = scope === 'all' ? Object.values(CACHE_SCOPES).flat() : CACHE_SCOPES[scope];
    if (!patterns) return fail(res, 400, `scope must be one of: all, ${Object.keys(CACHE_SCOPES).join(', ')}`);
    const { deletedCount } = await req.models.CachedStats.deleteMany({ $or: patterns.map((p) => ({ key: p })) });
    overviewCache = null;
    const edge = await purgeEdge();
    return ok(res, { deleted: deletedCount, edge }, `Cleared ${deletedCount} cache entr${deletedCount === 1 ? 'y' : 'ies'}`);
  } catch (err) {
    return next(err);
  }
};

/* ── POST /api/admin/:college/stats/recompute ───────────────────────── */
const recompute = async (req, res, next) => {
  try {
    const { data, cachedAt } = await recomputeStats(req.college, req.models);
    const edge = await purgeEdge();
    return ok(res, { cachedAt, years: Object.keys(data), edge }, 'Statistics recomputed');
  } catch (err) {
    return next(err);
  }
};

/* ── Students ───────────────────────────────────────────────────────── */
const STUDENT_FIELDS = 'rollNo name branch_code year_of_study cgpa rank branch_rank percentile credits_completed profile_views';

const searchStudents = async (req, res, next) => {
  try {
    const { Student, SGPA } = req.models;
    const page = Math.max(1, parseInt(req.query.page, 10) || 1);
    const filter = {};
    const q = String(req.query.q || '').trim();
    if (q) {
      const rx = { $regex: escapeRegex(q), $options: 'i' };
      filter.$or = [{ rollNo: rx }, { name: rx }];
    }
    if (req.query.year) filter.year_of_study = String(req.query.year);
    if (req.query.branch) filter.branch_code = String(req.query.branch).toUpperCase();

    const [items, total] = await Promise.all([
      Student.find(filter, STUDENT_FIELDS).sort({ year_of_study: 1, rank: 1 }).skip((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE).lean(),
      Student.countDocuments(filter),
    ]);
    const sems = await SGPA.aggregate([
      { $match: { roll_no: { $in: items.map((s) => s.rollNo) } } },
      { $group: { _id: '$roll_no', semesters: { $addToSet: { $toString: '$semester' } } } },
    ]);
    const semByRoll = Object.fromEntries(sems.map((s) => [s._id, s.semesters.sort((a, b) => a - b)]));
    return ok(res, {
      items: items.map(({ _id, ...s }) => ({ ...s, profile_views: s.profile_views || 0, semesters: semByRoll[s.rollNo] || [] })),
      page,
      total,
      totalPages: Math.ceil(total / PAGE_SIZE),
    });
  } catch (err) {
    return next(err);
  }
};

const loadStudent = async (models, rollNo) => {
  const { Student, SGPA, Score } = models;
  const student = await Student.findOne({ rollNo }, `${STUDENT_FIELDS} -_id`).lean();
  if (!student) return null;
  const [sgpas, scores] = await Promise.all([
    SGPA.find({ roll_no: rollNo }, '-_id -__v -createdAt -updatedAt').lean(),
    Score.find({ roll_no: rollNo }, '-_id -__v -createdAt -updatedAt').lean(),
  ]);
  const bySem = new Map();
  const sem = (s) => String(s);
  for (const g of sgpas) {
    bySem.set(sem(g.semester), { semester: sem(g.semester), sgpa: g.sgpa, credits_registered: g.credits_registered,
                                 credits_secured: g.credits_secured, subjects: [] });
  }
  for (const s of scores) {
    if (!bySem.has(sem(s.semester))) {
      bySem.set(sem(s.semester), { semester: sem(s.semester), sgpa: null, credits_registered: null, credits_secured: null, subjects: [] });
    }
    bySem.get(sem(s.semester)).subjects.push({
      subject_code: s.subject_code, grade: s.grade, marks: s.marks,
      credits: s.credits ?? null, credits_source: s.credits_source ?? null,
    });
  }
  return {
    ...student,
    profile_views: student.profile_views || 0,
    semesters: [...bySem.values()].sort((a, b) => Number(a.semester) - Number(b.semester)),
  };
};

const getStudent = async (req, res, next) => {
  try {
    const data = await loadStudent(req.models, req.params.rollNo);
    if (!data) return fail(res, 404, `Student '${req.params.rollNo}' not found`);
    return ok(res, data);
  } catch (err) {
    return next(err);
  }
};

const EDITABLE = ['name', 'branch_code', 'year_of_study'];

const patchStudent = async (req, res, next) => {
  try {
    const { rollNo } = req.params;
    const set = {};
    for (const f of EDITABLE) {
      if (req.body?.[f] === undefined) continue;
      const v = String(req.body[f]).trim();
      if (!v || v.length > 120) return fail(res, 400, `${f} must be a non-empty string (max 120 chars)`);
      set[f] = f === 'branch_code' ? v.toUpperCase() : v;
    }
    if (!Object.keys(set).length) return fail(res, 400, `Provide at least one of: ${EDITABLE.join(', ')}`);
    const updated = await req.models.Student.findOneAndUpdate({ rollNo }, { $set: set }, { new: true });
    if (!updated) return fail(res, 404, `Student '${rollNo}' not found`);
    await req.models.CachedStats.deleteMany({ key: { $regex: `^wrapped:[^:]+:${escapeRegex(rollNo)}:` } });
    await purgeEdge();
    return ok(res, await loadStudent(req.models, rollNo), 'Student updated');
  } catch (err) {
    return next(err);
  }
};

const resetViews = async (req, res, next) => {
  try {
    const { rollNo } = req.params;
    const s = await req.models.Student.findOneAndUpdate({ rollNo }, { $set: { profile_views: 0 } }, { new: true });
    if (!s) return fail(res, 404, `Student '${rollNo}' not found`);
    return ok(res, { rollNo, profile_views: 0 }, 'Profile views reset');
  } catch (err) {
    return next(err);
  }
};

/* ── Subjects (credit catalog) ──────────────────────────────────────── */
const SOURCES = ['printed', 'inferred', 'catalog', 'manual'];

const listSubjects = async (req, res, next) => {
  try {
    const { Subject, Score } = req.models;
    const page = Math.max(1, parseInt(req.query.page, 10) || 1);
    const filter = {};
    const q = String(req.query.q || '').trim();
    if (q) filter.subject_code = { $regex: escapeRegex(q), $options: 'i' };
    if (req.query.source) {
      if (!SOURCES.includes(req.query.source)) return fail(res, 400, `source must be one of: ${SOURCES.join(', ')}`);
      filter.credits_source = req.query.source;
    }
    const [items, total] = await Promise.all([
      Subject.find(filter, '-_id').sort({ subject_code: 1 }).skip((page - 1) * PAGE_SIZE).limit(PAGE_SIZE).lean(),
      Subject.countDocuments(filter),
    ]);
    const counts = await Score.aggregate([
      { $match: { subject_code: { $in: items.map((s) => s.subject_code) } } },
      { $group: { _id: '$subject_code', n: { $sum: 1 } } },
    ]);
    const n = Object.fromEntries(counts.map((c) => [c._id, c.n]));
    return ok(res, {
      items: items.map((s) => ({ ...s, score_rows: n[s.subject_code] || 0 })),
      page,
      total,
      totalPages: Math.ceil(total / PAGE_SIZE),
    });
  } catch (err) {
    return next(err);
  }
};

const patchSubject = async (req, res, next) => {
  try {
    const { Subject, Score } = req.models;
    const code = String(req.params.code || '').trim();
    const credits = Number(req.body?.credits);
    if (!code) return fail(res, 400, 'subject code required');
    if (!Number.isFinite(credits) || credits < 0 || credits > 12) return fail(res, 400, 'credits must be a number between 0 and 12');

    await Subject.updateOne(
      { subject_code: code },
      { $set: { credits, credits_source: 'manual', updated_at: new Date() } },
      { upsert: true },
    );
    // Printed credits come straight from the result PDF and are never overridden by hand.
    const { modifiedCount } = await Score.updateMany(
      { subject_code: code, credits_source: { $ne: 'printed' } },
      { $set: { credits, credits_source: 'manual' } },
    );
    await req.models.CachedStats.deleteMany({ key: { $regex: '^(subjectAnalytics|subjectAverages)' } });
    await purgeEdge();
    return ok(res, { subject_code: code, credits, scores_updated: modifiedCount }, 'Subject credits updated');
  } catch (err) {
    return next(err);
  }
};

module.exports = {
  withCollege,
  extractRollNo,
  session,
  overview,
  clearCache,
  recompute,
  searchStudents,
  getStudent,
  patchStudent,
  resetViews,
  listSubjects,
  patchSubject,
};
