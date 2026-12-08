"""Tests for Muramasa group-read import and Hikaru/Muramasa event merging."""

import json
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from app.services import events_service, muramasa_import


def _create_muramasa_db(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            """
            CREATE TABLE group_read_cycles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id TEXT NOT NULL,
                vndb_id TEXT NOT NULL,
                title TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                duration_days INTEGER NOT NULL,
                estimated_hours REAL,
                params_version TEXT,
                hikaru_cycle_id INTEGER,
                discord_event_id TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                created_by TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE group_read_completions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_id INTEGER NOT NULL,
                guild_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                rating REAL,
                review TEXT,
                completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE immersion_activities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                media_type TEXT NOT NULL,
                duration INTEGER NOT NULL,
                date TEXT NOT NULL,
                meta TEXT,
                deleted_at TEXT
            );
            CREATE TABLE user_blacklist (
                user_id TEXT PRIMARY KEY
            );
            """
        )
        con.execute(
            """
            INSERT INTO group_read_cycles (
                id, guild_id, vndb_id, title, start_date, end_date, duration_days,
                estimated_hours, hikaru_cycle_id, status
            ) VALUES (1, '123', 'v10', 'First Pick', '2026-10-01T00:00:00+00:00',
                      '2026-11-01T00:00:00+00:00', 31, 25.0, 5, 'completed')
            """
        )
        con.execute(
            """
            INSERT INTO group_read_cycles (
                id, guild_id, vndb_id, title, start_date, end_date, duration_days,
                estimated_hours, hikaru_cycle_id, status
            ) VALUES (2, '123', 'v20', 'Active Pick', '2026-12-01T00:00:00+00:00',
                      '2027-01-10T00:00:00+00:00', 40, 38.5, 6, 'active')
            """
        )
        # Activity linked by group_read_cycle_id
        con.execute(
            """
            INSERT INTO immersion_activities (user_id, media_type, duration, date, meta, deleted_at)
            VALUES ('u1', 'visual_novel', 3600, '2026-12-03T10:00:00+00:00',
                    '{"group_read_cycle_id": 2, "characters": 15000}', NULL)
            """
        )
        # Activity matched by vndb_id + date window
        con.execute(
            """
            INSERT INTO immersion_activities (user_id, media_type, duration, date, meta, deleted_at)
            VALUES ('u2', 'visual_novel', 1800, '2026-12-04T10:00:00+00:00',
                    '{"vndb_id": "v20", "characters": 8000}', NULL)
            """
        )
        # Blacklisted user should be ignored
        con.execute("INSERT INTO user_blacklist (user_id) VALUES ('u_bad')")
        con.execute(
            """
            INSERT INTO immersion_activities (user_id, media_type, duration, date, meta, deleted_at)
            VALUES ('u_bad', 'visual_novel', 9999, '2026-12-04T10:00:00+00:00',
                    '{"group_read_cycle_id": 2, "characters": 99999}', NULL)
            """
        )
        # Completion for u1 on cycle 2
        con.execute(
            """
            INSERT INTO group_read_completions (cycle_id, guild_id, user_id, rating)
            VALUES (2, '123', 'u1', 9.0)
            """
        )
        con.commit()
    finally:
        con.close()


def test_read_cycles_with_progress_and_start_number():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "vnbot.db"
        cfg_path = Path(tmp) / "config.json"
        cfg_path.write_text(
            json.dumps({"guilds": {"123": {"group_read_start_number": 14}}}),
            encoding="utf-8",
        )
        _create_muramasa_db(db_path)

        start_num = muramasa_import._read_start_number(str(cfg_path), 123)
        assert start_num == 14

        cycles = muramasa_import._read_cycles_with_progress(str(db_path), 123, start_num)
        assert len(cycles) == 2

        by_id = {c["id"]: c for c in cycles}
        assert by_id[1]["cycle_number"] == 14
        assert by_id[1]["status"] == "completed"

        active = by_id[2]
        assert active["cycle_number"] == 15
        assert active["participant_count"] == 2
        assert active["completed_count"] == 1
        assert active["total_duration_seconds"] == 5400
        assert active["total_characters"] == 23000
        assert active["total_logs"] == 2


def _make_event(
    ev_id: int,
    *,
    title: str,
    start_at: datetime,
    end_at: datetime,
    created_by: str,
    extra_data: dict,
):
    return SimpleNamespace(
        id=ev_id,
        event_type="group_read",
        title=title,
        description=None,
        start_at=start_at,
        end_at=end_at,
        all_day=True,
        image_url=None,
        url=None,
        location=None,
        is_active=True,
        external_key=f"{created_by}:group_read:123:{ev_id}",
        created_by=created_by,
        extra_data=extra_data,
    )


