"""Regression tests for FB Crossposter Meta reconciliation and no-op update avoidance."""

import sqlite3
import time

import pytest

from nexus_engine.services import database as db
from nexus_engine.services import fb_crossposter_service as fb_service


@pytest.fixture
def isolated_reconcile_db(tmp_path, monkeypatch: pytest.MonkeyPatch):
    database_path = tmp_path / "crossposter-reconcile.db"
    monkeypatch.setattr(db, "DB_PATH", database_path)
    conn = sqlite3.connect(database_path)
    conn.executescript(
        """
        CREATE TABLE fb_crossposter_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_page_id TEXT DEFAULT '',
            youtube_id TEXT NOT NULL,
            youtube_url TEXT DEFAULT '',
            original_title TEXT DEFAULT '',
            original_description TEXT DEFAULT '',
            original_tags_json TEXT DEFAULT '[]',
            thumbnail_url TEXT DEFAULT '',
            youtube_upload_date TEXT DEFAULT '',
            fb_title TEXT DEFAULT '',
            fb_description TEXT DEFAULT '',
            fb_description_source TEXT DEFAULT 'auto',
            status TEXT DEFAULT 'pending',
            sort_order INTEGER DEFAULT 0,
            scheduled_publish_time INTEGER DEFAULT 0,
            fb_post_id TEXT DEFAULT '',
            error_message TEXT DEFAULT '',
            meta_published INTEGER DEFAULT 0,
            meta_video_status TEXT DEFAULT '',
            meta_scheduled_publish_time INTEGER DEFAULT 0,
            meta_status_json TEXT DEFAULT '{}',
            meta_verified_at TEXT DEFAULT '',
            meta_state TEXT DEFAULT '',
            meta_state_since TEXT DEFAULT '',
            meta_error_message TEXT DEFAULT '',
            upload_session_id TEXT DEFAULT '',
            upload_video_id TEXT DEFAULT '',
            upload_phase TEXT DEFAULT '',
            upload_retry_count INTEGER DEFAULT 0,
            upload_next_retry_at TEXT DEFAULT '',
            previous_fb_post_id TEXT DEFAULT '',
            cleanup_status TEXT DEFAULT '',
            repair_history_json TEXT DEFAULT '[]',
            checkpoint_phase TEXT DEFAULT '',
            checkpoint_data_json TEXT DEFAULT '{}',
            checkpoint_screenshot TEXT DEFAULT '',
            can_resume INTEGER DEFAULT 0,
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        );
        """
    )
    conn.commit()
    conn.close()
    return database_path


def test_reconcile_fb_queue_verifies_video_id_before_browser_verifying_fallback(
    isolated_reconcile_db,
    monkeypatch: pytest.MonkeyPatch,
):
    future_ts = int(time.time()) + 7200
    conn = sqlite3.connect(isolated_reconcile_db)
    cur = conn.execute(
        """
        INSERT INTO fb_crossposter_queue (
            target_page_id, youtube_id, original_title, fb_title, status,
            scheduled_publish_time, fb_post_id, upload_video_id,
            checkpoint_phase, can_resume, meta_state, error_message,
            meta_error_message, created_at, updated_at
        ) VALUES (
            'page-1', 'yt-1', 'Video 1', 'Video 1', 'verifying',
            ?, 'fb-vid-999', 'fb-vid-999',
            'CP8_SUBMITTED', 0, 'verifying',
            'Chưa tìm thấy thẻ lịch thực tế trên Meta Calendar',
            'Chưa tìm thấy thẻ lịch thực tế trên Meta Calendar',
            '2026-11-29T00:00:00+00:00', '2026-11-29T00:00:00+00:00'
        )
        """,
        (future_ts,),
    )
    item_id = int(cur.lastrowid)
    conn.commit()
    conn.close()

    monkeypatch.setattr(
        db,
        "get_fb_crossposter_runtime_settings",
        lambda _pid="": {
            "target_access_token": "tok-test",
            "target_gpm_profile_id": "",
            "publication_timezone": "Asia/Ho_Chi_Minh",
        },
    )
    monkeypatch.setattr(fb_service, "_fetch_meta_page_posts_index", lambda *a, **kw: [])
    monkeypatch.setattr(
        fb_service,
        "get_facebook_video_metadata",
        lambda video_id, *_a, **_kw: {
            "id": video_id,
            "published": False,
            "status": {"video_status": "ready"},
        },
    )

    result = fb_service.reconcile_fb_queue("page-1")

    assert result["counts"]["meta_scheduled"] == 1
    assert result["counts"]["verifying"] == 0
    row = db.get_fb_crossposter_queue_item(item_id)
    assert row["status"] == "meta_scheduled"
    assert row["meta_state"] == "meta_scheduled"
    assert row["error_message"] == ""


