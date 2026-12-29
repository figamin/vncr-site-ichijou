"""Public and admin help commands for Ichijou on Fluxer."""

from __future__ import annotations

import fluxer
from fluxer import Cog

from discord_bot.config import get_bot_settings
from discord_bot.fluxer_bot.embeds import Colors, create_embed
from discord_bot.fluxer_bot.permissions import require_admin


class FluxerHelpCog(Cog):
    """Public and admin command directory."""

    @Cog.command(name="help")
    async def help(self, ctx: fluxer.Message) -> None:
        p = get_bot_settings().fluxer_command_prefix
        embed = create_embed(
            title="📖 Ichijou Commands",
            description=(
                "Ichijou handles **Movie Night**, **Weekly Roudoku**, the **events calendar**, "
                "and the site's daily picks."
            ),
            color=Colors.INFO,
            footer_text="Ichijou · VN Club",
        )
        embed.add_field(
            name="🎬 Movie Night",
            value="\n".join([
                f"**{p}movie** `[plain]`: Show the next Movie Night selection",
                f"**{p}movie_nominate** `<query>`: Nominate a film for Movie Night",
                f"**{p}movie_vote** `[letter|remove|participants [letter]|mine]`: Vote or inspect standings",
            ]),
            inline=False,
        )
        embed.add_field(
            name="📚 Weekly Roudoku",
            value="\n".join([
                f"**{p}roudoku** `[plain]`: Show the VN the club is reading aloud next",
                f"**{p}roudoku_nominate** `<query|vndb_id>`: Nominate a short VN",
                f"**{p}roudoku_vote** `[letter|remove|participants [letter]|mine]`: Vote or inspect standings",
            ]),
            inline=False,
        )
        embed.add_field(
            name="🗓️ Calendar & daily picks",
            value="\n".join([
                f"**{p}events**: See upcoming VN Club events",
                f"**{p}vnotd**: See today's VN of the Day",
                f"**{p}wotd**: See today's Word of the Day",
                f"**{p}news**: See today's news summary",
            ]),
            inline=False,
        )
        embed.add_field(
            name="ℹ️ General",
            value=f"**{p}help**: Show this command directory",
            inline=False,
        )
        embed.add_field(
            name="🏆 VN of the Month / Season & reading club",
            value=(
                "Nominating and voting on the club's VNs, reading logs, and leaderboards "
                "are on the **Hikaru** bot; see its **/help**."
            ),
            inline=False,
        )
        await ctx.reply(embed=embed)

    @Cog.command(name="admin_help")
    async def admin_help(self, ctx: fluxer.Message) -> None:
        if not await require_admin(ctx):
            return
        p = get_bot_settings().fluxer_command_prefix
        embed = create_embed(
            title="🛠️ Ichijou Admin Commands",
            description="All commands below require your Fluxer ID in `FLUXER_ADMIN_USER_IDS`.",
            color=Colors.INFO,
            footer_text="Ichijou Admin · VN Club",
        )
        embed.add_field(
            name="System & Config",
            value="\n".join([
                f"**{p}manage_dashboard** `[overview|stats|imports|logs [level]]`",
                f"**{p}manage_settings** `[show|set <daily_channel|wotd_channel|backup_channel> <id|clear>]`",
                f"**{p}manage_test_daily** `[both|votd|wotd|news]`",
                f"**{p}manage_backup**",
                f"**{p}manage_event_sync** `[status|enable|disable|run]` *(Discord Guild Events)*",
            ]),
            inline=False,
        )
        embed.add_field(
            name="Daily Content & Moderation",
            value="\n".join([
                f"**{p}manage_vnotd** `[status|override <vn_id> [YYYY-MM-DD]|reroll|history]`",
                f"**{p}manage_wotd** `[status|override <word_id> [YYYY-MM-DD]|reroll|post_now|history]`",
                f"**{p}manage_imports** `[status|start|force|cancel|history [page]|logs <id>]`",
                f"**{p}manage_blacklist** `[status|add <vn_id> [reason]|list [page]|remove <vn_id>|run_auto|rules|add_rule <args>|toggle_rule <id>|delete_rule <id>]`",
                f"**{p}manage_news** `[list [page]|hidden [page]|refresh|hide <id>|unhide <id>]`",
                f"**{p}manage_announcements** `[list|create <title> | <content> [| <type>]|toggle <id>|delete <id>]`",
                f"**{p}manage_links** `[list [page]|filter <type>|delete <short_id>]`",
            ]),
            inline=False,
        )
        embed.add_field(
            name="Events, Movie Night & Roudoku",
            value="\n".join([
                f"**{p}manage_events** `[list|all|create|edit|toggle|delete]`",
                f"**{p}manage_movie_night** `[status|pick [letter]|reopen|new_vote|pause|resume|schedule|post_board|remove|votes|remove_vote|events|config]`",
                f"**{p}manage_roudoku** `[status|pick [letter]|reopen|new_round|pause|resume|schedule|post_board|add|remove|cover|votes|remove_vote|config]`",
            ]),
            inline=False,
        )
        await ctx.reply(embed=embed)


async def setup(bot: fluxer.Bot) -> None:
    await bot.add_cog(FluxerHelpCog(bot))
