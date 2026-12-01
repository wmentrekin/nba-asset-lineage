"""TEMPORARY B0 spike: probe Cloudflare D1 REST behaviour. Delete before merge.

Reads CLOUDFLARE_ACCOUNT_ID, D1_DATABASE_ID, CLOUDFLARE_API_TOKEN from the environment. Touches only
tables named scratch_spike_*; drops them at start and in a finally block. Prints labelled JSON per
case, never headers or tokens. Exits 0 even when cases fail; exits 2 on config/auth errors.
"""

import json
import os
import sys

import httpx

TABLES = [
    "scratch_spike_a", "scratch_spike_b", "scratch_spike_parent", "scratch_spike_child",
    "scratch_spike_types", "scratch_spike_conflict", "scratch_spike_checks",
    "scratch_spike_transaction", "scratch_spike_select", "scratch_spike_limits",
    "scratch_spike_json", "scratch_spike_multi", "scratch_spike_batch",
]


class Client:
    def __init__(self, acct, db, token):
        self.base = f"https://api.cloudflare.com/client/v4/accounts/{acct}/d1/database/{db}"
        self.http = httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=60)

    def call(self, endpoint, body):
        """Return (http_status, parsed_json_or_text). Never raises on HTTP errors."""
        try:
            r = self.http.post(f"{self.base}/{endpoint}", json=body)
        except httpx.HTTPError as exc:
            return None, f"transport error: {type(exc).__name__}"
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, r.text[:500]


