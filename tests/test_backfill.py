"""Tests for the temporary Supabase backfill script, with a fake source (no psycopg needed)."""

import argparse
import csv
import datetime as dt
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from lineage.blobstore import LocalStore
from lineage.cli import _run_derive
from lineage.config import get_local_dir
from lineage.db import SqliteDatabase, connect
from lineage.fetch import store_payload
from lineage.migrate import apply_migrations

REPO_ROOT = Path(__file__).resolve().parent.parent
FEED_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "nba_player_movement_mem_2026_11.json"

_spec = importlib.util.spec_from_file_location(
    "backfill_from_supabase", REPO_ROOT / "scripts" / "backfill_from_supabase.py"
)
backfill = importlib.util.module_from_spec(_spec)
sys.modules["backfill_from_supabase"] = backfill
_spec.loader.exec_module(backfill)

PLUS_FIVE_THIRTY = dt.timezone(dt.timedelta(hours=5, minutes=30))
OBSOLETE_PAYLOAD = b'{"picks": [1, 2]}'


class FakeReader:
    """Rows shaped like psycopg's: date objects, list counterparties, tz-aware fetched_at."""

    def __init__(self, records, tables):
        self._records = records
        self._tables = tables

    def source_records(self):
        return [dict(row) for row in self._records]

    def table_rows(self, table):
        return [dict(row) for row in self._tables[table]]

    def close(self):
        pass


def _rows(db, table, columns):
    names = ", ".join(f'"{c}"' for c in columns)
    return [dict(zip(columns, row)) for row in db.query(f'SELECT {names} FROM "{table}" ORDER BY 1')]


@pytest.fixture
def source(tmp_path, monkeypatch):
    """Derive on a separate local backend, then reshape it as 'Supabase' rows."""
    monkeypatch.setenv("LINEAGE_LOCAL_DIR", str(tmp_path / "supabase-side"))
    local_dir = get_local_dir()
    with connect() as db:
        apply_migrations(db, REPO_ROOT / "migrations")
        store = LocalStore(local_dir / "blobs")
        store_payload(db, store, OBSOLETE_PAYLOAD, "file://old", "curated_pick_events")
        store_payload(db, store, FEED_FIXTURE.read_bytes(), "https://feed.example/x")
    assert _run_derive(argparse.Namespace(feed_fixture=None, dry_run=False)) == 0

    with connect() as db:
        store = LocalStore(local_dir / "blobs")
        records = []
        for rid, src, url, fetched, sha, key in db.query(
            "SELECT id, source, source_url, fetched_at, payload_sha256, r2_key FROM source_record ORDER BY id"
        ):
            moment = dt.datetime.strptime(fetched, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=dt.timezone.utc)
            records.append(
                {
                    "id": rid,
                    "source": src,
                    "source_url": url,
                    "fetched_at": moment.astimezone(PLUS_FIVE_THIRTY),  # as Postgres may return it
                    "payload": json.loads(store.get(key)),
                    "payload_sha256": sha,
                    "_fetched_text": fetched,
                }
            )
        tables = {
            "player": _rows(db, "player", backfill.TABLE_COLUMNS["player"]),
            "pick": _rows(db, "pick", backfill.TABLE_COLUMNS["pick"]),
            "transaction": _rows(db, "transaction", backfill.TABLE_COLUMNS["transaction"]),
            "asset_movement": _rows(db, "asset_movement", backfill.TABLE_COLUMNS["asset_movement"]),
        }
    for row in tables["transaction"]:
        row["occurred_on"] = dt.date.fromisoformat(row["occurred_on"])
        row["counterparties"] = json.loads(row["counterparties"])
    # Point the target at a fresh, empty backend.
    monkeypatch.setenv("LINEAGE_LOCAL_DIR", str(tmp_path / "target"))
    return records, tables


def _run(source, tmp_path, tables=None):
    records, default_tables = source
    reader = FakeReader(records, tables or default_tables)
    return backfill.main(["--archive-dir", str(tmp_path / "archive")], reader_factory=lambda: reader)


def _target():
    local_dir = get_local_dir()
    return connect(), LocalStore(local_dir / "blobs")


