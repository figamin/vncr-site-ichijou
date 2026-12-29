"""Admin management commands for Ichijou on Fluxer (feature parity with Discord panels)."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

import fluxer
import psutil
from fluxer import Cog
from sqlalchemy import desc, func, select

from app.core.cache import get_cache
from app.db.database import async_session_maker
from app.db.models import (
    Announcement,
    AppLog,
    BotConfig,
    CoverBlacklist,
    CoverBlacklistConfig,
    ImportLog,
    ImportRun,
    NewsItem,
    SharedLayout,
    VisualNovel,
)
from app.services import vn_of_the_day_service as votd
from app.services import word_of_the_day_service as wotd
from app.services.jiten_client import strip_furigana
from discord_bot.fluxer_bot.cogs.daily_posts import (
    CONFIG_FLUXER_BACKUP_CHANNEL,
    CONFIG_FLUXER_DAILY_CHANNEL,
    CONFIG_FLUXER_WOTD_CHANNEL,
)
from discord_bot.fluxer_bot.embeds import (
    Colors,
    create_embed,
    create_error_embed,
    create_success_embed,
    inert_text,
)
from discord_bot.fluxer_bot.permissions import require_admin

logger = logging.getLogger(__name__)


class FluxerAdminCog(Cog):
    """Admin commands covering dashboard, settings, daily picks, imports, blacklist, news, announcements, links, and event sync."""

    @Cog.command(name="manage_dashboard")
    async def manage_dashboard(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split()
        tab = parts[0].lower() if parts else "overview"

        if tab == "stats":
            async with async_session_maker() as db:
                vn_count = (await db.execute(select(func.count(VisualNovel.id)))).scalar_one()
                news_count = (await db.execute(select(func.count(NewsItem.id)))).scalar_one()
                bl_count = (await db.execute(select(func.count(CoverBlacklist.id)))).scalar_one()
                ann_count = (await db.execute(select(func.count(Announcement.id)))).scalar_one()
                link_count = (await db.execute(select(func.count(SharedLayout.id)))).scalar_one()
            embed = create_embed("📊 Database Stats", color=Colors.INFO)
            embed.add_field(name="Visual Novels", value=f"{vn_count:,}", inline=True)
            embed.add_field(name="News Items", value=f"{news_count:,}", inline=True)
            embed.add_field(name="Blacklisted Covers", value=f"{bl_count:,}", inline=True)
            embed.add_field(name="Announcements", value=f"{ann_count:,}", inline=True)
            embed.add_field(name="Shared Links", value=f"{link_count:,}", inline=True)
            await ctx.reply(embed=embed)
            return

        if tab == "imports":
            async with async_session_maker() as db:
                rows = (
                    await db.execute(select(ImportRun).order_by(desc(ImportRun.started_at)).limit(5))
                ).scalars().all()
            lines = [
                f"`#{r.id}` **{r.status}** · {r.run_type or 'full'} · {r.started_at.strftime('%Y-%m-%d %H:%M') if r.started_at else '?'}"
                for r in rows
            ]
            await ctx.reply(embed=create_embed("📥 Recent Imports", "\n".join(lines) or "_None._", color=Colors.INFO))
            return

        if tab == "logs":
            level = parts[1].upper() if len(parts) > 1 else None
            async with async_session_maker() as db:
                stmt = select(AppLog).order_by(desc(AppLog.created_at)).limit(12)
                if level:
                    stmt = stmt.where(AppLog.level == level)
                rows = (await db.execute(stmt)).scalars().all()
            lines = [
                f"`{r.level}` {r.created_at.strftime('%H:%M:%S') if r.created_at else ''} {inert_text(r.message, 100)}"
                for r in rows
            ]
            await ctx.reply(embed=create_embed("📜 Recent Logs", "\n".join(lines) or "_No logs._", color=Colors.INFO))
            return

        # Default: overview
        mem = psutil.virtual_memory()
        cpu = psutil.cpu_percent(interval=0.1)
        disk = psutil.disk_usage("/")
        embed = create_embed("🖥️ System Dashboard", color=Colors.INFO)
        embed.add_field(name="CPU", value=f"{cpu:.1f}%", inline=True)
        embed.add_field(name="Memory", value=f"{mem.percent:.1f}% ({mem.used // (1024**2)} MB)", inline=True)
        embed.add_field(name="Disk", value=f"{disk.percent:.1f}%", inline=True)
        await ctx.reply(embed=embed)

    @Cog.command(name="manage_settings")
    async def manage_settings(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split()
        action = parts[0].lower() if parts else "show"
        mapping = {
            "daily_channel": CONFIG_FLUXER_DAILY_CHANNEL,
            "wotd_channel": CONFIG_FLUXER_WOTD_CHANNEL,
            "backup_channel": CONFIG_FLUXER_BACKUP_CHANNEL,
        }
        if action == "set" and len(parts) >= 3 and parts[1].lower() in mapping:
            key_alias = parts[1].lower()
            raw_val = parts[2].strip()
            val = "" if raw_val.lower() == "clear" else raw_val
            if val and not val.isdigit():
                await ctx.reply(embed=create_error_embed("Invalid Channel ID", "Provide a numeric channel ID or `clear`."))
                return
            db_key = mapping[key_alias]
            async with async_session_maker() as db:
                row = await db.get(BotConfig, db_key)
                if row:
                    row.value = val
                    row.updated_at = datetime.now(timezone.utc)
                else:
                    db.add(BotConfig(key=db_key, value=val))
                await db.commit()
            cog = self.bot.get_cog("FluxerDailyPostsCog")
            if cog is not None:
                await cog._load_channel_ids()
            await ctx.reply(embed=create_success_embed("Settings Updated", f"`{key_alias}` → `{val or '(cleared)'}`"))
            return

        async with async_session_maker() as db:
            rows = (await db.execute(select(BotConfig).where(BotConfig.key.in_(mapping.values())))).scalars().all()
            cfg = {r.key: r.value for r in rows}
        embed = create_embed("⚙️ Fluxer Bot Settings", color=Colors.INFO)
        for alias, db_key in mapping.items():
            v = cfg.get(db_key)
            embed.add_field(name=alias, value=f"`{v}`" if v else "Not set", inline=False)
        await ctx.reply(embed=embed)

    @Cog.command(name="manage_test_daily")
    async def manage_test_daily(self, ctx: fluxer.Message, *, post: str = "both") -> None:
        if not await require_admin(ctx):
            return
        cog = self.bot.get_cog("FluxerDailyPostsCog")
        if cog is None:
            await ctx.reply(embed=create_error_embed("Error", "Fluxer daily posts cog not loaded."))
            return
        choice = post.strip().lower() or "both"
        results = []
        if choice in ("both", "votd"):
            results.append(await cog._check_and_post_votd(force=True))
        if choice in ("both", "wotd"):
            results.append(await cog._check_and_post_wotd(force=True))
        if choice in ("both", "news"):
            results.append(await cog._check_and_post_news(force=True))
        await ctx.reply("\n".join(results) or "Nothing to post.")

    @Cog.command(name="manage_backup")
    async def manage_backup(self, ctx: fluxer.Message) -> None:
        if not await require_admin(ctx):
            return
        cog = self.bot.get_cog("FluxerDailyPostsCog")
        if cog is None:
            await ctx.reply(embed=create_error_embed("Error", "Fluxer daily posts cog not loaded."))
            return
        await ctx.reply(await cog._run_backup(force=True))

    @Cog.command(name="manage_vnotd")
    async def manage_vnotd(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split()
        action = parts[0].lower() if parts else "status"

        if action == "override" and len(parts) >= 2:
            vn_id = parts[1].strip()
            if vn_id.isdigit():
                vn_id = f"v{vn_id}"
            target_date = date.today() + timedelta(days=1)
            if len(parts) >= 3:
                try:
                    target_date = date.fromisoformat(parts[2])
                except ValueError:
                    await ctx.reply(embed=create_error_embed("Invalid Date", "Use `YYYY-MM-DD`."))
                    return
            async with async_session_maker() as db:
                pick = await votd.set_override(db, vn_id, target_date, admin_name=f"fluxer:{ctx.author.id}")
            if not pick:
                await ctx.reply(embed=create_error_embed("Not Found", f"VN `{vn_id}` not found."))
                return
            if target_date == date.today():
                await get_cache().delete("vn_of_the_day:current")
            await ctx.reply(embed=create_success_embed("VOTD Override", f"{target_date}: **{pick.visual_novel.title}** (`{vn_id}`)"))
            return

        if action == "reroll":
            async with async_session_maker() as db:
                pick = await votd.reroll_today(db)
            if not pick or not pick.visual_novel:
                await ctx.reply(embed=create_error_embed("Reroll Failed", "No eligible VN found."))
                return
            await get_cache().delete("vn_of_the_day:current")
            await ctx.reply(embed=create_success_embed("VOTD Rerolled", f"Today: **{pick.visual_novel.title}** (`{pick.visual_novel.id}`)"))
            return

        if action == "history":
            async with async_session_maker() as db:
                picks = await votd.get_history(db, limit=10)
            lines = [
                f"**{p.date}** — {p.visual_novel.title} (`{p.visual_novel.id}`){' *(override)*' if p.is_override else ''}"
                for p in picks
                if p.visual_novel
            ]
            await ctx.reply(embed=create_embed("📜 VOTD History", "\n".join(lines) or "_None._", color=Colors.VOTD))
            return

        async with async_session_maker() as db:
            pick = await votd.get_or_select(db)
        if not pick or not pick.visual_novel:
            await ctx.reply(embed=create_embed("VN of the Day", "No pick selected yet.", color=Colors.VOTD))
            return
        await ctx.reply(
            embed=create_embed(
                f"VN of the Day — {pick.date}",
                f"**{pick.visual_novel.title}** (`{pick.visual_novel.id}`)",
                color=Colors.VOTD,
                footer_text="Override" if pick.is_override else "Auto-selected",
            )
        )

    @Cog.command(name="manage_wotd")
    async def manage_wotd(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split()
        action = parts[0].lower() if parts else "status"

        if action == "override" and len(parts) >= 2 and parts[1].isdigit():
            word_id = int(parts[1])
            target_date = date.today() + timedelta(days=1)
            if len(parts) >= 3:
                try:
                    target_date = date.fromisoformat(parts[2])
                except ValueError:
                    await ctx.reply(embed=create_error_embed("Invalid Date", "Use `YYYY-MM-DD`."))
                    return
            async with async_session_maker() as db:
                pick = await wotd.set_override(db, word_id, target_date, admin_name=f"fluxer:{ctx.author.id}")
            if not pick:
                await ctx.reply(embed=create_error_embed("Failed", f"Could not fetch word `{word_id}`."))
                return
            if target_date == date.today():
                await get_cache().delete("word_of_the_day:current")
            word = strip_furigana(((pick.cached_data or {}).get("word_info", {})).get("mainReading", {}).get("text", "?"))
            await ctx.reply(embed=create_success_embed("WOTD Override", f"{target_date}: **{word}** (`{word_id}`)"))
            return

        if action == "reroll":
            async with async_session_maker() as db:
                pick = await wotd.reroll_today(db)
            if not pick:
                await ctx.reply(embed=create_error_embed("Reroll Failed", "No eligible word found."))
                return
            await get_cache().delete("word_of_the_day:current")
            word = strip_furigana(((pick.cached_data or {}).get("word_info", {})).get("mainReading", {}).get("text", "?"))
            await ctx.reply(embed=create_success_embed("WOTD Rerolled", f"Today: **{word}**"))
            return

        if action == "post_now":
            cog = self.bot.get_cog("FluxerDailyPostsCog")
            if cog is None:
                await ctx.reply(embed=create_error_embed("Error", "Daily posts cog not loaded."))
                return
            await ctx.reply(await cog._check_and_post_wotd(force=True))
            return

        if action == "history":
            async with async_session_maker() as db:
                picks = await wotd.get_history(db, limit=10)
            lines = [
                f"**{p.date}** | {strip_furigana(((p.cached_data or {}).get('word_info', {})).get('mainReading', {}).get('text', '?'))} (`{p.word_id}`)"
                for p in picks
            ]
            await ctx.reply(embed=create_embed("📜 WOTD History", "\n".join(lines) or "_None._", color=Colors.SUCCESS))
            return

        async with async_session_maker() as db:
            pick = await wotd.get_or_select(db)
        if not pick:
            await ctx.reply(embed=create_embed("Word of the Day", "No word selected yet.", color=Colors.SUCCESS))
            return
        word = strip_furigana(((pick.cached_data or {}).get("word_info", {})).get("mainReading", {}).get("text", "?"))
        await ctx.reply(
            embed=create_embed(
                f"Word of the Day | {pick.date}",
                f"**{word}** (`{pick.word_id}`)",
                color=Colors.SUCCESS,
            )
        )

    @Cog.command(name="manage_imports")
    async def manage_imports(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split()
        action = parts[0].lower() if parts else "status"

        if action == "history":
            async with async_session_maker() as db:
                rows = (
                    await db.execute(select(ImportRun).order_by(desc(ImportRun.started_at)).limit(10))
                ).scalars().all()
            lines = [
                f"`#{r.id}` **{r.status}** · {r.run_type or 'full'} · {r.started_at.strftime('%Y-%m-%d %H:%M') if r.started_at else '?'}"
                for r in rows
            ]
            await ctx.reply(embed=create_embed("📜 Import History", "\n".join(lines) or "_None._", color=Colors.INFO))
            return

        if action == "logs" and len(parts) >= 2 and parts[1].isdigit():
            imp_id = int(parts[1])
            async with async_session_maker() as db:
                rows = (
                    await db.execute(
                        select(ImportLog)
                        .where(ImportLog.run_id == imp_id)
                        .order_by(desc(ImportLog.created_at))
                        .limit(12)
                    )
                ).scalars().all()
            if not rows:
                await ctx.reply(embed=create_error_embed("Not Found", f"No logs found for import `#{imp_id}`."))
                return
            details = "\n".join(f"`{r.level}` {inert_text(r.message, 100)}" for r in rows)
            await ctx.reply(embed=create_embed(f"Import #{imp_id} Logs", details, color=Colors.INFO))
            return

        if action in ("start", "force"):
            from app.services.import_trigger import trigger_import

            try:
                msg = await trigger_import(force=(action == "force"))
                await ctx.reply(embed=create_success_embed("Import Triggered", str(msg)))
            except Exception as e:
                await ctx.reply(embed=create_error_embed("Import Trigger Failed", str(e)))
            return

        if action == "cancel":
            async with async_session_maker() as db:
                row = (
                    await db.execute(
                        select(ImportRun)
                        .where(ImportRun.status.in_(["running", "pending"]))
                        .order_by(desc(ImportRun.started_at))
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if not row:
                    await ctx.reply(embed=create_error_embed("No Active Import", "Nothing running to cancel."))
                    return
                row.status = "cancelled"
                await db.commit()
            await ctx.reply(embed=create_success_embed("Import Cancelled", f"Marked import `#{row.id}` as cancelled."))
            return

        async with async_session_maker() as db:
            row = (
                await db.execute(select(ImportRun).order_by(desc(ImportRun.started_at)).limit(1))
            ).scalar_one_or_none()
        if not row:
            await ctx.reply(embed=create_embed("Imports", "No imports recorded yet.", color=Colors.INFO))
            return
        await ctx.reply(
            embed=create_embed(
                "📥 Latest Import",
                f"`#{row.id}` **{row.status}** ({row.run_type or 'full'})\nStarted: {row.started_at}",
                color=Colors.INFO,
            )
        )

    @Cog.command(name="manage_blacklist")
    async def manage_blacklist(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split(None, 2) if args.strip() else ["status"]
        action = parts[0].lower()

        if action == "add" and len(parts) >= 2:
            vn_id = parts[1] if parts[1].startswith("v") else f"v{parts[1]}"
            reason = parts[2] if len(parts) > 2 else "Manual blacklist via Fluxer"
            async with async_session_maker() as db:
                existing = (
                    await db.execute(select(CoverBlacklist).where(CoverBlacklist.vn_id == vn_id))
                ).scalar_one_or_none()
                if existing:
                    await ctx.reply(embed=create_error_embed("Already Listed", f"`{vn_id}` is already blacklisted."))
                    return
                db.add(CoverBlacklist(vn_id=vn_id, reason=reason, source="manual"))
                await db.commit()
            await ctx.reply(embed=create_success_embed("Blacklisted", f"Added `{vn_id}` ({reason})."))
            return

        if action == "remove" and len(parts) >= 2:
            vn_id = parts[1] if parts[1].startswith("v") else f"v{parts[1]}"
            async with async_session_maker() as db:
                row = (
                    await db.execute(select(CoverBlacklist).where(CoverBlacklist.vn_id == vn_id))
                ).scalar_one_or_none()
                if not row:
                    await ctx.reply(embed=create_error_embed("Not Found", f"`{vn_id}` not in blacklist."))
                    return
                await db.delete(row)
                await db.commit()
            await ctx.reply(embed=create_success_embed("Removed", f"Removed `{vn_id}` from blacklist."))
            return

        if action == "list":
            async with async_session_maker() as db:
                rows = (
                    await db.execute(select(CoverBlacklist).order_by(desc(CoverBlacklist.created_at)).limit(20))
                ).scalars().all()
            lines = [f"`{r.vn_id}` · {r.source or 'manual'} · {inert_text(r.reason, 60)}" for r in rows]
            await ctx.reply(embed=create_embed("🚫 Blacklist Entries", "\n".join(lines) or "_Empty._", color=Colors.WARNING))
            return

        if action == "rules":
            async with async_session_maker() as db:
                rows = (await db.execute(select(CoverBlacklistConfig).order_by(CoverBlacklistConfig.id))).scalars().all()
            lines = [f"`#{r.id}` {'✅' if r.enabled else '⏸'} **{r.rule_type}**" for r in rows]
            await ctx.reply(embed=create_embed("📖 Blacklist Rules", "\n".join(lines) or "_No rules._", color=Colors.INFO))
            return

        if action == "toggle_rule" and len(parts) >= 2 and parts[1].isdigit():
            async with async_session_maker() as db:
                rule = await db.get(CoverBlacklistConfig, int(parts[1]))
                if not rule:
                    await ctx.reply(embed=create_error_embed("Not Found", f"Rule `#{parts[1]}` not found."))
                    return
                rule.enabled = not bool(rule.enabled)
                await db.commit()
            await ctx.reply(embed=create_success_embed("Rule Toggled", f"Rule `#{rule.id}` is now **{'active' if rule.enabled else 'inactive'}**."))
            return

        if action == "delete_rule" and len(parts) >= 2 and parts[1].isdigit():
            async with async_session_maker() as db:
                rule = await db.get(CoverBlacklistConfig, int(parts[1]))
                if not rule:
                    await ctx.reply(embed=create_error_embed("Not Found", f"Rule `#{parts[1]}` not found."))
                    return
                await db.delete(rule)
                await db.commit()
            await ctx.reply(embed=create_success_embed("Rule Deleted", f"Deleted rule `#{parts[1]}`."))
            return

        async with async_session_maker() as db:
            total = (await db.execute(select(func.count(CoverBlacklist.id)))).scalar_one()
            rules = (await db.execute(select(func.count(CoverBlacklistConfig.id)))).scalar_one()
        await ctx.reply(
            embed=create_embed(
                "🚫 Cover Blacklist",
                f"**Entries:** {total:,}\n**Rules:** {rules:,}",
                color=Colors.INFO,
            )
        )

    @Cog.command(name="manage_news")
    async def manage_news(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split()
        action = parts[0].lower() if parts else "list"

        if action in ("hide", "unhide") and len(parts) >= 2 and parts[1].isdigit():
            nid = int(parts[1])
            async with async_session_maker() as db:
                item = await db.get(NewsItem, nid)
                if not item:
                    await ctx.reply(embed=create_error_embed("Not Found", f"News item `#{nid}` not found."))
                    return
                item.is_hidden = action == "hide"
                await db.commit()
            await ctx.reply(embed=create_success_embed("Updated", f"News `#{nid}` is now **{'hidden' if item.is_hidden else 'visible'}**."))
            return

        show_hidden = action == "hidden"
        async with async_session_maker() as db:
            rows = (
                await db.execute(
                    select(NewsItem)
                    .where(NewsItem.is_hidden == show_hidden)
                    .order_by(desc(NewsItem.published_at))
                    .limit(15)
                )
            ).scalars().all()
        lines = [f"`#{r.id}` [{r.source}] {inert_text(r.title, 70)}" for r in rows]
        await ctx.reply(
            embed=create_embed(
                "📰 Hidden News" if show_hidden else "📰 Recent News",
                "\n".join(lines) or "_None._",
                color=Colors.PRIMARY,
            )
        )

    @Cog.command(name="manage_announcements")
    async def manage_announcements(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split(None, 1) if args.strip() else ["list"]
        action = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if action == "create":
            fields = [f.strip() for f in rest.split("|")]
            if len(fields) < 2:
                await ctx.reply(
                    embed=create_error_embed(
                        "Usage",
                        "`!manage_announcements create <title> | <content> [| <type>]`",
                    )
                )
                return
            ann_type = fields[2] if len(fields) > 2 else "info"
            async with async_session_maker() as db:
                ann = Announcement(title=fields[0], content=fields[1], announcement_type=ann_type, is_active=True)
                db.add(ann)
                await db.commit()
                await db.refresh(ann)
            await ctx.reply(embed=create_success_embed("Announcement Created", f"`#{ann.id}` **{ann.title}**"))
            return

        if action in ("toggle", "delete") and rest.isdigit():
            aid = int(rest)
            async with async_session_maker() as db:
                ann = await db.get(Announcement, aid)
                if not ann:
                    await ctx.reply(embed=create_error_embed("Not Found", f"Announcement `#{aid}` not found."))
                    return
                if action == "toggle":
                    ann.is_active = not bool(ann.is_active)
                    await db.commit()
                    await ctx.reply(embed=create_success_embed("Toggled", f"`#{aid}` is now **{'active' if ann.is_active else 'inactive'}**."))
                else:
                    await db.delete(ann)
                    await db.commit()
                    await ctx.reply(embed=create_success_embed("Deleted", f"Deleted announcement `#{aid}`."))
            return

        async with async_session_maker() as db:
            rows = (
                await db.execute(select(Announcement).order_by(desc(Announcement.created_at)).limit(15))
            ).scalars().all()
        lines = [f"`#{r.id}` {'✅' if r.is_active else '⏸'} **{inert_text(r.title, 60)}**" for r in rows]
        await ctx.reply(embed=create_embed("📢 Announcements", "\n".join(lines) or "_None._", color=Colors.INFO))

    @Cog.command(name="manage_links")
    async def manage_links(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        parts = args.strip().split()
        action = parts[0].lower() if parts else "list"

        if action == "delete" and len(parts) >= 2:
            sid = parts[1].strip()
            async with async_session_maker() as db:
                row = (
                    await db.execute(select(SharedLayout).where(SharedLayout.short_id == sid))
                ).scalar_one_or_none()
                if not row:
                    await ctx.reply(embed=create_error_embed("Not Found", f"Link `{sid}` not found."))
                    return
                await db.delete(row)
                await db.commit()
            await ctx.reply(embed=create_success_embed("Link Deleted", f"Deleted shared link `{sid}`."))
            return

        filter_type = parts[1].lower() if (action == "filter" and len(parts) >= 2) else None
        async with async_session_maker() as db:
            stmt = select(SharedLayout).order_by(desc(SharedLayout.created_at)).limit(15)
            if filter_type:
                stmt = stmt.where(SharedLayout.layout_type == filter_type)
            rows = (await db.execute(stmt)).scalars().all()
        lines = [f"`{r.short_id}` ({r.layout_type}) · {inert_text(r.title or 'untitled', 50)}" for r in rows]
        await ctx.reply(embed=create_embed("🔗 Shared Links", "\n".join(lines) or "_None._", color=Colors.INFO))

    @Cog.command(name="manage_event_sync")
    async def manage_event_sync(self, ctx: fluxer.Message, *, args: str = "") -> None:
        if not await require_admin(ctx):
            return
        action = args.strip().lower() or "status"
        bridge = getattr(self.bot, "bridge", None)
        discord_bot = getattr(bridge, "discord_bot", None) if bridge else None
        mirror = discord_bot.get_cog("EventMirrorCog") if discord_bot else None
        if mirror is None:
            await ctx.reply(
                embed=create_embed(
                    "📅 Event Sync (Discord Guild Events)",
                    "Native scheduled events are a Discord-only feature and the Discord bot is not connected in this process.",
                    color=Colors.WARNING,
                )
            )
            return
        if action == "run":
            await mirror._reconcile()
            await ctx.reply(embed=create_success_embed("Event Sync Ran", str(mirror.last_status)))
            return
        if action in ("enable", "disable"):
            val = "1" if action == "enable" else "0"
            async with async_session_maker() as db:
                row = await db.get(BotConfig, "event_mirror_enabled")
                if row:
                    row.value = val
                else:
                    db.add(BotConfig(key="event_mirror_enabled", value=val))
                await db.commit()
            await mirror.load_config()
            await ctx.reply(embed=create_success_embed("Event Sync Updated", f"Enabled: **{mirror.enabled}**"))
            return
        await ctx.reply(
            embed=create_embed(
                "📅 Event Sync Status",
                f"**Enabled:** {mirror.enabled}\n**Last status:** {mirror.last_status}",
                color=Colors.INFO,
            )
        )


async def setup(bot: fluxer.Bot) -> None:
    await bot.add_cog(FluxerAdminCog(bot))
