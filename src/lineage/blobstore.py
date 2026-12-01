"""Blob storage for raw payloads and published outputs: R2 in production, a directory locally.

Keys are relative to the store's prefix (R2_PREFIX for R2), so `raw/<source>/<sha>.json` is the
same logical key on every backend.
"""

import os
import tempfile
from pathlib import Path
from typing import Any, Protocol

import boto3
import botocore.exceptions
from botocore.config import Config

from lineage.config import BACKEND_LOCAL, BackendError, get_backend, get_local_dir, get_r2_config

LOCAL_BLOB_DIR = "blobs"


class BlobNotFound(BackendError):
    """Raised when a key does not exist in the store."""


class BlobStore(Protocol):
    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str | None = None,
        cache_control: str | None = None,
    ) -> None: ...

    def get(self, key: str) -> bytes: ...

    def delete(self, key: str) -> None: ...


class LocalStore:
    """A directory of files; content type and cache control are not recorded."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).resolve()

    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str | None = None,
        cache_control: str | None = None,
    ) -> None:
        path = self._path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_name, path)
        except OSError as exc:
            raise BackendError(f"cannot write {path}: {exc}") from exc

    def get(self, key: str) -> bytes:
        path = self._path(key)
        try:
            return path.read_bytes()
        except FileNotFoundError as exc:
            raise BlobNotFound(f"no blob at {key}") from exc
        except OSError as exc:
            raise BackendError(f"cannot read {path}: {exc}") from exc

    def delete(self, key: str) -> None:
        try:
            self._path(key).unlink(missing_ok=True)
        except OSError as exc:
            raise BackendError(f"cannot delete {key}: {exc}") from exc

    def _path(self, key: str) -> Path:
        path = (self._root / key).resolve()
        if not path.is_relative_to(self._root):
            raise BackendError(f"blob key escapes the store: {key}")
        return path


class R2Store:
    """Cloudflare R2 through its S3 API; every key is stored under `prefix`."""

    def __init__(
        self,
        account_id: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        prefix: str,
        *,
        client: Any = None,
    ) -> None:
        self._bucket = bucket
        self._prefix = prefix
        self._client = client or boto3.client(
            "s3",
            endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name="auto",
            config=Config(
                signature_version="s3v4",
                # R2 does not support the SDK's newer default checksum trailers.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str | None = None,
        cache_control: str | None = None,
    ) -> None:
        extra: dict[str, str] = {}
        if content_type:
            extra["ContentType"] = content_type
        if cache_control:
            extra["CacheControl"] = cache_control
        try:
            self._client.put_object(Bucket=self._bucket, Key=self._prefix + key, Body=data, **extra)
        except (botocore.exceptions.ClientError, botocore.exceptions.BotoCoreError) as exc:
            raise BackendError(f"R2 put {key} failed: {exc}") from exc

    def get(self, key: str) -> bytes:
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=self._prefix + key)
            return response["Body"].read()
        except botocore.exceptions.ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                raise BlobNotFound(f"no blob at {key}") from exc
            raise BackendError(f"R2 get {key} failed: {exc}") from exc
        except botocore.exceptions.BotoCoreError as exc:
            raise BackendError(f"R2 get {key} failed: {exc}") from exc

    def delete(self, key: str) -> None:
        try:
            self._client.delete_object(Bucket=self._bucket, Key=self._prefix + key)
        except (botocore.exceptions.ClientError, botocore.exceptions.BotoCoreError) as exc:
            raise BackendError(f"R2 delete {key} failed: {exc}") from exc


def open_blobstore() -> BlobStore:
    """Return the blob store for the configured LINEAGE_BACKEND."""
    if get_backend() == BACKEND_LOCAL:
        return LocalStore(get_local_dir() / LOCAL_BLOB_DIR)
    config = get_r2_config()
    return R2Store(
        config.account_id,
        config.bucket,
        config.access_key_id,
        config.secret_access_key,
        config.prefix,
    )
