"""Import VNCR's VN-of-the-month/season and group-read winners from hikaru's SQLite into events.

Same-server, read-only: the worker mounts hikaru's data dir and this reads the
winners directly (no HTTP, no API key), upserts them into the events table, and
prunes winners hikaru no longer has. Enabled by mounting hikaru's data (the DB
path must exist); the source guild defaults to DISCORD_GUILD_ID, with
VNCR_GUILD_ID as an optional override.
"""

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from app.config import get_settings
from app.db.database import async_session_maker
from app.services import events_service

logger = logging.getLogger(__name__)

_STATUS_TO_TYPE = {
    "monthly": "vn_of_month",
    "seasonal": "vn_of_season",
    "group_read": "group_read",
}
_STATUS_LABEL = {
    "monthly": "VN of the Month",
    "seasonal": "VN of the Season",
    "group_read": "Group Read",
}

_OPTIONAL_COLS = (
    "start_date",
    "end_date",
    "duration_days",
    "estimated_hours",
    "discord_event_id",
    "cycle_id",
)


def is_enabled() -> bool:
    s = get_settings()
    # The mount is the opt-in: a real hikaru DB at the path enables it. The source
    # guild defaults to DISCORD_GUILD_ID, so no separate guild var is needed.
    return bool(s.hikaru_db_path) and os.path.exists(s.hikaru_db_path) and bool(s.hikaru_source_guild_id)


