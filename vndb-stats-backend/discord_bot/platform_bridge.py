"""In-process bridge connecting VNClubBot (Discord) and FluxerVNClubBot (Fluxer).

When both bots run in the same process, this keeps shared features (Movie Night
and Weekly Roudoku vote boards, winner announcements, showtime pings, and
cross-platform user tag resolution) synchronized in real time. Either side may
be ``None`` when running single-platform mode.
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

_USER_TAG_TTL = 600.0  # seconds


class PlatformBridge:
    """Coordinates real-time sync between Discord and Fluxer bot instances."""

    def __init__(
        self,
        discord_bot: Any | None = None,
        fluxer_bot: Any | None = None,
    ) -> None:
        self.discord_bot = discord_bot
        self.fluxer_bot = fluxer_bot
        self._tag_cache: dict[tuple[str, int], tuple[str, float]] = {}

    def is_primary_scheduler(self, platform: str) -> bool:
        """Return True for the single bot that should execute shared state transitions.

        Discord is primary whenever configured; otherwise Fluxer takes over so
        Fluxer-only deployments still run auto-pick, rollover, and showtime pings.
        """
        if self.discord_bot is not None:
            return platform == "discord"
        return platform == "fluxer" and self.fluxer_bot is not None

    async def resolve_user_tag(self, user_id: int, platform: str = "discord") -> str:
        """Resolve a platform-scoped user_id to a plain username (no ping)."""
        norm_platform = (platform or "discord").lower()
        key = (norm_platform, int(user_id))
        now = time.monotonic()
        cached = self._tag_cache.get(key)
        if cached and cached[1] > now:
            return cached[0]

        name: str | None = None
        if norm_platform == "fluxer" and self.fluxer_bot is not None:
            try:
                name = await self.fluxer_bot.resolve_user_name(int(user_id))
            except Exception as e:
                logger.debug("Bridge: Fluxer user lookup failed for %s: %s", user_id, e)
        elif norm_platform == "discord" and self.discord_bot is not None:
            user = self.discord_bot.get_user(int(user_id))
            if user is not None:
                name = user.name
            else:
                try:
                    user = await self.discord_bot.fetch_user(int(user_id))
                    name = user.name
                except Exception as e:
                    logger.debug("Bridge: Discord user lookup failed for %s: %s", user_id, e)

        if name:
            self._tag_cache[key] = (name, now + _USER_TAG_TTL)
            return name
        return f"{norm_platform}-user" if norm_platform != "discord" else "unknown-user"

    # ── Standing vote board refreshes ───────────────────────────────

    async def refresh_movie_vote_boards(self, cycle_id: int) -> None:
        if self.discord_bot is not None:
            try:
                from discord_bot.views.movie_vote import refresh_public_vote_message

                await refresh_public_vote_message(self.discord_bot, cycle_id, sync_other=False)
            except Exception as e:
                logger.warning("Bridge: failed to refresh Discord movie board: %s", e)

        if self.fluxer_bot is not None:
            try:
                cog = self.fluxer_bot.get_cog("FluxerMovieNightCog")
                if cog is not None:
                    await cog.refresh_vote_board(cycle_id)
            except Exception as e:
                logger.warning("Bridge: failed to refresh Fluxer movie board: %s", e)

    async def refresh_roudoku_vote_boards(self, cycle_id: int) -> None:
        if self.discord_bot is not None:
            try:
                from discord_bot.views.roudoku_vote import refresh_public_vote_message

                await refresh_public_vote_message(self.discord_bot, cycle_id, sync_other=False)
            except Exception as e:
                logger.warning("Bridge: failed to refresh Discord roudoku board: %s", e)

        if self.fluxer_bot is not None:
            try:
                cog = self.fluxer_bot.get_cog("FluxerRoudokuCog")
                if cog is not None:
                    await cog.refresh_vote_board(cycle_id)
            except Exception as e:
                logger.warning("Bridge: failed to refresh Fluxer roudoku board: %s", e)

    # ── Broadcasts (winner / showtime / new round board) ───────────

    async def broadcast_movie_winner(
        self,
        cycle_id: int,
        winner_info: Any,
        *,
        is_showtime_ping: bool = False,
        exclude: str | None = None,
    ) -> None:
        if exclude != "discord" and self.discord_bot is not None:
            try:
                cog = self.discord_bot.get_cog("MovieNightCog")
                if cog is not None:
                    if is_showtime_ping:
                        await cog._send_showtime_ping(cycle_id)
                    else:
                        await cog.announce_winner(winner_info)
            except Exception as e:
                logger.warning("Bridge: Discord movie winner broadcast failed: %s", e)

        if exclude != "fluxer" and self.fluxer_bot is not None:
            try:
                cog = self.fluxer_bot.get_cog("FluxerMovieNightCog")
                if cog is not None:
                    if is_showtime_ping:
                        await cog.send_showtime_ping(cycle_id)
                    else:
                        await cog.announce_winner(winner_info)
            except Exception as e:
                logger.warning("Bridge: Fluxer movie winner broadcast failed: %s", e)

    async def broadcast_roudoku_winner(
        self,
        cycle_id: int,
        pick_info: Any,
        *,
        is_showtime_ping: bool = False,
        exclude: str | None = None,
    ) -> None:
        if exclude != "discord" and self.discord_bot is not None:
            try:
                cog = self.discord_bot.get_cog("RoudokuCog")
                if cog is not None:
                    if is_showtime_ping:
                        await cog._send_session_ping(cycle_id)
                    else:
                        await cog.announce_winner(pick_info)
            except Exception as e:
                logger.warning("Bridge: Discord roudoku winner broadcast failed: %s", e)

        if exclude != "fluxer" and self.fluxer_bot is not None:
            try:
                cog = self.fluxer_bot.get_cog("FluxerRoudokuCog")
                if cog is not None:
                    if is_showtime_ping:
                        await cog.send_session_ping(cycle_id)
                    else:
                        await cog.announce_winner(pick_info)
            except Exception as e:
                logger.warning("Bridge: Fluxer roudoku winner broadcast failed: %s", e)

    async def broadcast_movie_new_board(
        self,
        cycle_id: int,
        *,
        ping: bool = False,
        exclude: str | None = None,
    ) -> None:
        if exclude != "discord" and self.discord_bot is not None:
            try:
                cog = self.discord_bot.get_cog("MovieNightCog")
                if cog is not None and getattr(cog, "_channel_id", 0):
                    await cog.post_vote_board(cog._channel_id, ping=ping)
            except Exception as e:
                logger.warning("Bridge: Discord movie new board broadcast failed: %s", e)

        if exclude != "fluxer" and self.fluxer_bot is not None:
            try:
                cog = self.fluxer_bot.get_cog("FluxerMovieNightCog")
                if cog is not None and getattr(cog, "_channel_id", 0):
                    await cog.post_vote_board(cog._channel_id, ping=ping)
            except Exception as e:
                logger.warning("Bridge: Fluxer movie new board broadcast failed: %s", e)

    async def broadcast_roudoku_new_board(
        self,
        cycle_id: int,
        *,
        ping: bool = False,
        exclude: str | None = None,
    ) -> None:
        if exclude != "discord" and self.discord_bot is not None:
            try:
                cog = self.discord_bot.get_cog("RoudokuCog")
                if cog is not None and getattr(cog, "_channel_id", 0):
                    await cog.post_vote_board(cog._channel_id, ping=ping)
            except Exception as e:
                logger.warning("Bridge: Discord roudoku new board broadcast failed: %s", e)

        if exclude != "fluxer" and self.fluxer_bot is not None:
            try:
                cog = self.fluxer_bot.get_cog("FluxerRoudokuCog")
                if cog is not None and getattr(cog, "_channel_id", 0):
                    await cog.post_vote_board(cog._channel_id, ping=ping)
            except Exception as e:
                logger.warning("Bridge: Fluxer roudoku new board broadcast failed: %s", e)

    # ── Daily posts / backups ──────────────────────────────────────

    async def post_daily_to_all(self, kind: str, force: bool = False) -> list[str]:
        """Trigger a daily post or backup on every connected platform."""
        results: list[str] = []
        if self.discord_bot is not None:
            cog = self.discord_bot.get_cog("DailyPostsCog")
            if cog is not None:
                try:
                    if kind == "votd":
                        res = await cog._check_and_post_votd(force=force)
                    elif kind == "wotd":
                        res = await cog._check_and_post_wotd(force=force)
                    elif kind == "news":
                        res = await cog._check_and_post_news(force=force)
                    elif kind == "backup":
                        res = await cog._run_backup(force=force)
                    else:
                        res = f"Unknown kind: {kind}"
                    results.append(f"[Discord] {res}")
                except Exception as e:
                    results.append(f"[Discord] Failed: {e}")

        if self.fluxer_bot is not None:
            cog = self.fluxer_bot.get_cog("FluxerDailyPostsCog")
            if cog is not None:
                try:
                    if kind == "votd":
                        res = await cog._check_and_post_votd(force=force)
                    elif kind == "wotd":
                        res = await cog._check_and_post_wotd(force=force)
                    elif kind == "news":
                        res = await cog._check_and_post_news(force=force)
                    elif kind == "backup":
                        res = await cog._run_backup(force=force)
                    else:
                        res = f"Unknown kind: {kind}"
                    results.append(f"[Fluxer] {res}")
                except Exception as e:
                    results.append(f"[Fluxer] Failed: {e}")

        return results
