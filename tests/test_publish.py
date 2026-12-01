"""Tests for lineage.publish and the `publish` verb (LocalStore, botocore Stubber, real sqlite)."""

import datetime as dt
import hashlib
import io
import json

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from lineage import cli
from lineage.blobstore import R2Store
from lineage.derive import DeriveError
from lineage.fetch import store_payload
from lineage.publish import CACHE_CONTROL, GRAPH_KEY, META_KEY, SVG_KEY, publish
from tests.conftest import DATA_DIR, FEED_FIXTURE

NOW = dt.datetime(2026, 12, 1, 10, 17, tzinfo=dt.timezone.utc)
LATER = dt.datetime(2026, 12, 2, 10, 17, tzinfo=dt.timezone.utc)


class RecordingStore:
    """A LocalStore that also records each put's headers."""

    def __init__(self, inner):
        self._inner = inner
        self.puts = []

    def put(self, key, data, *, content_type=None, cache_control=None):
        self.puts.append((key, content_type, cache_control))
        self._inner.put(key, data, content_type=content_type, cache_control=cache_control)

    def get(self, key):
        return self._inner.get(key)

    def delete(self, key):
        self._inner.delete(key)


@pytest.fixture
def outputs(tmp_path):
    graph = tmp_path / "graph.json"
    svg = tmp_path / "graph.svg"
    graph.write_text('{"nodes": []}\n')
    svg.write_text("<svg></svg>")
    return graph, svg


@pytest.fixture
def feed_in_db(db, store):
    store_payload(db, store, FEED_FIXTURE.read_bytes(), "file://fixture")
    return hashlib.sha256(FEED_FIXTURE.read_bytes()).hexdigest()


def test_publish_uploads_three_files_with_content_type_and_cache_control(
    db, store, outputs, feed_in_db
):
    recording = RecordingStore(store)

    uploaded = publish(db, recording, *outputs, DATA_DIR, now=NOW)

    assert uploaded is True
    assert recording.puts == [
        (GRAPH_KEY, "application/json", CACHE_CONTROL),
        (SVG_KEY, "image/svg+xml", CACHE_CONTROL),
        (META_KEY, "application/json", CACHE_CONTROL),  # meta last
    ]
    assert GRAPH_KEY == "published/graph.json"
    assert store.get(GRAPH_KEY) == outputs[0].read_bytes()
    assert store.get(SVG_KEY) == outputs[1].read_bytes()


def test_meta_records_every_sha_and_the_generation_time(db, store, outputs, feed_in_db):
    publish(db, store, *outputs, DATA_DIR, now=NOW)

    meta = json.loads(store.get(META_KEY))

    assert meta == {
        "feed_sha256": feed_in_db,
        "curated_sha256": {
            "snapshot": hashlib.sha256((DATA_DIR / "opening_snapshot_2025_26.json").read_bytes()).hexdigest(),
            "events": hashlib.sha256((DATA_DIR / "curated_events.json").read_bytes()).hexdigest(),
            "corrections": hashlib.sha256((DATA_DIR / "corrections.json").read_bytes()).hexdigest(),
        },
        "graph_sha256": hashlib.sha256(outputs[0].read_bytes()).hexdigest(),
        "svg_sha256": hashlib.sha256(outputs[1].read_bytes()).hexdigest(),
        "generated_at": "2026-12-01T10:17:00.000000Z",
    }


def test_publish_skips_every_put_when_the_shas_are_unchanged(db, store, outputs, feed_in_db, capsys):
    publish(db, store, *outputs, DATA_DIR, now=NOW)
    recording = RecordingStore(store)

    uploaded = publish(db, recording, *outputs, DATA_DIR, now=LATER)

    assert uploaded is False
    assert recording.puts == []
    assert json.loads(store.get(META_KEY))["generated_at"] == "2026-12-01T10:17:00.000000Z"
    assert "publish skipped" in capsys.readouterr().out


@pytest.mark.parametrize("changed", ["graph", "svg", "feed"])
def test_publish_uploads_again_when_an_input_or_output_changed(
    db, store, outputs, feed_in_db, changed
):
    publish(db, store, *outputs, DATA_DIR, now=NOW)
    if changed == "graph":
        outputs[0].write_text('{"nodes": [1]}\n')
    elif changed == "svg":
        outputs[1].write_text("<svg>new</svg>")
    else:
        store_payload(db, store, b'{"NBA_Player_Movement": {"rows": []}}', "file://newer")
    recording = RecordingStore(store)

    uploaded = publish(db, recording, *outputs, DATA_DIR, now=LATER)

    assert uploaded is True
    assert len(recording.puts) == 3
    assert json.loads(store.get(META_KEY))["generated_at"] == "2026-12-02T10:17:00.000000Z"


def test_a_corrupt_published_meta_is_treated_as_changed(db, store, outputs, feed_in_db):
    store.put(META_KEY, b"not json")

    assert publish(db, store, *outputs, DATA_DIR, now=NOW) is True


