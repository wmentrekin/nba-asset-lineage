"""One-off backfill: copy lineage.source_record from Supabase into the Cloudflare backend.

TEMPORARY (plan task T4.1): delete before merge.

    uv run --with 'psycopg[binary]>=3.2' python scripts/backfill_from_supabase.py [--dry-run-local DIR]

Source: Postgres (DATABASE_URL, schema `lineage`), opened read-only; nothing is ever written to it.
Target: whatever lineage.db.connect() / lineage.blobstore.open_blobstore() select via LINEAGE_BACKEND.

Steps: migrate -> abort unless target source_record is empty -> copy source_record (original id,
sha, source, source_url; fetched_at normalised to UTC text; canonical json.dumps bytes written to
raw/<source>/<original sha>.json; reserialized=1) in one batch -> verify blobs -> derive on the
target -> parity-diff player/pick/transaction/asset_movement against the source -> write an
archive (CSV per table, raw payloads, manifest.json). Exit 1 on any failure or parity diff.

psycopg is imported lazily (PsycopgReader only) so the core is testable without it.
"""

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from lineage.blobstore import BlobStore, open_blobstore
from lineage.cli import MIGRATIONS_DIR, _run_derive
from lineage.config import BackendError, ConfigError
from lineage.db import Database, connect, utc_timestamp
from lineage.migrate import apply_migrations

DEFAULT_ARCHIVE_DIR = Path("supabase-archive")
EXAMPLE_LIMIT = 10

# Column order is the CSV column order; source_record's payload goes to payloads/<id>.json instead.
TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "source_record": ("id", "source", "source_url", "fetched_at", "payload_sha256"),
    "player": ("id", "full_name", "slug"),
    "pick": ("id", "draft_year", "round", "original_team", "protections"),
    "transaction": (
        "id",
        "occurred_on",
        "kind",
        "description",
        "group_key",
        "source_record_id",
        "counterparties",
        "note",
    ),
    "asset_movement": (
        "id",
        "transaction_id",
        "asset_type",
        "asset_id",
        "from_holder",
        "to_holder",
        "contract_type",
        "note",
    ),
}
DERIVED_TABLES = ("player", "pick", "transaction", "asset_movement")


class BackfillError(Exception):
    """A precondition or verification failed; the run stops with exit code 1."""


class SourceReader(Protocol):
    """Read access to the Supabase `lineage` schema (rows as dicts, Postgres-typed values)."""

    def source_records(self) -> list[dict[str, Any]]:
        """All source_record rows ordered by id; `payload` is the parsed jsonb value."""
        ...

    def table_rows(self, table: str) -> list[dict[str, Any]]:
        """All rows of a lineage table (player, pick, transaction, asset_movement) ordered by id."""
        ...

    def close(self) -> None: ...


class PsycopgReader:
    """Reads Postgres through psycopg 3 on a read-only connection."""

    def __init__(self, database_url: str) -> None:
        import psycopg  # lazy: only the backfill job installs it
        from psycopg.rows import dict_row

        self._conn = psycopg.connect(database_url, row_factory=dict_row)
        self._conn.execute("SET default_transaction_read_only = on")

    def _select(self, table: str, columns: tuple[str, ...]) -> list[dict[str, Any]]:
        names = ", ".join(f'"{column}"' for column in columns)
        return list(self._conn.execute(f'SELECT {names} FROM lineage."{table}" ORDER BY id').fetchall())

    def source_records(self) -> list[dict[str, Any]]:
        return self._select("source_record", (*TABLE_COLUMNS["source_record"], "payload"))

    def table_rows(self, table: str) -> list[dict[str, Any]]:
        return self._select(table, TABLE_COLUMNS[table])

    def close(self) -> None:
        self._conn.close()


def canonical_bytes(payload: Any) -> bytes:
    """Exactly what the old fetch.py stored: json.dumps with default separators, utf-8."""
    return json.dumps(payload).encode("utf-8")


def raw_key(source: str, payload_sha256: str) -> str:
    """The key fetch.store_payload builds, relative to R2_PREFIX."""
    return f"raw/{source}/{payload_sha256}.json"


def target_is_empty(db: Database) -> bool:
    return db.query("SELECT COUNT(*) FROM source_record")[0][0] == 0


