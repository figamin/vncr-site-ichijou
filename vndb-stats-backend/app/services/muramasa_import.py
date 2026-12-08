"""Import VNCR's group-read cycles and live reading progress from muramasa's SQLite into events.

Same-server, read-only: the worker mounts muramasa's data dir and reads
group_read_cycles, group_read_completions, and immersion_activities directly
(no HTTP, no API key), upserts them into the events table, and prunes stale
muramasa-sourced group_read rows.
"""

import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any

from app.config import get_settings
from app.db.database import async_session_maker
from app.services import events_service

logger = logging.getLogger(__name__)

DEFAULT_GROUP_READ_START_NUMBER = 14


def is_enabled() -> bool:
    s = get_settings()
    return bool(s.muramasa_db_path) and os.path.exists(s.muramasa_db_path) and bool(s.hikaru_source_guild_id)


def _parse_iso_dt(value: str | None) -> datetime | None:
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


def _read_start_number(config_path: str | None, guild_id: int) -> int:
    if not config_path or not os.path.exists(config_path):
        return DEFAULT_GROUP_READ_START_NUMBER
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        if isinstance(cfg, dict):
            guild_cfg = (cfg.get("guilds") or {}).get(str(guild_id)) or {}
            raw = guild_cfg.get("group_read_start_number")
            if raw is not None:
                val = int(raw)
                if val >= 1:
                    return val
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not read muramasa config %s: %s", config_path, exc)
    return DEFAULT_GROUP_READ_START_NUMBER