def test_publish_needs_a_stored_feed(db, store, outputs):
    with pytest.raises(DeriveError, match="lineage fetch"):
        publish(db, store, *outputs, DATA_DIR)


def test_publish_needs_the_exported_files(db, store, tmp_path, feed_in_db):
    with pytest.raises(DeriveError, match="lineage export"):
        publish(db, store, tmp_path / "missing.json", tmp_path / "missing.svg", DATA_DIR)


def test_publish_against_r2_sends_the_expected_requests(db, outputs, feed_in_db):
    client = boto3.client(
        "s3",
        endpoint_url="https://acct.r2.cloudflarestorage.com",
        aws_access_key_id="id",
        aws_secret_access_key="secret",
        region_name="auto",
    )
    r2 = R2Store("acct", "bkt", "id", "secret", "nba-lineage/", client=client)
    stubber = Stubber(client)
    stubber.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)
    for key, content_type, body in (
        ("graph.json", "application/json", outputs[0].read_bytes()),
        ("graph.svg", "image/svg+xml", outputs[1].read_bytes()),
        ("meta.json", "application/json", ANY),
    ):
        stubber.add_response(
            "put_object",
            {},
            {
                "Bucket": "bkt",
                "Key": f"nba-lineage/published/{key}",
                "Body": body,
                "ContentType": content_type,
                "CacheControl": CACHE_CONTROL,
            },
        )

    with stubber:
        assert publish(db, r2, *outputs, DATA_DIR, now=NOW) is True

    stubber.assert_no_pending_responses()


def test_publish_against_r2_skips_when_the_remote_meta_matches(db, store, outputs, feed_in_db):
    publish(db, store, *outputs, DATA_DIR, now=NOW)
    remote_meta = store.get(META_KEY)
    client = boto3.client(
        "s3",
        endpoint_url="https://acct.r2.cloudflarestorage.com",
        aws_access_key_id="id",
        aws_secret_access_key="secret",
        region_name="auto",
    )
    r2 = R2Store("acct", "bkt", "id", "secret", "nba-lineage/", client=client)
    stubber = Stubber(client)
    stubber.add_response(
        "get_object",
        {"Body": StreamingBody(io.BytesIO(remote_meta), len(remote_meta))},
        {"Bucket": "bkt", "Key": "nba-lineage/published/meta.json"},
    )

    with stubber:
        assert publish(db, r2, *outputs, DATA_DIR, now=LATER) is False

    stubber.assert_no_pending_responses()


def test_publish_verb_uploads_the_exported_files(tmp_path, monkeypatch, capsys):
    graph, svg = tmp_path / "graph.json", tmp_path / "graph.svg"
    monkeypatch.setattr(cli, "DEFAULT_EXPORT_PATH", graph)
    monkeypatch.setattr(cli, "DEFAULT_RENDER_PATH", svg)
    assert cli.main(["migrate"]) == 0
    assert cli.main(["fetch", "--payload-file", str(FEED_FIXTURE)]) == 0
    assert cli.main(["export", "--feed-fixture", str(FEED_FIXTURE), "--out", str(graph)]) == 0
    assert cli.main(["render", "--in", str(graph), "--out", str(svg)]) == 0

    assert cli.main(["publish"]) == 0
    assert cli.main(["publish"]) == 0

    out = capsys.readouterr().out
    assert "published published/graph.json" in out
    assert "publish skipped" in out
    blobs = tmp_path / "lineage-local" / "blobs" / "published"
    assert (blobs / "graph.json").read_bytes() == graph.read_bytes()


def test_publish_verb_reports_a_missing_feed_without_a_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "DEFAULT_EXPORT_PATH", tmp_path / "g.json")
    monkeypatch.setattr(cli, "DEFAULT_RENDER_PATH", tmp_path / "g.svg")
    (tmp_path / "g.json").write_text("{}")
    (tmp_path / "g.svg").write_text("<svg/>")
    assert cli.main(["migrate"]) == 0

    assert cli.main(["publish"]) == 1
    assert "publish failed:" in capsys.readouterr().err


def test_load_runs_publish_last_but_not_with_a_fixture(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "DEFAULT_EXPORT_PATH", tmp_path / "graph.json")
    monkeypatch.setattr(cli, "DEFAULT_RENDER_PATH", tmp_path / "graph.svg")
    monkeypatch.setattr(cli, "fetch_payload", lambda url: FEED_FIXTURE.read_bytes())
    assert cli.main(["migrate"]) == 0
    capsys.readouterr()

    assert cli.main(["load", "--feed-fixture", str(FEED_FIXTURE)]) == 0
    assert "published" not in capsys.readouterr().out
    assert not (tmp_path / "lineage-local" / "blobs" / "published").exists()

    assert cli.main(["load"]) == 0
    out = capsys.readouterr().out
    assert out.index("nodes=") < out.index("published published/graph.json")
    assert (tmp_path / "lineage-local" / "blobs" / "published" / "meta.json").exists()

