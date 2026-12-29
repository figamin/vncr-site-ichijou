"""Public events calendar and admin custom-event management for Fluxer."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import fluxer
from fluxer import Cog
from sqlalchemy import select

from app.db.database import async_session_maker
from app.db.models import Event
from app.services import events_service
from discord_bot.config import get_bot_settings
from discord_bot.fluxer_bot.embeds import (
    Colors,
    append_links_field,
    create_embed,
    create_error_embed,
    create_success_embed,
)
from discord_bot.fluxer_bot.permissions import require_admin

logger = logging.getLogger(__name__)

_EMOJI = {
    "vn_of_month": "✨",
    "vn_of_season": "🍃",
    "movie_night": "🎬",
    "roudoku": "📚",
    "vn_month_voting": "🗳️",
    "vn_season_voting": "🗳️",
    "custom": "📌",
    "anniversary": "🎉",
    "season_start": "🍂",
    "holiday": "🎏",
}
UPCOMING_LIMIT = 8


def _format_when(e: dict) -> str:
    start = datetime.fromisoformat(e["start_at"])
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if e["all_day"]:
        s_txt = start.strftime("%b %d, %Y")
        if e.get("end_at"):
            end = datetime.fromisoformat(e["end_at"])
            if end.date() != start.date():
                return f"**{s_txt} – {end.strftime('%b %d, %Y')}**"
        return f"**{s_txt}**"
    return f"**{start.strftime('%a, %b %d %Y · %H:%M UTC')}**"


def _parse_dt(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if len(text) == 10:
        try:
            return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    text = text.replace("Z", "+00:00").replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class FluxerEventsCog(Cog):
    """Public upcoming events and admin custom-event CRUD."""

    @Cog.command(name="events")
    async def events(self, ctx: fluxer.Message) -> None:
        async with async_session_maker() as db:
            items = (
                await events_service.get_upcoming_merged(db, datetime.now(timezone.utc))
            )[:UPCOMING_LIMIT]
        site = get_bot_settings().frontend_url.rstrip("/")
        if items:
            lines = []
            for e in items:
                emoji = _EMOJI.get(e["event_type"], "📌")
                link = f"{site}/events?date={e['start_at'][:10]}"
                lines.append(f"{emoji} {_format_when(e)} · [{e['title']}]({link})")
            desc = "\n".join(lines)
        else:
            desc = "No upcoming events right now."

        embed = create_embed(
            title="📅 Upcoming VN Club Events",
            description=desc,
            color=Colors.INFO,
            footer_text="VN Club",
        )
        append_links_field(embed, [("Open full calendar", f"{site}/events/")])
        await ctx.reply(embed=embed)

    @Cog.command(name="manage_events")
    async def manage_events(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split(None, 1) if args.strip() else ["list"]
        action = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if action in ("list", "all"):
            include_inactive = action == "all"
            async with async_session_maker() as db:
                stmt = select(Event).where(Event.event_type == "custom").order_by(Event.start_at.desc()).limit(25)
                if not include_inactive:
                    stmt = stmt.where(Event.is_active == True)  # noqa: E712
                rows = list((await db.execute(stmt)).scalars().all())
            if not rows:
                await ctx.reply(embed=create_embed("📅 Custom Events", "No custom events found.", color=Colors.INFO))
                return
            lines = [
                f"`#{r.id}` {'✅' if r.is_active else '⏸'} **{r.title}** · {r.start_at.strftime('%Y-%m-%d %H:%M UTC') if r.start_at else '?'}"
                for r in rows
            ]
            await ctx.reply(embed=create_embed("📅 Custom Events", "\n".join(lines), color=Colors.INFO))
            return

        if action == "create":
            # !manage_events create Title | YYYY-MM-DD [HH:MM] [| description]
            fields = [f.strip() for f in rest.split("|")]
            if len(fields) < 2:
                await ctx.reply(
                    embed=create_error_embed(
                        "Usage",
                        "`!manage_events create <title> | <YYYY-MM-DD [HH:MM]> [| <description>]`",
                    )
                )
                return
            start_at = _parse_dt(fields[1])
            if not start_at:
                await ctx.reply(embed=create_error_embed("Invalid date", f"Could not parse `{fields[1]}`."))
                return
            all_day = len(fields[1].strip()) == 10
            desc = fields[2] if len(fields) > 2 else None
            async with async_session_maker() as db:
                ev = await events_service.create_event(
                    db,
                    event_type="custom",
                    title=fields[0],
                    start_at=start_at,
                    description=desc,
                    all_day=all_day,
                    created_by=f"fluxer:{ctx.author.id}",
                )
                await events_service.invalidate_events_cache()
            await ctx.reply(embed=create_success_embed("Event Created", f"`#{ev.id}` **{ev.title}**"))
            return

        if action == "edit":
            # !manage_events edit <id> | <title> | <YYYY-MM-DD [HH:MM]> [| <description>]
            fields = [f.strip() for f in rest.split("|")]
            if len(fields) < 3 or not fields[0].isdigit():
                await ctx.reply(
                    embed=create_error_embed(
                        "Usage",
                        "`!manage_events edit <id> | <title> | <YYYY-MM-DD [HH:MM]> [| <description>]`",
                    )
                )
                return
            ev_id = int(fields[0])
            start_at = _parse_dt(fields[2])
            if not start_at:
                await ctx.reply(embed=create_error_embed("Invalid date", f"Could not parse `{fields[2]}`."))
                return
            all_day = len(fields[2].strip()) == 10
            desc = fields[3] if len(fields) > 3 else None
            async with async_session_maker() as db:
                ev = await db.get(Event, ev_id)
                if not ev:
                    await ctx.reply(embed=create_error_embed("Not Found", f"Event `#{ev_id}` not found."))
                    return
                ev.title = fields[1]
                ev.start_at = start_at
                ev.all_day = all_day
                if desc is not None:
                    ev.description = desc
                await db.commit()
                await events_service.invalidate_events_cache()
            await ctx.reply(embed=create_success_embed("Event Updated", f"`#{ev_id}` **{fields[1]}**"))
            return

        if action in ("toggle", "delete"):
            if not rest.isdigit():
                await ctx.reply(embed=create_error_embed("Usage", f"`!manage_events {action} <id>`"))
                return
            ev_id = int(rest)
            async with async_session_maker() as db:
                ev = await db.get(Event, ev_id)
                if not ev:
                    await ctx.reply(embed=create_error_embed("Not Found", f"Event `#{ev_id}` not found."))
                    return
                if action == "toggle":
                    ev.is_active = not bool(ev.is_active)
                    state = "active" if ev.is_active else "inactive"
                    await db.commit()
                    await events_service.invalidate_events_cache()
                    await ctx.reply(embed=create_success_embed("Event Toggled", f"`#{ev_id}` is now **{state}**."))
                else:
                    title = ev.title
                    await db.delete(ev)
                    await db.commit()
                    await events_service.invalidate_events_cache()
                    await ctx.reply(embed=create_success_embed("Event Deleted", f"Removed `#{ev_id}` **{title}**."))
            return

        await ctx.reply(
            embed=create_error_embed(
                "Unknown Subcommand",
                "Use `list`, `all`, `create`, `edit`, `toggle`, or `delete`.",
            )
        )


async def setup(bot: fluxer.Bot) -> None:
    await bot.add_cog(FluxerEventsCog(bot))
