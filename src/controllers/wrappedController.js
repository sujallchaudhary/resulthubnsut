const OpenAI = require('openai');
const { normalizeGrade, isResultGrade, recordMarks } = require('../utils/grades');

const TOP_PERCENTILE_THRESHOLD = 90;
const BOTTOM_PERCENTILE_THRESHOLD = 30;

// Nebius retires models periodically (the old Llama-3.3-70B-Instruct-fast id now 404s,
// which silently nulled every narrative). Keep the model overridable via env.
const LLM_MODEL = process.env.WRAPPED_LLM_MODEL || 'Qwen/Qwen3-30B-A3B-Instruct-2507';
const LLM_TIMEOUT_MS = 20_000;

// A semester's results don't change once published, so the full wrapped payload
// (including the LLM narrative) is cached to avoid paying for a fresh generation per view.
const WRAPPED_CACHE_VERSION = 'v3';
const WRAPPED_CACHE_TTL_MS = 7 * 24 * 60 * 60 * 1000;

/* ── Nebius LLM client (lazy-init to avoid crash when env is missing) ── */
let _client = null;
const getClient = () => {
  if (!_client) {
    _client = new OpenAI({
      baseURL: 'https://api.tokenfactory.nebius.com/v1/',
      apiKey: process.env.NEBIUS_API_KEY,
      timeout: LLM_TIMEOUT_MS,
      maxRetries: 1,
    });
  }
  return _client;
};

const SYSTEM_PROMPT = `You are ResultHub Wrapped — a witty, Gen-Z-friendly AI narrator that turns a student's semester performance data into a short, fun, Spotify-Wrapped-style story.

Rules:
1. Keep the narrative between 80-150 words.
2. Use 2-3 relevant emojis naturally (don't overdo it).
3. Reference specific subjects, grades, and percentile numbers from the data.
4. Match the tone to the student's academic personality type provided.
5. Include one motivational or humorous closing line.
6. Do NOT hallucinate data — only reference what is provided.
7. Write in second person ("you").
8. Return ONLY the narrative text as plain prose: no markdown, no asterisks or underscores for emphasis, no headings or bullet points.`;

/** % of peers the student scored at least as well as (ties count in the student's favour). */
const percentileOf = (value, pool) => {
  if (value == null || pool.length === 0) return null;
  const atOrBelow = pool.filter((v) => v <= value).length;
  return Math.round((atOrBelow / pool.length) * 100);
};

/**
 * Build the user message that feeds academic data to the LLM.
 */
const buildUserMessage = (data) => {
  const subjectLines = data.subject_rankings
    .map(
      (s) =>
        `  - ${s.subject_code}: grade ${s.grade}, grade points ${s.marks ?? 'N/A'}, percentile ${s.percentile ?? 'N/A'} (among ${s.total_students} batchmates)`,
    )
    .join('\n');

  const sgpaTrendLine =
    data.sgpa_trend && data.sgpa_change !== null
      ? `SGPA trend vs previous semester: ${data.sgpa_trend} (${data.sgpa_change > 0 ? '+' : ''}${data.sgpa_change})`
      : 'SGPA trend: N/A';

  return `Student: ${data.name} (${data.rollNo})
Branch: ${data.branch_code} | Batch: ${data.year_of_study} | Semester: ${data.semester}
SGPA: ${data.sgpa ?? 'N/A'}
${sgpaTrendLine}
Batch percentile (SGPA): ${data.batch_percentile ?? 'N/A'}%
Academic personality: ${data.personality_emoji} ${data.academic_personality}

Best subject: ${data.best_grade.subject_code} — ${data.best_grade.grade} (${data.best_grade.marks} grade points)
Toughest subject: ${data.toughest_subject.subject_code} — ${data.toughest_subject.grade} (${data.toughest_subject.marks} grade points)

Subject-wise breakdown:
${subjectLines}

Generate a personalized Wrapped narrative for this semester.`;
};

