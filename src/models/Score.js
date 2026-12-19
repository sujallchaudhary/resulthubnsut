const mongoose = require('mongoose');

const scoreSchema = new mongoose.Schema(
  {
    roll_no: { type: String, required: true },
    subject_code: { type: String, required: true },
    branch_code: { type: String, required: true },
    grade: { type: String, default: '' },
    marks: { type: Number, default: 0 },
    semester: { type: Number, required: true },
    // Per-subject credits written by the result pipeline (pipeline/). null = unknown.
    credits: { type: Number, default: null },
    credits_source: { type: String, default: null }, // "printed" | "inferred" | "catalog"
  },
  { timestamps: true }
);

// Every per-student query (profile, twins, wrapped) filters on roll_no, which this compound
// index's prefix serves — so there are deliberately no single-field roll_no / branch_code /
// semester indexes (they cost ~116 MB on a 512 MB Atlas tier and no query used them).
scoreSchema.index({ roll_no: 1, subject_code: 1, semester: 1 }, { unique: true });
// Subject analytics / wrapped percentiles look up all scores of a subject code.
scoreSchema.index({ subject_code: 1, semester: 1 });

module.exports = mongoose.model('Score', scoreSchema);
