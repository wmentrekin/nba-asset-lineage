"""Tests for lineage.db: SqliteDatabase (real sqlite3), D1Database (MockTransport), connect."""

import datetime as dt
import json

import httpx
import pytest

from lineage import db as db_module
from lineage.config import BackendError, ConfigError
from lineage.db import D1Database, SqliteDatabase, check_db, connect, split_script, utc_timestamp

D1_URL = "https://api.cloudflare.com/client/v4/accounts/acct/d1/database/dbid/raw"


def test_utc_timestamp_is_fixed_width_and_sorts_as_time():
    early = utc_timestamp(dt.datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=dt.timezone.utc))
    late = utc_timestamp(dt.datetime(2026, 1, 2, 3, 4, 5, 120000, tzinfo=dt.timezone.utc))

    assert early == "2026-01-02T03:04:05.000006Z"
    assert len(early) == len(late) == 27
    assert early < late
    assert len(utc_timestamp()) == 27


def test_utc_timestamp_rejects_naive_datetimes():
    with pytest.raises(ValueError, match="timezone-aware"):
        utc_timestamp(dt.datetime(2026, 1, 2, 3, 4, 5))


def test_split_script_keeps_semicolons_inside_strings_and_comments():
    script = "-- a; comment\nCREATE TABLE t (a TEXT DEFAULT 'x;y');\nINSERT INTO t VALUES ('1');\n"

    statements = split_script(script)

    assert len(statements) == 2
    assert "'x;y'" in statements[0]


class TestSqliteDatabase:
    def test_foreign_keys_are_on(self):
        with SqliteDatabase() as database:
            assert database.query("PRAGMA foreign_keys") == [(1,)]

    def test_query_returns_tuples_and_binds_params(self):
        with SqliteDatabase() as database:
            database.query("CREATE TABLE t (a INTEGER, b TEXT)")
            database.query("INSERT INTO t VALUES (?, ?)", (1, None))

            assert database.query("SELECT a, b FROM t") == [(1, None)]

    def test_returning_works(self):
        with SqliteDatabase() as database:
            database.query("CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT UNIQUE)")
            sql = "INSERT INTO t (a) VALUES (?) ON CONFLICT (a) DO NOTHING RETURNING id"

            assert database.query(sql, ("x",)) == [(1,)]
            assert database.query(sql, ("x",)) == []

    def test_batch_commits_every_statement_and_returns_rows_per_statement(self):
        with SqliteDatabase() as database:
            database.query("CREATE TABLE t (a INTEGER)")

            results = database.batch(
                [("INSERT INTO t VALUES (?)", (1,)), ("SELECT a FROM t", ())]
            )

            assert results == [[], [(1,)]]

    def test_batch_is_atomic(self):
        with SqliteDatabase() as database:
            database.query("CREATE TABLE t (a INTEGER CHECK (a > 0))")

            with pytest.raises(BackendError, match="CHECK"):
                database.batch([("INSERT INTO t VALUES (1)", ()), ("INSERT INTO t VALUES (-1)", ())])

            assert database.query("SELECT count(*) FROM t") == [(0,)]

    def test_batch_items_are_single_statements(self):
        with SqliteDatabase() as database:
            with pytest.raises(BackendError):
                database.batch([("CREATE TABLE t (a); CREATE TABLE u (a)", ())])

    def test_errors_become_backend_errors(self):
        with SqliteDatabase() as database:
            with pytest.raises(BackendError, match="no such table"):
                database.query("SELECT * FROM nope")

    def test_data_persists_in_a_file(self, tmp_path):
        with SqliteDatabase(tmp_path / "f.db") as database:
            database.query("CREATE TABLE t (a INTEGER)")
            database.query("INSERT INTO t VALUES (7)")
        with SqliteDatabase(tmp_path / "f.db") as database:
            assert database.query("SELECT a FROM t") == [(7,)]


def _d1(handler, sleeps=None, **kwargs):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return D1Database(
        "acct",
        "dbid",
        "tok",
        client=client,
        sleep=(sleeps.append if sleeps is not None else lambda _: None),
        **kwargs,
    )


def _ok(*row_sets):
    return httpx.Response(
        200,
        json={
            "success": True,
            "errors": [],
            "result": [
                {"success": True, "results": {"columns": ["c"], "rows": rows}, "meta": {}}
                for rows in row_sets
            ],
        },
    )