def shape(value, depth=0):
    """Compact description of a JSON value's structure (types, keys, lengths)."""
    if isinstance(value, dict):
        if depth > 3:
            return "dict"
        return {k: shape(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return {"list_len": len(value), "first": shape(value[0], depth + 1) if value else None}
    return type(value).__name__


def summarize(status, body, extra=None):
    out = {"http_status": status}
    if isinstance(body, dict):
        out["success"] = body.get("success")
        out["errors"] = body.get("errors")
        out["messages"] = body.get("messages")
        result = body.get("result")
        out["result_shape"] = shape(result)
        out["result"] = result if len(json.dumps(result, default=str)) < 3000 else "<omitted: large>"
    else:
        out["raw"] = body
    if extra:
        out.update(extra)
    return out


def report(label, data):
    print(f"=== CASE {label} ===")
    print(json.dumps(data, indent=2, default=str))
    sys.stdout.flush()


def run(label, fn):
    try:
        report(label, fn())
    except Exception as exc:  # evidence run: record and continue
        report(label, {"harness_error": f"{type(exc).__name__}: {exc}"})


def count(c, table):
    s, b = c.call("query", {"sql": f"SELECT count(*) AS n FROM {table}"})
    try:
        return b["result"][0]["results"][0]["n"]
    except Exception:
        return {"unreadable": summarize(s, b)}


def drop_all(c):
    # child before parent
    stmts = [{"sql": f"DROP TABLE IF EXISTS {t}"} for t in reversed(TABLES)]
    return [c.call("query", s) for s in stmts]


def case1(c):
    s, b = c.call("query", {"sql": "SELECT sqlite_version() AS v"})
    return summarize(s, b)


def case2(c):
    c.call("query", {"sql": "CREATE TABLE scratch_spike_a (id INTEGER PRIMARY KEY, name TEXT)"})
    c.call("query", {"sql": "INSERT INTO scratch_spike_a (name) VALUES ('x'), ('y')"})
    s, b = c.call("raw", {"sql": "SELECT id, name FROM scratch_spike_a ORDER BY id"})
    s2, b2 = c.call("query", {"sql": "SELECT id, name FROM scratch_spike_a ORDER BY id"})
    return {"raw": summarize(s, b), "query_for_comparison": summarize(s2, b2)}


def case3(c):
    stmts = [
        {"sql": "CREATE TABLE scratch_spike_batch (id INTEGER PRIMARY KEY, v TEXT)"},
        {"sql": "INSERT INTO scratch_spike_batch (v) VALUES (?)", "params": ["a"]},
        {"sql": "SELECT id, v FROM scratch_spike_batch"},
    ]
    out = {}
    for ep in ("query", "raw"):
        if ep == "raw":
            c.call("query", {"sql": "DROP TABLE IF EXISTS scratch_spike_batch"})
        s, b = c.call(ep, {"batch": stmts})
        res = b.get("result") if isinstance(b, dict) else None
        entry_keys = [sorted(e.keys()) if isinstance(e, dict) else type(e).__name__ for e in res] if isinstance(res, list) else None
        out[ep] = summarize(s, b, {"result_count": len(res) if isinstance(res, list) else None, "per_entry_keys": entry_keys})
    return out


def atomicity_batch(c, name, setup, stmts, table):
    for t in (table, "scratch_spike_child", "scratch_spike_parent"):
        c.call("query", {"sql": f"DROP TABLE IF EXISTS {t}"})
    for sql in setup:
        c.call("query", {"sql": sql})
    s, b = c.call("query", {"batch": stmts})
    return {
        "violation_reply": summarize(s, b),
        "row_count_after": count(c, table),
        "verdict": "ATOMIC (0 rows)" if count(c, table) == 0 else "NOT ATOMIC (rows persisted)",
    }


def case4(c):
    out = {}
    out["check_violation"] = atomicity_batch(
        c, "check",
        ["CREATE TABLE scratch_spike_a (id INTEGER PRIMARY KEY, n INTEGER CHECK (n >= 0))"],
        [
            {"sql": "INSERT INTO scratch_spike_a (n) VALUES (?)", "params": [1]},
            {"sql": "INSERT INTO scratch_spike_a (n) VALUES (?)", "params": [2]},
            {"sql": "INSERT INTO scratch_spike_a (n) VALUES (?)", "params": [-1]},
        ],
        "scratch_spike_a",
    )
    out["fk_violation"] = atomicity_batch(
        c, "fk",
        [
            "CREATE TABLE scratch_spike_parent (id INTEGER PRIMARY KEY)",
            "CREATE TABLE scratch_spike_child (id INTEGER PRIMARY KEY, pid INTEGER NOT NULL REFERENCES scratch_spike_parent(id))",
            "INSERT INTO scratch_spike_parent (id) VALUES (1)",
        ],
        [
            {"sql": "INSERT INTO scratch_spike_child (pid) VALUES (?)", "params": [1]},
            {"sql": "INSERT INTO scratch_spike_child (pid) VALUES (?)", "params": [1]},
            {"sql": "INSERT INTO scratch_spike_child (pid) VALUES (?)", "params": [999]},
        ],
        "scratch_spike_child",
    )
    return out


def case5(c):
    out = {}
    for label, setup, sql, table in (
        (
            "check_violation",
            "CREATE TABLE scratch_spike_a (id INTEGER PRIMARY KEY, n INTEGER CHECK (n >= 0))",
            "INSERT INTO scratch_spike_a (n) VALUES (1); INSERT INTO scratch_spike_a (n) VALUES (2); INSERT INTO scratch_spike_a (n) VALUES (-1);",
            "scratch_spike_a",
        ),
        (
            "fk_violation",
            None,
            "INSERT INTO scratch_spike_child (pid) VALUES (1); INSERT INTO scratch_spike_child (pid) VALUES (1); INSERT INTO scratch_spike_child (pid) VALUES (999);",
            "scratch_spike_child",
        ),
    ):
        for t in ("scratch_spike_a", "scratch_spike_child", "scratch_spike_parent"):
            c.call("query", {"sql": f"DROP TABLE IF EXISTS {t}"})
        if setup:
            c.call("query", {"sql": setup})
        else:
            c.call("query", {"sql": "CREATE TABLE scratch_spike_parent (id INTEGER PRIMARY KEY)"})
            c.call("query", {"sql": "CREATE TABLE scratch_spike_child (id INTEGER PRIMARY KEY, pid INTEGER NOT NULL REFERENCES scratch_spike_parent(id))"})
            c.call("query", {"sql": "INSERT INTO scratch_spike_parent (id) VALUES (1)"})
        s, b = c.call("query", {"sql": sql})
        n = count(c, table)
        out[label] = {
            "reply": summarize(s, b),
            "row_count_after": n,
            "verdict": "ATOMIC (0 rows)" if n == 0 else "NOT ATOMIC (rows persisted)",
        }
    return out


def case6(c):
    c.call("query", {"sql": "CREATE TABLE scratch_spike_types (k TEXT, v)"})
    values = [("int", 42), ("float", 1.5), ("null", None), ("str", "hello"), ("numeric_str", "123"), ("bool", True)]
    for k, v in values:
        c.call("query", {"sql": "INSERT INTO scratch_spike_types (k, v) VALUES (?, ?)", "params": [k, v]})
    s, b = c.call("query", {"sql": "SELECT k, v, typeof(v) AS t FROM scratch_spike_types ORDER BY rowid"})
    return summarize(s, b)


def case7(c):
    c.call("query", {"sql": "CREATE TABLE scratch_spike_conflict (id INTEGER PRIMARY KEY, sha TEXT UNIQUE)"})
    c.call("query", {"sql": "INSERT INTO scratch_spike_conflict (sha) VALUES ('s1')"})
    sql = "INSERT INTO scratch_spike_conflict (sha) VALUES (?) ON CONFLICT(sha) DO NOTHING RETURNING id"
    out = {}
    for ep in ("query", "raw"):
        s, b = c.call(ep, {"sql": sql, "params": ["s1"]})
        out[f"{ep}_on_conflict"] = summarize(s, b)
    s, b = c.call("query", {"sql": sql, "params": ["s2"]})
    out["query_new_row"] = summarize(s, b)
    s, b = c.call("raw", {"sql": sql, "params": ["s3"]})
    out["raw_new_row"] = summarize(s, b)
    return out


def case8(c):
    out = {}
    s, b = c.call("query", {"sql": (
        "CREATE TABLE scratch_spike_checks (id INTEGER PRIMARY KEY, doc TEXT NOT NULL CHECK (json_valid(doc)), "
        "sha TEXT NOT NULL CHECK (length(sha) = 4 AND sha NOT GLOB '*[^0-9a-f]*'))"
    )})
    out["create_checks"] = summarize(s, b)
    for label, doc, sha in (("valid", '{"a":1}', "ab12"), ("bad_json", "{nope", "ab12"), ("bad_glob", "{}", "zz99")):
        s, b = c.call("query", {"sql": "INSERT INTO scratch_spike_checks (doc, sha) VALUES (?, ?)", "params": [doc, sha]})
        out[f"insert_{label}"] = summarize(s, b)
    s, b = c.call("query", {"sql": 'CREATE TABLE scratch_spike_transaction (id INTEGER PRIMARY KEY, note TEXT)'})
    out["create_scratch_spike_transaction"] = summarize(s, b)
    s, b = c.call("query", {"sql": 'CREATE TABLE "scratch_spike_select" (id INTEGER PRIMARY KEY, "order" TEXT, "group" TEXT)'})
    out["create_quoted_scratch_spike_select"] = summarize(s, b)
    s, b = c.call("query", {"sql": 'INSERT INTO "scratch_spike_select" ("order", "group") VALUES (?, ?)', "params": ["o", "g"]})
    out["insert_quoted_columns"] = summarize(s, b)
    return out


def case9(c):
    out = {}
    c.call("query", {"sql": "CREATE TABLE scratch_spike_limits (a INTEGER)"})
    for n in (100, 101):
        sql = "INSERT INTO scratch_spike_limits (a) VALUES " + ", ".join(["(?)"] * n)
        s, b = c.call("query", {"sql": sql, "params": list(range(n))})
        out[f"multi_row_insert_{n}_params"] = summarize(s, b)
    c.call("query", {"sql": "DROP TABLE IF EXISTS scratch_spike_limits"})
    c.call("query", {"sql": "CREATE TABLE scratch_spike_limits (a INTEGER, t TEXT)"})
    # ~95 KB total: SQL text plus one param.
    payload = "x" * 95_000
    s, b = c.call("query", {"sql": "INSERT INTO scratch_spike_limits (a, t) VALUES (1, ?)", "params": [payload]})
    out["stmt_95kb_param"] = summarize(s, b)
    literal = "y" * 95_000
    s, b = c.call("query", {"sql": f"INSERT INTO scratch_spike_limits (a, t) VALUES (2, '{literal}')"})
    out["stmt_95kb_sql_literal"] = summarize(s, b)
    stmts = [{"sql": "INSERT INTO scratch_spike_limits (a) VALUES (?)", "params": [i]} for i in range(150)]
    s, b = c.call("query", {"batch": stmts})
    res = b.get("result") if isinstance(b, dict) else None
    out["batch_150_statements"] = summarize(s, b, {"result_count": len(res) if isinstance(res, list) else None})
    out["batch_150_statements"].pop("result", None)
    return out


def case10(c):
    c.call("query", {"sql": "CREATE TABLE scratch_spike_json (id INTEGER PRIMARY KEY, v TEXT)"})
    doc = json.dumps([{"id": i, "v": "z" * 40} for i in range(3500)])
    s, b = c.call("query", {
        "sql": "INSERT INTO scratch_spike_json (id, v) SELECT json_extract(value, '$.id'), json_extract(value, '$.v') FROM json_each(?)",
        "params": [doc],
    })
    out = {"param_bytes": len(doc), "insert": summarize(s, b)}
    out["row_count_after"] = count(c, "scratch_spike_json")
    return out


def main():
    try:
        acct = os.environ["CLOUDFLARE_ACCOUNT_ID"]
        db = os.environ["D1_DATABASE_ID"]
        token = os.environ["CLOUDFLARE_API_TOKEN"]
    except KeyError as exc:
        print(f"missing environment variable: {exc.args[0]}", file=sys.stderr)
        return 2
    c = Client(acct, db, token)
    status, body = c.call("query", {"sql": "SELECT 1 AS ok"})
    if status in (401, 403) or status is None or (isinstance(body, dict) and body.get("success") is not True):
        print("auth/config check failed:", json.dumps(summarize(status, body), default=str), file=sys.stderr)
        return 2
    try:
        drop_all(c)
        for label, fn in (
            ("1 sqlite_version", case1),
            ("2 /raw response shape", case2),
            ("3 batch CREATE+INSERT+SELECT", case3),
            ("4 batch atomicity (CHECK, FK)", case4),
            ("5 multi-statement sql atomicity (CHECK, FK)", case5),
            ("6 param types", case6),
            ("7 ON CONFLICT DO NOTHING RETURNING", case7),
            ("8 CHECK json_valid/GLOB, keyword-ish names", case8),
            ("9 limits (params, size, batch)", case9),
            ("10 json_each with large param", case10),
        ):
            run(label, lambda fn=fn: fn(c))
    finally:
        try:
            leftovers = drop_all(c)
            report("cleanup", {"drop_statuses": [s for s, _ in leftovers]})
        except Exception as exc:
            report("cleanup", {"harness_error": f"{type(exc).__name__}: {exc}"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
