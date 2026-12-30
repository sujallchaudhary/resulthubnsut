// Results only change when a batch is promoted, and promotions purge Cloudflare
// (utils/cloudflare.js), so the edge can hold responses for a day. Browsers can't be
// purged, so they only keep them for a few minutes.
const FOUND = 'public, max-age=300, s-maxage=86400';
// Someone may look up a roll number just before its result is added.
const NOT_FOUND = 'public, max-age=0, s-maxage=300';
const NO_STORE = 'no-store';

/**
 * Sets Cache-Control on public GET responses once the status is known, so errors are never
 * cached. A handler that sets its own Cache-Control first keeps it.
 */
function edgeCache(req, res, next) {
  const json = res.json.bind(res);
  res.json = (body) => {
    if (!res.get('Cache-Control')) {
      const cacheable = req.method === 'GET' || req.method === 'HEAD';
      const policy = { 200: FOUND, 404: NOT_FOUND }[res.statusCode];
      res.set('Cache-Control', (cacheable && policy) || NO_STORE);
    }
    return json(body);
  };
  next();
}

/** For admin and health routes. */
function noStore(_req, res, next) {
  res.set('Cache-Control', NO_STORE);
  next();
}

module.exports = { edgeCache, noStore };