def test_backfill_preserves_ids_shas_and_timestamps(source, tmp_path, capsys):
    records, _ = source
    assert _run(source, tmp_path) == 0
    assert "parity ok: 0 diffs" in capsys.readouterr().out

    db, store = _target()
    with db:
        rows = db.query(
            "SELECT id, source, source_url, fetched_at, payload_sha256, r2_key, byte_size, reserialized "
            "FROM source_record ORDER BY id"
        )
        assert len(rows) == len(records)
        for row, record in zip(rows, records):
            rid, src, url, fetched, sha, key, size, reserialized = row
            assert (rid, src, url, sha) == (
                record["id"],
                record["source"],
                record["source_url"],
                record["payload_sha256"],
            )
            # Normalised back to UTC, fixed width. (The derive step re-touches the curated rows'
            # fetched_at, exactly as every `lineage derive` run does, so only check the others.)
            assert len(fetched) == len("2026-01-01T00:00:00.000000Z") and fetched.endswith("Z")
            if not src.startswith("curated_") or src == "curated_pick_events":
                assert fetched == record["_fetched_text"]
            assert key == f"raw/{src}/{sha}.json"
            assert reserialized == 1
            data = store.get(key)
            assert size == len(data) == len(json.dumps(record["payload"]).encode())
            assert json.loads(data) == record["payload"]
        assert "curated_pick_events" in {row[1] for row in rows}
        assert db.query("SELECT MAX(id) FROM source_record")[0][0] == max(r["id"] for r in records)
        assert db.query("SELECT typeof(id), typeof(byte_size) FROM source_record LIMIT 1") == [
            ("integer", "integer")
        ]


def test_nonempty_target_aborts_without_writing(source, tmp_path, capsys):
    with connect() as db:
        apply_migrations(db, REPO_ROOT / "migrations")
        db.query(
            "INSERT INTO source_record (source, source_url, fetched_at, payload_sha256, r2_key, byte_size) "
            "VALUES ('x', 'u', '2026-01-01T00:00:00.000000Z', 'abc', 'raw/x/abc.json', 1)"
        )
    assert _run(source, tmp_path) == 1
    assert "not empty" in capsys.readouterr().err
    db, _ = _target()
    with db:
        assert db.query("SELECT COUNT(*) FROM source_record") == [(1,)]
        assert db.query("SELECT COUNT(*) FROM player") == [(0,)]
    assert not (tmp_path / "archive").exists()


def test_tampered_row_fails_parity(source, tmp_path, capsys):
    records, tables = source
    tampered = {name: [dict(row) for row in rows] for name, rows in tables.items()}
    tampered["transaction"][0]["description"] += " (edited)"
    tampered["player"].append({"id": 1, "full_name": "Ghost", "slug": "ghost"})
    del tampered["asset_movement"][-1]

    assert _run(source, tmp_path, tampered) == 1
    captured = capsys.readouterr()
    assert "PARITY FAILED" in captured.err
    assert "transaction:" in captured.out and "different=1" in captured.out
    assert "player:" in captured.out and "missing=1" in captured.out
    assert "asset_movement:" in captured.out and "extra=1" in captured.out
    # The archive is still written so the owner keeps a copy even when parity fails.
    assert (tmp_path / "archive" / "manifest.json").exists()


def test_archive_files_and_manifest(source, tmp_path):
    records, tables = source
    assert _run(source, tmp_path) == 0
    archive = tmp_path / "archive"
    for table in ("source_record", "player", "pick", "transaction", "asset_movement"):
        with (archive / f"{table}.csv").open(newline="") as handle:
            assert len(list(csv.reader(handle))) == 1 + (
                len(records) if table == "source_record" else len(tables[table])
            )
    manifest = json.loads((archive / "manifest.json").read_text())
    assert manifest["row_counts"]["source_record"] == len(records)
    assert manifest["row_counts"]["transaction"] == len(tables["transaction"])
    for entry, record in zip(manifest["source_records"], records):
        payload_file = archive / "payloads" / f"{record['id']}.json"
        assert json.loads(payload_file.read_text()) == record["payload"]
        assert entry["id"] == record["id"]
        assert entry["payload_sha256"] == record["payload_sha256"]
        assert entry["archived_sha256"] == hashlib.sha256(payload_file.read_bytes()).hexdigest()


def test_dry_run_refuses_cloudflare_backend(monkeypatch, capsys):
    monkeypatch.setenv("LINEAGE_BACKEND", "cloudflare")
    assert backfill.main(["--dry-run-local", "somewhere"]) == 2
    assert "refuses LINEAGE_BACKEND=cloudflare" in capsys.readouterr().err


def test_script_does_not_import_psycopg_at_module_level():
    assert "psycopg" not in [
        line.split()[1] for line in (REPO_ROOT / "scripts" / "backfill_from_supabase.py").read_text().splitlines()
        if line.startswith(("import ", "from "))
    ]
