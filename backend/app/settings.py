from __future__ import annotations

import re
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
GTFS_DIR = REPO_ROOT / "gtfs"
DEFAULT_GTFS_DIR = GTFS_DIR / "gtfs_subway"
# Bus feeds in priority order: where a stop appears in several, the earliest folder's name and
# position win. The NYC Transit borough feeds come first, the MTA Bus Company feed last.
DEFAULT_BUS_DIRS = tuple(
    GTFS_DIR / name for name in ("gtfs_bx", "gtfs_b", "gtfs_m", "gtfs_q", "gtfs_si", "gtfs_busco")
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
    # Live trains (see app/live.py and app/ingest.py).
    live_poll_interval_s: int = 30
    # How long the stored trains survive if the ingest worker stops, so a dead worker empties the
    # map instead of leaving trains standing on it for ever.
    live_ttl_s: int = 300
    # A feed that has failed for this long has its trains taken off the map.
    live_stale_after_s: int = 180
    live_fetch_timeout_s: float = 10.0
    # MTA Bus Time key for live buses (free, from the MTA's developer site). Without it the ingest
    # worker polls the subway only.
    bustime_api_key: str | None = None

    # Accounts (see app/auth.py). Signing in is off until the Google client is set.
    session_secret: str | None = None
    google_client_id: str | None = None
    google_client_secret: str | None = None
    # Where the browser reaches the app, for the sign-in redirect and the page to return to.
    public_url: str = "http://localhost:5173"
    # Commute messages (see app/notify.py). Without these the messages are only logged.
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_from_number: str | None = None
    # The watcher (python -m app.watch) starts looking at a commute this long before it leaves.
    watch_lead_s: int = 3600
    watch_interval_s: int = 30

    @field_validator("db_schema")
    @classmethod
    def _safe_schema(cls, v: str | None) -> str | None:
        if v is not None and not _IDENT.match(v):
            raise ValueError("db_schema must be a plain lower-case identifier")
        return v