def copy_source_records(db: Database, store: BlobStore, records: list[dict[str, Any]]) -> int:
    """Write every blob, then insert all rows in one atomic batch. Returns the max id."""
    statements = []
    for record in sorted(records, key=lambda row: row["id"]):
        raw = canonical_bytes(record["payload"])
        key = raw_key(record["source"], record["payload_sha256"])
        store.put(key, raw, content_type="application/json")
        statements.append(
            (
                "INSERT INTO source_record "
                "(id, source, source_url, fetched_at, payload_sha256, r2_key, byte_size, reserialized) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                (
                    int(record["id"]),
                    record["source"],
                    record["source_url"],
                    utc_timestamp(record["fetched_at"]),
                    record["payload_sha256"],
                    key,
                    len(raw),
                ),
            )
        )
    db.batch(statements)
    return max(int(record["id"]) for record in records)


def verify_copy(db: Database, store: BlobStore, records: list[dict[str, Any]], max_id: int) -> None:
    """Every blob reads back and parses equal to the Supabase payload; ids are max+1-ready."""
    by_id = {int(record["id"]): record for record in records}
    rows = db.query("SELECT id, r2_key, byte_size, payload_sha256, reserialized FROM source_record")
    if {row[0] for row in rows} != set(by_id):
        raise BackfillError("target source_record ids differ from the source ids")
    for record_id, r2_key, byte_size, sha, reserialized in rows:
        record = by_id[record_id]
        data = store.get(r2_key)
        if len(data) != byte_size:
            raise BackfillError(f"source_record {record_id}: byte_size {byte_size} != blob {len(data)}")
        if json.loads(data) != record["payload"]:
            raise BackfillError(f"source_record {record_id}: blob does not equal the Supabase payload")
        if sha != record["payload_sha256"] or reserialized != 1:
            raise BackfillError(f"source_record {record_id}: sha/reserialized not preserved")
    actual_max = db.query("SELECT MAX(id) FROM source_record")[0][0]
    if actual_max != max_id:
        raise BackfillError(f"target max(id)={actual_max}, expected {max_id}")
    print(f"verified {len(rows)} blobs; next auto id will be {max_id + 1}")


def _int(value: Any) -> Any:
    return int(value) if value is not None else None


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, (dt.date, dt.datetime)) else value


def _counterparties(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = json.loads(value)
    return list(value)


def normalize(table: str, row: dict[str, Any]) -> tuple[Any, tuple]:
    """Return (natural key, comparable value tuple) with types unified across Postgres and D1."""
    if table == "player":
        return _int(row["id"]), (row["full_name"], row["slug"])
    if table == "pick":
        return row["id"], (
            _int(row["draft_year"]),
            _int(row["round"]),
            row["original_team"],
            row["protections"],
        )
    if table == "transaction":
        return row["id"], (
            _iso(row["occurred_on"]),
            row["kind"],
            row["description"],
            row["group_key"],
            _int(row["source_record_id"]),
            tuple(_counterparties(row["counterparties"])),
            row["note"],
        )
    key = (row["transaction_id"], row["asset_type"], row["asset_id"])
    return key, (row["from_holder"], row["to_holder"], row["contract_type"], row["note"])


def target_rows(db: Database, table: str) -> list[dict[str, Any]]:
    columns = TABLE_COLUMNS[table]
    names = ", ".join(f'"{column}"' for column in columns)
    rows = db.query(f'SELECT {names} FROM "{table}" ORDER BY 1')
    return [dict(zip(columns, row)) for row in rows]


def compare_tables(source: dict[str, list[dict]], db: Database) -> tuple[list[str], int]:
    """Return (report lines, number of differing rows incl. missing/extra and count mismatches)."""
    lines: list[str] = []
    total = 0
    for table in DERIVED_TABLES:
        src = dict(normalize(table, row) for row in source[table])
        target = target_rows(db, table)
        tgt = dict(normalize(table, row) for row in target)
        if len(src) != len(source[table]) or len(tgt) != len(target):
            raise BackfillError(f"{table}: duplicate natural keys")
        missing = sorted((k for k in src if k not in tgt), key=repr)
        extra = sorted((k for k in tgt if k not in src), key=repr)
        different = sorted((k for k in src if k in tgt and src[k] != tgt[k]), key=repr)
        diffs = len(missing) + len(extra) + len(different)
        total += diffs
        lines.append(
            f"{table}: supabase={len(src)} target={len(tgt)} "
            f"missing={len(missing)} extra={len(extra)} different={len(different)}"
        )
        for label, keys in (("missing", missing), ("extra", extra)):
            for key in keys[:EXAMPLE_LIMIT]:
                lines.append(f"  {label}: {key!r}")
        for key in different[:EXAMPLE_LIMIT]:
            lines.append(f"  different: {key!r}\n    supabase={src[key]!r}\n    target  ={tgt[key]!r}")
    return lines, total


def _csv_value(value: Any) -> Any:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, (list, dict)):
        return json.dumps(value)
    return value


