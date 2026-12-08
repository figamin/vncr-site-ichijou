"""Service for the unified club calendar (events table).

Read paths feed the public calendar; write paths are used by the admin API and
the Discord bot. Bot-pushed rows carry a stable external_key so re-pushes upsert
in place; reconcile_external() lets a source prune rows it no longer owns.
"""

import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, func, and_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import get_cache
from app.db.models import Event, VisualNovel
from app.services import recurring_events

logger = logging.getLogger(__name__)

EVENTS_UPCOMING_KEY = "events:upcoming"
EVENTS_GROUP_READS_KEY = "events:group_reads"

# Event types the public history listing covers: every stored row that names a pick
# the club actually made. Recurring placeholders are computed rather than stored and
# name no title, so they have no place in a history.
HISTORY_TYPES = ("group_read", "vn_of_month", "vn_of_season", "roudoku", "movie_night")

# Event types that have a weekly placeholder to suppress in recurring_events.
_SESSION_TYPES = ("movie_night", "roudoku")
# A session can sit this far from its usual weekday and still own the slot, so the
# rendered window has to be searched this much wider to find one that moved past
# its edge (across a month boundary, or into yesterday on the upcoming feed).
_SLOT_PAD = timedelta(days=recurring_events.SLOT_MATCH_DAYS)
# Covers every weekly placeholder upcoming() can emit, so none of them is judged
# against a window that stops short of the session filling it.
_UPCOMING_SESSION_WINDOW = timedelta(
    days=7 * max(recurring_events.MOVIE_NIGHT_UPCOMING_COUNT, recurring_events.ROUDOKU_UPCOMING_COUNT)
) + _SLOT_PAD


def events_month_key(year: int, month: int) -> str:
    return f"events:month:{year}:{month:02d}"


def events_history_key(types: list[str], limit: int, offset: int) -> str:
    return f"events:history:{'+'.join(types)}:{limit}:{offset}"


def parse_history_types(raw: str | None) -> list[str]:
    """Comma-separated type filter for the history listing, in HISTORY_TYPES order.

    Anything outside the allowlist is dropped, and a filter that names nothing
    recognised falls back to every pick type: a listing narrowed to nothing by a
    misspelled name reads as "the club has no history", which is never true.
    """
    if not raw:
        return list(HISTORY_TYPES)
    wanted = {t.strip() for t in raw.split(",") if t.strip()}
    picked = [t for t in HISTORY_TYPES if t in wanted]
    return picked or list(HISTORY_TYPES)


def _month_window(year: int, month: int) -> tuple[datetime, datetime]:
    """UTC [start, end) bounds for a calendar month."""
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    return start, end


def _vn_url_from_extra(extra: dict | None) -> str | None:
    """Compose the internal /vn/<numeric>/ link from a stored vndb_id."""
    if not extra:
        return None
    vndb_id = extra.get("vndb_id") or extra.get("vndbId")
    if not vndb_id:
        return None
    numeric = str(vndb_id).lstrip("v")
    return f"/vn/{numeric}/" if numeric else None


def event_to_dict(ev: Event) -> dict:
    """Serialize an Event for the API (snake_case, matching the VOTD response)."""
    extra = ev.extra_data or {}
    return {
        "id": ev.id,
        "event_type": ev.event_type,
        "title": ev.title,
        "title_jp": extra.get("title_jp"),
        "title_romaji": extra.get("title_romaji"),
        "description": ev.description,
        "start_at": ev.start_at.isoformat() if ev.start_at else None,
        "end_at": ev.end_at.isoformat() if ev.end_at else None,
        "all_day": ev.all_day,
        "image_url": ev.image_url,
        "url": ev.url or _vn_url_from_extra(ev.extra_data),
        "location": ev.location,
        "is_active": ev.is_active,
        "external_key": ev.external_key,
        "created_by": ev.created_by,
    }


_VN_URL_RE = re.compile(r"^/vn/(\d+)/?$")


