"""Tests for migrations/0001_lineage.sql and lineage.migrate.apply_migrations (real sqlite3)."""

from pathlib import Path

import pytest

from lineage.config import BackendError
from lineage.db import SqliteDatabase
from lineage.migrate import apply_migrations

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

TRANSACTION_KINDS = [
    "baseline",
    "trade",
    "signing",
    "waiver",
    "two_way_signing",
    "two_way_conversion",
    "ten_day",
    "draft_selection",
    "expiry",
    "contract_void",
    "pick_horizon",
]
CONTRACT_TYPES = ["standard", "two_way", "ten_day", "draft_rights"]


def _schema(db):
    return db.query("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")


def _insert_source_record(db, record_id=1):
    db.query(
        "INSERT INTO source_record (id, source, source_url, fetched_at, payload_sha256, r2_key, byte_size) "
        "VALUES (?, 's', 'u', '2026-01-01T00:00:00.000000Z', ?, 'k', 1)",
        (record_id, f"sha{record_id}"),
    )


def _insert_transaction(db, **overrides):
    row = {
        "id": "T1",
        "occurred_on": "2026-01-02",
        "kind": "trade",
        "description": "d",
        "source_record_id": 1,
        "counterparties": "[]",
    }
    row.update(overrides)
    columns = ", ".join(row)
    marks = ", ".join("?" * len(row))
    db.query(f'INSERT INTO "transaction" ({columns}) VALUES ({marks})', tuple(row.values()))


def test_the_five_data_tables_and_the_bookkeeping_table_exist(db):
    tables = {name for kind, name, _ in _schema(db) if kind == "table"}

    assert tables == {
        "source_record",
        "player",
        "pick",
        "transaction",
        "asset_movement",
        "schema_migrations",
    }


def test_migrate_twice_gives_the_same_schema_and_applies_nothing_the_second_time(tmp_path):
    db = SqliteDatabase(tmp_path / "x.db")
    first = apply_migrations(db, MIGRATIONS_DIR)
    schema = _schema(db)
    applied = db.query("SELECT name, applied_at FROM schema_migrations")

    second = apply_migrations(db, MIGRATIONS_DIR)

    assert first == ["0001_lineage.sql"]
    assert second == []
    assert _schema(db) == schema
    assert db.query("SELECT name, applied_at FROM schema_migrations") == applied
    assert len(applied) == 1


@pytest.mark.parametrize("kind", TRANSACTION_KINDS)
def test_every_transaction_kind_from_the_old_sql_is_accepted(db, kind):
    _insert_source_record(db)
    _insert_transaction(db, kind=kind)


def test_an_unknown_transaction_kind_is_rejected(db):
    _insert_source_record(db)
    with pytest.raises(BackendError, match="CHECK"):
        _insert_transaction(db, kind="mystery")


@pytest.mark.parametrize("contract_type", CONTRACT_TYPES + [None])
def test_every_contract_type_is_accepted(db, contract_type):
    _insert_source_record(db)
    _insert_transaction(db)
    db.query(
        "INSERT INTO asset_movement (transaction_id, asset_type, asset_id, to_holder, contract_type) "
        "VALUES ('T1', 'player', '1', 'MEM', ?)",
        (contract_type,),
    )


def test_an_unknown_contract_type_is_rejected(db):
    _insert_source_record(db)
    _insert_transaction(db)
    with pytest.raises(BackendError, match="CHECK"):
        db.query(
            "INSERT INTO asset_movement (transaction_id, asset_type, asset_id, to_holder, contract_type) "
            "VALUES ('T1', 'player', '1', 'MEM', 'lifetime')"
        )


@pytest.mark.parametrize("bad_date", ["2026-1-2", "20260102", "2026-01-02T00:00:00", "soon"])
def test_occurred_on_must_be_an_iso_date(db, bad_date):
    _insert_source_record(db)
    with pytest.raises(BackendError, match="CHECK"):
        _insert_transaction(db, occurred_on=bad_date)


def test_counterparties_must_be_valid_json(db):
    _insert_source_record(db)
    with pytest.raises(BackendError, match="CHECK"):
        _insert_transaction(db, counterparties="{not json")


def test_counterparties_default_to_an_empty_json_array(db):
    _insert_source_record(db)
    db.query(
        'INSERT INTO "transaction" (id, occurred_on, kind, description, source_record_id) '
        "VALUES ('T1', '2026-01-02', 'trade', 'd', 1)"
    )

    assert db.query('SELECT counterparties FROM "transaction"') == [("[]",)]


