from unittest.mock import MagicMock, patch

import pytest

from nexus_engine.services import database as db
from nexus_engine.services import fb_crossposter_service as fb_service


@pytest.fixture()
def isolated_fb_jobs_db(tmp_path, monkeypatch):
    database_path = tmp_path / "fb-jobs.db"
    monkeypatch.setattr(db, "DB_PATH", database_path)
    db.init_db()
    db.upsert_fb_crossposter_queue_items(
        [{
            "youtube_id": "ownership-video",
            "youtube_url": "https://youtube.com/watch?v=ownership-video",
            "original_title": "Ownership video",
            "target_page_id": "page-ownership",
        }],
        target_page_id="page-ownership",
    )
    return db.get_fb_crossposter_queue(target_page_id="page-ownership")["items"][0]


def test_missing_target_proxy_uses_direct_connection_for_meta():
    response = MagicMock()
    response.read.return_value = b'{"id":"page-1","name":"Page 1"}'
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value = response
    with (
        patch.object(fb_service, "_get_proxy_for_gpm_profile", return_value=None),
        patch.object(fb_service, "_build_urllib_opener", return_value=opener) as build_opener,
    ):
        result = fb_service.test_fb_connection("page-1", "token-1", "profile-1")

    assert result["success"] is True
    assert result["proxy_used"] == "Direct (IP Local)"
    build_opener.assert_called_once_with(None)


def test_enqueue_claim_is_atomic_and_deduplicated(isolated_fb_jobs_db):
    item_id = int(isolated_fb_jobs_db["id"])
    first, first_created = db.enqueue_fb_crosspost_system_job(
        item_id,
        operation="publish",
        publish_now=True,
        title="Publish Facebook",
    )
    second, second_created = db.enqueue_fb_crosspost_system_job(
        item_id,
        operation="publish",
        publish_now=True,
        title="Publish Facebook",
    )

    assert first_created is True
    assert second_created is False
    assert second["id"] == first["id"]
    assert db.get_fb_crossposter_queue_item(item_id)["active_job_id"] == first["id"]
    active = [
        job
        for job in db.list_active_system_jobs(job_type="fb_crosspost")
        if int((job.get("payload") or {}).get("item_id") or 0) == item_id
    ]
    assert len(active) == 1


def test_resume_requeues_existing_paused_owner(isolated_fb_jobs_db):
    item_id = int(isolated_fb_jobs_db["id"])
    job, _ = db.enqueue_fb_crosspost_system_job(
        item_id,
        operation="publish",
        publish_now=False,
        title="Publish Facebook",
    )
    db.update_system_job(job["id"], status="paused", finished_at="")

    resumed, created = db.enqueue_fb_crosspost_system_job(
        item_id,
        operation="resume",
        publish_now=False,
        title="Resume Facebook",
    )

    assert created is False
    assert resumed["id"] == job["id"]
    assert resumed["status"] == "queued"
    assert resumed["payload"]["operation"] == "resume"


def test_orphan_recovery_preserves_active_owner_then_pauses_terminal_owner(
    isolated_fb_jobs_db,
):
    item_id = int(isolated_fb_jobs_db["id"])
    job, _ = db.enqueue_fb_crosspost_system_job(
        item_id,
        operation="publish",
        publish_now=False,
        title="Publish Facebook",
    )
    db.update_fb_crossposter_queue_item(item_id, {
        "status": "downloading",
        "checkpoint_phase": "CP1_SOURCE_READY",
        "can_resume": 1,
    })

    assert db.pause_interrupted_fb_queue_checkpoints() == 0
    db.update_system_job(job["id"], status="completed", finished_at=db.utc_now())
    assert db.pause_interrupted_fb_queue_checkpoints() == 1

    recovered = db.get_fb_crossposter_queue_item(item_id)
    assert recovered["status"] == "checkpoint_paused"
    assert recovered["active_job_id"] == ""
    assert recovered["error_code"] == "FB_CHECKPOINT_PAUSED"
