"""Discord bot configuration."""

import os
from functools import lru_cache


class BotSettings:
    """Bot settings loaded from environment variables."""

    def __init__(self):
        self.token: str = os.environ.get("DISCORD_BOT_TOKEN", "")
        guild_id_str = os.environ.get("DISCORD_GUILD_ID", "").strip()
        self.guild_id: int = int(guild_id_str) if guild_id_str else 0

        # Parse comma-separated admin user ID list
        user_ids = os.environ.get("DISCORD_ADMIN_USER_IDS", "")
        self.admin_user_ids: list[int] = [
            int(x.strip()) for x in user_ids.split(",") if x.strip()
        ]

        # Fluxer bot settings
        self.fluxer_token: str = os.environ.get("FLUXER_BOT_TOKEN", "").strip()
        fluxer_guild_str = os.environ.get("FLUXER_GUILD_ID", "").strip()
        self.fluxer_guild_id: int = int(fluxer_guild_str) if fluxer_guild_str else 0
        fluxer_admin_ids = os.environ.get("FLUXER_ADMIN_USER_IDS", "")
        self.fluxer_admin_user_ids: list[int] = [
            int(x.strip()) for x in fluxer_admin_ids.split(",") if x.strip()
        ]
        self.fluxer_command_prefix: str = (
            os.environ.get("FLUXER_COMMAND_PREFIX", "!").strip() or "!"
        )
        self.fluxer_api_url: str | None = (
            os.environ.get("FLUXER_API_URL", "").strip() or None
        )
        self.fluxer_log_webhook_url: str = os.environ.get(
            "FLUXER_LOG_WEBHOOK_URL", ""
        ).strip()

        # Frontend links. Treat an empty env value (the .env.example
        # placeholder) as unset: Discord requires absolute http(s) URLs for
        # link buttons, so frontend_url must never be "".
        frontend_url = os.environ.get("FRONTEND_URL", "").strip().rstrip("/")
        self.frontend_url: str = frontend_url or "https://vnclub.figamin.net"
        self.blacklist_refresh_secret: str = os.environ.get("BLACKLIST_REFRESH_SECRET", "")


@lru_cache()
def get_bot_settings() -> BotSettings:
    return BotSettings()
