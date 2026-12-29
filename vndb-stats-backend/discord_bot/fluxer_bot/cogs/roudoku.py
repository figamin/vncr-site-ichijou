"""Weekly Roudoku cog for Fluxer (shared pool & votes with Discord, reaction voting)."""

from __future__ import annotations

import asyncio
import io
import logging
import re
from datetime import datetime, timedelta, timezone

import fluxer
from fluxer import Cog
from sqlalchemy import select

from app.db.database import async_session_maker
from app.db.models import BotConfig, RoudokuCycle, RoudokuNomination
from app.services import length_utils
from app.services import roudoku_service as rd
from app.services.movie_banner import render_winner_banner
from discord_bot.config import get_bot_settings
from discord_bot.fluxer_bot.embeds import (
    Colors,
    append_links_field,
    create_embed,
    create_error_embed,
    create_success_embed,
    inert_text,
)
from discord_bot.fluxer_bot.permissions import check_fluxer_vote_role, require_admin
from discord_bot.fluxer_bot.scheduler import IntervalLoop
from discord_bot.views.roudoku_vote import jiten_url, safe_link_label, safe_title, vn_url

logger = logging.getLogger(__name__)

CONFIG_CHANNEL = "fluxer_roudoku_channel_id"
CONFIG_VOTE_ROLE = rd.CONFIG_FLUXER_VOTE_ROLE
CONFIG_NOTIFY_ROLE = "fluxer_roudoku_notify_role_id"
CONFIG_SHOW_WEEKDAY = "roudoku_show_weekday"
CONFIG_SHOW_TIME = "roudoku_show_time"
CONFIG_MAX_LENGTH = rd.CONFIG_MAX_LENGTH
DEFAULT_SHOW_WEEKDAY = 6
DEFAULT_SHOW_TIME = "12:00"
ACCENT_RGB = (217, 70, 239)
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_VNDB_ID_RE = re.compile(r"^v\d+$")

_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXY"
_REGIONAL_EMOJI = [chr(0x1F1E6 + i) for i in range(20)]
_EMOJI_TO_INDEX = {emoji: i for i, emoji in enumerate(_REGIONAL_EMOJI)}


def _voting_closed_reason(cycle: RoudokuCycle | None) -> str | None:
    if cycle is None:
        return "Weekly Roudoku isn't running right now."
    if cycle.phase == "paused":
        return "Weekly Roudoku voting is paused right now."
    if cycle.winner_nomination_id is not None:
        return "This week's pick is locked in - voting reopens with the next round."
    return None


