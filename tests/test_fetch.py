"""Tests for lineage.fetch: store_payload and the `lineage fetch` CLI verb (sqlite + LocalStore)."""

import hashlib
import json

import pytest

from lineage import cli
from lineage.db import SqliteDatabase
from lineage.fetch import store_payload

RAW = json.dumps({"a": 1}).encode()


class CountingStore:
    """Wraps a store and counts calls, to prove which paths touch the blob store."""

    def __init__(self, inner):
        self._inner = inner
        self.puts = []
        self.gets = []

    def put(self, key, data, **kwargs):
        self.puts.append(key)
        self._inner.put(key, data, **kwargs)

    def get(self, key):
        self.gets.append(key)
        return self._inner.get(key)

    def delete(self, key):
        self._inner.delete(key)


def test_store_payload_writes_the_blob_and_a_metadata_row(db, store):
    sha = hashlib.sha256(RAW).hexdigest()

    source_record_id, inserted = store_payload(db, store, RAW, "https://example.com/feed.json")

    assert (source_record_id, inserted) == (1, True)
    assert store.get(f"raw/nba_player_movement/{sha}.json") == RAW
    source, source_url, fetched_at, stored_sha, r2_key, byte_size, reserialized = db.query(
        "SELECT source, source_url, fetched_at, payload_sha256, r2_key, byte_size, reserialized "
        "FROM source_record"
    )[0]
    assert (source, source_url, stored_sha) == ("nba_player_movement", "https://example.com/feed.json", sha)
    assert r2_key == f"raw/nba_player_movement/{sha}.json"
    assert (byte_size, reserialized) == (len(RAW), 0)
    assert len(fetched_at) == 27 and fetched_at.endswith("Z")


def test_store_payload_keys_the_blob_by_source(db, store):
    store_payload(db, store, RAW, "file://data/x.json", "curated_events")

    sha = hashlib.sha256(RAW).hexdigest()
    assert store.get(f"raw/curated_events/{sha}.json") == RAW


def test_store_payload_dedupes_identical_payload_with_no_blob_write(db, store):
    counting = CountingStore(store)

    first_id, first_inserted = store_payload(db, counting, RAW, "https://example.com/feed.json")
    second_id, second_inserted = store_payload(db, counting, RAW, "https://example.com/feed.json")

    assert (first_inserted, second_inserted) == (True, False)
    assert first_id == second_id
    assert len(counting.puts) == 1
    assert db.query("SELECT count(*) FROM source_record") == [(1,)]


def test_store_payload_dedupe_hit_makes_that_payload_the_newest(db, store):
    other = json.dumps({"b": 2}).encode()
    a_id, _ = store_payload(db, store, RAW, "u")
    b_id, _ = store_payload(db, store, other, "u")
    assert db.query("SELECT id FROM source_record ORDER BY fetched_at DESC LIMIT 1") == [(b_id,)]

    again_id, inserted = store_payload(db, store, RAW, "u")

    assert (again_id, inserted) == (a_id, False)
    assert db.query("SELECT id FROM source_record ORDER BY fetched_at DESC LIMIT 1") == [(a_id,)]
    assert db.query("SELECT count(*) FROM source_record") == [(2,)]


def test_store_payload_survives_losing_the_insert_race(db, store):
    sha = hashlib.sha256(RAW).hexdigest()

    class RacingDatabase:
        """Reports no row on the first SELECT, as if another run inserted it right after."""

        def __init__(self, inner):
            self._inner = inner
            self._raced = False

        def query(self, sql, params=()):
            if not self._raced and sql.startswith("SELECT id FROM source_record"):
                self._raced = True
                self._inner.query(
                    "INSERT INTO source_record (source, source_url, fetched_at, payload_sha256, r2_key, byte_size) "
                    "VALUES ('x', 'u', '2026-01-01T00:00:00.000000Z', ?, 'k', 1)",
                    (sha,),
                )
                return []
            return self._inner.query(sql, params)

    source_record_id, inserted = store_payload(RacingDatabase(db), store, RAW, "u")

    assert (source_record_id, inserted) == (1, False)


def test_store_payload_rejects_invalid_json_before_touching_anything(db, store):
    counting = CountingStore(store)

    with pytest.raises(json.JSONDecodeError):
        store_payload(db, counting, b"not json", "https://example.com/feed.json")

    assert counting.puts == []
    assert db.query("SELECT count(*) FROM source_record") == [(0,)]


def _migrated_local_db(tmp_path):
    cli.main(["migrate"])
    return SqliteDatabase(tmp_path / "lineage-local" / "lineage.db")


def test_fetch_cli_with_payload_file(tmp_path, capsys):
    payload_path = tmp_path / "payload.json"
    payload_path.write_text(json.dumps({"NBA_Player_Movement": []}))
    database = _migrated_local_db(tmp_path)

    exit_code = cli.main(["fetch", "--payload-file", str(payload_path)])

    assert exit_code == 0
    assert database.query("SELECT source_url FROM source_record") == [
        (f"file://{payload_path.resolve()}",)
    ]
    assert "source_record id=1 inserted sha=" in capsys.readouterr().out


def test_fetch_cli_is_idempotent(tmp_path, capsys):
    payload_path = tmp_path / "payload.json"
    payload_path.write_text(json.dumps({"NBA_Player_Movement": []}))
    database = _migrated_local_db(tmp_path)

    cli.main(["fetch", "--payload-file", str(payload_path)])
    cli.main(["fetch", "--payload-file", str(payload_path)])

    assert database.query("SELECT count(*) FROM source_record") == [(1,)]
    assert "already-present" in capsys.readouterr().out


def test_fetch_cli_save_to_writes_raw_bytes(tmp_path):
    payload_path = tmp_path / "payload.json"
    raw_text = json.dumps({"NBA_Player_Movement": []})
    payload_path.write_text(raw_text)
    save_path = tmp_path / "out" / "saved.json"
    database = _migrated_local_db(tmp_path)

    exit_code = cli.main(
        ["fetch", "--payload-file", str(payload_path), "--save-to", str(save_path)]
    )

    assert exit_code == 0
    assert save_path.read_bytes() == raw_text.encode()
    expected_sha = hashlib.sha256(raw_text.encode()).hexdigest()
    assert database.query("SELECT payload_sha256 FROM source_record") == [(expected_sha,)]
