"""Standard Fluxer embed builders mirroring discord_bot/utils/embeds.py."""

from __future__ import annotations

from datetime import datetime, timezone

import fluxer

_EMBED_SPECIAL = frozenset("\\`*_~|[]")


def inert_text(text: str | None, limit: int | None = None) -> str:
    """Flatten a stored value into a single literal line safe for embeds."""
    if not text:
        return ""
    if limit is not None and len(text) > limit:
        text = text[:limit] + "..."
    out: list[str] = []
    for ch in text:
        if ord(ch) < 32:
            out.append(" ")
        elif ch in _EMBED_SPECIAL:
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


class Colors:
    """Standard embed hex colors (Fluxer embeds take int RGB)."""

    PRIMARY = 0x3B82F6
    SUCCESS = 0x10B981
    ERROR = 0xEF4444
    WARNING = 0xF59E0B
    INFO = 0x5865F2
    VOTD = 0x7C3AED
    MOVIE = 0xE11D48
    ROUDOKU = 0xD946EF


def create_embed(
    title: str,
    description: str | None = None,
    color: int = Colors.PRIMARY,
    footer_text: str | None = None,
    timestamp: datetime | None = None,
    thumbnail_url: str | None = None,
    url: str | None = None,
) -> fluxer.Embed:
    """Create a consistently styled Fluxer embed."""
    ts_str: str | None = None
    if timestamp is not None:
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        ts_str = timestamp.isoformat()

    embed = fluxer.Embed(
        title=title,
        description=description,
        color=color,
        url=url,
        timestamp=ts_str,
    )
    if footer_text:
        embed.set_footer(text=footer_text)
    if thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)
    return embed


def create_success_embed(title: str, description: str | None = None) -> fluxer.Embed:
    return create_embed(title=f"✅ {title}", description=description, color=Colors.SUCCESS)


def create_error_embed(
    title: str,
    description: str | None = None,
    suggestion: str | None = None,
) -> fluxer.Embed:
    full_description = description or ""
    if suggestion:
        full_description += f"\n\n**Suggestion:** {suggestion}"
    return create_embed(
        title=f"❌ {title}",
        description=full_description or None,
        color=Colors.ERROR,
    )


def create_warning_embed(title: str, description: str | None = None) -> fluxer.Embed:
    return create_embed(title=f"⚠️ {title}", description=description, color=Colors.WARNING)


def create_progress_embed(
    title: str,
    current: int,
    total: int,
    phase: str | None = None,
    extra_info: str | None = None,
) -> fluxer.Embed:
    percentage = (current / total * 100) if total > 0 else 0
    filled = int(percentage / 5)
    bar = "█" * filled + "░" * (20 - filled)
    parts = [
        f"**Progress:** `[{bar}]` {percentage:.1f}%",
        f"**Step:** {current}/{total}",
    ]
    if phase:
        parts.insert(0, f"**Phase:** {phase}")
    if extra_info:
        parts.append(f"\n{extra_info}")
    return create_embed(title=f"⏳ {title}", description="\n".join(parts), color=Colors.INFO)


def append_links_field(
    embed: fluxer.Embed,
    links: list[tuple[str, str]],
    *,
    name: str = "Links",
) -> fluxer.Embed:
    """Render link pairs as markdown links (Fluxer has no native button rows)."""
    valid = [(label, url) for label, url in links if url and url.startswith(("http://", "https://"))]
    if valid:
        embed.add_field(
            name=name,
            value=" · ".join(f"[{label}]({url})" for label, url in valid),
            inline=False,
        )
    return embed


def format_relative_time(dt: datetime) -> str:
    now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.utcnow()
    seconds = int((now - dt).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        minutes = seconds // 60
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    if seconds < 86400:
        hours = seconds // 3600
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = seconds // 86400
    return f"{days} day{'s' if days != 1 else ''} ago"
