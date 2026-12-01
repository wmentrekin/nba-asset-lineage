"""Applies the SQL migrations in migrations/ that this database has not seen yet."""

from pathlib import Path

from lineage.db import Database, utc_timestamp

CREATE_TRACKING_SQL = (
    "CREATE TABLE IF NOT EXISTS schema_migrations "
    "(name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
)


def apply_migrations(db: Database, migrations_dir: Path) -> list[str]:
    """Apply each unapplied `migrations_dir/*.sql` in sorted order; return the names applied.

    A file is sent whole (never split on ';') in the same batch as its schema_migrations row,
    so the file and its bookkeeping land together.
    """
    db.query(CREATE_TRACKING_SQL)
    applied = {row[0] for row in db.query("SELECT name FROM schema_migrations")}
    newly_applied: list[str] = []
    for sql_file in sorted(Path(migrations_dir).glob("*.sql")):
        if sql_file.name in applied:
            continue
        db.batch(
            [
                (sql_file.read_text(), ()),
                (
                    "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                    (sql_file.name, utc_timestamp()),
                ),
            ]
        )
        print(f"applied {sql_file.name}")
        newly_applied.append(sql_file.name)
    return newly_applied
