"""Movie Night cog for Fluxer (shared pool & votes with Discord, reaction voting)."""

from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import fluxer
from fluxer import Cog
from sqlalchemy import select

from app.db.database import async_session_maker
from app.db.models import BotConfig, MovieNightCycle, MovieNomination
from app.services import movie_night_service as mn
from app.services import tmdb_client as tmdb
from app.services.movie_banner import render_winner_banner
from discord_bot.config import get_bot_settings
from discord_bot.fluxer_bot.embeds import (
    Colors,
    append_links_field,
    create_embed,
    create_error_embed,
    create_success_embed,
)
from discord_bot.fluxer_bot.permissions import check_fluxer_vote_role, require_admin
from discord_bot.fluxer_bot.scheduler import IntervalLoop

logger = logging.getLogger(__name__)

CONFIG_CHANNEL = "fluxer_movie_night_channel_id"
CONFIG_VOTE_ROLE = mn.CONFIG_FLUXER_VOTE_ROLE
CONFIG_NOTIFY_ROLE = "fluxer_movie_night_notify_role_id"
CONFIG_SHOW_WEEKDAY = "movie_night_show_weekday"
CONFIG_SHOW_TIME = "movie_night_show_time"
CONFIG_TIMEZONE = "movie_night_timezone"
CONFIG_NOTIFIED_FOR = "movie_night_notified_showtime"
DEFAULT_TIMEZONE = "America/New_York"
DEFAULT_SHOW_TIME = "12:00"
TMDB_MOVIE_URL = "https://www.themoviedb.org/movie/{tmdb_id}?language=ja-JP"
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXY"
_REGIONAL_EMOJI = [chr(0x1F1E6 + i) for i in range(20)]  # 🇦..🇹 (Fluxer/Discord max 20 reactions/msg)
_EMOJI_TO_INDEX = {emoji: i for i, emoji in enumerate(_REGIONAL_EMOJI)}


def _voting_closed_reason(cycle: MovieNightCycle | None) -> str | None:
    if cycle is None:
        return "Movie Night isn't running right now."
    if cycle.phase == "paused":
        return "Movie Night voting is paused right now."
    if cycle.winner_nomination_id is not None:
        return "This round's pick is locked in - voting reopens with the next round."
    return None