def test_merge_group_read_events_dedupes_and_classifies():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    start_active = now - timedelta(days=7)
    end_active = now + timedelta(days=23)
    start_old = now - timedelta(days=60)
    end_old = now - timedelta(days=30)

    # Muramasa active cycle + matching Hikaru row (matched by hikaru_cycle_id)
    m_active = _make_event(
        1,
        title="Group Read: Active VN",
        start_at=start_active,
        end_at=end_active,
        created_by="muramasa",
        extra_data={
            "source": "muramasa",
            "vndb_id": "v20",
            "cycle_id": 2,
            "cycle_number": 15,
            "cycle_status": "active",
            "duration_days": 30,
            "hikaru_cycle_id": 6,
            "participant_count": 5,
            "completed_count": 1,
            "total_duration_seconds": 7200,
            "total_characters": 50000,
            "total_logs": 4,
        },
    )
    h_matching = _make_event(
        2,
        title="Group Read: Active VN",
        start_at=start_active,
        end_at=end_active,
        created_by="hikaru",
        extra_data={
            "source": "hikaru",
            "vndb_id": "v20",
            "cycle_id": 6,
            "title_jp": "Group Read: アクティブVN",
            "title_romaji": "Group Read: Active VN",
            "estimated_hours": 32.0,
        },
    )
    # Hikaru-only completed row (fallback when muramasa doesn't have it)
    h_old = _make_event(
        3,
        title="Group Read: Old VN",
        start_at=start_old,
        end_at=end_old,
        created_by="hikaru",
        extra_data={
            "source": "hikaru",
            "vndb_id": "v10",
            "cycle_id": 4,
            "duration_days": 30,
        },
    )

    merged = events_service.merge_group_read_events([m_active, h_matching, h_old], now)
    assert len(merged["active"]) == 1
    assert len(merged["recent"]) == 1

    act = merged["active"][0]
    assert act["vndb_id"] == "v20"
    assert act["cycle_number"] == 15
    assert act["source"] == "muramasa"
    assert act["title_jp"] == "Group Read: アクティブVN"
    assert act["estimated_hours"] == 32.0
    assert act["progress"]["participant_count"] == 5

    rec = merged["recent"][0]
    assert rec["vndb_id"] == "v10"
    assert rec["source"] == "hikaru"
    assert rec["progress"] is None


def test_settings_resolves_bot_data_dirs_and_config_fallback():
    from app.config import Settings

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        hikaru_dir = root / "hikaru"
        muramasa_root = root / "muramasa"
        muramasa_data = muramasa_root / "data"
        hikaru_dir.mkdir(parents=True)
        muramasa_data.mkdir(parents=True)
        (muramasa_root / "config.json").write_text("{}", encoding="utf-8")

        s = Settings(
            _env_file=None,
            hikaru_data_dir=str(hikaru_dir),
            muramasa_data_dir=str(muramasa_data),
        )
        assert s.hikaru_db_path == str(hikaru_dir / "db.sqlite3")
        assert s.muramasa_db_path == str(muramasa_data / "vnbot.db")
        assert s.muramasa_config_path == str(muramasa_root / "config.json")


def test_dedupe_calendar_events_keeps_only_latest_started():
    older_gr = {
        "id": 10,
        "event_type": "group_read",
        "title": "Group Read: Older",
        "start_at": "2026-11-01T00:00:00+00:00",
        "url": "/vn/10/",
        "created_by": "muramasa",
    }
    newer_gr_hikaru = {
        "id": 11,
        "event_type": "group_read",
        "title": "Group Read: Newer",
        "start_at": "2026-12-01T00:00:00+00:00",
        "url": "/vn/20/",
        "created_by": "hikaru",
    }
    newer_gr_muramasa = {
        "id": 12,
        "event_type": "group_read",
        "title": "Group Read: Newer",
        "start_at": "2026-12-01T00:00:00+00:00",
        "url": "/vn/20/",
        "created_by": "muramasa",
    }
    dup_movie_old = {
        "id": 20,
        "event_type": "movie_night",
        "title": "Movie Night: Film",
        "start_at": "2026-12-05T20:00:00+00:00",
        "url": "https://example.com/movie/1",
        "created_by": "ichijou",
    }
    dup_movie_new = {
        "id": 21,
        "event_type": "movie_night",
        "title": "Movie Night: Film",
        "start_at": "2026-12-12T20:00:00+00:00",
        "url": "https://example.com/movie/1",
        "created_by": "ichijou",
    }

    deduped = events_service.dedupe_calendar_events(
        [older_gr, newer_gr_hikaru, newer_gr_muramasa, dup_movie_old, dup_movie_new]
    )
    assert [e["id"] for e in deduped] == [12, 21]


def test_merge_group_read_events_returns_only_single_latest_active():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    older = _make_event(
        1,
        title="Group Read: Older Active",
        start_at=now - timedelta(days=20),
        end_at=now + timedelta(days=10),
        created_by="muramasa",
        extra_data={"source": "muramasa", "vndb_id": "v1", "cycle_id": 1, "cycle_number": 14, "cycle_status": "active"},
    )
    newer = _make_event(
        2,
        title="Group Read: Newer Active",
        start_at=now - timedelta(days=2),
        end_at=now + timedelta(days=28),
        created_by="muramasa",
        extra_data={"source": "muramasa", "vndb_id": "v2", "cycle_id": 2, "cycle_number": 15, "cycle_status": "active"},
    )

    merged = events_service.merge_group_read_events([older, newer], now)
    assert len(merged["active"]) == 1
    assert merged["active"][0]["vndb_id"] == "v2"
    assert merged["active"][0]["cycle_number"] == 15
