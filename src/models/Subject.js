const mongoose = require('mongoose');

// Per-subject credit catalog, filled by the result pipeline (pipeline/) on promotion and
// editable from the admin dashboard (credits_source "manual").
const subjectSchema = new mongoose.Schema(
  {
    subject_code: { type: String, required: true, unique: true },
    credits: { type: Number, default: null },
    credits_source: { type: String, default: null }, // printed | inferred | catalog | manual
    semesters: { type: [String], default: [] },
    branches: { type: [String], default: [] },
    updated_at: { type: Date, default: null },
  },
  { collection: 'subjects', versionKey: false }
);

module.exports = mongoose.model('Subject', subjectSchema);