async def enrich_with_covers(db: AsyncSession, items: list[dict]) -> list[dict]:
    """Attach a blur-capable cover (`cover_url`), NSFW score (`image_sexual`) and the
    catalogue title scripts (`title_jp`, `title_romaji`, where the event has none) to
    VN-linked events from the local VN data, so the website can show NSFW covers
    blurred (click-to-reveal) like the rest of the site.

    The stored row's `image_url` is intentionally left untouched (null for NSFW),
    so JSON-LD metadata and Discord embeds, which read `image_url`, stay safe. Only
    the website's calendar reads `cover_url`. Mutates and returns `items`.
    """
    wanted: dict[str, list[dict]] = {}
    for it in items:
        if it.get("event_type") in ("group_read", "vn_of_month", "vn_of_season", "roudoku"):
            m = _VN_URL_RE.match(it.get("url") or "")
            if m:
                wanted.setdefault(f"v{m.group(1)}", []).append(it)
    if not wanted:
        return items
    rows = await db.execute(
        select(
            VisualNovel.id,
            VisualNovel.image_url,
            VisualNovel.image_sexual,
            VisualNovel.title_jp,
            VisualNovel.title_romaji,
        ).where(VisualNovel.id.in_(list(wanted)))
    )
    for vid, image_url, image_sexual, title_jp, title_romaji in rows.all():
        for it in wanted.get(vid, []):
            if image_url:
                it["cover_url"] = image_url
            it["image_sexual"] = image_sexual
            # An event names its pick in one script; the catalogue supplies the other so
            # the site can show the title in the reader's preferred script.
            if not it.get("title_jp"):
                it["title_jp"] = title_jp
            if not it.get("title_romaji"):
                it["title_romaji"] = title_romaji
    return items


async def get_month(db: AsyncSession, year: int, month: int) -> list[Event]:
    """Active events overlapping the given month (excluding retired vn_of_season)."""
    start, end = _month_window(year, month)
    result = await db.execute(
        select(Event)
        .where(
            and_(
                Event.is_active.is_(True),
                Event.event_type != "vn_of_season",
                Event.start_at < end,
                func.coalesce(Event.end_at, Event.start_at) >= start,
            )
        )
        .order_by(Event.start_at)
    )
    return list(result.scalars().all())


async def get_session_dates(
    db: AsyncSession, start: datetime, end: datetime
) -> tuple[set[str], set[str]]:
    """(movie_night dates, roudoku dates) as UTC ISO days in [start, end).

    Feeds recurring_events' per-type placeholder suppression. Kept separate from
    the rendered event list because the search window is deliberately wider: a
    session that moved off its weekday can sit outside the month or the feed it
    belongs to, and it still has to hide its own placeholder.
    """
    result = await db.execute(
        select(Event.event_type, Event.start_at).where(
            and_(
                Event.is_active.is_(True),
                Event.event_type.in_(_SESSION_TYPES),
                Event.start_at >= start,
                Event.start_at < end,
            )
        )
    )
    movie: set[str] = set()
    roudoku: set[str] = set()
    for event_type, start_at in result.all():
        if start_at is None:
            continue
        iso = start_at.astimezone(timezone.utc).date().isoformat()
        (movie if event_type == "movie_night" else roudoku).add(iso)
    return movie, roudoku


async def get_month_session_dates(db: AsyncSession, year: int, month: int) -> tuple[set[str], set[str]]:
    """Session dates for a month, padded so a move across either edge still counts."""
    start, end = _month_window(year, month)
    return await get_session_dates(db, start - _SLOT_PAD, end + _SLOT_PAD)


async def get_upcoming(db: AsyncSession, now: datetime, limit: int = 20) -> list[Event]:
    """Active events that have not yet ended, soonest first (excluding retired vn_of_season)."""
    result = await db.execute(
        select(Event)
        .where(
            and_(
                Event.is_active.is_(True),
                Event.event_type != "vn_of_season",
                func.coalesce(Event.end_at, Event.start_at) >= now,
            )
        )
        .order_by(Event.start_at)
        .limit(limit)
    )
    return list(result.scalars().all())


def _event_recency_key(item: dict) -> tuple[str, int, int]:
    """Sort key for picking the latest-started event when deduplicating."""
    return (
        str(item.get("start_at") or ""),
        1 if item.get("created_by") == "muramasa" else 0,
        int(item.get("id") or 0),
    )