def _table_exists(con: sqlite3.Connection, table_name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _read_cycles_with_progress(db_path: str, guild_id: int, start_number: int) -> list[dict[str, Any]]:
    """Read active/completed group-read cycles and aggregate progress from muramasa's SQLite."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        if not _table_exists(con, "group_read_cycles"):
            return []

        has_immersion = _table_exists(con, "immersion_activities")
        has_completions = _table_exists(con, "group_read_completions")
        has_blacklist = _table_exists(con, "user_blacklist")

        blacklist_subquery = "SELECT user_id FROM user_blacklist" if has_blacklist else "SELECT NULL WHERE 0"

        cycle_rows = con.execute(
            """
            SELECT *,
                   (SELECT COUNT(*) FROM group_read_cycles c2
                    WHERE c2.guild_id = group_read_cycles.guild_id
                      AND c2.id <= group_read_cycles.id) AS cycle_ordinal
            FROM group_read_cycles
            WHERE guild_id = ? AND status IN ('active', 'completed')
            ORDER BY id DESC
            """,
            (str(guild_id),),
        ).fetchall()

        results: list[dict[str, Any]] = []
        for row in cycle_rows:
            c = dict(row)
            cycle_id = int(c["id"])
            vndb_id = c["vndb_id"]
            start_date = c["start_date"]
            end_date = c["end_date"]
            ordinal = int(c.get("cycle_ordinal") or cycle_id or 1)
            cycle_number = start_number + max(1, ordinal) - 1

            participant_set: set[str] = set()
            total_duration = 0
            total_characters = 0
            total_logs = 0

            if has_immersion:
                act_rows = con.execute(
                    f"""
                    SELECT
                        user_id,
                        COALESCE(SUM(duration), 0) AS duration,
                        COALESCE(SUM(CAST(json_extract(meta, '$.characters') AS INTEGER)), 0) AS characters,
                        COUNT(*) AS logs
                    FROM immersion_activities
                    WHERE deleted_at IS NULL
                      AND user_id NOT IN ({blacklist_subquery})
                      AND (
                          CAST(json_extract(meta, '$.group_read_cycle_id') AS INTEGER) = ?
                          OR (
                              media_type = 'visual_novel'
                              AND COALESCE(json_extract(meta, '$.vndb_id'), json_extract(meta, '$.vn.id')) = ?
                              AND datetime(date) >= datetime(?)
                              AND datetime(date) <= datetime(?)
                          )
                      )
                    GROUP BY user_id
                    """,
                    (cycle_id, vndb_id, start_date, end_date),
                ).fetchall()
                for ar in act_rows:
                    participant_set.add(str(ar["user_id"]))
                    total_duration += int(ar["duration"] or 0)
                    total_characters += int(ar["characters"] or 0)
                    total_logs += int(ar["logs"] or 0)

            completed_set: set[str] = set()
            if has_completions:
                comp_rows = con.execute(
                    f"""
                    SELECT user_id
                    FROM group_read_completions
                    WHERE cycle_id = ?
                      AND user_id NOT IN ({blacklist_subquery})
                    """,
                    (cycle_id,),
                ).fetchall()
                for cr in comp_rows:
                    uid = str(cr["user_id"])
                    completed_set.add(uid)
                    participant_set.add(uid)

            c["cycle_number"] = cycle_number
            c["participant_count"] = len(participant_set)
            c["completed_count"] = len(completed_set)
            c["total_duration_seconds"] = total_duration
            c["total_characters"] = total_characters
            c["total_logs"] = total_logs
            results.append(c)

        return results
    finally:
        con.close()


async def run_import() -> dict:
    """Mirror muramasa's group-read cycles and progress into the events table."""
    s = get_settings()
    if not is_enabled():
        logger.info("Muramasa import disabled (mount muramasa data via MURAMASA_DATA_DIR; needs DISCORD_GUILD_ID or VNCR_GUILD_ID)")
        return {"enabled": False}

    guild_id = int(s.hikaru_source_guild_id)
    start_number = _read_start_number(s.muramasa_config_path, guild_id)
    try:
        cycles = await asyncio.to_thread(_read_cycles_with_progress, s.muramasa_db_path, guild_id, start_number)
    except Exception:
        logger.exception("Muramasa import: failed reading %s", s.muramasa_db_path)
        return {"enabled": True, "error": "read_failed"}

    usable = [
        c for c in cycles
        if c.get("vndb_id") and _parse_iso_dt(c.get("start_date")) is not None and _parse_iso_dt(c.get("end_date")) is not None
    ]
    if not usable:
        logger.warning(
            "Muramasa import: no usable group_read_cycles in %s; calendar left unchanged",
            s.muramasa_db_path,
        )
        return {"enabled": True, "upserted": 0, "removed": 0, "source_empty": True}

    keys: set[str] = set()
    upserted = 0
    async with async_session_maker() as db:
        for c in usable:
            cycle_id = int(c["id"])
            vndb_id = str(c["vndb_id"])
            title_raw = str(c.get("title") or vndb_id)
            start_at = _parse_iso_dt(c["start_date"])
            end_at = _parse_iso_dt(c["end_date"])
            assert start_at is not None and end_at is not None

            ext = f"muramasa:group_read:{guild_id}:{cycle_id}"
            extra: dict[str, Any] = {
                "vndb_id": vndb_id,
                "source": "muramasa",
                "cycle_id": cycle_id,
                "cycle_number": int(c["cycle_number"]),
                "cycle_status": str(c.get("status") or "active"),
                "duration_days": int(c.get("duration_days") or max(1, (end_at.date() - start_at.date()).days)),
                "participant_count": int(c["participant_count"]),
                "completed_count": int(c["completed_count"]),
                "total_duration_seconds": int(c["total_duration_seconds"]),
                "total_characters": int(c["total_characters"]),
                "total_logs": int(c["total_logs"]),
            }
            if c.get("estimated_hours") is not None:
                extra["estimated_hours"] = float(c["estimated_hours"])
            if c.get("hikaru_cycle_id") is not None:
                extra["hikaru_cycle_id"] = int(c["hikaru_cycle_id"])
            if c.get("discord_event_id") is not None:
                extra["discord_event_id"] = str(c["discord_event_id"])

            await events_service.upsert_by_external_key(
                db,
                external_key=ext,
                event_type="group_read",
                title=f"Group Read: {title_raw}",
                start_at=start_at,
                end_at=end_at,
                all_day=True,
                created_by="muramasa",
                extra_data=extra,
            )
            keys.add(ext)
            upserted += 1

        removed = await events_service.reconcile_external(db, f"muramasa:group_read:{guild_id}:", keys)

    await events_service.invalidate_events_cache()
    logger.info("Muramasa import: upserted %d, removed %d stale", upserted, removed)
    return {"enabled": True, "upserted": upserted, "removed": removed}
