"""Database access for the lineage package: a thin protocol over D1 (REST) or local sqlite.

Neither backend exposes BEGIN/COMMIT to callers (D1 rejects them). Atomic multi-statement
work goes through `batch()`: SqliteDatabase wraps it in one transaction; D1Database sends it
as one REST request.
"""

import datetime as dt
import sqlite3
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

import httpx

from lineage.blobstore import open_blobstore
from lineage.config import (
    BACKEND_LOCAL,
    BackendError,
    get_backend,
    get_d1_config,
    get_local_dir,
)

Params = Sequence[Any]
Statement = tuple[str, Params]

LOCAL_DB_NAME = "lineage.db"
D1_API_BASE = "https://api.cloudflare.com/client/v4"
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER_SECONDS = 60.0


def utc_timestamp(now: dt.datetime | None = None) -> str:
    """Fixed-width UTC text, 'YYYY-MM-DDTHH:MM:SS.ffffffZ', so text ordering is time ordering."""
    moment = now if now is not None else dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("utc_timestamp requires a timezone-aware datetime")
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Database(Protocol):
    """What the pipeline needs from a database; usable as a context manager."""

    def query(self, sql: str, params: Params = ()) -> list[tuple]: ...

    def batch(self, statements: Sequence[Statement]) -> list[list[tuple]]: ...

    def close(self) -> None: ...

    def __enter__(self) -> "Database": ...

    def __exit__(self, *exc_info: object) -> None: ...


def split_script(sql: str) -> list[str]:
    """Split a multi-statement script into complete statements using sqlite's own tokenizer."""
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer)
            buffer = ""
    # A trailing chunk of only comments/whitespace is not a statement; D1 would reject it.
    if any(ln.strip() and not ln.strip().startswith("--") for ln in buffer.splitlines()):
        statements.append(buffer)
    return statements


class SqliteDatabase:
    """stdlib sqlite3 with foreign keys on and no caller-visible transactions (mirrors D1)."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        try:
            self._conn = sqlite3.connect(str(path), isolation_level=None)
            self._conn.execute("PRAGMA foreign_keys = ON")
        except sqlite3.Error as exc:
            raise BackendError(f"cannot open sqlite database {path}: {exc}") from exc

    def query(self, sql: str, params: Params = ()) -> list[tuple]:
        try:
            return [tuple(row) for row in self._conn.execute(sql, tuple(params)).fetchall()]
        except sqlite3.Error as exc:
            raise BackendError(f"sqlite error: {exc}") from exc

    def batch(self, statements: Sequence[Statement]) -> list[list[tuple]]:
        """Run every statement in one transaction; roll back everything if any fails.

        Each item is exactly one SQL statement and yields one result, as on D1.
        """
        results: list[list[tuple]] = []
        try:
            self._conn.execute("BEGIN")
            try:
                for sql, params in statements:
                    cursor = self._conn.execute(sql, tuple(params))
                    results.append([tuple(row) for row in cursor.fetchall()])
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
        except sqlite3.Error as exc:
            raise BackendError(f"sqlite error: {exc}") from exc
        return results

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SqliteDatabase":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class D1Database:
    """Cloudflare D1 over the REST `/raw` endpoint (positional `?` params, no BEGIN/COMMIT)."""

    def __init__(
        self,
        account_id: str,
        database_id: str,
        api_token: str,
        *,
        client: httpx.Client | None = None,
        max_attempts: int = 5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._url = f"{D1_API_BASE}/accounts/{account_id}/d1/database/{database_id}/raw"
        self._headers = {"Authorization": f"Bearer {api_token}"}
        self._client = client if client is not None else httpx.Client(timeout=60)
        self._max_attempts = max_attempts
        self._sleep = sleep

    def query(self, sql: str, params: Params = ()) -> list[tuple]:
        return self._request({"sql": sql, "params": list(params)}, expected=1)[0]

    def batch(self, statements: Sequence[Statement]) -> list[list[tuple]]:
        body = {"batch": [{"sql": sql, "params": list(params)} for sql, params in statements]}
        return self._request(body, expected=len(statements))

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "D1Database":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _request(self, body: dict[str, Any], expected: int) -> list[list[tuple]]:
        payload = self._post(body)
        if not payload.get("success", False):
            raise BackendError(f"D1 request failed: {_describe_errors(payload)}")
        results = payload.get("result")
        if not isinstance(results, list) or len(results) != expected:
            raise BackendError(
                f"D1 returned {len(results) if isinstance(results, list) else 'no'} "
                f"result(s) for {expected} statement(s)"
            )
        out: list[list[tuple]] = []
        for index, entry in enumerate(results):
            if not isinstance(entry, dict):
                raise BackendError(f"D1 statement {index} returned a non-object result")
            if entry.get("success") is False:
                raise BackendError(f"D1 statement {index} failed: {_describe_errors(entry)}")
            rows = (entry.get("results") or {}).get("rows") or []
            out.append([tuple(row) for row in rows])
        return out

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = self._client.post(self._url, headers=self._headers, json=body)
            except httpx.TransportError as exc:
                if attempt < self._max_attempts:
                    self._sleep(min(0.5 * 2 ** (attempt - 1), MAX_RETRY_AFTER_SECONDS))
                    continue
                raise BackendError(f"D1 request failed: {exc}") from exc
            except httpx.HTTPError as exc:
                raise BackendError(f"D1 request failed: {exc}") from exc
            if response.status_code in RETRY_STATUSES and attempt < self._max_attempts:
                self._sleep(_retry_delay(response, attempt))
                continue
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if response.status_code >= 400:
                detail = _describe_errors(payload) if isinstance(payload, dict) else response.text[:200]
                raise BackendError(f"D1 HTTP {response.status_code}: {detail}")
            if not isinstance(payload, dict):
                raise BackendError("D1 returned a non-JSON response")
            return payload
        raise AssertionError("unreachable")  # pragma: no cover


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            return min(max(float(retry_after), 0.0), MAX_RETRY_AFTER_SECONDS)
        except ValueError:
            pass
    return min(0.5 * 2 ** (attempt - 1), MAX_RETRY_AFTER_SECONDS)


def _describe_errors(payload: dict[str, Any]) -> str:
    errors = payload.get("errors") or []
    messages = [
        str(error.get("message", error)) if isinstance(error, dict) else str(error)
        for error in errors
    ]
    return "; ".join(messages) or "unknown error"


def connect() -> Database:
    """Return the database for the configured LINEAGE_BACKEND."""
    if get_backend() == BACKEND_LOCAL:
        local_dir = get_local_dir()
        try:
            local_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BackendError(f"cannot create {local_dir}: {exc}") from exc
        return SqliteDatabase(local_dir / LOCAL_DB_NAME)
    config = get_d1_config()
    return D1Database(config.account_id, config.database_id, config.api_token)


def check_db() -> None:
    """Prove both backends are reachable: D1 `SELECT 1`, then put/get/delete an R2 marker key.

    Object-scoped R2 tokens cannot list or head the bucket, so the probe round-trips an object.
    """
    with connect() as db:
        db.query("SELECT 1")
    store = open_blobstore()
    key = f"_check/{uuid.uuid4().hex}"
    marker = b"lineage check-db"
    store.put(key, marker)
    try:
        if store.get(key) != marker:
            raise BackendError("blob store returned different bytes than were written")
    finally:
        try:
            store.delete(key)
        except Exception:  # best-effort cleanup must not mask the original get/put error
            pass
    print("db ok")