def write_archive(archive_dir: Path, records: list[dict[str, Any]], source: dict[str, list[dict]]) -> dict:
    """CSV per lineage table, payloads/<id>.json per source_record, and manifest.json."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    payload_dir = archive_dir / "payloads"
    payload_dir.mkdir(exist_ok=True)

    manifest: dict[str, Any] = {"row_counts": {}, "source_records": []}
    tables = {"source_record": records, **{table: source[table] for table in DERIVED_TABLES}}
    for table, rows in tables.items():
        columns = TABLE_COLUMNS[table]
        with (archive_dir / f"{table}.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(columns)
            for row in rows:
                writer.writerow([_csv_value(row[column]) for column in columns])
        manifest["row_counts"][table] = len(rows)
    for record in records:
        raw = canonical_bytes(record["payload"])
        (payload_dir / f"{record['id']}.json").write_bytes(raw)
        manifest["source_records"].append(
            {
                "id": int(record["id"]),
                "source": record["source"],
                "payload_sha256": record["payload_sha256"],
                "archived_sha256": hashlib.sha256(raw).hexdigest(),
                "byte_size": len(raw),
            }
        )
    (archive_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def run_backfill(
    reader: SourceReader,
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    migrations_dir: Path = MIGRATIONS_DIR,
) -> int:
    """Run the whole backfill against the configured target; return the process exit code."""
    records = reader.source_records()
    if not records:
        raise BackfillError("the source has no source_record rows; nothing to backfill")
    source = {table: reader.table_rows(table) for table in DERIVED_TABLES}

    store = open_blobstore()
    with connect() as db:
        apply_migrations(db, migrations_dir)
        if not target_is_empty(db):
            raise BackfillError("target source_record is not empty; refusing to backfill")
        max_id = copy_source_records(db, store, records)
        print(f"copied {len(records)} source_record rows (max id {max_id})")
        verify_copy(db, store, records, max_id)

    # Same code path as `lineage derive`: stores the curated data/*.json, then reloads the graph.
    if _run_derive(argparse.Namespace(feed_fixture=None, dry_run=False)) != 0:
        raise BackfillError("derive failed")

    with connect() as db:
        lines, diffs = compare_tables(source, db)
    print("parity report")
    print("\n".join(lines))

    manifest = write_archive(archive_dir, records, source)
    print(f"archive written to {archive_dir} ({manifest['row_counts']})")

    if diffs:
        print(f"PARITY FAILED: {diffs} differing row(s)", file=sys.stderr)
        return 1
    print("parity ok: 0 diffs")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dry-run-local",
        metavar="DIR",
        help="Target the local backend (sqlite + blobs under DIR) instead of Cloudflare",
    )
    parser.add_argument("--archive-dir", default=str(DEFAULT_ARCHIVE_DIR))
    return parser


def main(
    argv: list[str] | None = None,
    reader_factory: Callable[[], SourceReader] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    if args.dry_run_local:
        if os.environ.get("LINEAGE_BACKEND", "").strip() == "cloudflare":
            print("--dry-run-local refuses LINEAGE_BACKEND=cloudflare", file=sys.stderr)
            return 2
        os.environ["LINEAGE_BACKEND"] = "local"
        os.environ["LINEAGE_LOCAL_DIR"] = args.dry_run_local

    if reader_factory is None:
        database_url = os.environ.get("DATABASE_URL")
        if not database_url:
            print("DATABASE_URL is not set", file=sys.stderr)
            return 2
        reader_factory = lambda: PsycopgReader(database_url)  # noqa: E731

    try:
        reader = reader_factory()
        try:
            return run_backfill(reader, Path(args.archive_dir))
        finally:
            reader.close()
    except (BackfillError, BackendError, ConfigError) as exc:
        print(f"backfill failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