def dedupe_calendar_events(items: list[dict]) -> list[dict]:
    """Deduplicate stored calendar events, keeping only the one started latest.

    For ``group_read``, only the single latest-started row is kept. For other
    event types, rows sharing ``(event_type, url)`` or
    ``(event_type, normalized_title, start_day)`` are collapsed to the latest-started.
    """
    latest_group_read: dict | None = None
    best_by_key: dict[tuple, dict] = {}
    order_keys: list[tuple] = []

    for item in items:
        ev_type = item.get("event_type")
        if ev_type == "group_read":
            if latest_group_read is None or _event_recency_key(item) > _event_recency_key(latest_group_read):
                latest_group_read = item
            continue

        url = (item.get("url") or "").strip()
        if url:
            key: tuple = ("url", ev_type, url)
        else:
            title = (item.get("title") or "").strip().lower()
            day = str(item.get("start_at") or "")[:10]
            key = ("title_day", ev_type, title, day)

        if key not in best_by_key:
            best_by_key[key] = item
            order_keys.append(key)
        elif _event_recency_key(item) > _event_recency_key(best_by_key[key]):
            best_by_key[key] = item

    out = [best_by_key[k] for k in order_keys]
    if latest_group_read is not None:
        out.append(latest_group_read)
    out.sort(key=lambda e: str(e.get("start_at") or ""))
    return out


async def get_latest_group_read_end(db: AsyncSession) -> datetime | None:
    """Return the scheduled UTC end_at of the latest-started active group read, or None."""
    result = await db.execute(
        select(Event).where(
            and_(
                Event.is_active.is_(True),
                Event.event_type == "group_read",
                Event.end_at.is_not(None),
            )
        )
    )
    rows = list(result.scalars().all())
    if not rows:
        return None
    deduped = dedupe_calendar_events([event_to_dict(e) for e in rows])
    for item in deduped:
        if item.get("event_type") == "group_read":
            return _as_utc(item.get("end_at"))
    return None


async def get_upcoming_merged(db: AsyncSession, now: datetime) -> list[dict]:
    """Stored upcoming events + computed recurring ones, deduped and sorted.

    Shared by the /events/upcoming API and the ichijou /events command so both
    show the same list. Returns serialized dicts (not sliced; callers slice).
    """
    rows = await get_upcoming(db, now, limit=100)
    db_items = dedupe_calendar_events([event_to_dict(e) for e in rows])
    movie_dates, roudoku_dates = await get_session_dates(
        db, now - _SLOT_PAD, now + _UPCOMING_SESSION_WINDOW
    )
    group_read_end = await get_latest_group_read_end(db)
    items = db_items + recurring_events.upcoming(
        now,
        skip_movie_dates=movie_dates,
        skip_roudoku_dates=roudoku_dates,
        group_read_end=group_read_end,
    )
    items.sort(key=lambda e: e["start_at"])
    return items


def _months_spanned(start: datetime, end: datetime) -> list[tuple[int, int]]:
    """(year, month) pairs a window touches, in order."""
    out: list[tuple[int, int]] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        out.append((year, month))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


