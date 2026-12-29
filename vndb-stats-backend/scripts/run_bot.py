"""Entry point for the VN Club bot (Discord and/or Fluxer)."""

import asyncio
import logging
import logging.handlers
import os
import sys
from pathlib import Path

# Ensure the project root is on the path
sys.path.insert(0, str(Path(__file__).parent.parent))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)

# Mirror the bot's logs to a flat rotating file so the muramasa web console can read
# them the same way it reads hikaru's log. Stdout/webhook logging is unaffected. The
# " - " separated format is what that console's shared log reader parses.
_LOG_FILE = os.environ.get("ICHIJOU_LOG_FILE", "/app/logs/ichijou_bot.log")
try:
    os.makedirs(os.path.dirname(_LOG_FILE), exist_ok=True)
    _file_handler = logging.handlers.RotatingFileHandler(
        _LOG_FILE, maxBytes=5_000_000, backupCount=3, encoding="utf-8"
    )
    _file_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    logging.getLogger().addHandler(_file_handler)
except OSError as _e:
    logging.getLogger(__name__).warning("Could not open log file %s: %s", _LOG_FILE, _e)

# Suppress noisy loggers
logging.getLogger("sqlalchemy").setLevel(logging.WARNING)
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
logging.getLogger("discord").setLevel(logging.INFO)
logging.getLogger("discord.gateway").setLevel(logging.WARNING)
logging.getLogger("fluxer").setLevel(logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


async def main():
    from app.config import get_settings
    from app.db.database import init_db
    from app.logging import DiscordWebhookLogHandler
    from discord_bot.config import get_bot_settings
    from discord_bot.platform_bridge import PlatformBridge

    settings = get_bot_settings()

    if not settings.token and not settings.fluxer_token:
        logger.error("Neither DISCORD_BOT_TOKEN nor FLUXER_BOT_TOKEN is set. Cannot start bot.")
        sys.exit(1)

    await init_db()
    logger.info("Database initialized")

    log_handlers: list[DiscordWebhookLogHandler] = []
    app_settings = get_settings()
    for label, url in (
        ("Discord", app_settings.discord_log_webhook_url),
        ("Fluxer", settings.fluxer_log_webhook_url),
    ):
        if url:
            handler = DiscordWebhookLogHandler(webhook_url=url, flush_interval=5.0)
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
            )
            handler.start()
            logging.getLogger().addHandler(handler)
            log_handlers.append(handler)
            logger.info("%s webhook logging enabled for bot", label)

    bridge = PlatformBridge()
    discord_bot = None
    fluxer_bot = None
    tasks: list[asyncio.Task] = []

    if settings.token:
        from discord_bot.bot import VNClubBot

        discord_bot = VNClubBot(bridge=bridge)
        bridge.discord_bot = discord_bot
        tasks.append(asyncio.create_task(discord_bot.start(settings.token), name="discord-bot"))
        logger.info("Starting Discord bot")

    if settings.fluxer_token:
        from discord_bot.fluxer_bot.bot import FluxerVNClubBot

        fluxer_bot = FluxerVNClubBot(bridge=bridge)
        bridge.fluxer_bot = fluxer_bot
        tasks.append(asyncio.create_task(fluxer_bot.start(settings.fluxer_token), name="fluxer-bot"))
        logger.info("Starting Fluxer bot (prefix=%r)", settings.fluxer_command_prefix)

    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        if discord_bot is not None:
            try:
                await discord_bot.close()
            except Exception:
                pass
        if fluxer_bot is not None:
            try:
                await fluxer_bot.close()
            except Exception:
                pass
        for handler in log_handlers:
            handler.stop()


if __name__ == "__main__":
    asyncio.run(main())
