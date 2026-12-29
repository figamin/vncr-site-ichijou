"""Permission and role-gate helpers for Fluxer commands."""

from __future__ import annotations

import logging
from typing import Any

from discord_bot.config import get_bot_settings
from discord_bot.fluxer_bot.embeds import create_error_embed

logger = logging.getLogger(__name__)


def is_fluxer_admin(user_id: int) -> bool:
    """Return True if the Fluxer user ID is in FLUXER_ADMIN_USER_IDS."""
    settings = get_bot_settings()
    return int(user_id) in settings.fluxer_admin_user_ids


async def require_admin(ctx: Any) -> bool:
    """Verify the message author is an authorized Fluxer admin; reply on failure."""
    author = getattr(ctx, "author", None)
    user_id = int(author.id) if author is not None else 0
    if is_fluxer_admin(user_id):
        return True
    await ctx.reply(
        embed=create_error_embed(
            "Unauthorized",
            "You do not have permission to run this command.",
        )
    )
    return False


async def check_fluxer_vote_role(
    bot: Any,
    ctx: Any,
    role_id: int | None,
    feature_name: str = "this event",
) -> str | None:
    """If voting is gated to a Fluxer role and the member lacks it, return a rejection string."""
    if not role_id:
        return None
    guild_id = getattr(ctx, "guild_id", None)
    if not guild_id and getattr(ctx, "channel", None) is not None:
        guild_id = getattr(ctx.channel, "guild_id", None)
    if not guild_id:
        return "You can only vote from within the server."

    author = getattr(ctx, "author", None)
    user_id = int(author.id) if author is not None else 0
    if not user_id:
        return "Could not identify your user account."

    http = getattr(bot, "_http", None)
    if http is None:
        return "Bot HTTP client is not ready yet."
    try:
        member_data = await http.get_guild_member(guild_id, user_id)
        roles = [int(r) for r in member_data.get("roles", [])]
    except Exception as e:
        logger.warning("Fluxer role check failed for user %s in guild %s: %s", user_id, guild_id, e)
        return f"Could not verify your roles for {feature_name}. Please try again."

    if int(role_id) in roles:
        return None
    return f"You need role `<@&{role_id}>` to take part in {feature_name}."