def _as_utc(value: str | None) -> datetime | None:
    """Read a serialized calendar timestamp back, tolerating a missing offset."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


# An item that names no end (a weekly slot, a published session) is read for this
# long past its start, so a caller that assigns it a length still sees it.
OPEN_ENDED_GRACE = timedelta(days=1)


def _overlaps(item: dict, start: datetime, end: datetime) -> bool:
    item_start = _as_utc(item.get("start_at"))
    if item_start is None:
        return False
    item_end = _as_utc(item.get("end_at")) or item_start + OPEN_ENDED_GRACE
    return item_start < end and item_end >= start


async def get_window(db: AsyncSession, start: datetime, end: datetime) -> list[Event]:
    """Active events overlapping [start, end), soonest first. A row with no end
    counts as running for OPEN_ENDED_GRACE past its start."""
    result = await db.execute(
        select(Event)
        .where(
            and_(
                Event.is_active.is_(True),
                Event.event_type != "vn_of_season",
                Event.start_at < end,
                func.coalesce(Event.end_at, Event.start_at + OPEN_ENDED_GRACE) >= start,
            )
        )
        .order_by(Event.start_at)
    )
    return list(result.scalars().all())


async def get_window_merged(db: AsyncSession, start: datetime, end: datetime) -> list[dict]:
    """Stored events + computed recurring ones overlapping [start, end), sorted.

    get_upcoming_merged cannot serve a window this wide: the recurring feed
    caps its weekly placeholders (MOVIE_NIGHT_UPCOMING_COUNT and
    ROUDOKU_UPCOMING_COUNT) so the site's sidebar is not filled with repeats. This walks the calendar months the window touches
    instead, so every weekly slot inside the range is present. Suppression stays
    where it already lives, in recurring_events, fed by the same padded session
    dates the month view uses.
    """
    db_items = dedupe_calendar_events([event_to_dict(ev) for ev in await get_window(db, start, end)])
    movie_dates, roudoku_dates = await get_session_dates(db, start - _SLOT_PAD, end + _SLOT_PAD)
    group_read_end = await get_latest_group_read_end(db)
    computed: list[dict] = []
    for year, month in _months_spanned(start, end):
        computed.extend(
            recurring_events.for_month(
                year,
                month,
                skip_movie_dates=movie_dates,
                skip_roudoku_dates=roudoku_dates,
                group_read_end=group_read_end,
            )
        )
    items = db_items + [item for item in computed if _overlaps(item, start, end)]
    items.sort(key=lambda e: e["start_at"])
    return await enrich_with_covers(db, items)


async def get_past(
    db: AsyncSession,
    now: datetime,
    types: list[str],
    limit: int = 60,
    offset: int = 0,
) -> tuple[list[Event], int]:
    """Picks whose session has already been and gone, newest first, plus the total.

    A row is past once it has started: a monthly pick is dated to the month it
    covers, so waiting for end_at would hold the current month's winner out of a
    listing that is meant to include it the moment the next one lands.
    """
    where = and_(
        Event.is_active.is_(True),
        Event.event_type.in_(types),
        Event.start_at < now,
    )
    total = await db.scalar(select(func.count()).select_from(Event).where(where))
    result = await db.execute(
        select(Event)
        .where(where)
        .order_by(Event.start_at.desc(), Event.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars().all()), int(total or 0)


async def create_event(
    db: AsyncSession,
    *,
    event_type: str,
    title: str,
    start_at: datetime,
    description: str | None = None,
    end_at: datetime | None = None,
    all_day: bool = False,
    image_url: str | None = None,
    url: str | None = None,
    location: str | None = None,
    external_key: str | None = None,
    created_by: str | None = None,
    extra_data: dict | None = None,
) -> Event:
    ev = Event(
        event_type=event_type,
        title=title,
        start_at=start_at,
        description=description,
        end_at=end_at,
        all_day=all_day,
        image_url=image_url,
        url=url,
        location=location,
        external_key=external_key,
        created_by=created_by,
        extra_data=extra_data,
        is_active=True,
    )
    db.add(ev)
    await db.commit()
    await db.refresh(ev)
    return ev


async def update_event(db: AsyncSession, event_id: int, fields: dict) -> Event | None:
    """Apply only the provided fields (None-valued keys should be omitted by the caller)."""
    ev = await db.get(Event, event_id)
    if not ev:
        return None
    for key, value in fields.items():
        setattr(ev, key, value)
    await db.commit()
    await db.refresh(ev)
    return ev


async def delete_event(db: AsyncSession, event_id: int) -> bool:
    ev = await db.get(Event, event_id)
    if not ev:
        return False
    await db.delete(ev)
    await db.commit()
    return True


async def upsert_by_external_key(
    db: AsyncSession,
    *,
    external_key: str,
    event_type: str,
    title: str,
    start_at: datetime,
    description: str | None = None,
    end_at: datetime | None = None,
    all_day: bool = True,
    image_url: str | None = None,
    url: str | None = None,
    location: str | None = None,
    created_by: str | None = None,
    extra_data: dict | None = None,
) -> Event:
    """Insert or update the row identified by external_key."""
    result = await db.execute(select(Event).where(Event.external_key == external_key))
    ev = result.scalar_one_or_none()

    if ev is None:
        ev = Event(external_key=external_key)
        db.add(ev)

    ev.event_type = event_type
    ev.title = title
    ev.start_at = start_at
    ev.description = description
    ev.end_at = end_at
    ev.all_day = all_day
    ev.image_url = image_url
    ev.url = url
    ev.location = location
    if created_by:
        ev.created_by = created_by
    ev.extra_data = extra_data
    ev.is_active = True

    try:
        await db.commit()
    except IntegrityError:
        # Race: another writer inserted the same external_key first. The row is
        # guaranteed to exist now, so scalar_one() honors the Event return type.
        await db.rollback()
        result = await db.execute(select(Event).where(Event.external_key == external_key))
        return result.scalar_one()

    await db.refresh(ev)
    return ev


async def reconcile_external(db: AsyncSession, source_prefix: str, keep_keys: set[str]) -> int:
    """Delete events whose external_key starts with source_prefix and is not in keep_keys.

    Lets a publisher (e.g. hikaru) prune winners it no longer owns. source_prefix
    must be lane-scoped (e.g. "hikaru:monthly:<guild>:") so it never crosses lanes.
    """
    result = await db.execute(
        select(Event).where(Event.external_key.like(f"{source_prefix}%"))
    )
    removed = 0
    for ev in result.scalars().all():
        if ev.external_key not in keep_keys:
            await db.delete(ev)
            removed += 1
    if removed:
        await db.commit()
    return removed


async def invalidate_events_cache() -> None:
    """Flush cached month, upcoming, group-reads and history reads after any write."""
    cache = get_cache()
    await cache.flush_pattern("events:month:*")
    await cache.flush_pattern("events:history:*")
    await cache.delete(EVENTS_UPCOMING_KEY)
    await cache.delete(EVENTS_GROUP_READS_KEY)


def _norm_vndb_id(raw: str | None) -> str | None:
    if not raw:
        return None
    s = str(raw).strip().lower()
    if s.startswith("v") and s[1:].isdigit():
        return s
    if s.isdigit():
        return f"v{s}"
    return s


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _windows_overlap(
    s1: datetime | None, e1: datetime | None, s2: datetime | None, e2: datetime | None
) -> bool:
    if s1 is None or s2 is None:
        return False
    end1 = e1 or s1
    end2 = e2 or s2
    return s1 <= end2 and s2 <= end1


def _serialize_group_read(
    ev: Event,
    extra: dict,
    *,
    source: str,
    status: str,
    title_jp: str | None,
    title_romaji: str | None,
    estimated_hours: float | None,
    image_url: str | None,
) -> dict:
    vndb_id = _norm_vndb_id(extra.get("vndb_id") or extra.get("vndbId"))
    url = ev.url or _vn_url_from_extra(extra)
    start_at = _ensure_utc(ev.start_at)
    end_at = _ensure_utc(ev.end_at)
    duration_days = extra.get("duration_days")
    if duration_days is None and start_at and end_at:
        duration_days = max(1, (end_at.date() - start_at.date()).days)

    progress = None
    if source == "muramasa":
        progress = {
            "participant_count": int(extra.get("participant_count") or 0),
            "completed_count": int(extra.get("completed_count") or 0),
            "total_duration_seconds": int(extra.get("total_duration_seconds") or 0),
            "total_characters": int(extra.get("total_characters") or 0),
            "total_logs": int(extra.get("total_logs") or 0),
        }

    return {
        "id": ev.id,
        "event_type": "group_read",
        "vndb_id": vndb_id,
        "url": url,
        "title": ev.title,
        "title_jp": title_jp,
        "title_romaji": title_romaji,
        "image_url": image_url,
        "start_at": start_at.isoformat() if start_at else None,
        "end_at": end_at.isoformat() if end_at else None,
        "duration_days": int(duration_days) if duration_days is not None else None,
        "estimated_hours": float(estimated_hours) if estimated_hours is not None else None,
        "cycle_number": int(extra["cycle_number"]) if extra.get("cycle_number") is not None else None,
        "status": status,
        "source": source,
        "progress": progress,
    }


def _classify_group_read_status(
    cycle_status: str | None,
    start_at: datetime | None,
    end_at: datetime | None,
    now: datetime,
) -> str:
    now_utc = _ensure_utc(now) or datetime.now(timezone.utc)
    if cycle_status == "active":
        return "active"
    if cycle_status == "completed":
        return "completed"
    if start_at is not None and start_at > now_utc:
        return "upcoming"
    if start_at is not None and start_at <= now_utc and (end_at is None or end_at >= now_utc):
        return "active"
    return "completed"


def merge_group_read_events(rows: list[Event], now: datetime) -> dict[str, list[dict]]:
    """Deduplicate Muramasa and Hikaru group_read events and split into active/recent."""
    muramasa_rows: list[Event] = []
    hikaru_rows: list[Event] = []
    for ev in rows:
        extra = ev.extra_data or {}
        src = extra.get("source") or ev.created_by
        if src == "muramasa":
            muramasa_rows.append(ev)
        else:
            hikaru_rows.append(ev)

    claimed_hikaru_ids: set[int] = set()
    active_items: list[dict] = []
    completed_items: list[dict] = []

    for m_ev in muramasa_rows:
        m_extra = m_ev.extra_data or {}
        m_vndb = _norm_vndb_id(m_extra.get("vndb_id") or m_extra.get("vndbId"))
        m_hikaru_cid = m_extra.get("hikaru_cycle_id")
        m_start = _ensure_utc(m_ev.start_at)
        m_end = _ensure_utc(m_ev.end_at)

        matched_h: Event | None = None
        for h_ev in hikaru_rows:
            if h_ev.id in claimed_hikaru_ids:
                continue
            h_extra = h_ev.extra_data or {}
            h_cid = h_extra.get("cycle_id")
            if m_hikaru_cid is not None and h_cid is not None and int(m_hikaru_cid) == int(h_cid):
                matched_h = h_ev
                break

        if matched_h is None and m_vndb:
            for h_ev in hikaru_rows:
                if h_ev.id in claimed_hikaru_ids:
                    continue
                h_extra = h_ev.extra_data or {}
                h_vndb = _norm_vndb_id(h_extra.get("vndb_id") or h_extra.get("vndbId"))
                if h_vndb == m_vndb and _windows_overlap(
                    m_start, m_end, _ensure_utc(h_ev.start_at), _ensure_utc(h_ev.end_at)
                ):
                    matched_h = h_ev
                    break

        h_extra = (matched_h.extra_data or {}) if matched_h is not None else {}
        if matched_h is not None:
            claimed_hikaru_ids.add(matched_h.id)

        title_jp = m_extra.get("title_jp") or h_extra.get("title_jp")
        title_romaji = m_extra.get("title_romaji") or h_extra.get("title_romaji")
        estimated_hours = (
            m_extra.get("estimated_hours")
            if m_extra.get("estimated_hours") is not None
            else h_extra.get("estimated_hours")
        )
        image_url = m_ev.image_url or (matched_h.image_url if matched_h is not None else None)
        status = _classify_group_read_status(m_extra.get("cycle_status"), m_start, m_end, now)
        item = _serialize_group_read(
            m_ev,
            m_extra,
            source="muramasa",
            status=status,
            title_jp=title_jp,
            title_romaji=title_romaji,
            estimated_hours=estimated_hours,
            image_url=image_url,
        )
        if status == "active":
            active_items.append(item)
        elif status == "completed":
            completed_items.append(item)

    for h_ev in hikaru_rows:
        if h_ev.id in claimed_hikaru_ids:
            continue
        h_extra = h_ev.extra_data or {}
        h_start = _ensure_utc(h_ev.start_at)
        h_end = _ensure_utc(h_ev.end_at)
        status = _classify_group_read_status(h_extra.get("cycle_status"), h_start, h_end, now)
        item = _serialize_group_read(
            h_ev,
            h_extra,
            source="hikaru",
            status=status,
            title_jp=h_extra.get("title_jp"),
            title_romaji=h_extra.get("title_romaji"),
            estimated_hours=h_extra.get("estimated_hours"),
            image_url=h_ev.image_url,
        )
        if status == "active":
            active_items.append(item)
        elif status == "completed":
            completed_items.append(item)

    active_items.sort(
        key=lambda x: (x["start_at"] or "", 1 if x.get("source") == "muramasa" else 0, int(x.get("id") or 0)),
        reverse=True,
    )
    completed_items.sort(key=lambda x: x["start_at"] or "", reverse=True)
    return {"active": active_items[:1], "recent": completed_items[:4]}


async def get_group_reads(db: AsyncSession, now: datetime) -> dict[str, list[dict]]:
    """Fetch active and recent completed group reads, merged across Muramasa and Hikaru."""
    result = await db.execute(
        select(Event)
        .where(
            and_(
                Event.is_active.is_(True),
                Event.event_type == "group_read",
            )
        )
        .order_by(Event.start_at.desc(), Event.id.desc())
    )
    rows = list(result.scalars().all())
    payload = merge_group_read_events(rows, now)
    await enrich_with_covers(db, payload["active"])
    await enrich_with_covers(db, payload["recent"])
    return payload
