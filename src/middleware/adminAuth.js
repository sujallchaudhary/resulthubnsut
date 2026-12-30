const crypto = require('crypto');
const rateLimit = require('express-rate-limit');

const MIN_TOKEN_LENGTH = 24;

const deny = (res, status, message) => res.status(status).json({ success: false, data: null, message });

/**
 * Admin routes require `Authorization: Bearer <ADMIN_TOKEN>` (or the legacy `x-admin-token`
 * header). Admin is disabled entirely unless ADMIN_TOKEN is set to a long random value.
 */
function adminAuth(req, res, next) {
  // Trimmed like the token from the login form: a stray space in .env would reject every login.
  const expected = (process.env.ADMIN_TOKEN || '').trim();
  if (expected.length < MIN_TOKEN_LENGTH) {
    return deny(res, 503, `Admin API disabled: set ADMIN_TOKEN (at least ${MIN_TOKEN_LENGTH} characters)`);
  }
  const header = req.get('authorization') || '';
  const given = header.startsWith('Bearer ') ? header.slice(7).trim() : (req.get('x-admin-token') || '');
  const a = crypto.createHash('sha256').update(given).digest();
  const b = crypto.createHash('sha256').update(expected).digest();
  if (!given || !crypto.timingSafeEqual(a, b)) return deny(res, 401, 'Unauthorized');
  return next();
}

const limiterOptions = (limit) => ({
  windowMs: 60 * 1000,
  limit,
  standardHeaders: 'draft-7',
  legacyHeaders: false,
  handler: (_req, res) => deny(res, 429, 'Too many admin requests, slow down'),
});

/** 60 req/min per IP for all admin routes; 10/min for mutating ones (also slows token guessing). */
const adminReadLimiter = rateLimit(limiterOptions(60));
const adminWriteLimiter = rateLimit(limiterOptions(10));

module.exports = { adminAuth, adminReadLimiter, adminWriteLimiter };
