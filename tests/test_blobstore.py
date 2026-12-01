"""Tests for lineage.blobstore: LocalStore (real files) and R2Store (botocore Stubber)."""

import io

import boto3
import pytest
from botocore.config import Config
from botocore.response import StreamingBody
from botocore.stub import Stubber

from lineage.blobstore import BlobNotFound, LocalStore, R2Store, open_blobstore
from lineage.config import BackendError, ConfigError


class TestLocalStore:
    def test_put_get_delete_round_trip(self, tmp_path):
        store = LocalStore(tmp_path)

        store.put("raw/src/abc.json", b"{}", content_type="application/json")

        assert store.get("raw/src/abc.json") == b"{}"
        assert (tmp_path / "raw" / "src" / "abc.json").read_bytes() == b"{}"
        store.delete("raw/src/abc.json")
        with pytest.raises(BlobNotFound):
            store.get("raw/src/abc.json")

    def test_put_overwrites_and_leaves_no_temp_files(self, tmp_path):
        store = LocalStore(tmp_path)
        store.put("a/b", b"1")
        store.put("a/b", b"2")

        assert store.get("a/b") == b"2"
        assert [path.name for path in (tmp_path / "a").iterdir()] == ["b"]

    def test_delete_of_a_missing_key_is_a_no_op(self, tmp_path):
        LocalStore(tmp_path).delete("nope")

    def test_keys_cannot_escape_the_root(self, tmp_path):
        with pytest.raises(BackendError, match="escapes"):
            LocalStore(tmp_path / "root").put("../outside", b"x")


def _r2(prefix="nba-lineage/"):
    client = boto3.client(
        "s3",
        endpoint_url="https://acct.r2.cloudflarestorage.com",
        aws_access_key_id="id",
        aws_secret_access_key="secret",
        region_name="auto",
    )
    return R2Store("acct", "bkt", "id", "secret", prefix, client=client), Stubber(client)


class TestR2Store:
    def test_put_sends_prefixed_key_with_headers(self):
        store, stubber = _r2()
        stubber.add_response(
            "put_object",
            {},
            {
                "Bucket": "bkt",
                "Key": "nba-lineage/published/graph.json",
                "Body": b"{}",
                "ContentType": "application/json",
                "CacheControl": "public, max-age=300",
            },
        )
        with stubber:
            store.put(
                "published/graph.json",
                b"{}",
                content_type="application/json",
                cache_control="public, max-age=300",
            )
        stubber.assert_no_pending_responses()

    def test_empty_prefix_writes_at_the_bucket_root(self):
        store, stubber = _r2(prefix="")
        stubber.add_response("put_object", {}, {"Bucket": "bkt", "Key": "raw/a.json", "Body": b"x"})
        with stubber:
            store.put("raw/a.json", b"x")
        stubber.assert_no_pending_responses()

    def test_put_without_headers_sends_only_bucket_key_body(self):
        store, stubber = _r2()
        stubber.add_response(
            "put_object", {}, {"Bucket": "bkt", "Key": "nba-lineage/k", "Body": b"x"}
        )
        with stubber:
            store.put("k", b"x")

    def test_get_returns_the_body(self):
        store, stubber = _r2()
        body = StreamingBody(io.BytesIO(b"hello"), 5)
        stubber.add_response(
            "get_object", {"Body": body}, {"Bucket": "bkt", "Key": "nba-lineage/raw/a.json"}
        )
        with stubber:
            assert store.get("raw/a.json") == b"hello"

    def test_get_of_a_missing_key_raises_blob_not_found(self):
        store, stubber = _r2()
        stubber.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)
        with stubber, pytest.raises(BlobNotFound):
            store.get("raw/a.json")

    def test_other_client_errors_become_backend_errors(self):
        store, stubber = _r2()
        stubber.add_client_error("get_object", service_error_code="AccessDenied", http_status_code=403)
        stubber.add_client_error("put_object", service_error_code="AccessDenied", http_status_code=403)
        stubber.add_client_error("delete_object", service_error_code="AccessDenied", http_status_code=403)
        with stubber:
            with pytest.raises(BackendError, match="AccessDenied") as get_error:
                store.get("k")
            assert not isinstance(get_error.value, BlobNotFound)
            with pytest.raises(BackendError, match="R2 put"):
                store.put("k", b"x")
            with pytest.raises(BackendError, match="R2 delete"):
                store.delete("k")

    def test_delete_sends_prefixed_key(self):
        store, stubber = _r2()
        stubber.add_response("delete_object", {}, {"Bucket": "bkt", "Key": "nba-lineage/_check/x"})
        with stubber:
            store.delete("_check/x")

    def test_real_client_uses_r2_endpoint_and_when_required_checksums(self):
        store = R2Store("acct", "bkt", "id", "secret", "p/")

        client_config = store._client.meta.config
        assert store._client.meta.endpoint_url == "https://acct.r2.cloudflarestorage.com"
        assert client_config.request_checksum_calculation == "when_required"
        assert client_config.response_checksum_validation == "when_required"
        assert isinstance(client_config, Config)


class TestOpenBlobstore:
    def test_local_backend_gives_a_local_store(self):
        assert isinstance(open_blobstore(), LocalStore)

    def test_cloudflare_backend_names_missing_variables(self, monkeypatch):
        monkeypatch.setenv("LINEAGE_BACKEND", "cloudflare")

        with pytest.raises(ConfigError) as excinfo:
            open_blobstore()

        for name in ("R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
            assert name in str(excinfo.value)

    @pytest.mark.parametrize("value", [None, "", "  "])
    def test_prefix_is_empty_when_unset_or_blank(self, monkeypatch, value):
        monkeypatch.setenv("LINEAGE_BACKEND", "cloudflare")
        for name in ("CLOUDFLARE_ACCOUNT_ID", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
            monkeypatch.setenv(name, "x")
        if value is not None:
            monkeypatch.setenv("R2_PREFIX", value)

        assert open_blobstore()._prefix == ""

    def test_cloudflare_backend_normalises_the_prefix(self, monkeypatch):
        monkeypatch.setenv("LINEAGE_BACKEND", "cloudflare")
        for name, value in {
            "CLOUDFLARE_ACCOUNT_ID": "acct",
            "R2_BUCKET": "bkt",
            "R2_ACCESS_KEY_ID": "id",
            "R2_SECRET_ACCESS_KEY": "secret",
            "R2_PREFIX": "nba-lineage",
        }.items():
            monkeypatch.setenv(name, value)

        store = open_blobstore()

        assert isinstance(store, R2Store)
        assert store._prefix == "nba-lineage/"
