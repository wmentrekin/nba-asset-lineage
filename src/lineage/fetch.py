"""Fetches the raw NBA player-movement feed and stores it verbatim."""

import hashlib
import json

import httpx

from lineage.blobstore import BlobStore
from lineage.db import Database, utc_timestamp

FEED_URL = "https://stats.nba.com/js/data/playermovement/NBA_Player_Movement.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.nba.com/",
    "Origin": "https://www.nba.com",
    "Accept-Language": "en-US,en;q=0.9",
}


def fetch_payload(url: str) -> bytes:
    """GET `url` with browser-like headers and a 30s timeout; raise on non-200."""
    response = httpx.get(url, headers=HEADERS, timeout=30)
    response.raise_for_status()
    return response.content


def store_payload(
    db: Database,
    store: BlobStore,
    raw: bytes,
    source_url: str,
    source: str = "nba_player_movement",
) -> tuple[int, bool]:
    """Validate `raw` as JSON, then store its bytes in the blob store and a source_record row.

    Deduped by sha256: an already-known payload costs a D1 read plus a fetched_at bump and no blob write.
    Returns (source_record_id, inserted) where inserted is False if an identical payload was
    already stored.
    """
    json.loads(raw)
    payload_sha256 = hashlib.sha256(raw).hexdigest()

    source_record_id = _find_by_sha(db, payload_sha256)
    inserted = source_record_id is None
    if not inserted:
        # A payload seen again becomes the newest one (A -> B -> A must select A again).
        db.query(
            "UPDATE source_record SET fetched_at = ? WHERE id = ?",
            (utc_timestamp(), source_record_id),
        )
    else:
        r2_key = f"raw/{source}/{payload_sha256}.json"
        store.put(r2_key, raw, content_type="application/json")
        rows = db.query(
            "INSERT INTO source_record "
            "(source, source_url, fetched_at, payload_sha256, r2_key, byte_size) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (payload_sha256) DO NOTHING RETURNING id",
            (source, source_url, utc_timestamp(), payload_sha256, r2_key, len(raw)),
        )
        if rows:
            source_record_id = rows[0][0]
        else:  # a concurrent run stored the same bytes between our SELECT and INSERT
            source_record_id = _find_by_sha(db, payload_sha256)
            inserted = False

    status = "inserted" if inserted else "already-present"
    print(f"source_record id={source_record_id} {status} sha={payload_sha256[:12]}")
    return source_record_id, inserted


def _find_by_sha(db: Database, payload_sha256: str) -> int | None:
    rows = db.query("SELECT id FROM source_record WHERE payload_sha256 = ?", (payload_sha256,))
    return rows[0][0] if rows else None
