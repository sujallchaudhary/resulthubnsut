"""Cloudflare cache purge after production data changes (same job as src/utils/cloudflare.js)."""

from __future__ import annotations

import logging
import os
import time

import requests

logger = logging.getLogger(__name__)

DEFAULT_HOSTS = "api.resulthubnsut.com,www.resulthubnsut.com,resulthubnsut.com"
ATTEMPTS = 3
RETRY_DELAY_S = 15  # approving several batches in a row can hit Cloudflare's purge rate limit


def purge_edge() -> str:
    """
    Drop everything Cloudflare holds for the API and the website, so new results show at once.
    Never raises: the promotion it follows is already saved.
    Returns "purged", "failed" or "not configured".
    """
    zone, token = os.getenv("CLOUDFLARE_ZONE_ID"), os.getenv("CLOUDFLARE_API_TOKEN")
    if not zone or not token:
        return "not configured"
    hosts = [h.strip() for h in (os.getenv("CLOUDFLARE_PURGE_HOSTS") or DEFAULT_HOSTS).split(",") if h.strip()]
    for attempt in range(1, ATTEMPTS + 1):
        try:
            res = requests.post(f"https://api.cloudflare.com/client/v4/zones/{zone}/purge_cache",
                                headers={"Authorization": f"Bearer {token}"}, json={"hosts": hosts}, timeout=10)
            if res.ok and res.json().get("success"):
                return "purged"
            logger.warning("cloudflare purge failed (%s): %s", res.status_code, res.text[:300])
            if res.status_code != 429 and res.status_code < 500:
                break  # a wrong token or zone won't fix itself
        except (requests.RequestException, ValueError) as e:
            logger.warning("cloudflare purge failed: %s", type(e).__name__)
        if attempt < ATTEMPTS:
            time.sleep(RETRY_DELAY_S)
    return "failed"
