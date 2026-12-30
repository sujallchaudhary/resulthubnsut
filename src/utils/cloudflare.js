const PURGE_TIMEOUT_MS = 10 * 1000;

/**
 * Drops everything Cloudflare holds for the API and the website. Needs CLOUDFLARE_ZONE_ID and
 * CLOUDFLARE_API_TOKEN (permission: Zone > Cache Purge). Never throws: the data change it
 * follows has already been saved.
 * @returns {Promise<'purged' | 'failed' | 'not configured'>}
 */
async function purgeEdge() {
  const zone = process.env.CLOUDFLARE_ZONE_ID;
  const token = process.env.CLOUDFLARE_API_TOKEN;
  if (!zone || !token) return 'not configured';
  const hosts = (process.env.CLOUDFLARE_PURGE_HOSTS
    || 'api.resulthubnsut.com,www.resulthubnsut.com,resulthubnsut.com')
    .split(',').map((h) => h.trim()).filter(Boolean);
  try {
    const res = await fetch(`https://api.cloudflare.com/client/v4/zones/${zone}/purge_cache`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ hosts }),
      signal: AbortSignal.timeout(PURGE_TIMEOUT_MS),
    });
    const body = await res.json().catch(() => null);
    if (res.ok && body?.success) return 'purged';
    console.error('[cloudflare] purge failed:', res.status, JSON.stringify(body?.errors ?? null));
  } catch (err) {
    console.error('[cloudflare] purge failed:', err.message);
  }
  return 'failed';
}

module.exports = { purgeEdge };