def _parse_dt_utc(raw: str) -> datetime | None:
    text = raw.strip().replace("Z", "+00:00").replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class FluxerRoudokuCog(Cog):
    """Shared Weekly Roudoku pool & voting on Fluxer."""

    def __init__(self, bot: fluxer.Bot) -> None:
        super().__init__(bot)
        self._board_lock = asyncio.Lock()
        self._channel_id = 0
        self._vote_role_id: int | None = None
        self._notify_role_id: int | None = None
        self._show_weekday = DEFAULT_SHOW_WEEKDAY
        self._show_time = DEFAULT_SHOW_TIME
        self._max_length = rd.DEFAULT_MAX_LENGTH_MIN

        self._scheduler_loop = IntervalLoop(
            self._tick,
            seconds=600,
            name="roudoku",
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
            CONFIG_MAX_LENGTH,
        ]
        try:
            async with async_session_maker() as db:
                rows = (await db.execute(select(BotConfig).where(BotConfig.key.in_(keys)))).scalars().all()
                cfg = {r.key: r.value for r in rows}
        except Exception as e:
            logger.warning("Fluxer Roudoku: failed to load config: %s", e)
            return

        self._channel_id = int(cfg[CONFIG_CHANNEL]) if cfg.get(CONFIG_CHANNEL) else 0
        self._vote_role_id = int(cfg[CONFIG_VOTE_ROLE]) if cfg.get(CONFIG_VOTE_ROLE) else None
        self._notify_role_id = int(cfg[CONFIG_NOTIFY_ROLE]) if cfg.get(CONFIG_NOTIFY_ROLE) else None
        wd = cfg.get(CONFIG_SHOW_WEEKDAY)
        self._show_weekday = int(wd) if wd not in (None, "") else DEFAULT_SHOW_WEEKDAY
        self._show_time = cfg.get(CONFIG_SHOW_TIME) or DEFAULT_SHOW_TIME
        ml = cfg.get(CONFIG_MAX_LENGTH)
        self._max_length = int(ml) if ml not in (None, "") else rd.DEFAULT_MAX_LENGTH_MIN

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
            await bridge.refresh_roudoku_vote_boards(cycle_id)
        else:
            await self.refresh_vote_board(cycle_id)

    async def build_vote_embed(
        self,
        cycle: RoudokuCycle,
        standings: list[tuple[RoudokuNomination, int]],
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
            lines.append(f"**Session:** {cycle.scheduled_for.strftime('%a, %b %d %Y · %H:%M UTC')}")
        if cycle.closes_at and cycle.phase != "paused" and cycle.winner_nomination_id is None:
            lines.append(f"**Voting closes:** {cycle.closes_at.strftime('%a, %b %d %Y · %H:%M UTC')}")

        pick_id = cycle.winner_nomination_id
        pick_nom = next((n for n in noms_by_creation if n.id == pick_id), None)
        if pick_nom:
            lines.append(f"🏆 **This week's pick:** {safe_title(pick_nom)}")
        if lines and lines[-1] != "":
            lines.append("")

        choices: list[str] = []
        for i, n in enumerate(noms_by_creation):
            letter = _LETTERS[i] if i < len(_LETTERS) else "?"
            title = safe_link_label(n)
            n_plat = getattr(n, "nominated_by_platform", "discord") or "discord"
            tag = tags.get((n_plat, n.nominated_by), "unknown-user")
            length = length_utils.format_length(rd.nomination_length_minutes(n))
            crown = " 👑" if n.id == pick_id else ""
            choices.append(f"`{letter}` · [{title}]({vn_url(n.vndb_id)}) · @{tag} · {length}{crown}")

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
            standings_lines.append(
                f"`{rank:>2}.` `{letter}` · {safe_title(n, limit=40)} · **{pct:.1f}%** ({c})"
            )

        lines.append("📋 **Choices**")
        lines += choices or [f"No VNs yet - add one with **{p}roudoku_nominate <title>**."]
        lines += ["", f"📊 **Standings** · {total_votes} vote{'s' if total_votes != 1 else ''}"]
        lines += standings_lines or ["_No votes yet._"]
        if zero:
            lines.append(f"_No votes: {', '.join(zero)}_")
        if cycle.winner_nomination_id is not None and cycle.phase != "paused":
            lines += ["", "🔒 Voting is closed - this week's pick is locked in."]
        else:
            lines += [
                "",
                f"React with a letter (`🇦`–`🇹`) or use **{p}roudoku_vote <letter>** to vote. "
                f"Use **{p}roudoku_vote participants** to see voters or **{p}roudoku_vote remove** to clear yours.",
            ]

        return create_embed(
            title="📚 Weekly Roudoku: Vote",
            description="\n".join(lines)[:4000],
            color=Colors.ROUDOKU,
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
            return False, "No Fluxer Roudoku channel configured."
        channel = await self.bot.resolve_channel(target)
        if channel is None:
            return False, f"Could not access Fluxer channel `{target}`."
        async with self._board_lock:
            async with async_session_maker() as db:
                cycle = await rd.ensure_active_cycle(db)
                standings = await rd.tally(db, cycle.id)
            embed = await self.build_vote_embed(cycle, standings)
            content = (
                f"<@&{self._notify_role_id}> 📚 Weekly Roudoku voting is open!"
                if (ping and self._notify_role_id)
                else None
            )
            msg = await channel.send(content=content, embed=embed)
            async with async_session_maker() as db:
                await rd.set_vote_message(db, cycle.id, msg.id, platform="fluxer", channel_id=target)
            await self._sync_reactions(target, msg.id, len(standings))
        return True, f"Posted Fluxer Roudoku vote board in <#{target}>."

    async def refresh_vote_board(self, cycle_id: int) -> None:
        async with async_session_maker() as db:
            cycle = await rd.get_cycle(db, cycle_id)
            if not cycle or not cycle.fluxer_message_id or not cycle.fluxer_channel_id:
                return
            standings = await rd.tally(db, cycle_id)
        try:
            msg = await self.bot.fetch_message(str(cycle.fluxer_channel_id), str(cycle.fluxer_message_id))
            embed = await self.build_vote_embed(cycle, standings)
            await msg.edit(embed=embed)
            await self._sync_reactions(cycle.fluxer_channel_id, cycle.fluxer_message_id, len(standings))
        except Exception as e:
            logger.warning("Fluxer Roudoku: failed to refresh board %s: %s", cycle.fluxer_message_id, e)

    async def announce_winner(self, winner: rd.RoudokuPick) -> None:
        async with async_session_maker() as db:
            cycle = await rd.get_active_cycle(db)
        target = self._channel_id or (cycle.fluxer_channel_id if cycle else 0)
        if not target:
            return
        channel = await self.bot.resolve_channel(target)
        if channel is None:
            return
        plural = "s" if winner.votes != 1 else ""
        length = length_utils.format_length(winner.length_minutes)
        desc = (
            f"**{inert_text(winner.title, 80)}** is what we're reading aloud this week "
            f"({winner.votes} vote{plural})."
        )
        if winner.title_romaji and winner.title_romaji != winner.title:
            desc += f"\n-# {inert_text(winner.title_romaji, 80)}"
        embed = create_embed(title="🏆 Weekly Roudoku Pick", description=desc, color=Colors.ROUDOKU)
        embed.add_field(name="Length", value=length, inline=True)
        if winner.session_at:
            embed.add_field(
                name="Session",
                value=winner.session_at.strftime("%a, %b %d %Y · %H:%M UTC"),
                inline=True,
            )
        links = [("VNDB", vn_url(winner.vndb_id))]
        jiten = await jiten_url(winner.vndb_id)
        if jiten:
            links.append(("Jiten", jiten))
        append_links_field(embed, links)

        session_str = winner.session_at.strftime("%a, %b %d %Y · %H:%M UTC") if winner.session_at else ""
        sub = winner.title_romaji if winner.title_romaji != winner.title else ""
        banner = await render_winner_banner(
            poster_url=winner.cover_url,
            title=winner.title,
            subtitle=sub,
            meta=" · ".join(x for x in (session_str, f"{winner.votes} vote{plural}", length) if x),
            eyebrow="WEEKLY ROUDOKU PICK",
            blur=winner.cover_blur,
            show_cover=winner.cover_show,
            accent=ACCENT_RGB,
        )
        try:
            if banner:
                embed.set_image(url="attachment://roudoku.png")
                await channel.send(embed=embed, file=fluxer.File(io.BytesIO(banner), filename="roudoku.png"))
            else:
                if winner.cover_show and not winner.cover_blur and winner.cover_url:
                    embed.set_image(url=winner.cover_url)
                await channel.send(embed=embed)
        except Exception as e:
            logger.warning("Fluxer Roudoku: winner announcement failed: %s", e)

    async def send_session_ping(self, cycle_id: int | None = None) -> None:
        async with async_session_maker() as db:
            cycle = await rd.get_cycle(db, cycle_id) if cycle_id else await rd.get_active_cycle(db)
            if not cycle or not cycle.winner_nomination_id:
                return
            nom = await rd.get_nomination(db, cycle.winner_nomination_id)
        if not nom:
            return
        target = self._channel_id or cycle.fluxer_channel_id or 0
        channel = await self.bot.resolve_channel(target)
        if channel is None:
            return
        embed = create_embed(
            title="📚 Weekly Roudoku Starting Now!",
            description=f"**{safe_title(nom)}**",
            color=Colors.ROUDOKU,
        )
        if cycle.scheduled_for:
            embed.add_field(
                name="Session",
                value=cycle.scheduled_for.strftime("%a, %b %d %Y · %H:%M UTC"),
                inline=False,
            )
        append_links_field(embed, [("VNDB", vn_url(nom.vndb_id))])
        mention = f"<@&{self._notify_role_id}> " if self._notify_role_id else ""
        await channel.send(content=f"{mention}📚 **Weekly Roudoku** starts now!", embed=embed)

    async def _tick(self) -> None:
        bridge = getattr(self.bot, "bridge", None)
        if bridge is not None and not bridge.is_primary_scheduler("fluxer"):
            return
        now = datetime.now(timezone.utc)
        async with async_session_maker() as db:
            cycle = await rd.get_active_cycle(db)
        if not cycle or cycle.phase == "paused":
            return
        if cycle.winner_nomination_id is None and cycle.closes_at and now >= cycle.closes_at:
            async with async_session_maker() as db:
                winner, updated = await rd.pick_winner(db, cycle.id)
            if winner is not None:
                await self._sync_all_boards(updated.id)
                await self.announce_winner(winner)
                if bridge is not None:
                    await bridge.broadcast_roudoku_winner(updated.id, winner, exclude="fluxer")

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
            cycle = await rd.get_active_cycle(db)
            if not cycle or cycle.fluxer_message_id != int(payload.message_id):
                return
            if _voting_closed_reason(cycle):
                return
            noms = sorted(await rd.list_nominations(db, cycle.id), key=lambda n: n.id)
            if idx >= len(noms):
                return
            role_id = await rd.get_vote_role_id(db, platform="fluxer")

        if role_id:
            try:
                if payload.guild_id:
                    member_data = await self.bot._http.get_guild_member(payload.guild_id, payload.user_id)
                    roles = [int(r) for r in member_data.get("roles", [])]
                    if role_id not in roles:
                        return
            except Exception:
                return

        nom = noms[idx]
        async with async_session_maker() as db:
            await rd.cast_vote(db, cycle.id, int(payload.user_id), nom.id, platform="fluxer")
        try:
            await self.bot.remove_reaction(payload.channel_id, payload.message_id, emoji_str, payload.user_id)
        except Exception:
            pass
        await self._sync_all_boards(cycle.id)

    # ── Member commands ──────────────────────────────────────────

    @Cog.command(name="roudoku")
    async def roudoku(self, ctx: fluxer.Message, *, args: str = "") -> None:
        banner = args.strip().lower() != "plain"
        now = datetime.now(timezone.utc)
        async with async_session_maker() as db:
            cycle = await rd.get_active_cycle(db)
            ev = await rd.get_pick_event(db, now)
            pick_nom = (
                await rd.get_nomination(db, cycle.winner_nomination_id)
                if cycle and cycle.winner_nomination_id
                else None
            )
        if ev and ev.start_at and ev.start_at < now and not (cycle and cycle.winner_nomination_id):
            ev = None
        p = get_bot_settings().fluxer_command_prefix
        if not ev:
            if cycle and cycle.phase == "paused":
                await ctx.reply("Weekly Roudoku is paused right now.")
                return
            msg = f"This week's VN hasn't been picked yet - voting is open, cast yours with **{p}roudoku_vote**."
            if cycle and cycle.scheduled_for and cycle.scheduled_for > now:
                msg += f"\nNext session: {cycle.scheduled_for.strftime('%a, %b %d %Y · %H:%M UTC')}"
            await ctx.reply(msg)
            return

        extra = ev.extra_data or {}
        strip = lambda s: (s or "").replace(f"{rd.EVENT_TITLE_PREFIX}: ", "", 1)
        name = strip(extra.get("title_jp")) or strip(ev.title)
        romaji = strip(extra.get("title_romaji")) or strip(ev.title)
        desc = f"**{inert_text(name, 80)}**"
        if romaji and romaji != name:
            desc += f"\n-# {inert_text(romaji, 80)}"
        embed = create_embed(title="📚 Next Weekly Roudoku", description=desc, color=Colors.ROUDOKU)
        if extra.get("length_minutes"):
            embed.add_field(name="Length", value=length_utils.format_length(extra["length_minutes"]), inline=True)
        if ev.start_at:
            embed.add_field(name="Session", value=ev.start_at.strftime("%a, %b %d %Y · %H:%M UTC"), inline=True)
        if cycle and cycle.phase == "voting" and not cycle.winner_nomination_id:
            embed.add_field(name="Heads up", value=f"Voting is open - cast yours with **{p}roudoku_vote**", inline=False)
        vndb_id = extra.get("vndb_id")
        if vndb_id:
            links = [("VNDB", vn_url(vndb_id))]
            jiten = await jiten_url(vndb_id)
            if jiten:
                links.append(("Jiten", jiten))
            append_links_field(embed, links)

        cover_url, blur, show_cover = ev.image_url, False, True
        if pick_nom:
            async with async_session_maker() as db:
                cover_url, blur, show_cover = await rd.resolve_nomination_cover(db, pick_nom.id)
        if banner:
            session_str = ev.start_at.strftime("%a, %b %d %Y · %H:%M UTC") if ev.start_at else ""
            png = await render_winner_banner(
                poster_url=cover_url,
                title=name,
                subtitle=romaji if romaji != name else "",
                meta=session_str,
                eyebrow="NEXT WEEKLY ROUDOKU",
                blur=blur,
                show_cover=show_cover,
                accent=ACCENT_RGB,
            )
            if png:
                embed.set_image(url="attachment://roudoku.png")
                await ctx.reply(embed=embed, file=fluxer.File(io.BytesIO(png), filename="roudoku.png"))
                return
        if cover_url and show_cover and not blur:
            embed.set_image(url=cover_url)
        await ctx.reply(embed=embed)

    @Cog.command(name="roudoku_nominate")
    async def roudoku_nominate(self, ctx: fluxer.Message, *, query: str = "") -> None:
        q = query.strip()
        if not q:
            p = get_bot_settings().fluxer_command_prefix
            await ctx.reply(f"Usage: `{p}roudoku_nominate <VN title or vndb_id>`")
            return
        async with async_session_maker() as db:
            role_id = await rd.get_vote_role_id(db, platform="fluxer")
            cycle = await rd.ensure_active_cycle(db)
            max_minutes = await rd.get_max_length_minutes(db)
        gate = await check_fluxer_vote_role(self.bot, ctx, role_id, "Weekly Roudoku")
        if gate:
            await ctx.reply(gate)
            return
        reason = _voting_closed_reason(cycle)
        if reason:
            await ctx.reply(reason)
            return

        if _VNDB_ID_RE.match(q):
            async with async_session_maker() as db:
                found = await rd.get_vn(db, q)
            if not found:
                await ctx.reply(f"No VN found with id **{q}**.")
                return
            await self._finalize_nomination(ctx, cycle.id, found)
            return

        async with async_session_maker() as db:
            results = await rd.search_vns(db, q, limit=10)
        if not results:
            await ctx.reply(f"No visual novels found for **{q}**.")
            return
        if len(results) == 1:
            await self._finalize_nomination(ctx, cycle.id, results[0])
            return

        lines = []
        for i, vn in enumerate(results, start=1):
            ok, _ = length_utils.passes_length_gate(vn.get("length"), vn.get("length_minutes"), max_minutes)
            eff = length_utils.effective_length_minutes(vn.get("length"), vn.get("length_minutes"))
            lines.append(
                f"`{i}.` {'✅' if ok else '⛔'} **{rd.display_title(vn)}** (`{vn['vndb_id']}`) · {length_utils.format_length(eff)}"
            )
        lines.append(f"\nReply with the number (`1`–`{len(results)}`) within 2 minutes, or `cancel`.")
        await ctx.reply(embed=create_embed("📚 Select a VN to nominate", "\n".join(lines), color=Colors.ROUDOKU))

        async def _pick(msg: fluxer.Message, idx: int) -> None:
            await self._finalize_nomination(msg, cycle.id, results[idx])

        self.bot.register_picker(ctx.channel_id, ctx.author.id, len(results), _pick)

    async def _finalize_nomination(self, ctx: fluxer.Message, cycle_id: int, vn: dict) -> None:
        async with async_session_maker() as db:
            _nom, status = await rd.add_nomination(
                db, cycle_id, vn, int(ctx.author.id), platform="fluxer"
            )
            max_minutes = await rd.get_max_length_minutes(db)
        title = safe_title(vn)
        p = get_bot_settings().fluxer_command_prefix
        messages = {
            "too_long": f"⛔ **{title}** is over the length cap ({length_utils.format_length(max_minutes)}).",
            "no_length": f"⛔ **{title}** has no VNDB length data, so it can't be checked against the cap.",
            "duplicate": f"**{title}** is already in the pool.",
            "same": f"You've already nominated **{title}**.",
            "locked": "Your current nomination already has votes from other members and cannot be swapped.",
            "cap": f"The pool is full (25). Vote for one with **{p}roudoku_vote**.",
        }
        if status in messages:
            await ctx.reply(messages[status])
            return
        verb = "Swapped your nomination to" if status == "swapped" else "Added"
        await ctx.reply(f"✅ {verb} **{title}**!")
        await self._sync_all_boards(cycle_id)

    @Cog.command(name="roudoku_vote")
    async def roudoku_vote(self, ctx: fluxer.Message, *, args: str = "") -> None:
        parts = args.strip().split()
        sub = parts[0].lower() if parts else ""

        async with async_session_maker() as db:
            cycle = await rd.ensure_active_cycle(db)
            standings = await rd.tally(db, cycle.id)
            role_id = await rd.get_vote_role_id(db, platform="fluxer")

        noms_by_creation = sorted((n for n, _ in standings), key=lambda n: n.id)

        if not sub:
            await ctx.reply(embed=await self.build_vote_embed(cycle, standings))
            return

        if sub == "participants":
            target_letter = parts[1].upper() if len(parts) > 1 else ""
            if target_letter and target_letter in _LETTERS[: len(noms_by_creation)]:
                nom = noms_by_creation[_LETTERS.index(target_letter)]
                async with async_session_maker() as db:
                    voters = await rd.voters_for_nomination_with_platform(db, cycle.id, nom.id)
                lines = [f"• @{await self._resolve_tag(u, p)} *({p})*" for u, _, p in voters[:25]]
                await ctx.reply(
                    embed=create_embed(
                        f"👥 Voters · {target_letter} {safe_title(nom)}",
                        "\n".join(lines) or "_No votes yet._",
                        color=Colors.ROUDOKU,
                    )
                )
            else:
                lines = []
                async with async_session_maker() as db:
                    for i, n in enumerate(noms_by_creation):
                        voters = await rd.voters_for_nomination_with_platform(db, cycle.id, n.id)
                        letter = _LETTERS[i] if i < len(_LETTERS) else "?"
                        if voters:
                            tags = [f"@{await self._resolve_tag(u, p)}" for u, _, p in voters[:8]]
                            extra = f" (+{len(voters) - 8})" if len(voters) > 8 else ""
                            lines.append(f"`{letter}` **{safe_title(n, 40)}** ({len(voters)}): {', '.join(tags)}{extra}")
                await ctx.reply(
                    embed=create_embed(
                        "👥 Weekly Roudoku Participants",
                        "\n".join(lines) or "_No votes yet._",
                        color=Colors.ROUDOKU,
                    )
                )
            return

        if sub == "mine":
            async with async_session_maker() as db:
                vote = await rd.get_user_vote(db, cycle.id, int(ctx.author.id), platform="fluxer")
                nom = await rd.get_nomination(db, vote.nomination_id) if vote else None
            await ctx.reply(
                f"Your current vote: **{safe_title(nom)}**." if nom else "You haven't voted in this round yet."
            )
            return

        gate = await check_fluxer_vote_role(self.bot, ctx, role_id, "Weekly Roudoku")
        if gate:
            await ctx.reply(gate)
            return
        reason = _voting_closed_reason(cycle)
        if reason:
            await ctx.reply(reason)
            return

        if sub == "remove":
            async with async_session_maker() as db:
                removed = await rd.remove_user_vote(db, cycle.id, int(ctx.author.id), platform="fluxer")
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
                await rd.cast_vote(db, cycle.id, int(ctx.author.id), nom.id, platform="fluxer")
            await ctx.reply(f"✅ Voted for `{letter}` **{safe_title(nom)}**!")
            await self._sync_all_boards(cycle.id)
            return

        p = get_bot_settings().fluxer_command_prefix
        await ctx.reply(
            f"Unknown option. Use `{p}roudoku_vote <letter>`, `remove`, `mine`, or `participants [letter]`."
        )

    # ── Admin command ────────────────────────────────────────────

    @Cog.command(name="manage_roudoku")
    async def manage_roudoku(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split(None, 1) if args.strip() else ["status"]
        action = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        async with async_session_maker() as db:
            cycle = await rd.ensure_active_cycle(db)
            standings = await rd.tally(db, cycle.id)
        noms_by_creation = sorted((n for n, _ in standings), key=lambda n: n.id)

        if action == "status":
            embed = await self.build_vote_embed(cycle, standings)
            embed.set_footer(
                text=f"Phase: {cycle.phase} | Fluxer channel: {self._channel_id or 'unset'} | Max length: {length_utils.format_length(self._max_length)}"
            )
            await ctx.reply(embed=embed)
            return

        if action == "pick":
            nom_id = None
            if rest and len(rest) == 1 and rest.upper() in _LETTERS[: len(noms_by_creation)]:
                nom_id = noms_by_creation[_LETTERS.index(rest.upper())].id
            async with async_session_maker() as db:
                winner, updated = await rd.pick_winner(db, cycle.id, winner_nomination_id=nom_id)
            if not winner:
                await ctx.reply(embed=create_error_embed("Pick Failed", "No VN available to pick."))
                return
            await self._sync_all_boards(updated.id)
            await self.announce_winner(winner)
            bridge = getattr(self.bot, "bridge", None)
            if bridge is not None:
                await bridge.broadcast_roudoku_winner(updated.id, winner, exclude="fluxer")
            await ctx.reply(embed=create_success_embed("Winner Picked", f"**{inert_text(winner.title, 80)}**"))
            return

        if action == "reopen":
            async with async_session_maker() as db:
                await rd.clear_pick(db, cycle.id)
            await self._sync_all_boards(cycle.id)
            await ctx.reply(embed=create_success_embed("Reopened", "Cleared the pick; voting is open."))
            return

        if action in ("new_round", "new_vote"):
            async with async_session_maker() as db:
                await rd.start_new_vote(db, cycle.id)
            await self._sync_all_boards(cycle.id)
            await ctx.reply(embed=create_success_embed("New Round Started", "Cleared the pool and votes."))
            return

        if action in ("pause", "resume"):
            paused = action == "pause"
            async with async_session_maker() as db:
                await rd.set_paused(db, cycle.id, paused)
            await self._sync_all_boards(cycle.id)
            await ctx.reply(embed=create_success_embed("Updated", f"Weekly Roudoku is now **{'paused' if paused else 'voting'}**."))
            return

        if action == "schedule":
            dt = _parse_dt_utc(rest)
            if not dt:
                await ctx.reply(embed=create_error_embed("Usage", "`!manage_roudoku schedule YYYY-MM-DD HH:MM` (UTC)"))
                return
            async with async_session_maker() as db:
                await rd.set_schedule(db, cycle.id, scheduled_for=dt, closes_at=dt - timedelta(days=1))
            await self._sync_all_boards(cycle.id)
            await ctx.reply(
                embed=create_success_embed("Scheduled", f"Session set to **{dt.strftime('%a, %b %d %Y · %H:%M UTC')}**.")
            )
            return

        if action == "post_board":
            cid = int(rest) if rest.isdigit() else None
            ok, msg = await self.post_vote_board(cid)
            await ctx.reply(embed=create_success_embed("Vote Board", msg) if ok else create_error_embed("Vote Board", msg))
            return

        if action == "add":
            if not _VNDB_ID_RE.match(rest):
                await ctx.reply(embed=create_error_embed("Usage", "`!manage_roudoku add <v12345>`"))
                return
            async with async_session_maker() as db:
                vn = await rd.get_vn(db, rest)
                if not vn:
                    await ctx.reply(embed=create_error_embed("Not Found", f"VN `{rest}` not found."))
                    return
                _nom, status = await rd.add_nomination(
                    db, cycle.id, vn, int(ctx.author.id), enforce_length=False, platform="fluxer"
                )
            await self._sync_all_boards(cycle.id)
            await ctx.reply(embed=create_success_embed("Admin Add", f"`{rest}` status: **{status}**"))
            return

        if action == "remove":
            if len(rest) != 1 or rest.upper() not in _LETTERS[: len(noms_by_creation)]:
                await ctx.reply(embed=create_error_embed("Usage", "`!manage_roudoku remove <letter>`"))
                return
            nom = noms_by_creation[_LETTERS.index(rest.upper())]
            async with async_session_maker() as db:
                title = await rd.remove_nomination(db, cycle.id, nom.id)
            await self._sync_all_boards(cycle.id)
            await ctx.reply(embed=create_success_embed("Removed", f"Removed **{title}** from the pool."))
            return

        if action == "cover":
            sub_parts = rest.split()
            if len(sub_parts) != 2 or sub_parts[1].lower() not in rd.COVER_MODES:
                await ctx.reply(embed=create_error_embed("Usage", "`!manage_roudoku cover <letter> <auto|shown|blurred|hidden>`"))
                return
            letter, mode = sub_parts[0].upper(), sub_parts[1].lower()
            if len(letter) != 1 or letter not in _LETTERS[: len(noms_by_creation)]:
                await ctx.reply(embed=create_error_embed("Invalid Letter", f"Unknown nominee `{letter}`."))
                return
            nom = noms_by_creation[_LETTERS.index(letter)]
            async with async_session_maker() as db:
                await rd.set_cover_mode(db, nom.id, mode)
            await ctx.reply(embed=create_success_embed("Cover Updated", f"Set `{letter}` cover mode to **{mode}**."))
            return

        if action == "votes":
            async with async_session_maker() as db:
                rows = await rd.list_votes_with_platform(db, cycle.id)
            lines = [f"`{plat}` `{uid}` → **{title}**" for uid, plat, _nid, title, _ts in rows[:30]]
            await ctx.reply(embed=create_embed("🗳️ Cast Votes", "\n".join(lines) or "_No votes yet._", color=Colors.ROUDOKU))
            return

        if action == "remove_vote":
            sub_parts = rest.split()
            if len(sub_parts) != 2 or not sub_parts[1].isdigit():
                await ctx.reply(embed=create_error_embed("Usage", "`!manage_roudoku remove_vote <discord|fluxer> <user_id>`"))
                return
            plat, uid = sub_parts[0].lower(), int(sub_parts[1])
            async with async_session_maker() as db:
                removed = await rd.remove_user_vote(db, cycle.id, uid, platform=plat)
            await self._sync_all_boards(cycle.id)
            await ctx.reply(
                embed=create_success_embed("Vote Removed", f"Removed vote for `{plat}:{uid}`.")
                if removed
                else create_error_embed("Not Found", f"No vote found for `{plat}:{uid}`.")
            )
            return

        if action == "config":
            cparts = rest.split(None, 1) if rest else ["show"]
            key = cparts[0].lower()
            val = cparts[1].strip() if len(cparts) > 1 else ""
            if key == "show":
                await ctx.reply(
                    embed=create_embed(
                        "⚙️ Roudoku Config",
                        "\n".join([
                            f"**Fluxer Channel:** `{self._channel_id or 'unset'}`",
                            f"**Fluxer Vote Role:** `{self._vote_role_id or 'none'}`",
                            f"**Fluxer Notify Role:** `{self._notify_role_id or 'none'}`",
                            f"**Weekday:** `{WEEKDAY_NAMES[self._show_weekday]}`",
                            f"**Show Time:** `{self._show_time} UTC`",
                            f"**Max Length:** `{length_utils.format_length(self._max_length)}`",
                        ]),
                        color=Colors.ROUDOKU,
                    )
                )
                return
            mapping = {
                "channel": CONFIG_CHANNEL,
                "vote_role": CONFIG_VOTE_ROLE,
                "notify_role": CONFIG_NOTIFY_ROLE,
                "weekday": CONFIG_SHOW_WEEKDAY,
                "time": CONFIG_SHOW_TIME,
                "max_length": CONFIG_MAX_LENGTH,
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
                "Use `status`, `pick`, `reopen`, `new_round`, `pause`, `resume`, `schedule`, "
                "`post_board`, `add`, `remove`, `cover`, `votes`, `remove_vote`, or `config`.",
            )
        )


async def setup(bot: fluxer.Bot) -> None:
    await bot.add_cog(FluxerRoudokuCog(bot))
