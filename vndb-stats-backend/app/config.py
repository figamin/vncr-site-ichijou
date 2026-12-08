"""
Application configuration using pydantic-settings.

============================================================================
IMPORTANT: DATA SOURCE ARCHITECTURE
============================================================================
This backend uses a LOCAL PostgreSQL database as the PRIMARY data source,
populated from VNDB daily database dumps. The database contains:
- 40k+ visual novels with complete metadata
- All tags, traits, staff, producers, characters
- User votes for statistics and recommendations
- Precomputed recommendation models

The VNDB dumps are downloaded daily and imported into PostgreSQL.
This approach provides:
- Complete dataset (not limited by API rate limits)
- Fast queries (local database vs remote API)
- Accurate statistics (full data, not sampled)
- Precomputed recommendations

VNDB API (vndb_api_url below) is ONLY used for:
- Real-time user list fetching
- Username/UID lookups
- Data that must be current (can't wait for daily dumps)

DO NOT add new features that query the VNDB API for VN metadata, tags,
staff, or any bulk data. Use the local database via app/db/models.py instead.
============================================================================
"""

import json
import os
from functools import lru_cache

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",  # Ignore extra env vars (e.g., AUTH_* for auth module)
    )

    # Application
    app_name: str = "VNDB Stats API"
    debug: bool = False
    enable_api_docs: bool = False  # Enable Swagger UI at /docs without full debug mode

    # Development mode - when True:
    # - Worker won't auto-trigger imports on startup
    # - More verbose logging about data persistence
    # Set DEV_MODE=true in docker-compose.yml for local development
    dev_mode: bool = False

    # Database: always override via DATABASE_URL env var in deployment
    database_url: str = "postgresql+asyncpg://vndb:changeme@localhost:5432/vndb_stats"
    database_pool_size: int = 30   # Increased for concurrent heavy stats calculations
    database_max_overflow: int = 50  # Allow burst capacity for large user profiles

    # Triple-database + dedicated Jiten PostgreSQL server (11.11.11.4:5432)
    # Set any of these to empty string to disable that external database connection.
    vndb_source_database_url: str | None = (
        "postgresql+asyncpg://vnuser:supermio@11.11.11.4:5432/vndb"
    )
    egs_database_url: str | None = (
        "postgresql+asyncpg://vnuser:supermio@11.11.11.4:5432/egs"
    )
    bangumi_database_url: str | None = (
        "postgresql+asyncpg://vnuser:supermio@11.11.11.4:5432/bangumi"
    )
    jiten_database_url: str | None = (
        "postgresql+asyncpg://vnuser:supermio@11.11.11.4:5432/jiten"
    )
    external_db_pool_size: int = 5
    external_db_max_overflow: int = 10

    # Redis
    redis_url: str = "redis://localhost:6379"
    cache_ttl_seconds: int = 600  # 10 minutes default cache (increased from 5 min)

    # VNDB API
    vndb_api_url: str = "https://api.vndb.org/kana"
    vndb_api_token: str | None = None  # Optional, for private lists
    vndb_rate_limit_requests: int = 200
    vndb_rate_limit_window: int = 300  # 5 minutes

    # Data dumps
    vndb_dump_url_db: str = "https://dl.vndb.org/dump/vndb-db-latest.tar.zst"
    vndb_dump_url_votes: str = "https://dl.vndb.org/dump/vndb-votes-latest.gz"
    vndb_dump_url_tags: str = "https://dl.vndb.org/dump/vndb-tags-latest.json.gz"
    vndb_dump_url_traits: str = "https://dl.vndb.org/dump/vndb-traits-latest.json.gz"
    dump_storage_path: str = "/app/data"  # Persistent volume for downloaded dumps (mounted from docker-compose)

    # Cloudflare Turnstile (bot protection for shared link creation)
    turnstile_secret_key: str | None = None  # If set, Turnstile tokens are verified on POST /shared
    turnstile_fail_open: bool = False  # If True, allow requests when Turnstile verification errors out

    # Admin authentication
    admin_api_key: str | None = None  # Required for admin/logs endpoints

    # TMDB (Movie Night film search). https://www.themoviedb.org/settings/api
    # Accepts a v4 read access token or a v3 API key.
    tmdb_api_key: str | None = None

    # Hikaru -> calendar sync (same-server, read-only). The worker mounts
    # hikaru's data dir (HIKARU_DATA_DIR) read-only at /hikaru-data, so the DB
    # path is fixed in-container; only the mount dir + guild id vary per env.
    hikaru_db_path: str = "/hikaru-data/db.sqlite3"  # mounted hikaru SQLite (override only if mount differs)
    hikaru_data_dir: str | None = None
    # Muramasa -> calendar import (same-server, read-only). The worker mounts
    # muramasa's data dir (MURAMASA_DATA_DIR) read-only at /muramasa-data.
    muramasa_db_path: str = "/muramasa-data/vnbot.db"
    muramasa_data_dir: str | None = None
    muramasa_config_path: str = "/muramasa-data/config.json"
    # The bot's home guild: used for slash-command sync and as the default hikaru
    # import source. Same VNCR id the bot config reads from DISCORD_GUILD_ID.
    discord_guild_id: int | None = None
    # Optional override for the hikaru import source guild; defaults to
    # discord_guild_id (same VNCR guild for a single-server bot). Set this only if
    # the source differs, e.g. a multi-server bot that syncs commands globally.
    vncr_guild_id: int | None = None

    # CORS: production deployments MUST set CORS_ORIGINS env var explicitly.
    # Default includes localhost for development convenience only.
    cors_origins: list[str] = [
        "http://localhost:3000",
    ]

    # Recommendation engine
    cf_factors: int = 64  # Latent factors for collaborative filtering
    cf_iterations: int = 50
    cf_regularization: float = 0.1
    # Confidence a full-marks vote adds over a bare interaction in the collaborative
    # model. Votes below the floor are not interactions the model should learn from.
    cf_alpha: float = 15.0
    cf_min_vote: int = 60
    tag_weight: float = 0.4
    cf_weight: float = 0.6

    # Scoring switches for the hybrid recommender. Each defaults to the behaviour it
    # replaces, so a deployment that sets none of them is unaffected and an evaluation
    # run can attribute a movement to exactly one of them. app/services/
    # hybrid_recommender.py binds these to module constants at import; read that module
    # for what each one does to the scoring.
    rec_entity_desaturation: bool = False
    rec_entity_desaturation_top_n: int = 3  # No effect while the switch above is off
    rec_mmr_normalize_relevance: bool = False


    # =========================================================================
    # Timeout and Resilience Settings
    # =========================================================================

    # Timeouts (in seconds)
    vndb_pagination_timeout: int = 300  # 5 min for paginated user list fetching
    sse_connection_timeout: int = 3600  # 1 hour max SSE connection
    full_import_timeout: int = 86400  # 24 hours max for entire import pipeline
    http_request_timeout: int = 30  # Default HTTP request timeout

    # Concurrency limits
    max_concurrent_precompute: int = 20  # Max concurrent DB ops in precompute
    precompute_batch_size: int = 100  # Users per batch in precompute
    # Readers the nightly recommendation refresh will rewrite pages for, most recently
    # seen first. A refreshed page is never old enough for the retention sweep to reach,
    # so this number times the page size is the floor the cache table settles at on a
    # disk-constrained host. Raise it only against measured table size.
    precompute_max_users: int = 500
    precompute_timeout: int = 7200  # 2 hours max for the nightly refresh
    max_concurrent_user_stats: int = 5  # Max concurrent heavy user stats calculations
    user_stats_timeout: int = 60  # Timeout for user stats calculation (seconds)
    max_user_vns: int = 2000  # Maximum VNs to process per user (prevents extreme cases)
    vndb_parallel_pages: int = 5  # Number of pages to fetch in parallel from VNDB

    # Retry settings
    max_retry_attempts: int = 3  # Default retry attempts for network operations
    retry_base_delay: float = 1.0  # Initial retry delay in seconds
    retry_max_delay: float = 60.0  # Maximum retry delay

    # Logging handler
    log_handler_shutdown_timeout: float = 30.0  # Seconds to wait for log flush
    log_handler_circuit_breaker_threshold: int = 5  # Failures before circuit opens
    discord_log_webhook_url: str | None = None  # Worker logs mirrored to Discord channel

    @field_validator("vncr_guild_id", "discord_guild_id", mode="before")
    @classmethod
    def _blank_int_to_none(cls, v):
        # An env var set to an empty string (e.g. DISCORD_GUILD_ID= for a global
        # command sync) must read as None, not fail integer parsing at startup.
        if isinstance(v, str) and v.strip() == "":
            return None
        return v

    @field_validator(
        "vndb_source_database_url",
        "egs_database_url",
        "bangumi_database_url",
        "jiten_database_url",
        "hikaru_data_dir",
        "muramasa_data_dir",
        mode="before",
    )
    @classmethod
    def _blank_str_to_none(cls, v):
        if isinstance(v, str) and v.strip() == "":
            return None
        return v

    @model_validator(mode="after")
    def _resolve_bot_data_dirs(self):
        if (
            self.hikaru_data_dir
            and self.hikaru_db_path == "/hikaru-data/db.sqlite3"
            and not os.path.exists(self.hikaru_db_path)
        ):
            if self.hikaru_data_dir.endswith((".sqlite3", ".db")) or os.path.isfile(self.hikaru_data_dir):
                self.hikaru_db_path = self.hikaru_data_dir
            else:
                self.hikaru_db_path = os.path.join(self.hikaru_data_dir, "db.sqlite3")

        if (
            self.muramasa_data_dir
            and self.muramasa_db_path == "/muramasa-data/vnbot.db"
            and not os.path.exists(self.muramasa_db_path)
        ):
            if self.muramasa_data_dir.endswith((".sqlite3", ".db")) or os.path.isfile(self.muramasa_data_dir):
                self.muramasa_db_path = self.muramasa_data_dir
            else:
                self.muramasa_db_path = os.path.join(self.muramasa_data_dir, "vnbot.db")

        if (
            self.muramasa_config_path == "/muramasa-data/config.json"
            and not os.path.exists(self.muramasa_config_path)
        ):
            db_dir = os.path.dirname(self.muramasa_db_path)
            for candidate in (
                os.path.join(db_dir, "config.json"),
                os.path.join(os.path.dirname(db_dir), "config.json"),
            ):
                if os.path.exists(candidate):
                    self.muramasa_config_path = candidate
                    break

        return self

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, v):
        """Accept a JSON array or a plain comma-separated list.

        docker-compose and .env files use the JSON form. systemd's
        EnvironmentFile parser can strip the quotes inside a JSON literal, so
        the native deployment writes ``CORS_ORIGINS=https://a,https://b`` and
        relies on this branch. A value that looks like JSON but no longer
        parses is also split, so a mangled environment file cannot stop the
        API from starting.
        """
        if v is None or isinstance(v, list):
            return v
        if not isinstance(v, str):
            return v

        text = v.strip()
        if not text:
            return []

        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                text = text[1:-1] if text.endswith("]") else text[1:]
            else:
                if not isinstance(parsed, list):
                    raise ValueError(
                        "CORS_ORIGINS must be a JSON array or a comma-separated list"
                    )
                return [str(item) for item in parsed]

        return [
            item.strip().strip("'\"")
            for item in text.split(",")
            if item.strip().strip("'\"")
        ]

    @property
    def hikaru_source_guild_id(self) -> int | None:
        """Guild whose hikaru winners are mirrored: explicit override or the bot's home guild."""
        return self.vncr_guild_id or self.discord_guild_id


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()
