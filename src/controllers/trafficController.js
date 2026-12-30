// Traffic report for the admin dashboard. Cloudflare already counts every request, so nothing
// is logged here and visitors cost nothing extra.
const ENDPOINT = 'https://api.cloudflare.com/client/v4/graphql';
const TIMEOUT_MS = 20 * 1000;
const REPORT_TTL_MS = 10 * 60 * 1000;
const DAY_MS = 24 * 60 * 60 * 1000;
const PERIODS = [7, 30];
/** The free plan limits how wide one time range may be, so each day is its own sub-query. */
const DAYS_PER_QUERY = 5;
const GROUP_LIMIT = 1000;
const PATH_LIMIT = 5000;
const TOP_ROUTES = 12;

const HOSTS = {
  site: ['www.resulthubnsut.com', 'resulthubnsut.com'],
  api: ['api.resulthubnsut.com'],
};
const ALL_HOSTS = [...HOSTS.site, ...HOSTS.api];
/** Answered by Cloudflare alone. "none" and "unknown" are redirects and blocked requests. */
const EDGE_STATUSES = ['hit', 'stale', 'updating', 'none', 'unknown'];

const isEdge = (status) => EDGE_STATUSES.includes(String(status).toLowerCase());
const serviceOf = (host) => (HOSTS.api.includes(host) ? 'api' : 'site');
const emptySide = () => ({ requests: 0, bytes: 0, origin_requests: 0, origin_bytes: 0 });

async function cloudflare(query) {
  const res = await fetch(ENDPOINT, {
    method: 'POST',
    headers: { Authorization: `Bearer ${process.env.CLOUDFLARE_API_TOKEN}`, 'Content-Type': 'application/json' },
    body: JSON.stringify({ query, variables: { zone: process.env.CLOUDFLARE_ZONE_ID, hosts: ALL_HOSTS } }),
    signal: AbortSignal.timeout(TIMEOUT_MS),
  });
  const body = await res.json().catch(() => null);
  const problem = body?.errors?.[0]?.message ?? (res.ok ? null : `HTTP ${res.status}`);
  if (problem) throw new Error(problem);
  const zone = body?.data?.viewer?.zones?.[0];
  if (!zone) throw new Error('zone not found; check CLOUDFLARE_ZONE_ID and the token’s Analytics permission');
  return zone;
}

const zoneQuery = (fields) => `query ($zone: string, $hosts: [string!]) {
  viewer { zones(filter: { zoneTag: $zone }) { ${fields} } }
}`;
const range = (from, to) => `datetime_geq: "${new Date(from).toISOString()}", datetime_lt: "${new Date(to).toISOString()}", clientRequestHTTPHost_in: $hosts`;

/** UTC days, oldest first. The last one is today, so far. */
function dayWindows(days, now) {
  const today = Math.floor(now / DAY_MS) * DAY_MS;
  return Array.from({ length: days }, (_, i) => {
    const from = today - (days - 1 - i) * DAY_MS;
    return { date: new Date(from).toISOString().slice(0, 10), from, to: Math.min(from + DAY_MS, now) };
  });
}

async function dailyTraffic(days, now) {
  const windows = dayWindows(days, now);
  const chunks = [];
  for (let i = 0; i < windows.length; i += DAYS_PER_QUERY) chunks.push(windows.slice(i, i + DAYS_PER_QUERY));
  const results = await Promise.all(chunks.map(async (chunk) => {
    const zone = await cloudflare(zoneQuery(chunk.map((w, i) => `
      d${i}: httpRequestsAdaptiveGroups(limit: ${GROUP_LIMIT}, filter: { ${range(w.from, w.to)} }) {
        count sum { edgeResponseBytes } dimensions { clientRequestHTTPHost cacheStatus }
      }`).join('')));
    return chunk.map((w, i) => {
      const day = { date: w.date, site: emptySide(), api: emptySide() };
      for (const row of zone[`d${i}`] ?? []) {
        const side = day[serviceOf(row.dimensions.clientRequestHTTPHost)];
        const bytes = row.sum?.edgeResponseBytes ?? 0;
        side.requests += row.count;
        side.bytes += bytes;
        if (!isEdge(row.dimensions.cacheStatus)) {
          side.origin_requests += row.count;
          side.origin_bytes += bytes;
        }
      }
      return day;
    });
  }));
  return results.flat();
}