def _parse_dt_utc(raw: str) -> datetime | None:
    text = raw.strip().replace("Z", "+00:00").replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class FluxerMovieNightCog(Cog):
    """Shared Movie Night pool & voting on Fluxer."""

    def __init__(self, bot: fluxer.Bot) -> None:
        super().__init__(bot)
        self._board_lock = asyncio.Lock()
        self._channel_id = 0
        self._vote_role_id: int | None = None
        self._notify_role_id: int | None = None
        self._show_weekday: int | None = None
        self._show_time = DEFAULT_SHOW_TIME
        self._timezone = DEFAULT_TIMEZONE
        self._notified_showtime = ""

        self._scheduler_loop = IntervalLoop(
            self._tick,
            seconds=600,
            name="movie-night",
            wait_for_ready=self.bot.wait_until_ready,
        )

    async def cog_load(self) -> None:
        await self._load_config()
        self._scheduler_loop.start()

    async def cog_unload(self) -> None:
        self._scheduler_loop.cancel()

    async def _load_config(self) -> None:
        keys = [
            CONFIG_CHANNEL,
            CONFIG_VOTE_ROLE,
            CONFIG_NOTIFY_ROLE,
            CONFIG_SHOW_WEEKDAY,
            CONFIG_SHOW_TIME,
            CONFIG_TIMEZONE,
            CONFIG_NOTIFIED_FOR,
        ]
        try:
            async with async_session_maker() as db:
                rows = (await db.execute(select(BotConfig).where(BotConfig.key.in_(keys)))).scalars().all()
                cfg = {r.key: r.value for r in rows}
        except Exception as e:
            logger.warning("Fluxer Movie Night: failed to load config: %s", e)
            return

        self._channel_id = int(cfg[CONFIG_CHANNEL]) if cfg.get(CONFIG_CHANNEL) else 0
        self._vote_role_id = int(cfg[CONFIG_VOTE_ROLE]) if cfg.get(CONFIG_VOTE_ROLE) else None
        self._notify_role_id = int(cfg[CONFIG_NOTIFY_ROLE]) if cfg.get(CONFIG_NOTIFY_ROLE) else None
        wd = cfg.get(CONFIG_SHOW_WEEKDAY)
        self._show_weekday = int(wd) if wd not in (None, "") else None
        self._show_time = cfg.get(CONFIG_SHOW_TIME) or DEFAULT_SHOW_TIME
        self._timezone = cfg.get(CONFIG_TIMEZONE) or DEFAULT_TIMEZONE
        self._notified_showtime = cfg.get(CONFIG_NOTIFIED_FOR) or ""

    async def _save_config(self, key: str, value: str) -> None:
        async with async_session_maker() as db:
            row = await db.get(BotConfig, key)
            if row:
                row.value = value
                row.updated_at = datetime.now(timezone.utc)
            else:
                db.add(BotConfig(key=key, value=value))
            await db.commit()
        await self._load_config()

    def _fmt_time(self, dt: datetime | None) -> str:
        if dt is None:
            return ""
        try:
            tz = ZoneInfo(self._timezone)
            return dt.astimezone(tz).strftime(f"%a, %b %d %Y · %H:%M {self._timezone}")
        except (ZoneInfoNotFoundError, ValueError):
            return dt.astimezone(timezone.utc).strftime("%a, %b %d %Y · %H:%M UTC")

    async def _resolve_tag(self, user_id: int, platform: str = "discord") -> str:
        bridge = getattr(self.bot, "bridge", None)
        if bridge is not None:
            return await bridge.resolve_user_tag(user_id, platform)
        if platform == "fluxer":
            return await self.bot.resolve_user_name(user_id)
        return "discord-user"

    async def _sync_all_boards(self, cycle_id: int) -> None:
        bridge = getattr(self.bot, "bridge", None)
        if bridge is not None:
            await bridge.refresh_movie_vote_boards(cycle_id)
        else:
            await self.refresh_vote_board(cycle_id)

    async def build_vote_embed(
        self,
        cycle: MovieNightCycle,
        standings: list[tuple[MovieNomination, int]],
    ) -> fluxer.Embed:
        noms_by_creation = sorted((n for n, _ in standings), key=lambda n: n.id)
        letter_of = {n.id: _LETTERS[i] for i, n in enumerate(noms_by_creation) if i < len(_LETTERS)}
        tags: dict[tuple[str, int], str] = {}
        for n in noms_by_creation:
            n_plat = getattr(n, "nominated_by_platform", "discord") or "discord"
            if n.nominated_by and (n_plat, n.nominated_by) not in tags:
                tags[(n_plat, n.nominated_by)] = await self._resolve_tag(n.nominated_by, n_plat)

        p = get_bot_settings().fluxer_command_prefix
        lines: list[str] = []
        if cycle.phase == "paused":
            lines += ["⏸ **Voting is paused.**", ""]
        if cycle.scheduled_for:
            lines.append(f"**Showtime:** {self._fmt_time(cycle.scheduled_for)}")
        if cycle.closes_at and cycle.phase != "paused" and cycle.winner_nomination_id is None:
            lines.append(f"**Voting closes:** {self._fmt_time(cycle.closes_at)}")

        pick_id = cycle.winner_nomination_id
        pick_nom = next((n for n in noms_by_creation if n.id == pick_id), None)
        if pick_nom:
            lines.append(f"🏆 **This week's pick:** {pick_nom.title}")
        if lines and lines[-1] != "":
            lines.append("")

        choices: list[str] = []
        for i, n in enumerate(noms_by_creation):
            letter = _LETTERS[i] if i < len(_LETTERS) else "?"
            year = f" ({n.release_year})" if n.release_year else ""
            url = TMDB_MOVIE_URL.format(tmdb_id=n.tmdb_id)
            n_plat = getattr(n, "nominated_by_platform", "discord") or "discord"
            tag = tags.get((n_plat, n.nominated_by), "unknown-user")
            crown = " 👑" if n.id == pick_id else ""
            choices.append(f"`{letter}` · [{n.title}{year}]({url}) · @{tag}{crown}")

        total_votes = sum(c for _, c in standings)
        standings_lines: list[str] = []
        zero: list[str] = []
        prev_count, rank = None, 0
        for idx, (n, c) in enumerate(standings):
            letter = letter_of.get(n.id, "?")
            if c <= 0:
                zero.append(letter)
                continue
            if c != prev_count:
                rank = idx + 1
                prev_count = c
            pct = (c / total_votes * 100) if total_votes else 0
            standings_lines.append(f"`{rank:>2}.` `{letter}` · {n.title[:40]} · **{pct:.1f}%** ({c})")

        lines.append("📋 **Choices**")
        lines += choices or [f"No films yet - add one with **{p}movie_nominate <title>**."]
        lines += ["", f"📊 **Standings** · {total_votes} vote{'s' if total_votes != 1 else ''}"]
        lines += standings_lines or ["_No votes yet._"]
        if zero:
            lines.append(f"_No votes: {', '.join(zero)}_")
        if cycle.winner_nomination_id is not None and cycle.phase != "paused":
            lines += ["", "🔒 Voting is closed - this round's pick is locked in."]
        else:
            lines += [
                "",
                f"React with a letter (`🇦`–`🇹`) or use **{p}movie_vote <letter>** to vote. "
                f"Use **{p}movie_vote participants** to see voters or **{p}movie_vote remove** to clear yours.",
            ]

        return create_embed(
            title="🎬 Movie Night: Vote",
            description="\n".join(lines)[:4000],
            color=Colors.MOVIE,
        )

    async def _sync_reactions(self, channel_id: int, message_id: int, count: int) -> None:
        for emoji in _REGIONAL_EMOJI[: min(count, len(_REGIONAL_EMOJI))]:
            try:
                await self.bot.add_reaction(channel_id, message_id, emoji)
            except Exception:
                pass

    async def post_vote_board(self, channel_id: int | None = None, *, ping: bool = False) -> tuple[bool, str]:
        target = channel_id or self._channel_id
        if not target:
            return False, "No Fluxer Movie Night channel configured."
        channel = await self.bot.resolve_channel(target)
        if channel is None:
            return False, f"Could not access Fluxer channel `{target}`."
        async with self._board_lock:
            async with async_session_maker() as db:
                cycle = await mn.ensure_active_cycle(db)
                standings = await mn.tally(db, cycle.id)
            embed = await self.build_vote_embed(cycle, standings)
            content = f"<@&{self._notify_role_id}> 🎬 Movie Night voting is open!" if (ping and self._notify_role_id) else None
            msg = await channel.send(content=content, embed=embed)
            async with async_session_maker() as db:
                await mn.set_vote_message(db, cycle.id, msg.id, platform="fluxer", channel_id=target)
            await self._sync_reactions(target, msg.id, len(standings))
        return True, f"Posted Fluxer vote board in <#{target}>."

    async def refresh_vote_board(self, cycle_id: int) -> None:
        async with async_session_maker() as db:
            cycle = await mn.get_cycle(db, cycle_id)
            if not cycle or not cycle.fluxer_message_id or not cycle.fluxer_channel_id:
                return
            standings = await mn.tally(db, cycle_id)
        try:
            msg = await self.bot.fetch_message(str(cycle.fluxer_channel_id), str(cycle.fluxer_message_id))
            embed = await self.build_vote_embed(cycle, standings)
            await msg.edit(embed=embed)
            await self._sync_reactions(cycle.fluxer_channel_id, cycle.fluxer_message_id, len(standings))
        except Exception as e:
            logger.warning("Fluxer Movie Night: failed to refresh board %s: %s", cycle.fluxer_message_id, e)

    async def announce_winner(self, winner: mn.WinnerInfo) -> None:
        async with async_session_maker() as db:
            cycle = await mn.get_active_cycle(db)
        target = self._channel_id or (cycle.fluxer_channel_id if cycle else 0)
        if not target:
            return
        channel = await self.bot.resolve_channel(target)
        if channel is None:
            return
        year = f" ({winner.release_year})" if winner.release_year else ""
        plural = "s" if winner.votes != 1 else ""
        embed = create_embed(
            title="🏆 Movie Night Pick",
            description=f"**{winner.title}{year}** is this week's movie ({winner.votes} vote{plural})!",
            color=Colors.MOVIE,
        )
        if winner.showtime:
            embed.add_field(name="Showtime", value=self._fmt_time(winner.showtime), inline=False)
        append_links_field(embed, [("View on TMDB", TMDB_MOVIE_URL.format(tmdb_id=winner.tmdb_id))])
        banner = await render_winner_banner(
            poster_url=winner.poster_url,
            title=f"{winner.title}{year}",
            subtitle=self._fmt_time(winner.showtime),
            meta=f"{winner.votes} vote{plural}",
        )
        try:
            if banner:
                embed.set_image(url="attachment://movie_night.png")
                await channel.send(embed=embed, file=fluxer.File(io.BytesIO(banner), filename="movie_night.png"))
            else:
                if winner.poster_url:
                    embed.set_image(url=winner.poster_url)
                await channel.send(embed=embed)
        except Exception as e:
            logger.warning("Fluxer Movie Night: winner announcement failed: %s", e)

    async def send_showtime_ping(self, cycle_id: int | None = None) -> None:
        async with async_session_maker() as db:
            cycle = await mn.get_cycle(db, cycle_id) if cycle_id else await mn.get_active_cycle(db)
            if not cycle or not cycle.winner_nomination_id:
                return
            nom = await mn.get_nomination(db, cycle.winner_nomination_id)
        if not nom:
            return
        target = self._channel_id or cycle.fluxer_channel_id or 0
        channel = await self.bot.resolve_channel(target)
        if channel is None:
            return
        year = f" ({nom.release_year})" if nom.release_year else ""
        embed = create_embed(
            title="🎬 Movie Night Starting Now!",
            description=f"**{nom.title}{year}**",
            color=Colors.MOVIE,
            thumbnail_url=nom.poster_url,
        )
        if cycle.scheduled_for:
            embed.add_field(name="Showtime", value=self._fmt_time(cycle.scheduled_for), inline=False)
        append_links_field(embed, [("View on TMDB", TMDB_MOVIE_URL.format(tmdb_id=nom.tmdb_id))])
        mention = f"<@&{self._notify_role_id}> " if self._notify_role_id else ""
        await channel.send(content=f"{mention}🎬 **Movie Night** starts now!", embed=embed)

    async def _tick(self) -> None:
        """Standalone fallback scheduler (active only when Fluxer is the primary bot)."""
        bridge = getattr(self.bot, "bridge", None)
        if bridge is not None and not bridge.is_primary_scheduler("fluxer"):
            return
        now = datetime.now(timezone.utc)
        async with async_session_maker() as db:
            cycle = await mn.get_active_cycle(db)
        if not cycle or cycle.phase == "paused":
            return
        if cycle.winner_nomination_id is None and cycle.closes_at and now >= cycle.closes_at:
            async with async_session_maker() as db:
                winner, updated = await mn.pick_winner(db, cycle.id)
            if winner is not None:
                await self._sync_all_boards(updated.id)
                await self.announce_winner(winner)
                if bridge is not None:
                    await bridge.broadcast_movie_winner(updated.id, winner, exclude="fluxer")

    # ── Reaction voting listener ─────────────────────────────────

    @Cog.listener("on_raw_reaction_add")
    async def on_raw_reaction_add(self, payload: Any) -> None:
        if self.bot.user and int(payload.user_id) == int(self.bot.user.id):
            return
        emoji_str = str(payload.emoji)
        idx = _EMOJI_TO_INDEX.get(emoji_str)
        if idx is None:
            return
        async with async_session_maker() as db:
            cycle = await mn.get_active_cycle(db)
            if not cycle or cycle.fluxer_message_id != int(payload.message_id):
                return
            if _voting_closed_reason(cycle):
                return
            noms = sorted(await mn.list_nominations(db, cycle.id), key=lambda n: n.id)
            if idx >= len(noms):
                return
            role_id = await mn.get_vote_role_id(db, platform="fluxer")

        if role_id:
            try:
                guild_id = payload.guild_id
                if guild_id:
                    member_data = await self.bot._http.get_guild_member(guild_id, payload.user_id)
                    roles = [int(r) for r in member_data.get("roles", [])]
                    if role_id not in roles:
                        return
            except Exception:
                return

        nom = noms[idx]
        async with async_session_maker() as db:
            await mn.cast_vote(db, cycle.id, int(payload.user_id), nom.id, platform="fluxer")
        try:
            await self.bot.remove_reaction(payload.channel_id, payload.message_id, emoji_str, payload.user_id)
        except Exception:
            pass
        await self._sync_all_boards(cycle.id)

    # ── Member commands ──────────────────────────────────────────

    @Cog.command(name="movie")
    async def movie(self, ctx: fluxer.Message, *, args: str = "") -> None:
        banner = args.strip().lower() != "plain"
        now = datetime.now(timezone.utc)
        async with async_session_maker() as db:
            cycle = await mn.get_active_cycle(db)
            ev = await mn.get_pick_event(db, now)
        if ev and ev.start_at and ev.start_at < now and not (cycle and cycle.winner_nomination_id):
            ev = None
        p = get_bot_settings().fluxer_command_prefix
        if not ev:
            if cycle and cycle.phase == "paused":
                await ctx.reply("Movie Night is paused right now.")
                return
            msg = f"The next movie hasn't been picked yet - voting is open, cast yours with **{p}movie_vote**."
            if cycle and cycle.scheduled_for and cycle.scheduled_for > now:
                msg += f"\nNext showtime: {self._fmt_time(cycle.scheduled_for)}"
            await ctx.reply(msg)
            return

        extra = ev.extra_data or {}
        name = (extra.get("title_jp") or ev.title or "").replace("Movie Night: ", "", 1)
        embed = create_embed(title="🎬 Next Movie Night", description=f"**{name}**", color=Colors.MOVIE)
        if ev.start_at:
            embed.add_field(name="Showtime", value=self._fmt_time(ev.start_at), inline=False)
        if cycle and cycle.phase == "voting" and not cycle.winner_nomination_id:
            embed.add_field(name="Heads up", value=f"Voting is open - cast yours with **{p}movie_vote**", inline=False)
        if ev.url:
            append_links_field(embed, [("View on TMDB", ev.url)])
        if banner:
            png = await render_winner_banner(
                poster_url=ev.image_url,
                title=name,
                subtitle=self._fmt_time(ev.start_at),
                eyebrow="NEXT MOVIE NIGHT",
            )
            if png:
                embed.set_image(url="attachment://movie.png")
                await ctx.reply(embed=embed, file=fluxer.File(io.BytesIO(png), filename="movie.png"))
                return
        if ev.image_url:
            embed.set_image(url=ev.image_url)
        await ctx.reply(embed=embed)

    @Cog.command(name="movie_nominate")
    async def movie_nominate(self, ctx: fluxer.Message, *, query: str = "") -> None:
        if not query.strip():
            p = get_bot_settings().fluxer_command_prefix
            await ctx.reply(f"Usage: `{p}movie_nominate <film title>`")
            return
        async with async_session_maker() as db:
            role_id = await mn.get_vote_role_id(db, platform="fluxer")
            cycle = await mn.ensure_active_cycle(db)
        gate = await check_fluxer_vote_role(self.bot, ctx, role_id, "Movie Night")
        if gate:
            await ctx.reply(gate)
            return
        reason = _voting_closed_reason(cycle)
        if reason:
            await ctx.reply(reason)
            return
        if not tmdb.is_configured():
            await ctx.reply("Film search isn't set up yet. An admin needs to add a TMDB API key.")
            return
        try:
            results = await tmdb.search_movies(query.strip(), limit=10)
        except tmdb.TMDBError:
            results = []
        if not results:
            await ctx.reply(f"No films found for **{query.strip()}**.")
            return

        if len(results) == 1:
            await self._finalize_nomination(ctx, cycle.id, results[0])
            return

        lines = []
        for i, film in enumerate(results, start=1):
            year = f" ({film['release_year']})" if film.get("release_year") else ""
            lines.append(f"`{i}.` **{film['title']}{year}**")
        lines.append("\nReply with the number (`1`–`{}`) within 2 minutes, or `cancel`.".format(len(results)))
        await ctx.reply(embed=create_embed("🎬 Select a film to nominate", "\n".join(lines), color=Colors.MOVIE))

        async def _pick(msg: fluxer.Message, idx: int) -> None:
            await self._finalize_nomination(msg, cycle.id, results[idx])

        self.bot.register_picker(ctx.channel_id, ctx.author.id, len(results), _pick)

    async def _finalize_nomination(self, ctx: fluxer.Message, cycle_id: int, film: dict) -> None:
        async with async_session_maker() as db:
            cycle = await mn.get_cycle(db, cycle_id)
            reason = _voting_closed_reason(cycle)
            if reason:
                await ctx.reply(reason)
                return
            _nom, status = await mn.add_nomination(db, cycle_id, film, int(ctx.author.id), platform="fluxer")
        p = get_bot_settings().fluxer_command_prefix
        if status == "cap":
            await ctx.reply(f"The pool is full (25). Vote for one with **{p}movie_vote**.")
            return
        if status == "duplicate":
            await ctx.reply(f"**{film['title']}** is already in the pool.")
            return
        if status == "same":
            await ctx.reply(f"You've already nominated **{film['title']}**.")
            return
        await ctx.reply(f"✅ Added **{film['title']}**!")
        await self._sync_all_boards(cycle_id)

    @Cog.command(name="movie_vote")
    async def movie_vote(self, ctx: fluxer.Message, *, args: str = "") -> None:
        parts = args.strip().split()
        sub = parts[0].lower() if parts else ""

        async with async_session_maker() as db:
            cycle = await mn.ensure_active_cycle(db)
            standings = await mn.tally(db, cycle.id)
            role_id = await mn.get_vote_role_id(db, platform="fluxer")

        noms_by_creation = sorted((n for n, _ in standings), key=lambda n: n.id)

        if not sub:
            embed = await self.build_vote_embed(cycle, standings)
            await ctx.reply(embed=embed)
            return

        if sub == "participants":
            target_letter = parts[1].upper() if len(parts) > 1 else ""
            if target_letter and target_letter in _LETTERS[: len(noms_by_creation)]:
                nom = noms_by_creation[_LETTERS.index(target_letter)]
                async with async_session_maker() as db:
                    voters = await mn.voters_for_nomination_with_platform(db, cycle.id, nom.id)
                lines = [
                    f"• @{await self._resolve_tag(uid, plat)} *({plat})*"
                    for uid, _ts, plat in voters[:25]
                ]
                await ctx.reply(
                    embed=create_embed(
                        f"👥 Voters · {target_letter} {nom.title}",
                        "\n".join(lines) or "_No votes yet._",
                        color=Colors.MOVIE,
                    )
                )
            else:
                lines = []
                async with async_session_maker() as db:
                    for i, n in enumerate(noms_by_creation):
                        voters = await mn.voters_for_nomination_with_platform(db, cycle.id, n.id)
                        letter = _LETTERS[i] if i < len(_LETTERS) else "?"
                        if voters:
                            tags = [f"@{await self._resolve_tag(u, p)}" for u, _, p in voters[:8]]
                            extra = f" (+{len(voters) - 8})" if len(voters) > 8 else ""
                            lines.append(f"`{letter}` **{n.title}** ({len(voters)}): {', '.join(tags)}{extra}")
                await ctx.reply(
                    embed=create_embed(
                        "👥 Movie Night Participants",
                        "\n".join(lines) or "_No votes yet._",
                        color=Colors.MOVIE,
                    )
                )
            return

        if sub == "mine":
            async with async_session_maker() as db:
                vote = await mn.get_user_vote(db, cycle.id, int(ctx.author.id), platform="fluxer")
                nom = await mn.get_nomination(db, vote.nomination_id) if vote else None
            if not nom:
                await ctx.reply("You haven't voted in this round yet.")
            else:
                await ctx.reply(f"Your current vote: **{nom.title}**.")
            return

        gate = await check_fluxer_vote_role(self.bot, ctx, role_id, "Movie Night")
        if gate:
            await ctx.reply(gate)
            return
        reason = _voting_closed_reason(cycle)
        if reason:
            await ctx.reply(reason)
            return

        if sub == "remove":
            async with async_session_maker() as db:
                removed = await mn.remove_user_vote(db, cycle.id, int(ctx.author.id), platform="fluxer")
            if removed:
                await ctx.reply("🗑 Vote removed.")
                await self._sync_all_boards(cycle.id)
            else:
                await ctx.reply("You haven't voted in this round yet.")
            return

        letter = sub.upper()
        if len(letter) == 1 and letter in _LETTERS[: len(noms_by_creation)]:
            nom = noms_by_creation[_LETTERS.index(letter)]
            async with async_session_maker() as db:
                await mn.cast_vote(db, cycle.id, int(ctx.author.id), nom.id, platform="fluxer")
            await ctx.reply(f"✅ Voted for `{letter}` **{nom.title}**!")
            await self._sync_all_boards(cycle.id)
            return

        p = get_bot_settings().fluxer_command_prefix
        await ctx.reply(
            f"Unknown option. Use `{p}movie_vote <letter>`, `remove`, `mine`, or `participants [letter]`."
        )

    # ── Admin command ────────────────────────────────────────────

    @Cog.command(name="manage_movie_night")
    async def manage_movie_night(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split(None, 1) if args.strip() else ["status"]
        action = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        async with async_session_maker() as db:
            cycle = await mn.ensure_active_cycle(db)
            standings = await mn.tally(db, cycle.id)
        noms_by_creation = sorted((n for n, _ in standings), key=lambda n: n.id)

        if action == "status":
            embed = await self.build_vote_embed(cycle, standings)
            embed.set_footer(
                text=f"Phase: {cycle.phase} | Fluxer channel: {self._channel_id or 'unset'} | TZ: {self._timezone}"
            )
            await ctx.reply(embed=embed)
            return

        if action == "pick":
            nom_id = None
            if rest and len(rest) == 1 and rest.upper() in _LETTERS[: len(noms_by_creation)]:
                nom_id = noms_by_creation[_LETTERS.index(rest.upper())].id
            async with async_session_maker() as db:
                winner, updated = await mn.pick_winner(db, cycle.id, winner_nomination_id=nom_id)
            if not winner:
                await ctx.reply(embed=create_error_embed("Pick Failed", "No film available to pick."))
                return
            await self._sync_all_boards(updated.id)
            await self.announce_winner(winner)
            bridge = getattr(self.bot, "bridge", None)
            if bridge is not None:
                await bridge.broadcast_movie_winner(updated.id, winner, exclude="fluxer")
            await ctx.reply(embed=create_success_embed("Winner Picked", f"**{winner.title}**"))
            return

        if action == "reopen":
            async with async_session_maker() as db:
                await mn.clear_pick(db, cycle.id)
            await self._sync_all_boards(cycle.id)
            await ctx.reply(embed=create_success_embed("Reopened", "Cleared the pick; voting is open."))
            return

        if action == "new_vote":
            async with async_session_maker() as db:
                await mn.start_new_vote(db, cycle.id)
            await self._sync_all_boards(cycle.id)
            await ctx.reply(embed=create_success_embed("New Vote Started", "Cleared the pool and votes."))
            return

        if action in ("pause", "resume"):
            paused = action == "pause"
            async with async_session_maker() as db:
                await mn.set_paused(db, cycle.id, paused)
            await self._sync_all_boards(cycle.id)
            await ctx.reply(embed=create_success_embed("Updated", f"Movie Night is now **{'paused' if paused else 'voting'}**."))
            return

        if action == "schedule":
            dt = _parse_dt_utc(rest)
            if not dt:
                await ctx.reply(embed=create_error_embed("Usage", "`!manage_movie_night schedule YYYY-MM-DD HH:MM` (UTC)"))
                return
            async with async_session_maker() as db:
                await mn.set_schedule(db, cycle.id, scheduled_for=dt, closes_at=dt - timedelta(hours=2))
            await self._sync_all_boards(cycle.id)
            await ctx.reply(embed=create_success_embed("Scheduled", f"Showtime set to **{self._fmt_time(dt)}**."))
            return

        if action == "post_board":
            cid = int(rest) if rest.isdigit() else None
            ok, msg = await self.post_vote_board(cid)
            await ctx.reply(embed=create_success_embed("Vote Board", msg) if ok else create_error_embed("Vote Board", msg))
            return

        if action == "remove":
            if len(rest) != 1 or rest.upper() not in _LETTERS[: len(noms_by_creation)]:
                await ctx.reply(embed=create_error_embed("Usage", "`!manage_movie_night remove <letter>`"))
                return
            nom = noms_by_creation[_LETTERS.index(rest.upper())]
            async with async_session_maker() as db:
                title = await mn.remove_nomination(db, cycle.id, nom.id)
            await self._sync_all_boards(cycle.id)
            await ctx.reply(embed=create_success_embed("Removed", f"Removed **{title}** from the pool."))
            return

        if action == "votes":
            async with async_session_maker() as db:
                rows = await mn.list_votes_with_platform(db, cycle.id)
            lines = [
                f"`{plat}` `{uid}` → **{title}**"
                for uid, plat, _nid, title, _ts in rows[:30]
            ]
            await ctx.reply(embed=create_embed("🗳️ Cast Votes", "\n".join(lines) or "_No votes yet._", color=Colors.MOVIE))
            return

        if action == "remove_vote":
            sub_parts = rest.split()
            if len(sub_parts) != 2 or not sub_parts[1].isdigit():
                await ctx.reply(embed=create_error_embed("Usage", "`!manage_movie_night remove_vote <discord|fluxer> <user_id>`"))
                return
            plat, uid = sub_parts[0].lower(), int(sub_parts[1])
            async with async_session_maker() as db:
                removed = await mn.remove_user_vote(db, cycle.id, uid, platform=plat)
            await self._sync_all_boards(cycle.id)
            await ctx.reply(
                embed=create_success_embed("Vote Removed", f"Removed vote for `{plat}:{uid}`.")
                if removed
                else create_error_embed("Not Found", f"No vote found for `{plat}:{uid}`.")
            )
            return

        if action == "events":
            async with async_session_maker() as db:
                evs = await mn.list_movie_events(db, limit=15)
            lines = [
                f"`#{e.id}` **{e.title}** · {e.start_at.strftime('%Y-%m-%d %H:%M UTC') if e.start_at else '?'}"
                for e in evs
            ]
            await ctx.reply(embed=create_embed("📅 Movie Night Events", "\n".join(lines) or "_None._", color=Colors.MOVIE))
            return

        if action == "config":
            cparts = rest.split(None, 1) if rest else ["show"]
            key = cparts[0].lower()
            val = cparts[1].strip() if len(cparts) > 1 else ""
            if key == "show":
                await ctx.reply(
                    embed=create_embed(
                        "⚙️ Movie Night Config",
                        "\n".join([
                            f"**Fluxer Channel:** `{self._channel_id or 'unset'}`",
                            f"**Fluxer Vote Role:** `{self._vote_role_id or 'none'}`",
                            f"**Fluxer Notify Role:** `{self._notify_role_id or 'none'}`",
                            f"**Weekday:** `{WEEKDAY_NAMES[self._show_weekday] if self._show_weekday is not None else 'unset'}`",
                            f"**Show Time:** `{self._show_time}`",
                            f"**Timezone:** `{self._timezone}`",
                        ]),
                        color=Colors.MOVIE,
                    )
                )
                return
            mapping = {
                "channel": CONFIG_CHANNEL,
                "vote_role": CONFIG_VOTE_ROLE,
                "notify_role": CONFIG_NOTIFY_ROLE,
                "weekday": CONFIG_SHOW_WEEKDAY,
                "time": CONFIG_SHOW_TIME,
                "timezone": CONFIG_TIMEZONE,
            }
            if key not in mapping:
                await ctx.reply(embed=create_error_embed("Config Keys", ", ".join(mapping.keys())))
                return
            await self._save_config(mapping[key], "" if val.lower() == "clear" else val)
            await ctx.reply(embed=create_success_embed("Config Updated", f"Set `{key}` to `{val or '(cleared)'}`."))
            return

        await ctx.reply(
            embed=create_error_embed(
                "Unknown Subcommand",
                "Use `status`, `pick`, `reopen`, `new_vote`, `pause`, `resume`, `schedule`, "
                "`post_board`, `remove`, `votes`, `remove_vote`, `events`, or `config`.",
            )
        )


async def setup(bot: fluxer.Bot) -> None:
    await bot.add_cog(FluxerMovieNightCog(bot))