class TestD1Database:
    def test_query_posts_sql_and_params_with_bearer_auth(self):
        seen = []

        def handler(request):
            seen.append(request)
            return _ok([[1, "a"]])

        rows = _d1(handler).query("SELECT ?, ?", (1, None))

        assert rows == [(1, "a")]
        request = seen[0]
        assert request.method == "POST"
        assert str(request.url) == D1_URL
        assert request.headers["Authorization"] == "Bearer tok"
        assert json.loads(request.content) == {"sql": "SELECT ?, ?", "params": [1, None]}

    def test_batch_sends_one_request_and_returns_rows_per_statement(self):
        seen = []

        def handler(request):
            seen.append(json.loads(request.content))
            return _ok([], [[5]])

        results = _d1(handler).batch([("DELETE FROM a", ()), ("SELECT ?", (5,))])

        assert results == [[], [(5,)]]
        assert len(seen) == 1
        assert seen[0] == {
            "batch": [
                {"sql": "DELETE FROM a", "params": []},
                {"sql": "SELECT ?", "params": [5]},
            ]
        }

    def test_429_is_retried_honouring_retry_after(self):
        responses = [
            httpx.Response(429, headers={"Retry-After": "3"}, json={"success": False, "errors": []}),
            httpx.Response(503, json={"success": False, "errors": []}),
            _ok([[1]]),
        ]
        sleeps = []

        rows = _d1(lambda request: responses.pop(0), sleeps).query("SELECT 1")

        assert rows == [(1,)]
        assert sleeps == [3.0, 1.0]

    def test_gives_up_after_max_attempts(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(500, json={"success": False, "errors": [{"message": "boom"}]})

        with pytest.raises(BackendError, match="HTTP 500: boom"):
            _d1(handler, max_attempts=3).query("SELECT 1")

        assert len(calls) == 3

    def test_client_errors_are_not_retried_and_carry_the_api_message(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(
                401, json={"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]}
            )

        with pytest.raises(BackendError, match="HTTP 401: Authentication error"):
            _d1(handler).query("SELECT 1")

        assert len(calls) == 1

    def test_success_false_body_is_an_error(self):
        def handler(request):
            return httpx.Response(200, json={"success": False, "errors": [{"message": "bad sql"}], "result": []})

        with pytest.raises(BackendError, match="bad sql"):
            _d1(handler).query("SELECT 1")

    def test_a_failed_statement_in_a_batch_is_an_error(self):
        def handler(request):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        {"success": True, "results": {"rows": []}},
                        {"success": False, "errors": [{"message": "CHECK constraint failed"}]},
                    ],
                },
            )

        with pytest.raises(BackendError, match="statement 1 failed: CHECK constraint failed"):
            _d1(handler).batch([("a", ()), ("b", ())])

    def test_transport_errors_are_wrapped(self):
        def handler(request):
            raise httpx.ConnectError("no route")

        with pytest.raises(BackendError, match="no route"):
            _d1(handler).query("SELECT 1")

    def test_transport_errors_are_retried_then_succeed(self):
        attempts = []
        sleeps = []

        def handler(request):
            attempts.append(1)
            if len(attempts) < 3:
                raise httpx.ReadTimeout("slow")
            return _ok([[1]])

        assert _d1(handler, sleeps).query("SELECT 1") == [(1,)]
        assert sleeps == [0.5, 1.0]

    def test_transport_errors_give_up_after_max_attempts(self):
        calls = []

        def handler(request):
            calls.append(1)
            raise httpx.ConnectError("down")

        with pytest.raises(BackendError, match="down"):
            _d1(handler, max_attempts=3).query("SELECT 1")
        assert len(calls) == 3

    def test_missing_success_flag_is_not_a_failure(self):
        payload = {"success": True, "result": [{"results": {"rows": [[7]]}}]}

        assert _d1(lambda request: httpx.Response(200, json=payload)).query("SELECT 7") == [(7,)]

    def test_non_dict_result_entry_is_a_backend_error(self):
        payload = {"success": True, "result": ["oops"]}

        with pytest.raises(BackendError, match="non-object"):
            _d1(lambda request: httpx.Response(200, json=payload)).query("SELECT 1")

    def test_wrong_number_of_results_is_an_error(self):
        with pytest.raises(BackendError, match="1 result"):
            _d1(lambda request: _ok([])).batch([("a", ()), ("b", ())])

    def test_non_json_response_is_an_error(self):
        with pytest.raises(BackendError, match="non-JSON"):
            _d1(lambda request: httpx.Response(200, text="<html>")).query("SELECT 1")


class TestConnect:
    def test_local_backend_gives_a_file_backed_sqlite_database(self, tmp_path):
        with connect() as database:
            assert isinstance(database, SqliteDatabase)
            database.query("CREATE TABLE t (a INTEGER)")
        assert (tmp_path / "lineage-local" / "lineage.db").exists()

    def test_cloudflare_backend_names_every_missing_variable(self, monkeypatch):
        monkeypatch.setenv("LINEAGE_BACKEND", "cloudflare")

        with pytest.raises(ConfigError) as excinfo:
            connect()

        for name in ("CLOUDFLARE_ACCOUNT_ID", "D1_DATABASE_ID", "CLOUDFLARE_API_TOKEN"):
            assert name in str(excinfo.value)

    def test_cloudflare_backend_builds_a_d1_client(self, monkeypatch):
        monkeypatch.setenv("LINEAGE_BACKEND", "cloudflare")
        monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct")
        monkeypatch.setenv("D1_DATABASE_ID", "dbid")
        monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "tok")

        assert isinstance(connect(), D1Database)

    def test_unknown_backend_is_a_config_error(self, monkeypatch):
        monkeypatch.setenv("LINEAGE_BACKEND", "postgres")

        with pytest.raises(ConfigError, match="LINEAGE_BACKEND"):
            connect()


def test_check_db_round_trips_a_marker_and_cleans_up(tmp_path, capsys):
    check_db()

    assert capsys.readouterr().out.strip() == "db ok"
    blobs = tmp_path / "lineage-local" / "blobs"
    assert not [path for path in blobs.rglob("*") if path.is_file()]


def test_check_db_fails_when_the_blob_store_returns_other_bytes(monkeypatch):
    class Liar:
        def put(self, key, data, **kwargs):
            pass

        def get(self, key):
            return b"other"

        def delete(self, key):
            self.deleted = key

    liar = Liar()
    monkeypatch.setattr(db_module, "open_blobstore", lambda: liar)

    with pytest.raises(BackendError, match="different bytes"):
        check_db()
    assert liar.deleted.startswith("_check/")


def test_check_db_delete_failure_does_not_mask_the_original_error(monkeypatch):
    class Broken:
        def put(self, key, data, **kwargs):
            raise BackendError("put failed")

        def delete(self, key):
            raise RuntimeError("delete failed")

    monkeypatch.setattr(db_module, "open_blobstore", lambda: Broken())

    with pytest.raises(BackendError, match="put failed"):
        check_db()