def _parse_iso_dt(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime, or None."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_valid_ym(value: str | None) -> bool:
    if not value or "-" not in str(value):
        return False
    parts = str(value).split("-")
    if len(parts) != 2:
        return False
    try:
        y, m = int(parts[0]), int(parts[1])
        return 1900 <= y <= 3000 and 1 <= m <= 12
    except ValueError:
        return False


def _month_bounds(start_ym: str, end_ym: str) -> tuple[datetime, datetime]:
    """All-day UTC range from 'YYYY-MM' start/end (end is the last minute)."""
    sy, sm = (int(x) for x in start_ym.split("-"))
    ey, em = (int(x) for x in end_ym.split("-"))
    start_at = datetime(sy, sm, 1, tzinfo=timezone.utc)
    nxt = (
        datetime(ey + 1, 1, 1, tzinfo=timezone.utc)
        if em == 12
        else datetime(ey, em + 1, 1, tzinfo=timezone.utc)
    )
    return start_at, nxt - timedelta(minutes=1)


def usable_winners(rows: list[tuple]) -> list[tuple]:
    """Winner rows the calendar can date: a known status and valid date/month bounds.

    Supports both legacy 9-tuple rows and 15-tuple rows (with group-read date columns).
    """
    usable: list[tuple] = []
    for r in rows:
        status = r[3]
        if status not in _STATUS_TO_TYPE:
            continue
        if status == "group_read":
            has_dates = len(r) >= 11 and _parse_iso_dt(r[9]) is not None and _parse_iso_dt(r[10]) is not None
            has_months = _is_valid_ym(r[1]) and _is_valid_ym(r[2])
            if has_dates or has_months:
                usable.append(r)
        else:
            if _is_valid_ym(r[1]) and _is_valid_ym(r[2]):
                usable.append(r)
    return usable


def _read_winners(path: str, guild_id: int) -> list[tuple]:
    # Read-only: never modifies hikaru's database.
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        cols = {row[1] for row in con.execute("PRAGMA table_info(vn_titles)").fetchall()}
        extra_select = ", ".join(
            f"t.{col}" if col in cols else f"NULL AS {col}"
            for col in _OPTIONAL_COLS
        )
        query = f"""
            SELECT t.vndb_id, t.start_month, t.end_month, t.status, t.title_cache,
                   c.title_ja, c.title_en, c.thumbnail_url, c.thumbnail_is_nsfw,
                   {extra_select}
            FROM vn_titles t
            LEFT JOIN vndb_cache c ON c.vndb_id = t.vndb_id
            WHERE t.guild_id = ? AND t.status IN ('monthly', 'seasonal', 'group_read')
        """
        return con.execute(query, (guild_id,)).fetchall()
    finally:
        con.close()


async def run_import() -> dict:
    """Mirror the configured guild's month/season/group-read winners into the calendar.

    Best-effort and idempotent: upsert by a stable external_key, then prune any
    hikaru-sourced events whose winner row is gone. VN-linked rows store vndb_id
    so the API composes the internal /vn/<id> link itself. A read that yields no
    usable winner at all is treated as no news rather than as a source that has
    emptied, so it neither writes nor prunes.
    """
    s = get_settings()
    if not is_enabled():
        logger.info("Hikaru import disabled (mount hikaru data via HIKARU_DATA_DIR; needs DISCORD_GUILD_ID or VNCR_GUILD_ID)")
        return {"enabled": False}

    guild_id = int(s.hikaru_source_guild_id)
    try:
        rows = await asyncio.to_thread(_read_winners, s.hikaru_db_path, guild_id)
    except Exception:
        logger.exception("Hikaru import: failed reading %s", s.hikaru_db_path)
        return {"enabled": True, "error": "read_failed"}

    winners = usable_winners(rows)
    if not winners:
        logger.warning(
            "Hikaru import: source guild has no monthly/seasonal/group_read winners in %s; "
            "calendar left unchanged (check the source guild id)",
            s.hikaru_db_path,
        )
        return {"enabled": True, "upserted": 0, "removed": 0, "source_empty": True}

    lanes: dict[str, set[str]] = {"monthly": set(), "seasonal": set(), "group_read": set()}
    upserted = 0
    async with async_session_maker() as db:
        for row in winners:
            vndb_id, start_m, end_m, status, title_cache, title_ja, title_en, thumb, is_nsfw = row[:9]
            start_date_raw = row[9] if len(row) > 9 else None
            end_date_raw = row[10] if len(row) > 10 else None
            duration_days = row[11] if len(row) > 11 else None
            estimated_hours = row[12] if len(row) > 12 else None
            discord_event_id = row[13] if len(row) > 13 else None
            cycle_id = row[14] if len(row) > 14 else None

            if status == "group_read":
                parsed_start = _parse_iso_dt(start_date_raw)
                parsed_end = _parse_iso_dt(end_date_raw)
                if parsed_start is not None and parsed_end is not None:
                    start_at, end_at = parsed_start, parsed_end
                else:
                    start_at, end_at = _month_bounds(start_m, end_m)
                dur_days = (
                    int(duration_days)
                    if duration_days is not None
                    else max(1, (end_at.date() - start_at.date()).days)
                )
                ext = f"hikaru:group_read:{guild_id}:{start_at.date().isoformat()}_{end_at.date().isoformat()}:{vndb_id}"
            else:
                start_at, end_at = _month_bounds(start_m, end_m)
                dur_days = None
                ext = f"hikaru:{status}:{guild_id}:{start_m}_{end_m}:{vndb_id}"

            label = _STATUS_LABEL[status]
            romaji = title_en or title_cache or title_ja or vndb_id
            full = f"{label}: {romaji}"
            extra: dict = {"vndb_id": vndb_id, "title_romaji": full, "source": "hikaru"}
            if title_ja:
                extra["title_jp"] = f"{label}: {title_ja}"
            if status == "group_read":
                extra["duration_days"] = dur_days
                if estimated_hours is not None:
                    extra["estimated_hours"] = float(estimated_hours)
                if cycle_id is not None:
                    extra["cycle_id"] = int(cycle_id)
                if discord_event_id is not None:
                    extra["discord_event_id"] = str(discord_event_id)

            await events_service.upsert_by_external_key(
                db,
                external_key=ext,
                event_type=_STATUS_TO_TYPE[status],
                title=full,
                start_at=start_at,
                end_at=end_at,
                all_day=True,
                image_url=(thumb or None) if not is_nsfw else None,  # skip NSFW covers
                created_by="hikaru",
                extra_data=extra,
            )
            lanes[status].add(ext)
            upserted += 1

        removed = 0
        for status, keys in lanes.items():
            removed += await events_service.reconcile_external(db, f"hikaru:{status}:{guild_id}:", keys)

    await events_service.invalidate_events_cache()
    logger.info("Hikaru import: upserted %d, removed %d stale", upserted, removed)
    return {"enabled": True, "upserted": upserted, "removed": removed}
