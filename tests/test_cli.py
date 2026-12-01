"""Tests for the lineage CLI."""

import json
import pathlib
import subprocess
import sys

import pytest

from lineage import cli
from lineage.cli import VERBS
from lineage.config import BackendError
from lineage.db import SqliteDatabase

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
FEED_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "nba_player_movement_mem_2025_26.json"


def test_check_db_reports_missing_cloudflare_variables_without_a_traceback(monkeypatch, capsys):
    monkeypatch.setenv("LINEAGE_BACKEND", "cloudflare")

    exit_code = cli.main(["check-db"])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "check-db failed:" in captured.err
    assert "CLOUDFLARE_ACCOUNT_ID" in captured.err
    assert "Traceback" not in captured.err


def test_migrate_reports_missing_cloudflare_variables_without_a_traceback(monkeypatch, capsys):
    monkeypatch.setenv("LINEAGE_BACKEND", "cloudflare")

    exit_code = cli.main(["migrate"])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "migrate failed:" in captured.err
    assert "D1_DATABASE_ID" in captured.err
    assert "Traceback" not in captured.err


def test_a_backend_failure_is_reported_in_one_line(monkeypatch, capsys):
    def boom():
        raise BackendError("D1 HTTP 401: Authentication error")

    monkeypatch.setattr(cli, "connect", boom)

    assert cli.main(["migrate"]) == 1
    assert "migrate failed: D1 HTTP 401" in capsys.readouterr().err


def test_check_db_passes_on_the_local_backend(capsys):
    assert cli.main(["check-db"]) == 0
    assert "db ok" in capsys.readouterr().out


def test_migrate_is_a_no_op_the_second_time(capsys):
    assert cli.main(["migrate"]) == 0
    assert "applied 0001_lineage.sql" in capsys.readouterr().out

    assert cli.main(["migrate"]) == 0
    assert capsys.readouterr().out == ""


def test_local_backend_round_trips_fetch_derive_validate_export(tmp_path, capsys):
    graph_path = tmp_path / "graph.json"
    offline_path = tmp_path / "offline_graph.json"

    assert cli.main(["migrate"]) == 0
    assert cli.main(["fetch", "--payload-file", str(FEED_FIXTURE)]) == 0
    assert cli.main(["derive"]) == 0
    assert cli.main(["validate"]) == 0
    assert cli.main(["export", "--out", str(graph_path)]) == 0
    assert cli.main(["export", "--feed-fixture", str(FEED_FIXTURE), "--out", str(offline_path)]) == 0

    assert graph_path.read_bytes() == offline_path.read_bytes()
    database = SqliteDatabase(tmp_path / "lineage-local" / "lineage.db")
    assert database.query("SELECT count(*) FROM source_record WHERE source = 'nba_player_movement'") == [(1,)]
    assert database.query("SELECT count(*) FROM source_record") == [(4,)]
    assert database.query('SELECT count(*) FROM "transaction"')[0][0] > 0
    assert database.query("PRAGMA foreign_key_check") == []
    out = capsys.readouterr().out
    assert "players=" in out and "Errors (0):" in out


def test_derive_on_an_empty_local_database_asks_for_fetch(capsys):
    assert cli.main(["migrate"]) == 0
    assert cli.main(["derive"]) == 1
    assert "lineage fetch" in capsys.readouterr().err


def test_help_lists_all_verbs():
    result = subprocess.run(
        [sys.executable, "-m", "lineage.cli", "--help"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    for verb in VERBS:
        assert verb in result.stdout


def test_validate_runs_offline_against_the_fixture():
    result = subprocess.run(
        [sys.executable, "-m", "lineage.cli", "validate", "--feed-fixture", str(FEED_FIXTURE)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "Errors (0):" in result.stdout


def test_validate_strict_exits_nonzero_on_current_data():
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "lineage.cli",
            "validate",
            "--feed-fixture",
            str(FEED_FIXTURE),
            "--strict",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1


def test_export_then_render_offline_against_the_fixture(tmp_path):
    graph_path = tmp_path / "graph.json"
    svg_path = tmp_path / "graph.svg"

    export_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "lineage.cli",
            "export",
            "--feed-fixture",
            str(FEED_FIXTURE),
            "--out",
            str(graph_path),
        ],
        capture_output=True,
        text=True,
    )
    assert export_result.returncode == 0
    assert graph_path.exists()

    render_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "lineage.cli",
            "render",
            "--in",
            str(graph_path),
            "--out",
            str(svg_path),
        ],
        capture_output=True,
        text=True,
    )
    assert render_result.returncode == 0
    assert svg_path.exists()
    assert svg_path.read_text().startswith("<svg")


def test_load_runs_fetch_free_offline_pipeline_against_the_fixture():
    # `load` with a fixture writes to the repo's own exports/ dir (as `mise run load` does);
    # exports/ is gitignored, so this just needs to succeed and leave both files behind.
    result = subprocess.run(
        [sys.executable, "-m", "lineage.cli", "load", "--feed-fixture", str(FEED_FIXTURE)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert (REPO_ROOT / "exports" / "graph.json").exists()
    assert (REPO_ROOT / "exports" / "graph.svg").exists()


def test_derive_is_implemented_and_reports_bad_input_without_a_traceback(tmp_path):
    fixture = tmp_path / "feed.json"
    fixture.write_text(json.dumps({"NBA_Player_Movement": {"rows": []}}))

    result = subprocess.run(
        [sys.executable, "-m", "lineage.cli", "derive", "--feed-fixture", str(fixture)],
        capture_output=True,
        text=True,
    )

    # The captured feed cannot resolve every curated snapshot player, so derive stops with
    # a readable message rather than loading a half-built graph.
    assert result.returncode == 1
    assert "derive failed:" in result.stderr
    assert "Traceback" not in result.stderr


def test_fetch_with_malformed_json_payload_is_a_one_line_error(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert cli.main(["migrate"]) == 0
    capsys.readouterr()

    assert cli.main(["fetch", "--payload-file", str(bad)]) == 1

    err = capsys.readouterr().err
    assert err.startswith("fetch failed:")
    assert len(err.strip().splitlines()) == 1


@pytest.mark.parametrize("verb", ["derive", "validate", "export", "load"])
def test_json_decode_errors_in_verbs_are_one_line_errors(monkeypatch, capsys, verb):
    def boom(*args, **kwargs):
        raise json.JSONDecodeError("bad", "{", 0)

    for name in ("_run_derive", "run_validate", "run_export", "_run_load"):
        monkeypatch.setattr(cli, name, boom)

    assert cli.main([verb]) == 1

    err = capsys.readouterr().err
    assert err.startswith(f"{verb} failed:")
    assert len(err.strip().splitlines()) == 1
