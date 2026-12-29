"""Automated daily channel posts and public commands for Fluxer."""

from __future__ import annotations

import gzip
import io
import logging
import os
import re
import subprocess
from datetime import date, datetime, time, timezone

import fluxer
from fluxer import Cog
from sqlalchemy import Date, and_, cast, func, select, text
from sqlalchemy.engine import make_url

from app.core.cache import get_cache
from app.db.database import async_session_maker
from app.db.models import BotConfig, NewsItem, WordOfTheDay
from app.services.jiten_client import strip_furigana, to_hiragana
from app.services.vn_of_the_day_service import (
    MAX_IMAGE_SEXUAL,
    developer_labels,
    get_current,
    get_or_select,
    get_vn_developers,
    get_vn_tags,
)
from app.services.vndb_text import clean_vndb_description
from app.services.word_of_the_day_service import (
    get_current as wotd_get_current,
    get_or_select as wotd_get_or_select,
)
from discord_bot.cogs.daily_posts import SOURCE_EMOJI, SOURCE_LABELS
from discord_bot.config import get_bot_settings
from discord_bot.fluxer_bot.embeds import Colors, append_links_field, create_embed
from discord_bot.fluxer_bot.scheduler import DailyTimeLoop

logger = logging.getLogger(__name__)

CONFIG_FLUXER_DAILY_CHANNEL = "fluxer_daily_channel_id"
CONFIG_FLUXER_WOTD_CHANNEL = "fluxer_wotd_channel_id"
CONFIG_FLUXER_BACKUP_CHANNEL = "fluxer_backup_channel_id"

REDIS_KEY_VOTD = "daily_post:fluxer:votd:{date}"
REDIS_KEY_WOTD = "daily_post:fluxer:wotd:{date}"
REDIS_KEY_NEWS = "daily_post:fluxer:news:{date}"
REDIS_TTL = 48 * 3600

LENGTH_LABELS = {
    1: "Very Short (< 2h)",
    2: "Short (2-10h)",
    3: "Medium (10-30h)",
    4: "Long (30-50h)",
    5: "Very Long (> 50h)",
}


