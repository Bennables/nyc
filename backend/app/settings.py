from __future__ import annotations

import re
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
DEFAULT_GTFS_DIR = REPO_ROOT / "gtfs_subway"
# Bus feeds in priority order: where a stop appears in several, the earliest folder's name and
# position win. The NYC Transit borough feeds come first, the MTA Bus Company feed last.
DEFAULT_BUS_DIRS = tuple(
    REPO_ROOT / name for name in ("gtfs_bx", "gtfs_b", "gtfs_m", "gtfs_q", "gtfs_si", "gtfs_busco")
)
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


class Settings(BaseSettings):
    """Configuration from the environment, falling back to backend/.env."""

    model_config = SettingsConfigDict(env_file=BACKEND_DIR / ".env", extra="ignore")

    database_url: str
    redis_url: str | None = None
    # Isolates everything in one Postgres schema; the tests use this to avoid touching real data.
    db_schema: str | None = None
    cache_prefix: str = "nyc"

    @field_validator("db_schema")
    @classmethod
    def _safe_schema(cls, v: str | None) -> str | None:
        if v is not None and not _IDENT.match(v):
            raise ValueError("db_schema must be a plain lower-case identifier")
        return v
