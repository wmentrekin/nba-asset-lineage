"""Environment configuration for the lineage package."""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BACKEND_CLOUDFLARE = "cloudflare"
BACKEND_LOCAL = "local"
DEFAULT_LOCAL_DIR = ".local"
DEFAULT_R2_PREFIX = ""  # dedicated bucket: objects live at the bucket root


class ConfigError(Exception):
    """Raised when required configuration is missing or invalid."""


class BackendError(Exception):
    """Raised when D1, R2 or the local backend cannot complete a request."""


@dataclass(frozen=True)
class D1Config:
    account_id: str
    database_id: str
    api_token: str


@dataclass(frozen=True)
class R2Config:
    account_id: str
    bucket: str
    access_key_id: str
    secret_access_key: str
    prefix: str


def get_backend() -> str:
    """Return LINEAGE_BACKEND ('cloudflare' by default, or 'local')."""
    backend = os.environ.get("LINEAGE_BACKEND", BACKEND_CLOUDFLARE).strip() or BACKEND_CLOUDFLARE
    if backend not in (BACKEND_CLOUDFLARE, BACKEND_LOCAL):
        raise ConfigError(
            f"LINEAGE_BACKEND={backend!r} is not valid; use '{BACKEND_CLOUDFLARE}' or '{BACKEND_LOCAL}'."
        )
    return backend


def _require(*names: str) -> list[str]:
    """Return the values of `names`, or raise a ConfigError naming every missing one."""
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise ConfigError(
            f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} not set. "
            "Set the variable in a local .env file or as a repo secret in CI "
            f"(or set LINEAGE_BACKEND={BACKEND_LOCAL} for an offline run)."
        )
    return [os.environ[name] for name in names]


def get_d1_config() -> D1Config:
    account_id, database_id, api_token = _require(
        "CLOUDFLARE_ACCOUNT_ID", "D1_DATABASE_ID", "CLOUDFLARE_API_TOKEN"
    )
    return D1Config(account_id, database_id, api_token)


def get_r2_config() -> R2Config:
    account_id, bucket, access_key_id, secret_access_key = _require(
        "CLOUDFLARE_ACCOUNT_ID", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"
    )
    prefix = os.environ.get("R2_PREFIX", "").strip() or DEFAULT_R2_PREFIX
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return R2Config(account_id, bucket, access_key_id, secret_access_key, prefix)


def get_local_dir() -> Path:
    """Directory holding the local sqlite file and blobs (LINEAGE_LOCAL_DIR, default .local/)."""
    return Path(os.environ.get("LINEAGE_LOCAL_DIR") or DEFAULT_LOCAL_DIR)
