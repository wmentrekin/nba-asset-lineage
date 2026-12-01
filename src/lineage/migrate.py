"""Applies the SQL migrations in migrations/ that this database has not seen yet."""

from pathlib import Path

from lineage.db import Database, split_script, utc_timestamp

CREATE_TRACKING_SQL = (
    "CREATE TABLE IF NOT EXISTS schema_migrations "
    "(name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
)


def apply_migrations(db: Database, migrations_dir: Path) -> list[str]:
    """Apply each unapplied `migrations_dir/*.sql` in sorted order; return the names applied.

    A file is split into single statements (sqlite's own tokenizer, so ';' inside strings and
    comments is safe) and sent as one batch together with its schema_migrations row, so the
    file and its bookkeeping land together and D1 returns one result per statement.
    """
    db.query(CREATE_TRACKING_SQL)
    applied = {row[0] for row in db.query("SELECT name FROM schema_migrations")}
    newly_applied: list[str] = []
    for sql_file in sorted(Path(migrations_dir).glob("*.sql")):
        if sql_file.name in applied:
            continue
        statements = [(stmt, ()) for stmt in split_script(sql_file.read_text())]
        db.batch(
            statements
            + [
                (
                    "INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                    (sql_file.name, utc_timestamp()),
                ),
            ]
        )
        print(f"applied {sql_file.name}")
        newly_applied.append(sql_file.name)
    return newly_applied