def test_round_must_be_one_or_two(db):
    with pytest.raises(BackendError, match="CHECK"):
        db.query("INSERT INTO pick (id, draft_year, round, original_team) VALUES ('p', 2030, 3, 'MEM')")


def test_foreign_keys_are_enforced_and_deleting_a_transaction_cascades(db):
    with pytest.raises(BackendError, match="FOREIGN KEY"):
        _insert_transaction(db, source_record_id=99)

    _insert_source_record(db)
    _insert_transaction(db)
    db.query(
        "INSERT INTO asset_movement (transaction_id, asset_type, asset_id, to_holder) "
        "VALUES ('T1', 'player', '1', 'MEM')"
    )
    db.query('DELETE FROM "transaction"')

    assert db.query("SELECT count(*) FROM asset_movement") == [(0,)]


def test_movement_ids_restart_after_the_table_is_emptied(db):
    _insert_source_record(db)
    _insert_transaction(db)
    insert = (
        "INSERT INTO asset_movement (transaction_id, asset_type, asset_id, to_holder) "
        "VALUES ('T1', 'player', ?, 'MEM')"
    )
    db.query(insert, ("1",))
    db.query(insert, ("2",))
    db.query("DELETE FROM asset_movement")
    db.query(insert, ("3",))

    assert db.query("SELECT id FROM asset_movement") == [(1,)]


def test_duplicate_movement_for_an_asset_in_one_transaction_is_rejected(db):
    _insert_source_record(db)
    _insert_transaction(db)
    insert = (
        "INSERT INTO asset_movement (transaction_id, asset_type, asset_id, to_holder) "
        "VALUES ('T1', 'player', '1', 'MEM')"
    )
    db.query(insert)
    with pytest.raises(BackendError, match="UNIQUE"):
        db.query(insert)


def test_migration_sql_has_no_postgres_leftovers():
    text = (MIGRATIONS_DIR / "0001_lineage.sql").read_text().lower()

    for forbidden in ("lineage.", "bigserial", "timestamptz", "jsonb", "row level security", "text[]"):
        assert forbidden not in text


def test_only_new_files_are_applied(tmp_path):
    (tmp_path / "0001_a.sql").write_text("CREATE TABLE a (id INTEGER); -- one;\nINSERT INTO a VALUES (1);\n")
    db = SqliteDatabase(":memory:")
    apply_migrations(db, tmp_path)
    (tmp_path / "0002_b.sql").write_text("CREATE TABLE b (id INTEGER);")

    assert apply_migrations(db, tmp_path) == ["0002_b.sql"]
    assert db.query("SELECT id FROM a") == [(1,)]
    assert db.query("SELECT name FROM schema_migrations ORDER BY name") == [
        ("0001_a.sql",),
        ("0002_b.sql",),
    ]


def test_a_failing_migration_leaves_nothing_behind_and_is_not_recorded(tmp_path):
    (tmp_path / "0001_bad.sql").write_text("CREATE TABLE ok (id INTEGER); INSERT INTO missing VALUES (1);")
    db = SqliteDatabase(":memory:")

    with pytest.raises(BackendError):
        apply_migrations(db, tmp_path)

    assert db.query("SELECT name FROM sqlite_master WHERE name = 'ok'") == []
    assert db.query("SELECT count(*) FROM schema_migrations") == [(0,)]


class _RecordingDb:
    def __init__(self, inner):
        self._inner = inner
        self.batches = []

    def query(self, sql, params=()):
        return self._inner.query(sql, params)

    def batch(self, statements):
        self.batches.append(list(statements))
        return self._inner.batch(statements)


def test_each_migration_statement_is_its_own_batch_item_with_an_idempotent_tracking_insert(tmp_path):
    (tmp_path / "0001_a.sql").write_text(
        "CREATE TABLE a (id INTEGER, s TEXT DEFAULT 'x;y'); -- c;\nINSERT INTO a (id) VALUES (1);\n"
    )
    db = _RecordingDb(SqliteDatabase(":memory:"))

    apply_migrations(db, tmp_path)

    assert len(db.batches) == 1
    items = db.batches[0]
    assert len(items) == 3
    assert items[0][0].startswith("CREATE TABLE a")
    assert items[1][0].strip().startswith("INSERT INTO a")
    assert items[2][0].startswith("INSERT OR IGNORE INTO schema_migrations")
    assert db.query("SELECT id FROM a") == [(1,)]


def test_split_script_drops_a_trailing_comment_only_chunk():
    from lineage.db import split_script

    assert split_script("CREATE TABLE t (x INTEGER);\n-- trailing note\n") == ["CREATE TABLE t (x INTEGER);\n"]
