"""Unit tests for Fluxer bot integration and cross-platform parity."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from discord_bot.config import BotSettings, get_bot_settings
from discord_bot.fluxer_bot.bot import FluxerVNClubBot
from discord_bot.fluxer_bot.embeds import (
    Colors,
    append_links_field,
    create_embed,
    create_error_embed,
    create_progress_embed,
    create_success_embed,
    inert_text,
)
from discord_bot.fluxer_bot.permissions import check_fluxer_vote_role, is_fluxer_admin
from discord_bot.platform_bridge import PlatformBridge


def test_bot_settings_fluxer_env(monkeypatch):
    monkeypatch.setenv("FLUXER_BOT_TOKEN", "  tok123  ")
    monkeypatch.setenv("FLUXER_GUILD_ID", "42")
    monkeypatch.setenv("FLUXER_ADMIN_USER_IDS", "10, 20, , 30")
    monkeypatch.setenv("FLUXER_COMMAND_PREFIX", "?")
    monkeypatch.setenv("FLUXER_API_URL", "https://selfhosted.example/api/v1")
    monkeypatch.setenv("FLUXER_LOG_WEBHOOK_URL", "https://hook.example/1")

    s = BotSettings()
    assert s.fluxer_token == "tok123"
    assert s.fluxer_guild_id == 42
    assert s.fluxer_admin_user_ids == [10, 20, 30]
    assert s.fluxer_command_prefix == "?"
    assert s.fluxer_api_url == "https://selfhosted.example/api/v1"
    assert s.fluxer_log_webhook_url == "https://hook.example/1"


def test_bot_settings_fluxer_defaults(monkeypatch):
    for var in (
        "FLUXER_BOT_TOKEN",
        "FLUXER_GUILD_ID",
        "FLUXER_ADMIN_USER_IDS",
        "FLUXER_COMMAND_PREFIX",
        "FLUXER_API_URL",
        "FLUXER_LOG_WEBHOOK_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    s = BotSettings()
    assert s.fluxer_token == ""
    assert s.fluxer_guild_id == 0
    assert s.fluxer_admin_user_ids == []
    assert s.fluxer_command_prefix == "!"
    assert s.fluxer_api_url is None
    assert s.fluxer_log_webhook_url == ""


def test_fluxer_embeds_and_links():
    e = create_embed("Title", "Desc", color=Colors.INFO, footer_text="foot")
    assert e.title == "Title"
    assert e.description == "Desc"
    assert e.color == Colors.INFO
    assert e.footer == {"text": "foot"}

    append_links_field(e, [("VNDB", "https://vndb.org/v17"), ("Bad", "javascript:alert(1)")])
    assert len(e.fields) == 1
    assert "[VNDB](https://vndb.org/v17)" in e.fields[0]["value"]
    assert "javascript:" not in e.fields[0]["value"]

    assert create_success_embed("Done").title.startswith("✅")
    assert create_error_embed("Oops", "why", suggestion="retry").color == Colors.ERROR
    assert "50.0%" in create_progress_embed("Job", 5, 10, phase="half").description
    assert inert_text("a[b]*c*\nd", limit=10) == r"a\[b\]\*c\* d"


def test_is_fluxer_admin(monkeypatch):
    get_bot_settings.cache_clear()
    monkeypatch.setenv("FLUXER_ADMIN_USER_IDS", "111,222")
    try:
        assert is_fluxer_admin(111) is True
        assert is_fluxer_admin(999) is False
    finally:
        get_bot_settings.cache_clear()


@pytest.mark.asyncio
async def test_check_fluxer_vote_role():
    ctx = SimpleNamespace(guild_id=100, author=SimpleNamespace(id=55))
    bot = SimpleNamespace(_http=SimpleNamespace(get_guild_member=AsyncMock(return_value={"roles": ["7", "9"]})))

    assert await check_fluxer_vote_role(bot, ctx, None, "Movie Night") is None
    assert await check_fluxer_vote_role(bot, ctx, 7, "Movie Night") is None
    err = await check_fluxer_vote_role(bot, ctx, 99, "Movie Night")
    assert err is not None and "99" in err


@pytest.mark.asyncio
async def test_process_commands_word_boundary_and_picker():
    bot = FluxerVNClubBot()
    called: list[tuple[str, str]] = []

    @bot.command(name="movie")
    async def movie_cmd(ctx, *, args: str = ""):
        called.append(("movie", args))

    @bot.command(name="movie_vote")
    async def movie_vote_cmd(ctx, *, args: str = ""):
        called.append(("movie_vote", args))

    def make_msg(content: str, user_id: int = 1, channel_id: int = 10):
        m = SimpleNamespace(
            content=content,
            author=SimpleNamespace(id=user_id, bot=False),
            channel_id=channel_id,
            reply=AsyncMock(),
        )
        return m

    # "!movies" must NOT trigger "!movie"
    await bot._process_commands(make_msg("!movies"))
    assert called == []

    # Case-insensitive + args
    await bot._process_commands(make_msg("!MOVIE plain"))
    assert called == [("movie", "plain")]

    # Longer command name matched cleanly
    await bot._process_commands(make_msg("!movie_vote A"))
    assert called[-1] == ("movie_vote", "A")

    # PendingPicker captures numeric replies and ignores commands
    picked: list[int] = []

    async def _on_pick(_msg, idx: int):
        picked.append(idx)

    bot.register_picker(10, 1, 3, _on_pick)
    await bot._process_commands(make_msg("2"))
    assert picked == [1]

    # Cancel clears picker
    bot.register_picker(10, 1, 3, _on_pick)
    cancel_msg = make_msg("cancel")
    await bot._process_commands(cancel_msg)
    cancel_msg.reply.assert_awaited_once()
    await bot._process_commands(make_msg("1"))
    assert picked == [1]


@pytest.mark.asyncio
async def test_platform_bridge_scheduler_and_user_resolution():
    discord_bot = SimpleNamespace(
        get_user=MagicMock(return_value=SimpleNamespace(name="d_alice")),
        fetch_user=AsyncMock(),
        get_cog=MagicMock(return_value=None),
    )
    fluxer_bot = SimpleNamespace(
        resolve_user_name=AsyncMock(return_value="f_bob"),
        get_cog=MagicMock(return_value=None),
    )

    bridge = PlatformBridge(discord_bot=discord_bot, fluxer_bot=fluxer_bot)
    assert bridge.is_primary_scheduler("discord") is True
    assert bridge.is_primary_scheduler("fluxer") is False
    assert await bridge.resolve_user_tag(1, "discord") == "d_alice"
    assert await bridge.resolve_user_tag(2, "fluxer") == "f_bob"
    # Second lookup hits TTL cache
    assert await bridge.resolve_user_tag(2, "fluxer") == "f_bob"
    assert fluxer_bot.resolve_user_name.await_count == 1

    fluxer_only = PlatformBridge(discord_bot=None, fluxer_bot=fluxer_bot)
    assert fluxer_only.is_primary_scheduler("fluxer") is True
    assert fluxer_only.is_primary_scheduler("discord") is False


@pytest.mark.asyncio
async def test_platform_bridge_refresh_fanout():
    fluxer_movie_cog = SimpleNamespace(refresh_vote_board=AsyncMock())
    fluxer_bot = SimpleNamespace(get_cog=MagicMock(return_value=fluxer_movie_cog))
    discord_bot = SimpleNamespace(get_cog=MagicMock(return_value=None))
    bridge = PlatformBridge(discord_bot=discord_bot, fluxer_bot=fluxer_bot)

    with patch("discord_bot.views.movie_vote.refresh_public_vote_message", new_callable=AsyncMock) as d_refresh:
        await bridge.refresh_movie_vote_boards(7)
        d_refresh.assert_awaited_once_with(discord_bot, 7, sync_other=False)
        fluxer_movie_cog.refresh_vote_board.assert_awaited_once_with(7)


@pytest.mark.asyncio
async def test_service_set_vote_message_fluxer_platform():
    from app.services import movie_night_service as mn
    from app.services import roudoku_service as rd

    movie_cycle = SimpleNamespace(message_id=1, channel_id=2, fluxer_message_id=None, fluxer_channel_id=None)
    db = SimpleNamespace(get=AsyncMock(return_value=movie_cycle), commit=AsyncMock())
    await mn.set_vote_message(db, 1, 999, platform="fluxer", channel_id=888)
    assert movie_cycle.fluxer_message_id == 999
    assert movie_cycle.fluxer_channel_id == 888
    assert movie_cycle.message_id == 1

    roudoku_cycle = SimpleNamespace(message_id=3, channel_id=4, fluxer_message_id=None, fluxer_channel_id=None)
    db2 = SimpleNamespace(get=AsyncMock(return_value=roudoku_cycle), commit=AsyncMock())
    await rd.set_vote_message(db2, 1, 777, platform="fluxer", channel_id=666)
    assert roudoku_cycle.fluxer_message_id == 777
    assert roudoku_cycle.fluxer_channel_id == 666
    assert roudoku_cycle.message_id == 3