class FluxerDailyPostsCog(Cog):
    """Automated daily posts and public daily commands on Fluxer."""

    def __init__(self, bot: fluxer.Bot) -> None:
        super().__init__(bot)
        self._channel_id: int = 0
        self._wotd_channel_id: int = 0
        self._backup_channel_id: int = 0

        self._votd_loop = DailyTimeLoop(
            self._check_and_post_votd,
            times=[time(hour=9, minute=0, tzinfo=timezone.utc)],
            name="votd",
            wait_for_ready=self.bot.wait_until_ready,
            run_if_missed_after=time(hour=9, minute=0),
        )
        self._wotd_loop = DailyTimeLoop(
            self._check_and_post_wotd,
            times=[time(hour=9, minute=5, tzinfo=timezone.utc)],
            name="wotd",
            wait_for_ready=self.bot.wait_until_ready,
            run_if_missed_after=time(hour=9, minute=5),
        )
        self._news_loop = DailyTimeLoop(
            self._check_and_post_news,
            times=[time(hour=21, minute=0, tzinfo=timezone.utc)],
            name="news",
            wait_for_ready=self.bot.wait_until_ready,
            run_if_missed_after=time(hour=21, minute=0),
        )
        self._backup_loop = DailyTimeLoop(
            self._run_backup,
            times=[
                time(hour=0, minute=0, tzinfo=timezone.utc),
                time(hour=6, minute=0, tzinfo=timezone.utc),
                time(hour=12, minute=0, tzinfo=timezone.utc),
                time(hour=18, minute=0, tzinfo=timezone.utc),
            ],
            name="backup",
            wait_for_ready=self.bot.wait_until_ready,
        )

    async def cog_load(self) -> None:
        await self._load_channel_ids()
        self._votd_loop.start()
        self._wotd_loop.start()
        self._news_loop.start()
        self._backup_loop.start()

    async def cog_unload(self) -> None:
        self._votd_loop.cancel()
        self._wotd_loop.cancel()
        self._news_loop.cancel()
        self._backup_loop.cancel()

    async def _load_channel_ids(self) -> None:
        try:
            async with async_session_maker() as db:
                result = await db.execute(
                    select(BotConfig).where(
                        BotConfig.key.in_([
                            CONFIG_FLUXER_DAILY_CHANNEL,
                            CONFIG_FLUXER_WOTD_CHANNEL,
                            CONFIG_FLUXER_BACKUP_CHANNEL,
                        ])
                    )
                )
                for row in result.scalars():
                    if row.key == CONFIG_FLUXER_DAILY_CHANNEL:
                        self._channel_id = int(row.value) if row.value else 0
                    elif row.key == CONFIG_FLUXER_WOTD_CHANNEL:
                        self._wotd_channel_id = int(row.value) if row.value else 0
                    elif row.key == CONFIG_FLUXER_BACKUP_CHANNEL:
                        self._backup_channel_id = int(row.value) if row.value else 0
        except Exception as e:
            logger.warning("Fluxer daily posts: failed to load channel config: %s", e)

    async def _resolve_channel(self, channel_id: int) -> fluxer.Channel | None:
        if not channel_id:
            return None
        return await self.bot.resolve_channel(channel_id)

    # ── Embed builders ───────────────────────────────────────────

    def _build_votd_embed(
        self,
        pick,
        tags: list[dict],
        developers: list[str] | None = None,
        *,
        is_daily: bool = False,
    ) -> fluxer.Embed:
        vn = pick.visual_novel
        numeric_id = re.sub(r"[^0-9]", "", vn.id)
        settings = get_bot_settings()
        vn_url = f"{settings.frontend_url}/vn/{numeric_id}/"
        vndb_url = f"https://vndb.org/{vn.id}"
        title = vn.title_jp or vn.title
        date_str = pick.date.strftime("%b %d, %Y")

        embed = create_embed(
            title=f"VN of the Day, {date_str}: {title}",
            description=clean_vndb_description(vn.description) if vn.description else None,
            color=Colors.VOTD,
            footer_text="VN Club • Daily Spotlight" if is_daily else "VN Club",
            thumbnail_url=(
                vn.image_url
                if vn.image_url and (vn.image_sexual is None or vn.image_sexual < MAX_IMAGE_SEXUAL)
                else None
            ),
        )
        if vn.rating and vn.votecount:
            embed.add_field(
                name="Rating",
                value=f"⭐ {vn.rating:.2f} ({vn.votecount:,} votes)",
                inline=True,
            )
        names = developer_labels(developers, limit=3)
        if names:
            embed.add_field(name="Developer", value=", ".join(names), inline=True)
        if vn.released:
            embed.add_field(name="Released", value=vn.released.isoformat(), inline=True)
        if vn.length and vn.length in LENGTH_LABELS:
            embed.add_field(name="Length", value=LENGTH_LABELS[vn.length], inline=True)
        tag_names = ", ".join(t["name"] for t in tags) if tags else "—"
        embed.add_field(name="Tags", value=tag_names, inline=False)
        append_links_field(embed, [("View on VN Club", vn_url), ("View on VNDB", vndb_url)])
        return embed

    def _build_wotd_embed(self, pick: WordOfTheDay, *, is_daily: bool = False) -> fluxer.Embed:
        data = pick.cached_data or {}
        word_info = data.get("word_info", {})
        main_reading = word_info.get("mainReading", {})
        word_text = strip_furigana(main_reading.get("text", "?"))
        hiragana = to_hiragana(main_reading.get("text", ""))
        definitions = word_info.get("definitions", [])
        meanings = definitions[0].get("meanings", [])[:3] if definitions else []
        pos = word_info.get("partsOfSpeech", [])
        freq = main_reading.get("frequencyRank")

        settings = get_bot_settings()
        wotd_url = f"{settings.frontend_url}/word-of-the-day?date={pick.date.isoformat()}"
        jiten_url = f"https://jiten.moe/vocabulary/{pick.word_id}/{pick.reading_index}"
        date_str = pick.date.strftime("%b %d, %Y")

        desc_lines: list[str] = []
        reading_line = f"## {word_text}"
        if hiragana and hiragana != word_text:
            reading_line += f"\u3000*{hiragana}*"
        desc_lines.append(reading_line)
        if pos:
            desc_lines.append(f"`{'` `'.join(pos[:4])}`")
        if meanings:
            desc_lines.append(f"\n{'; '.join(meanings)}")

        embed = create_embed(
            title=f"📖 Word of the Day | {date_str}",
            description="\n".join(desc_lines),
            url=wotd_url,
            color=Colors.SUCCESS,
            footer_text="VN Club • Daily Vocabulary" if is_daily else "VN Club",
        )

        sentences = data.get("example_sentences", [])
        if sentences:
            s = sentences[0]
            deck = s.get("sourceDeck", {})
            sentence_text = s.get("text", "")
            if sentence_text and len(sentence_text) <= 200:
                source = (
                    deck.get("_parent_title")
                    or deck.get("originalTitle")
                    or deck.get("englishTitle")
                    or ""
                )
                wpos = s.get("wordPosition")
                wlen = s.get("wordLength")
                if (
                    wpos is not None
                    and wlen is not None
                    and 0 <= wpos
                    and wpos + wlen <= len(sentence_text)
                ):
                    sentence_text = (
                        sentence_text[:wpos]
                        + "**"
                        + sentence_text[wpos:wpos + wlen]
                        + "**"
                        + sentence_text[wpos + wlen:]
                    )
                val = f"> {sentence_text}"
                if source:
                    val += f"\n> *from {source}*"
                embed.add_field(name="Example", value=val, inline=False)

        stats_parts: list[str] = []
        if freq:
            stats_parts.append(f"Rank **#{freq:,}**")
        vns_count = data.get("media_frequency", {}).get("7")
        if vns_count:
            stats_parts.append(f"in **{vns_count}** VNs")
        top_vn = data.get("top_vn")
        if top_vn and isinstance(top_vn, dict):
            vn_title = top_vn.get("title", "")
            occ = top_vn.get("occurrences")
            if vn_title:
                stats_parts.append(f"most in **{vn_title}**" + (f" ({occ}x)" if occ else ""))
        if stats_parts:
            embed.add_field(name="Stats", value=" • ".join(stats_parts), inline=False)

        append_links_field(embed, [("View on VN Club", wotd_url), ("View on Jiten", jiten_url)])
        return embed

    def _build_news_embed(
        self,
        today: date,
        source_counts: dict[str, int],
        total: int,
        *,
        is_daily: bool = False,
    ) -> fluxer.Embed:
        settings = get_bot_settings()
        news_url = f"{settings.frontend_url}/news/all/{today.isoformat()}/"
        icon_url = f"{settings.frontend_url}/assets/hikaru-icon2.webp"

        embed = create_embed(
            title=f"📰 Daily News Summary: {today.strftime('%b %d, %Y')}",
            description=f"**{total}** news item{'s' if total != 1 else ''} today",
            color=Colors.PRIMARY,
            footer_text="VN Club • Daily Spotlight" if is_daily else "VN Club",
            thumbnail_url=icon_url,
        )
        lines = []
        for source, count in sorted(source_counts.items(), key=lambda x: x[1], reverse=True):
            emoji = SOURCE_EMOJI.get(source, "📌")
            label = SOURCE_LABELS.get(source, source)
            lines.append(f"{emoji} **{label}**: {count}")
        embed.add_field(name="Sources", value="\n".join(lines), inline=False)
        append_links_field(embed, [("Read Today's News", news_url)])
        return embed

    # ── Scheduled posters ────────────────────────────────────────

    async def _check_and_post_votd(self, force: bool = False) -> str:
        today = date.today()
        redis_key = REDIS_KEY_VOTD.format(date=today.isoformat())
        cache = get_cache()
        if not force and await cache.exists(redis_key):
            return "VOTD already posted today (skipped)"
        channel = await self._resolve_channel(self._channel_id)
        if channel is None:
            return "No Fluxer daily channel configured"
        async with async_session_maker() as db:
            pick = await get_current(db)
            if not pick or not pick.visual_novel:
                return "No VOTD pick for today"
            tags = await get_vn_tags(db, pick.visual_novel.id, limit=5)
            devs = await get_vn_developers(db, pick.visual_novel.id)
        try:
            embed = self._build_votd_embed(pick, tags, devs, is_daily=True)
            await channel.send(embed=embed)
            if not force:
                await cache.set(redis_key, True, ttl=REDIS_TTL)
            return f"Posted VOTD: {pick.visual_novel.title}"
        except Exception as e:
            logger.error("Fluxer VOTD post failed: %s", e, exc_info=True)
            return f"Failed: {e}"

    async def _check_and_post_wotd(self, force: bool = False) -> str:
        today = date.today()
        redis_key = REDIS_KEY_WOTD.format(date=today.isoformat())
        cache = get_cache()
        if not force and await cache.exists(redis_key):
            return "WotD already posted today (skipped)"
        channel = await self._resolve_channel(self._wotd_channel_id or self._channel_id)
        if channel is None:
            return "No Fluxer WotD channel configured"
        async with async_session_maker() as db:
            pick = await wotd_get_current(db)
            if not pick:
                return "No WotD pick for today"
        try:
            embed = self._build_wotd_embed(pick, is_daily=True)
            await channel.send(embed=embed)
            if not force:
                await cache.set(redis_key, True, ttl=REDIS_TTL)
            word_info = (pick.cached_data or {}).get("word_info", {})
            word_text = strip_furigana(word_info.get("mainReading", {}).get("text", "?"))
            return f"Posted WotD: {word_text}"
        except Exception as e:
            logger.error("Fluxer WotD post failed: %s", e, exc_info=True)
            return f"Failed: {e}"

    async def _check_and_post_news(self, force: bool = False) -> str:
        today = date.today()
        redis_key = REDIS_KEY_NEWS.format(date=today.isoformat())
        cache = get_cache()
        if not force and await cache.exists(redis_key):
            return "News already posted today (skipped)"
        channel = await self._resolve_channel(self._channel_id)
        if channel is None:
            return "No Fluxer daily channel configured"
        async with async_session_maker() as db:
            result = await db.execute(
                select(NewsItem.source, func.count(NewsItem.id))
                .where(
                    and_(
                        cast(NewsItem.published_at, Date) == today,
                        NewsItem.is_hidden == False,  # noqa: E712
                    )
                )
                .group_by(NewsItem.source)
            )
            source_counts = {row[0]: row[1] for row in result.all()}
        total = sum(source_counts.values())
        if total == 0:
            return "No news items for today"
        try:
            embed = self._build_news_embed(today, source_counts, total, is_daily=True)
            await channel.send(embed=embed)
            if not force:
                await cache.set(redis_key, True, ttl=REDIS_TTL)
            return f"Posted news summary: {total} items"
        except Exception as e:
            logger.error("Fluxer news post failed: %s", e, exc_info=True)
            return f"Failed: {e}"

    async def _run_backup(self, force: bool = False) -> str:
        if not self._backup_channel_id:
            return "No Fluxer backup channel configured"
        channel = await self._resolve_channel(self._backup_channel_id)
        if channel is None:
            return "Fluxer backup channel not found"
        try:
            db_url = os.environ.get("DATABASE_URL", "")
            if not db_url:
                return "DATABASE_URL not set"
            parsed = make_url(db_url)
            env = {**os.environ, "PGPASSWORD": parsed.password or ""}
            result = subprocess.run(
                [
                    "pg_dump",
                    "-h", parsed.host or "db",
                    "-p", str(parsed.port or 5432),
                    "-U", parsed.username or "vndb",
                    "-d", parsed.database or "vndb_stats",
                    "-t", "shared_layouts",
                    "--data-only", "--inserts",
                ],
                capture_output=True,
                timeout=60,
                env=env,
            )
            if result.returncode != 0:
                err = result.stderr.decode()
                logger.error("Fluxer pg_dump failed: %s", err)
                return f"pg_dump failed: {err[:200]}"
            dump = re.sub(rb"^SET transaction_timeout = .*;\n", b"", result.stdout, flags=re.M)
            compressed = gzip.compress(dump)
            async with async_session_maker() as db:
                row_count = (await db.execute(text("SELECT COUNT(*) FROM shared_layouts"))).scalar_one()
            size_kb = len(compressed) / 1024
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
            filename = f"shared_layouts_{timestamp}.sql.gz"
            file = fluxer.File(io.BytesIO(compressed), filename=filename)
            await channel.send(
                content=f"**Backup**: {row_count} shared layouts, {size_kb:.1f} KB",
                file=file,
            )
            return f"Backup uploaded: {row_count} rows, {size_kb:.1f} KB"
        except Exception as e:
            logger.error("Fluxer backup failed: %s", e, exc_info=True)
            return f"Backup failed: {e}"

    # ── Public commands ──────────────────────────────────────────

    @Cog.command(name="vnotd")
    async def vnotd_command(self, ctx: fluxer.Message) -> None:
        async with async_session_maker() as db:
            pick = await get_or_select(db)
            if not pick or not pick.visual_novel:
                await ctx.reply("No VN of the Day is available right now.")
                return
            tags = await get_vn_tags(db, pick.visual_novel.id, limit=5)
            devs = await get_vn_developers(db, pick.visual_novel.id)
        await ctx.reply(embed=self._build_votd_embed(pick, tags, devs))

    @Cog.command(name="wotd")
    async def wotd_command(self, ctx: fluxer.Message) -> None:
        async with async_session_maker() as db:
            pick = await wotd_get_or_select(db)
            if not pick:
                await ctx.reply("No Word of the Day is available right now.")
                return
        await ctx.reply(embed=self._build_wotd_embed(pick))

    @Cog.command(name="news")
    async def news_command(self, ctx: fluxer.Message) -> None:
        today = date.today()
        async with async_session_maker() as db:
            result = await db.execute(
                select(NewsItem.source, func.count(NewsItem.id))
                .where(
                    and_(
                        cast(NewsItem.published_at, Date) == today,
                        NewsItem.is_hidden == False,  # noqa: E712
                    )
                )
                .group_by(NewsItem.source)
            )
            source_counts = {row[0]: row[1] for row in result.all()}
        total = sum(source_counts.values())
        if total == 0:
            await ctx.reply("No news items yet today.")
            return
        await ctx.reply(embed=self._build_news_embed(today, source_counts, total))


async def setup(bot: fluxer.Bot) -> None:
    await bot.add_cog(FluxerDailyPostsCog(bot))