def test_reconcile_fb_queue_skips_noop_writes_preserving_updated_at(
    isolated_reconcile_db,
    monkeypatch: pytest.MonkeyPatch,
):
    future_ts = int(time.time()) + 7200
    original_updated_at = "2026-01-01T00:00:00+00:00"
    conn = sqlite3.connect(isolated_reconcile_db)
    cur = conn.execute(
        """
        INSERT INTO fb_crossposter_queue (
            target_page_id, youtube_id, original_title, fb_title, status,
            scheduled_publish_time, checkpoint_phase, can_resume,
            meta_state, meta_video_status, meta_verified_at,
            error_message, meta_error_message, created_at, updated_at
        ) VALUES (
            'page-1', 'yt-2', 'Video 2', 'Video 2', 'verifying',
            ?, 'CP8_SUBMITTED', 0,
            'verifying', '', '',
            'Chưa tìm thấy thẻ lịch thực tế trên Meta Calendar',
            'Chưa tìm thấy thẻ lịch thực tế trên Meta Calendar',
            '2026-01-01T00:00:00+00:00', ?
        )
        """,
        (future_ts, original_updated_at),
    )
    item_id = int(cur.lastrowid)
    conn.commit()
    conn.close()

    monkeypatch.setattr(
        db,
        "get_fb_crossposter_runtime_settings",
        lambda _pid="": {
            "target_access_token": "",
            "target_gpm_profile_id": "",
            "publication_timezone": "Asia/Ho_Chi_Minh",
        },
    )

    result = fb_service.reconcile_fb_queue("page-1")

    assert result["counts"]["verifying"] == 1
    row = db.get_fb_crossposter_queue_item(item_id)
    assert row["updated_at"] == original_updated_at


def test_get_fb_items_for_meta_reconciliation_excludes_verified_terminal_and_prioritizes_verifying(
    isolated_reconcile_db,
):
    conn = sqlite3.connect(isolated_reconcile_db)
    conn.execute(
        """
        INSERT INTO fb_crossposter_queue (
            target_page_id, youtube_id, status, fb_post_id, checkpoint_phase,
            scheduled_publish_time, meta_verified_at, created_at, updated_at
        ) VALUES (
            'page-1', 'yt-pub', 'published', 'post-pub', 'CP8_SUBMITTED',
            0, '2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00'
        )
        """
    )
    conn.execute(
        """
        INSERT INTO fb_crossposter_queue (
            target_page_id, youtube_id, status, fb_post_id, checkpoint_phase,
            scheduled_publish_time, meta_verified_at, created_at, updated_at
        ) VALUES (
            'page-1', 'yt-skip', 'skipped', 'post-skip', 'CP8_SUBMITTED',
            0, '', '2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00'
        )
        """
    )
    cur_stalled = conn.execute(
        """
        INSERT INTO fb_crossposter_queue (
            target_page_id, youtube_id, status, checkpoint_phase,
            meta_verified_at, created_at, updated_at
        ) VALUES (
            'page-1', 'yt-stalled', 'stalled', 'CP8_SUBMITTED',
            '', '2026-10-02T00:00:00+00:00', '2026-10-02T00:00:00+00:00'
        )
        """
    )
    stalled_id = int(cur_stalled.lastrowid)
    cur_verifying = conn.execute(
        """
        INSERT INTO fb_crossposter_queue (
            target_page_id, youtube_id, status, checkpoint_phase,
            meta_verified_at, created_at, updated_at
        ) VALUES (
            'page-1', 'yt-verify', 'verifying', 'CP8_SUBMITTED',
            '', '2026-11-30T00:00:00+00:00', '2026-11-30T00:00:00+00:00'
        )
        """
    )
    verifying_id = int(cur_verifying.lastrowid)
    conn.commit()
    conn.close()

    items = db.get_fb_items_for_meta_reconciliation("page-1", limit=10)
    assert [int(item["id"]) for item in items] == [verifying_id, stalled_id]
