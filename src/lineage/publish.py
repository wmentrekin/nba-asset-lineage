"""Publishes graph.json, graph.svg and meta.json to the blob store under published/."""

import datetime as dt
import hashlib
import json
from pathlib import Path

from lineage.blobstore import BlobNotFound, BlobStore
from lineage.db import Database, utc_timestamp
from lineage.derive import CURATED_SOURCES, SOURCE_FEED, DeriveError

PUBLISHED_PREFIX = "published/"
CACHE_CONTROL = "public, max-age=300"
GRAPH_KEY = PUBLISHED_PREFIX + "graph.json"
SVG_KEY = PUBLISHED_PREFIX + "graph.svg"
META_KEY = PUBLISHED_PREFIX + "meta.json"


def build_meta(
    db: Database,
    data_dir: Path,
    graph_bytes: bytes,
    svg_bytes: bytes,
    now: dt.datetime | None = None,
) -> dict:
    """The provenance of a publish: the inputs' and outputs' sha256s plus when it was made."""
    rows = db.query(
        "SELECT payload_sha256 FROM source_record WHERE source = ? "
        "ORDER BY fetched_at DESC, id DESC LIMIT 1",
        (SOURCE_FEED,),
    )
    if not rows:
        raise DeriveError(
            f"no source_record with source={SOURCE_FEED!r}; run `lineage fetch` first"
        )
    return {
        "feed_sha256": rows[0][0],
        "curated_sha256": {
            key: hashlib.sha256((data_dir / filename).read_bytes()).hexdigest()
            for key, (_, filename) in CURATED_SOURCES.items()
        },
        "graph_sha256": hashlib.sha256(graph_bytes).hexdigest(),
        "svg_sha256": hashlib.sha256(svg_bytes).hexdigest(),
        "generated_at": utc_timestamp(now),
    }


def _same_inputs_and_outputs(published: dict, meta: dict) -> bool:
    ignore = {"generated_at"}
    return {k: v for k, v in published.items() if k not in ignore} == {
        k: v for k, v in meta.items() if k not in ignore
    }


def _published_meta(store: BlobStore) -> dict | None:
    try:
        meta = json.loads(store.get(META_KEY))
    except (BlobNotFound, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def publish(
    db: Database,
    store: BlobStore,
    graph_path: Path,
    svg_path: Path,
    data_dir: Path,
    now: dt.datetime | None = None,
) -> bool:
    """Upload the three files; skip it all when meta.json's shas match what is already there.

    meta.json goes last, so an interrupted publish is never mistaken for a finished one.
    Returns True if anything was uploaded.
    """
    for path, verb in ((graph_path, "export"), (svg_path, "render")):
        if not path.exists():
            raise DeriveError(f"{path} not found; run `lineage {verb}` first")
    graph_bytes = graph_path.read_bytes()
    svg_bytes = svg_path.read_bytes()
    meta = build_meta(db, data_dir, graph_bytes, svg_bytes, now)

    published = _published_meta(store)
    if published is not None and _same_inputs_and_outputs(published, meta):
        print(f"publish skipped: unchanged since {published.get('generated_at')}")
        return False

    store.put(GRAPH_KEY, graph_bytes, content_type="application/json", cache_control=CACHE_CONTROL)
    store.put(SVG_KEY, svg_bytes, content_type="image/svg+xml", cache_control=CACHE_CONTROL)
    store.put(
        META_KEY,
        (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode(),
        content_type="application/json",
        cache_control=CACHE_CONTROL,
    )
    print(f"published {GRAPH_KEY}, {SVG_KEY}, {META_KEY}")
    return True
