"""
Polls Provider B.
Score and commentary are polled independently, so one failing never blocks the other.
"""

import asyncio
import logging

import httpx

from aggregator import config
from aggregator.payloads import normalize_update_from_commentary, normalize_update_from_score
from aggregator.dbstore import DatabaseStore

log = logging.getLogger(__name__)

_PAYLOAD_NORMALIZERS = {
    "score": normalize_update_from_score,
    "commentary": normalize_update_from_commentary,
}


async def poll_once(
    client: httpx.AsyncClient, store: DatabaseStore, provider_match_id: str, resource: str
) -> bool:
    """One poll. Any failure is logged and leaves stored data untouched."""
    try:
        response = await client.get(f"/provider/matches/{provider_match_id}/{resource}")
        response.raise_for_status()
        update = _PAYLOAD_NORMALIZERS[resource](response.json(), provider_match_id)
        await store.apply_provider_update(update)
        return True
    except Exception as error:  # network, bad status, bad body or database: try again next time
        log.warning("poll %s %s failed: %r", provider_match_id, resource, error)
        return False


async def run_poller(client: httpx.AsyncClient, store: DatabaseStore) -> None:
    """Poll every match until cancelled. A round starts only after the previous one ended."""
    match_ids = [                   # get provider B's match ids
        match["providers"][config.PROVIDER_B]
        for match in config.MATCHES
        if config.PROVIDER_B in match["providers"]
    ]
    while True:
        polls = [
            poll_once(client, store, match_id, resource)
            for match_id in match_ids
            for resource in _PAYLOAD_NORMALIZERS
        ]
        await asyncio.gather(*polls)     # multi-threaded as it is I/O bound
        await asyncio.sleep(config.POLL_INTERVAL_SECONDS)