/**
 * The model sometimes adds markdown emphasis despite the prompt ("*99% percentile*") —
 * the narrative is plain text, so strip emphasis/heading/bullet markers.
 */
const toPlainText = (text) =>
  text
    ? text
        .replace(/(\*\*|__)(.+?)\1/g, '$2')
        .replace(/(^|[^\w*])\*(?!\s)([^*\n]+?)\*(?!\w)/g, '$1$2')
        .replace(/(^|[^\w_])_(?!\s)([^_\n]+?)_(?!\w)/g, '$1$2')
        .replace(/^\s{0,3}(#{1,6}|[-*•])\s+/gm, '')
        .trim()
    : text;

/**
 * Call the Nebius LLM and return the generated narrative.
 * Returns null on failure so the API still responds with data.
 */
const generateWrappedNarrative = async (wrappedData) => {
  if (!process.env.NEBIUS_API_KEY) {
    console.warn('[wrapped] NEBIUS_API_KEY not set — skipping narrative');
    return null;
  }
  try {
    const response = await getClient().chat.completions.create({
      model: LLM_MODEL,
      max_tokens: 400,
      temperature: 0.8,
      messages: [
        { role: 'system', content: SYSTEM_PROMPT },
        { role: 'user', content: buildUserMessage(wrappedData) },
      ],
    });

    return toPlainText(response.choices?.[0]?.message?.content?.trim()) || null;
  } catch (error) {
    console.error(`[wrapped] LLM narrative generation failed (model=${LLM_MODEL}):`, error.message);
    return null;
  }
};

/**
 * Determine an academic personality label based on SGPA history and grade spread.
 */
const determinePersonality = (sgpaHistory, currentSemester, currentSgpa, subjectRankings) => {
  if (currentSgpa == null) return { type: 'The Mystery', emoji: '🔮' };

  if (currentSgpa >= 9.5) return { type: 'The Topper', emoji: '👑' };
  if (currentSgpa >= 9.0) return { type: 'The Perfectionist', emoji: '🎯' };

  const sgpas = sgpaHistory.filter((s) => s.semester <= currentSemester).map((s) => s.sgpa);

  if (sgpas.length >= 2) {
    const isRising = sgpas.every((val, i) => i === 0 || val > sgpas[i - 1]);
    const isFalling = sgpas.every((val, i) => i === 0 || val < sgpas[i - 1]);

    if (sgpas.length >= 3 && !isRising && !isFalling) {
      const prevMin = Math.min(...sgpas.slice(0, -1));
      if (currentSgpa > prevMin) return { type: 'The Comeback Kid', emoji: '🔥' };
    }

    if (isRising) return { type: 'The Steady Climber', emoji: '🦊' };
    if (isFalling) return { type: 'The Chill One', emoji: '😎' };

    const range = Math.max(...sgpas) - Math.min(...sgpas);
    if (range <= 0.5) return { type: 'The Consistent Performer', emoji: '🧠' };
  }

  const uniqueGrades = [...new Set(subjectRankings.map((s) => s.grade))];
  if (uniqueGrades.length >= 4) return { type: 'The Explorer', emoji: '🗺️' };

  if (currentSgpa >= 8.0) return { type: 'The Balanced Achiever', emoji: '⚖️' };
  if (currentSgpa >= 7.0) return { type: 'The Steady Player', emoji: '🎮' };
  return { type: 'The Underdog', emoji: '💪' };
};

/**
 * Compute the wrapped payload (everything except the narrative).
 * Returns { error: {status, message} } when the request can't be served.
 */
const computeWrapped = async ({ Student, SGPA, Score }, rollNo, semesterNum) => {
  const student = await Student.findOne({ rollNo }, '-__v -createdAt -updatedAt').lean();
  if (!student) {
    return { error: { status: 404, message: `Student with roll number '${rollNo}' not found` } };
  }

  // `semester` is stored as a string in the DB even though the schema says Number,
  // so query the raw collection with both representations.
  const semesterQuery = { $in: [semesterNum, String(semesterNum)] };

  const [rawScores, rawSgpa] = await Promise.all([
    Score.collection
      .find({ roll_no: rollNo, semester: semesterQuery }, { projection: { subject_code: 1, grade: 1, marks: 1 } })
      .toArray(),
    SGPA.collection.find({ roll_no: rollNo }, { projection: { semester: 1, sgpa: 1 } }).toArray(),
  ]);

  const sgpaHistory = rawSgpa
    .map((s) => ({ semester: Number(s.semester), sgpa: Number(s.sgpa) }))
    .filter((s) => Number.isFinite(s.semester) && Number.isFinite(s.sgpa))
    .sort((a, b) => a.semester - b.semester);

  // Ignore RL / blank placeholder rows — they aren't results yet.
  const resultScores = rawScores.filter((s) => isResultGrade(s.grade));

  if (rawScores.length > 0 && resultScores.length === 0) {
    return { error: { status: 404, message: `Results for semester ${semesterNum} haven't been declared yet` } };
  }

  if (resultScores.length === 0) {
    const available = sgpaHistory.map((s) => s.semester);
    return {
      error: {
        status: 404,
        message: available.length
          ? `No records found for semester ${semesterNum}. Available semesters: ${available.join(', ')}`
          : `No records found for semester ${semesterNum}`,
      },
    };
  }

  const scores = resultScores.map((s) => ({
    subject_code: s.subject_code,
    grade: normalizeGrade(s.grade),
    marks: recordMarks(s.grade, s.marks),
  }));

  const currentSgpa = sgpaHistory.find((s) => s.semester === semesterNum)?.sgpa ?? null;

  /* ── SGPA trend ──────────────────────────────────────────────── */
  let sgpaChange = null;
  let sgpaTrend = null;
  if (currentSgpa !== null) {
    const prev = sgpaHistory.find((s) => s.semester === semesterNum - 1);
    if (prev) {
      sgpaChange = parseFloat((currentSgpa - prev.sgpa).toFixed(2));
      sgpaTrend = sgpaChange > 0 ? 'UP' : sgpaChange < 0 ? 'DOWN' : 'STABLE';
    }
  }

  /* ── Batch peers (same year_of_study) ─────────────────────────── */
  // Percentiles are computed against the student's own batch only — the same subject
  // code in the same semester number is also taken by other batches (different year,
  // often different faculty/paper), so mixing them skews the comparison.
  const batchRollNos = new Set(
    (await Student.find({ year_of_study: student.year_of_study }, 'rollNo').lean()).map((s) => s.rollNo),
  );

  const subjectCodes = scores.map((s) => s.subject_code);
  const [batchSgpaDocs, subjectScoreDocs] = await Promise.all([
    currentSgpa === null
      ? []
      : SGPA.collection.find({ semester: semesterQuery }, { projection: { roll_no: 1, sgpa: 1 } }).toArray(),
    Score.collection
      .find(
        { subject_code: { $in: subjectCodes }, semester: semesterQuery },
        { projection: { roll_no: 1, subject_code: 1, grade: 1, marks: 1 } },
      )
      .toArray(),
  ]);

  const batchSgpas = batchSgpaDocs
    .filter((s) => batchRollNos.has(s.roll_no))
    .map((s) => Number(s.sgpa))
    .filter(Number.isFinite);
  const batchPercentile = percentileOf(currentSgpa, batchSgpas);

  const poolBySubject = {};
  for (const s of subjectScoreDocs) {
    if (!batchRollNos.has(s.roll_no)) continue;
    const m = recordMarks(s.grade, s.marks);
    if (m === null) continue;
    (poolBySubject[s.subject_code] ||= []).push(m);
  }

  /* ── Per-subject percentile rankings ─────────────────────────── */
  const subjectRankings = scores.map((score) => {
    const pool = poolBySubject[score.subject_code] || [];
    return {
      subject_code: score.subject_code,
      grade: score.grade,
      marks: score.marks,
      percentile: percentileOf(score.marks, pool),
      total_students: pool.length,
    };
  });

  const topSubjects = subjectRankings.filter((r) => r.percentile !== null && r.percentile >= TOP_PERCENTILE_THRESHOLD);
  const bottomSubjects = subjectRankings.filter((r) => r.percentile !== null && r.percentile <= BOTTOM_PERCENTILE_THRESHOLD);

  /* ── Best & toughest subject ──────────────────────────────────── */
  // Ranked by grade points (comparable across colleges, unlike letter grades — e.g.
  // IGDTUW's top grade is A+, DTU has P), tie-broken by percentile within the batch so
  // a student with all O's still gets a meaningful "toughest" subject.
  const byStrength = [...subjectRankings].sort(
    (a, b) => (b.marks ?? -1) - (a.marks ?? -1) || (b.percentile ?? -1) - (a.percentile ?? -1),
  );
  const pick = (r) => ({ subject_code: r.subject_code, grade: r.grade, marks: r.marks, percentile: r.percentile });
  const bestScore = byStrength[0];
  const toughestScore = byStrength[byStrength.length - 1];

  const personality = determinePersonality(sgpaHistory, semesterNum, currentSgpa, subjectRankings);

  return {
    data: {
      rollNo: student.rollNo,
      name: student.name,
      branch_code: student.branch_code,
      year_of_study: student.year_of_study,
      semester: semesterNum,
      subjects_count: scores.length,
      best_grade: pick(bestScore),
      toughest_subject: pick(toughestScore),
      sgpa: currentSgpa,
      sgpa_change: sgpaChange,
      sgpa_trend: sgpaTrend,
      batch_percentile: batchPercentile,
      batch_size: batchSgpas.length,
      academic_personality: personality.type,
      personality_emoji: personality.emoji,
      top_subjects: topSubjects,
      bottom_subjects: bottomSubjects,
      subject_rankings: subjectRankings,
    },
  };
};

/** De-duplicate concurrent generations for the same student/semester (one LLM call, not N). */
const inFlight = new Map();

/**
 * GET /api/:college/wrapped/:rollNo/:semester
 * Returns a "Spotify Wrapped"-style academic summary for a student's semester.
 */
const getWrapped = async (req, res, next) => {
  try {
    const { CachedStats } = req.models;
    const { rollNo } = req.params;
    const semesterNum = parseInt(req.params.semester, 10);
    const cacheKey = `wrapped:${WRAPPED_CACHE_VERSION}:${rollNo}:${semesterNum}`;

    const cached = await CachedStats.findOne({ key: cacheKey }).lean();
    if (cached && Date.now() - new Date(cached.updatedAt).getTime() < WRAPPED_CACHE_TTL_MS) {
      // Narratives cached before markdown stripping was added are cleaned on the way out.
      const data = { ...cached.data, ai_narrative: toPlainText(cached.data.ai_narrative) ?? null };
      return res.json({ success: true, data, message: 'Semester wrapped generated successfully' });
    }

    const flightKey = `${req.college}:${cacheKey}`;
    let job = inFlight.get(flightKey);
    if (!job) {
      job = (async () => {
        const result = await computeWrapped(req.models, rollNo, semesterNum);
        if (result.error) return result;
        result.data.ai_narrative = await generateWrappedNarrative(result.data);
        // Only cache complete payloads so a transient LLM failure is retried next time.
        if (result.data.ai_narrative) {
          await CachedStats.findOneAndUpdate({ key: cacheKey }, { data: result.data }, { upsert: true });
        }
        return result;
      })().finally(() => inFlight.delete(flightKey));
      inFlight.set(flightKey, job);
    }

    const result = await job;
    if (result.error) {
      return res.status(result.error.status).json({ success: false, data: null, message: result.error.message });
    }

    // Without its narrative the summary is incomplete; the next visit should try again.
    if (!result.data.ai_narrative) res.set('Cache-Control', 'no-store');
    return res.json({
      success: true,
      data: result.data,
      message: 'Semester wrapped generated successfully',
    });
  } catch (err) {
    next(err);
  }
};

module.exports = { getWrapped };
