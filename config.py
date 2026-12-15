"""
config.py
=========

Local environment / configuration settings for the BYOD Framework.

This module answers **HOW** BYOD runs locally (DB connection for the BYOD
metadata repository itself, Spark session settings, misc. runtime knobs).

It is intentionally NOT responsible for **WHAT** source system BYOD connects
to for a given tenant/table -- that configuration lives in the
`connection_metadata` table and is loaded through `metadata.get_connection()`.

Values are read from environment variables (with sane local-dev defaults),
so the same code works locally, in CI, and in a container without changes
to source. A `.env` file is loaded automatically if `python-dotenv` is
installed and a `.env` file is present -- this is optional and silently
skipped otherwise.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Optional

# ---------------------------------------------------------------------------
# Optional .env support (never a hard dependency)
# ---------------------------------------------------------------------------
try:  # pragma: no cover - purely environmental convenience
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass


def _env(key: str, default: Optional[str] = None) -> Optional[str]:
    """Fetch an environment variable, treating an empty string as unset."""
    value = os.environ.get(key)
    return value if value not in (None, "") else default


def _env_int(key: str, default: int) -> int:
    value = _env(key)
    return int(value) if value is not None else default


def _env_bool(key: str, default: bool) -> bool:
    value = _env(key)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


@dataclass(frozen=True)
class Config:
    """
    Immutable snapshot of local BYOD runtime configuration.

    BYOD_DB_* fields describe the PostgreSQL instance that stores the BYOD
    metadata repository (tenant_metadata, connection_metadata, table_metadata,
    column_metadata, etc.) -- NOT any customer source system.
    """

    # --- BYOD metadata repository (PostgreSQL) ---
    BYOD_DB_HOST: str = "localhost"
    BYOD_DB_PORT: int = 5432
    BYOD_DB_NAME: str = "byod_metadata"
    BYOD_DB_USER: str = "byod"
    BYOD_DB_PASSWORD: str = ""  # no built-in password -- set BYOD_DB_PASSWORD
    BYOD_DB_SSLMODE: Optional[str] = None
    BYOD_DB_POOL_SIZE: int = 5
    BYOD_DB_MAX_OVERFLOW: int = 10
    BYOD_DB_POOL_TIMEOUT: int = 30

    # --- Spark (potential; only needed once spark_utils.py is wired in) ---
    SPARK_MASTER: str = "local[*]"
    SPARK_APP_NAME: str = "BYOD"

    # --- Misc runtime behavior ---
    LOG_LEVEL: str = "INFO"
    ENV: str = "local"  # local | dev | staging | prod
    DEFAULT_LOAD_FREQUENCY: str = "daily"
    DEFAULT_TARGET_PATH_TYPE: str = "local"

    # Base directory that relative local-data paths (table_metadata.
    # target_path, ICEBERG_WAREHOUSE_PATH) are resolved against. Defaults
    # to "." (unchanged behavior for the app/ingestion container, whose
    # cwd already IS the mounted project folder). MUST be overridden for
    # any OTHER container that mounts the same host data at a different
    # path. Since the UI runs in the same container as the
    # backend (one image, the folder mounted at /app), and the compose file
    # sets BYOD_LOCAL_DATA_BASE=/app so a relative "./byod_data/..." always
    # resolves to the mounted project folder, whatever the process's cwd. See
    # for the full story (this was a real bug, found by
    # the user hitting a FileNotFoundError against a real Iceberg table
    # through the actual deployed UI, not caught by any earlier testing
    # since every earlier verification ran inside the app container).
    LOCAL_DATA_BASE_PATH: str = "."

    # File format used by ingestion.py's local-file fallback (when a
    # connection has no target_connection_id set, so data lands as files
    # under target_path instead of in a target database). "parquet" keeps
    # column types exactly; "csv" is more universally readable but loses
    # some type fidelity (e.g. dates/decimals round-trip as strings) and
    # merge/append is slightly less exact as a result. Valid values:
    # "parquet" or "csv".
    LOCAL_TARGET_FILE_FORMAT: str = "parquet"

    # Rows per chunk when reading a source table / writing a target table
    # (ingestion.py). Found necessary from a real OOM kill during a 3GB
    # stress test: the read/write path previously loaded an ENTIRE table
    # into memory as one pandas DataFrame before writing a single row.
    # 50,000 is a reasonable default for row-shaped tabular data; tune
    # down for very wide tables (many columns) or up for narrow ones.
    INGESTION_CHUNK_SIZE: int = 50000

    # Base directory for Iceberg table data files, used only by tables that
    # opt into storage_format='iceberg' (see sql/schema.sql's comment on
    # table_metadata.storage_format and iceberg_target.py). Table metadata/
    # snapshots are tracked in THIS database via a pyiceberg SqlCatalog --
    # only the actual Parquet data files Iceberg writes underneath live at
    # this path, one subdirectory per tenant/table.
    ICEBERG_WAREHOUSE_PATH: str = "./iceberg_warehouse"

    # Secrets resolution hook: when a connection_metadata row uses
    # `secret_reference` instead of a plaintext `password`, this prefix is
    # informational only in the local implementation (no external vault is
    # wired up yet); kept here so source.py has a single place to check.
    SECRET_RESOLUTION_ENABLED: bool = False

    # Phase 1.5 / tier 1: the Fernet key
    # credential_security.py uses to encrypt/decrypt connection_metadata.
    # password. Lives ONLY here (an env var) -- never in the database --
    # by design: the key is the new single point of failure, and it has
    # to live outside byod_manager for encryption to mean anything.
    # Generate one with `python credential_security.py generate-key`.
    # None is a valid value for local dev with no encrypted credentials
    # yet -- credential_security.decrypt_credential() only requires this
    # to actually be set once a row has an `enc::`-prefixed password.
    BYOD_CREDENTIAL_KEY: Optional[str] = None
    # the PREVIOUS key while switching to a new one -- decryption accepts either, encryption
    # always uses BYOD_CREDENTIAL_KEY. Set only during a rotation (see credential_security.py rotate-key).
    BYOD_CREDENTIAL_KEY_PREVIOUS: Optional[str] = None

    def database_url(self) -> str:
        """SQLAlchemy connection URL for the BYOD metadata repository."""
        auth = self.BYOD_DB_USER
        if self.BYOD_DB_PASSWORD:
            auth = f"{self.BYOD_DB_USER}:{self.BYOD_DB_PASSWORD}"
        url = f"postgresql+psycopg2://{auth}@{self.BYOD_DB_HOST}:{self.BYOD_DB_PORT}/{self.BYOD_DB_NAME}"
        if self.BYOD_DB_SSLMODE:
            url += f"?sslmode={self.BYOD_DB_SSLMODE}"
        return url


def _env_choice(key: str, default: str, choices: tuple) -> str:
    value = (_env(key) or default).strip().lower()
    if value not in choices:
        raise ValueError(f"{key}={value!r} is invalid; must be one of {choices}")
    return value


def resolve_local_path(relative_or_absolute_path: str) -> str:
    """
    Turns a possibly-relative path (table_metadata.target_path is always
    stored this way -- see metadata.build_target_path()) into a real
    filesystem path THIS PROCESS can actually open, by joining it against
    LOCAL_DATA_BASE_PATH when it's relative. Absolute paths (starting
    with / or a drive letter) pass through untouched -- this only matters
    for the relative case, which is the default/common one.

    THE reason this function exists at all: relative paths resolved via
    bare os.path-style joining depend on the CURRENT PROCESS's cwd, which
    is NOT the same across every container that might touch this data
    (see LOCAL_DATA_BASE_PATH's docstring /). Every
    place that turns a stored target_path (or the Iceberg warehouse path)
    into an actual file operation should go through this, not build the
    path directly.
    """
    if os.path.isabs(relative_or_absolute_path):
        return relative_or_absolute_path
    base = load_config().LOCAL_DATA_BASE_PATH
    # os.path.abspath, NOT just normpath -- this MUST resolve to an
    # absolute path, not merely a normalized relative one. Reason: Iceberg
    # BAKES the resolved warehouse path into its catalog's stored
    # metadata_location PERMANENTLY at table-creation time (see
    # -- a relative value stored there is broken for
    # every future reader, not just re-resolved fresh each time the way a
    # plain Parquet/CSV target_path lookup is. abspath() forces this to be
    # meaningful regardless of who reads it back later.
    return os.path.abspath(os.path.join(base, relative_or_absolute_path))


@lru_cache(maxsize=1)
def load_config() -> Config:
    """
    Build (and cache) the Config for this process from environment variables.

    Cached with lru_cache so every module in the BYOD package shares one
    consistent view of configuration without re-reading the environment on
    every call. Use `load_config.cache_clear()` in tests if env vars change
    between test cases.
    """
    return Config(
        BYOD_DB_HOST=_env("BYOD_DB_HOST", "localhost"),
        BYOD_DB_PORT=_env_int("BYOD_DB_PORT", 5432),
        BYOD_DB_NAME=_env("BYOD_DB_NAME", "byod_metadata"),
        BYOD_DB_USER=_env("BYOD_DB_USER", "byod"),
        BYOD_DB_PASSWORD=_env("BYOD_DB_PASSWORD", ""),
        BYOD_DB_SSLMODE=_env("BYOD_DB_SSLMODE"),
        BYOD_DB_POOL_SIZE=_env_int("BYOD_DB_POOL_SIZE", 5),
        BYOD_DB_MAX_OVERFLOW=_env_int("BYOD_DB_MAX_OVERFLOW", 10),
        BYOD_DB_POOL_TIMEOUT=_env_int("BYOD_DB_POOL_TIMEOUT", 30),
        SPARK_MASTER=_env("SPARK_MASTER", "local[*]"),
        SPARK_APP_NAME=_env("SPARK_APP_NAME", "BYOD"),
        LOG_LEVEL=_env("LOG_LEVEL", "INFO"),
        ENV=_env("ENV", "local"),
        DEFAULT_LOAD_FREQUENCY=_env("DEFAULT_LOAD_FREQUENCY", "daily"),
        DEFAULT_TARGET_PATH_TYPE=_env("DEFAULT_TARGET_PATH_TYPE", "local"),
        LOCAL_TARGET_FILE_FORMAT=_env_choice("BYOD_LOCAL_TARGET_FORMAT", "parquet", ("parquet", "csv")),
        INGESTION_CHUNK_SIZE=_env_int("BYOD_INGESTION_CHUNK_SIZE", 50000),
        LOCAL_DATA_BASE_PATH=_env("BYOD_LOCAL_DATA_BASE", "."),
        ICEBERG_WAREHOUSE_PATH=_env("BYOD_ICEBERG_WAREHOUSE_PATH", "./iceberg_warehouse"),
        SECRET_RESOLUTION_ENABLED=_env_bool("SECRET_RESOLUTION_ENABLED", False),
        BYOD_CREDENTIAL_KEY=_env("BYOD_CREDENTIAL_KEY"),
        BYOD_CREDENTIAL_KEY_PREVIOUS=_env("BYOD_CREDENTIAL_KEY_PREVIOUS"),
    )


if __name__ == "__main__":  # pragma: no cover
    cfg = load_config()
    print(f"ENV               : {cfg.ENV}")
    print(f"BYOD metadata DB  : {cfg.BYOD_DB_HOST}:{cfg.BYOD_DB_PORT}/{cfg.BYOD_DB_NAME}")
    print(f"Database URL      : {cfg.database_url()}")