/** One row per kind of page: /student/2023UEE4657 and /student/23/ME/323 are both /student/*. */
function routeOf(service, path) {
  const parts = path.split('/').filter(Boolean);
  if (service === 'api') {
    const [, college, area, ...rest] = parts;
    if (parts[0] !== 'api' || !area) return path.length > 40 ? `${path.slice(0, 40)}…` : path;
    if (college === 'admin') return '/api/admin/*';
    if (area === 'students' && rest.length) {
      const last = rest[rest.length - 1];
      return `/students/*${['view', 'twins'].includes(last) ? `/${last}` : ''}`;
    }
    if (area === 'subjects' && rest.length > 1) return '/subjects/*/analytics';
    if (area === 'wrapped') return '/wrapped/*';
    return `/${[area, ...rest].join('/')}`;
  }
  return parts.length > 1 ? `/${parts[0]}/*` : `/${parts[0] ?? ''}`;
}

/** What reached the servers in the last 24 hours, busiest first. */
async function originRoutes(now) {
  const zone = await cloudflare(zoneQuery(`
    rows: httpRequestsAdaptiveGroups(limit: ${PATH_LIMIT}, orderBy: [count_DESC], filter: { ${range(now - DAY_MS, now)}, cacheStatus_notin: ${JSON.stringify(EDGE_STATUSES)} }) {
      count sum { edgeResponseBytes } dimensions { clientRequestHTTPHost clientRequestPath }
    }`));
  const routes = new Map();
  for (const row of zone.rows ?? []) {
    const service = serviceOf(row.dimensions.clientRequestHTTPHost);
    const route = routeOf(service, row.dimensions.clientRequestPath);
    const key = `${service} ${route}`;
    const entry = routes.get(key) ?? { service, route, requests: 0, bytes: 0 };
    entry.requests += row.count;
    entry.bytes += row.sum?.edgeResponseBytes ?? 0;
    routes.set(key, entry);
  }
  return [...routes.values()].sort((a, b) => b.requests - a.requests).slice(0, TOP_ROUTES);
}

/** Server errors in the last 24 hours. */
async function serverErrors(now) {
  const zone = await cloudflare(zoneQuery(`
    rows: httpRequestsAdaptiveGroups(limit: ${GROUP_LIMIT}, filter: { ${range(now - DAY_MS, now)}, edgeResponseStatus_geq: 500 }) {
      count dimensions { clientRequestHTTPHost }
    }`));
  const errors = { site: 0, api: 0 };
  for (const row of zone.rows ?? []) errors[serviceOf(row.dimensions.clientRequestHTTPHost)] += row.count;
  return errors;
}

const reports = new Map();

/** GET /api/admin/traffic?days=7|30 */
const getTraffic = async (req, res) => {
  if (!process.env.CLOUDFLARE_ZONE_ID || !process.env.CLOUDFLARE_API_TOKEN) {
    return res.json({ success: true, data: { configured: false }, message: 'Cloudflare is not configured' });
  }
  const days = Number(req.query.days ?? PERIODS[0]);
  if (!PERIODS.includes(days)) {
    return res.status(400).json({ success: false, data: null, message: `days must be one of: ${PERIODS.join(', ')}` });
  }
  const now = Date.now();
  const saved = reports.get(days);
  if (saved && now - saved.at < REPORT_TTL_MS) return res.json({ success: true, data: saved.data, message: 'OK' });

  // The two details are extras: if Cloudflare refuses one, the daily figures still show.
  const optional = (name, job) => job.catch((err) => {
    console.error(`[traffic] ${name} failed:`, err.message);
    return null;
  });
  try {
    const [daily, routes, errors] = await Promise.all([
      dailyTraffic(days, now), optional('routes', originRoutes(now)), optional('errors', serverErrors(now)),
    ]);
    const data = { configured: true, generated_at: new Date(now).toISOString(), daily, routes, errors };
    // A partial report isn't kept, so the next visit tries again.
    if (routes && errors) reports.set(days, { at: now, data });
    return res.json({ success: true, data, message: 'OK' });
  } catch (err) {
    console.error('[traffic] failed:', err.message);
    return res.status(502).json({ success: false, data: null, message: `Cloudflare analytics: ${err.message}` });
  }
};

module.exports = { getTraffic, routeOf };
