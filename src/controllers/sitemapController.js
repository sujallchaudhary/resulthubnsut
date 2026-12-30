const { NON_RESULT_GRADES } = require('../utils/grades');

/** Subjects with fewer graded results than this make thin, unreliable pages. */
const MIN_SUBJECT_RESULTS = 20;

/**
 * GET /api/:college/sitemap
 * Roll numbers and subject codes the website lists in its sitemap.
 */
const getSitemap = async (req, res, next) => {
  try {
    const { Student, Score } = req.models;
    const [students, subjects] = await Promise.all([
      Student.find({ cgpa: { $gt: 0 } }, 'rollNo -_id').sort({ rollNo: 1 }).lean(),
      Score.aggregate([
        { $match: { grade: { $nin: [null, ...NON_RESULT_GRADES] } } },
        { $group: { _id: { $toUpper: '$subject_code' }, results: { $sum: 1 } } },
        { $match: { results: { $gte: MIN_SUBJECT_RESULTS } } },
        { $sort: { _id: 1 } },
      ]),
    ]);

    return res.json({
      success: true,
      data: { students: students.map((s) => s.rollNo), subjects: subjects.map((s) => s._id) },
      message: 'Sitemap entries retrieved successfully',
    });
  } catch (err) {
    next(err);
  }
};

module.exports = { getSitemap, MIN_SUBJECT_RESULTS };
