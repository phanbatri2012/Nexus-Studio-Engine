import sqlite3

import pytest

from nexus_engine.services import database as db


def test_init_db_migrates_legacy_fb_settings_created_at(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy.db"
    connection = sqlite3.connect(database_path)
    connection.execute(
        """
        CREATE TABLE fb_crossposter_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_channel_id TEXT DEFAULT '',
            source_channel_title TEXT DEFAULT '',
            source_gpm_profile_id TEXT DEFAULT '',
            target_fb_page_id TEXT DEFAULT '',
            target_fb_page_name TEXT DEFAULT '',
            target_gpm_profile_id TEXT DEFAULT '',
            target_access_token TEXT DEFAULT '',
            daily_quota INTEGER DEFAULT 2,
            schedule_times_json TEXT DEFAULT '[\"11:30\", \"19:30\"]',
            post_template TEXT DEFAULT '',
            sort_order_mode TEXT DEFAULT 'oldest_first',
            auto_sync_enabled INTEGER DEFAULT 0,
            auto_sync_type TEXT DEFAULT 'interval',
            auto_sync_interval_hours INTEGER DEFAULT 6,
            auto_sync_fixed_times_json TEXT DEFAULT '[\"06:00\", \"18:00\"]',
            last_synced_at TEXT DEFAULT '',
            auto_publish_enabled INTEGER DEFAULT 0,
            updated_at TEXT DEFAULT '',
            lead_time_minutes INTEGER DEFAULT 60
        )
        """
    )
    connection.execute(
        "INSERT INTO fb_crossposter_settings (target_fb_page_id, target_fb_page_name) VALUES (?, ?)",
        ("6158537318110", "Góc Khuất Việt Sử"),
    )
    connection.commit()
    connection.close()

    monkeypatch.setattr(db, "DB_PATH", database_path)
    db.init_db()

    connection = sqlite3.connect(database_path)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(fb_crossposter_settings)")}
    assert "created_at" in columns
    assert "source_download_mode" in columns
    connection.close()

    saved = db.save_fb_crossposter_settings(
        {
            "target_fb_page_id": "6158537318110",
            "target_fb_page_name": "Góc Khuất Việt Sử",
            "target_gpm_profile_id": "gpm-profile-zzzfb-gkvs",
        },
        page_id="6158537318110",
    )
    assert saved["target_gpm_profile_id"] == "gpm-profile-zzzfb-gkvs"
    assert saved["source_download_mode"] == "youtube_public"

    saved = db.save_fb_crossposter_settings(
        {
            **saved,
            "source_download_mode": "youtube_studio",
        },
        page_id="6158537318110",
    )
    assert saved["source_download_mode"] == "youtube_studio"

    with pytest.raises(ValueError, match="source_download_mode"):
        db.save_fb_crossposter_settings(
            {
                **saved,
                "source_download_mode": "automatic_fallback",
            },
            page_id="6158537318110",
        )
