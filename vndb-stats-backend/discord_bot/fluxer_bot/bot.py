"""Fluxer bot client for VN Club (Ichijou)."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import fluxer

from discord_bot.config import get_bot_settings

logger = logging.getLogger(__name__)

_USER_CACHE_TTL = 600.0

FLUXER_COGS = [
    "discord_bot.fluxer_bot.cogs.help",
    "discord_bot.fluxer_bot.cogs.daily_posts",
    "discord_bot.fluxer_bot.cogs.events",
    "discord_bot.fluxer_bot.cogs.movie_night",
    "discord_bot.fluxer_bot.cogs.roudoku",
    "discord_bot.fluxer_bot.cogs.admin",
]


@dataclass
class PendingPicker:
    """In-memory numbered-reply picker for multi-result nomination searches."""

    expires_at: float
    option_count: int
    callback: Callable[[fluxer.Message, int], Awaitable[None]]


class FluxerVNClubBot(fluxer.Bot):
    """Fluxer counterpart to VNClubBot with full feature parity."""

    def __init__(self, bridge: Any | None = None) -> None:
        settings = get_bot_settings()
        super().__init__(
            command_prefix=settings.fluxer_command_prefix,
            intents=fluxer.Intents.default(),
            api_url=settings.fluxer_api_url,
            retry_forever=True,
        )
        self.bridge = bridge
        self._ready_event = asyncio.Event()
        self._user_cache: dict[int, tuple[str, float]] = {}
        self._pending_pickers: dict[tuple[int, int], PendingPicker] = {}

    def register_picker(
        self,
        channel_id: int,
        user_id: int,
        option_count: int,
        callback: Callable[[fluxer.Message, int], Awaitable[None]],
        *,
        timeout: float = 120.0,
    ) -> None:
        """Register a numbered-reply picker scoped to (channel_id, user_id)."""
        self._pending_pickers[(int(channel_id), int(user_id))] = PendingPicker(
            expires_at=time.monotonic() + timeout,
            option_count=option_count,
            callback=callback,
        )

    async def _try_handle_picker(self, message: fluxer.Message) -> bool:
        key = (int(message.channel_id), int(message.author.id))
        picker = self._pending_pickers.get(key)
        if picker is None:
            return False
        if time.monotonic() > picker.expires_at:
            self._pending_pickers.pop(key, None)
            return False

        raw = (message.content or "").strip()
        if raw.lower() == "cancel":
            self._pending_pickers.pop(key, None)
            await message.reply("Selection cancelled.")
            return True

        if not raw.isdigit():
            return False

        choice = int(raw)
        if 1 <= choice <= picker.option_count:
            self._pending_pickers.pop(key, None)
            try:
                await picker.callback(message, choice - 1)
            except Exception as e:
                logger.exception("Error in Fluxer picker callback: %s", e)
                await message.reply(f"❌ Selection failed: {e}")
            return True

        return False

    async def _process_commands(self, message: fluxer.Message) -> None:
        """Dispatch prefix commands with strict word-boundary & case-insensitive matching.

        Overrides fluxer.py's default ``content.startswith(cmd)`` which could
        match prefixes of unrelated words (e.g. ``!movies`` matching ``!movie``).
        """
        if message.author.bot:
            return

        if await self._try_handle_picker(message):
            return

        command_prefix = await self._check_prefix(message)
        if not command_prefix:
            return

        content = message.content[len(command_prefix):]
        content_lower = content.lower()
        for cmd, handler in list(self._commands.items()):
            cmd_lower = cmd.lower()
            if content_lower.startswith(cmd_lower) and (
                len(content) == len(cmd) or content[len(cmd)].isspace()
            ):
                if handler:
                    args_str = content[len(cmd):].strip()
                    try:
                        await self._invoke_command(handler, message, args_str)
                    except TypeError as e:
                        if "missing" in str(e) and "required" in str(e):
                            await message.reply(f"❌ Error: {e}")
                        else:
                            raise
                    except Exception:
                        logger.exception("Error in Fluxer command '%s'", cmd)
                    break

    async def wait_until_ready(self) -> None:
        await self._ready_event.wait()

    def get_cog(self, name: str) -> Any | None:
        return self._cogs.get(name)

    async def resolve_channel(self, channel_id: int) -> fluxer.Channel | None:
        if not channel_id:
            return None
        cached = self._channels.get(int(channel_id))
        if cached is not None:
            return cached
        try:
            return await self.fetch_channel(str(channel_id))
        except Exception as e:
            logger.warning("Fluxer: could not resolve channel %s: %s", channel_id, e)
            return None

    async def resolve_user_name(self, user_id: int) -> str:
        uid = int(user_id)
        now = time.monotonic()
        cached = self._user_cache.get(uid)
        if cached and cached[1] > now:
            return cached[0]
        try:
            user = await self.fetch_user(str(uid))
            name = user.global_name or user.username or "unknown-user"
            self._user_cache[uid] = (name, now + _USER_CACHE_TTL)
            return name
        except Exception as e:
            logger.debug("Fluxer: user lookup failed for %s: %s", uid, e)
            return "fluxer-user"

    async def setup_hook(self) -> None:
        @self.event
        async def on_ready() -> None:
            self._ready_event.set()
            if self.user:
                logger.info("Fluxer bot ready: %s (ID: %s)", self.user.username, self.user.id)
            else:
                logger.info("Fluxer bot ready")

        import importlib

        for ext in FLUXER_COGS:
            try:
                module = importlib.import_module(ext)
                await module.setup(self)
                logger.info("Loaded Fluxer cog: %s", ext)
            except Exception as e:
                logger.error("Failed to load Fluxer cog %s: %s", ext, e, exc_info=True)
