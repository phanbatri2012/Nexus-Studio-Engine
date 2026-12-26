from __future__ import annotations

from unittest.mock import Mock

import pytest

from nexus_engine.services import fb_crossposter_service as fb_service


def _install_worker_fakes(monkeypatch: pytest.MonkeyPatch, items: list[dict]):
    updates: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        fb_service.db,
        "get_fb_queue_items_for_schedule_ahead",
        lambda **_kwargs: items,
    )
    monkeypatch.setattr(
        fb_service.db,
        "get_system_job",
        lambda _job_id: {"status": "running", "cancel_requested": 0},
    )
    monkeypatch.setattr(
        fb_service.db,
        "update_system_job",
        lambda job_id, **fields: updates.append((job_id, fields)),
    )
    monkeypatch.setattr(
        fb_service.db,
        "claim_fb_crosspost_item_for_job",
        lambda _item_id, _job_id: True,
    )
    monkeypatch.setattr(
        fb_service.db,
        "release_fb_crosspost_claim",
        lambda _item_id, _job_id: None,
    )
    monkeypatch.setattr(fb_service.db, "utc_now", lambda: "2026-12-26T00:00:00+00:00")
    monkeypatch.setattr(fb_service.random, "uniform", lambda _start, _end: 0)
    return updates


def _run_worker(
    monkeypatch: pytest.MonkeyPatch,
    process_side_effect,
    source_download_mode: str = "youtube_public",
):
    task_id = "task-test"
    job_id = "fb-crosspost-task-test"
    items = [
        {"id": 101, "original_title": "Video 1"},
        {"id": 102, "original_title": "Video 2"},
    ]
    updates = _install_worker_fakes(monkeypatch, items)
    process_mock = Mock(side_effect=process_side_effect)
    monkeypatch.setattr(fb_service, "process_queue_item_jit", process_mock)
    fb_service._schedule_ahead_tasks[task_id] = {
        "status": "starting",
        "cancel_requested": False,
    }
    try:
        fb_service._run_schedule_ahead_worker(
            task_id,
            "page-1",
            14,
            job_id,
            source_download_mode,
        )
        task = dict(fb_service._schedule_ahead_tasks[task_id])
    finally:
        fb_service._schedule_ahead_tasks.pop(task_id, None)
    return process_mock, updates, task


def test_start_schedule_batch_checks_source_proxy_before_meta_calendar(monkeypatch):
    settings = {
        "target_access_token": "configured-token",
        "target_fb_page_id": "page-1",
        "source_channel_id": "channel-1",
        "source_gpm_profile_id": "source-profile",
        "target_gpm_profile_id": "target-profile",
    }
    calendar_preflight = Mock()
    monkeypatch.setattr(
        fb_service.db,
        "get_fb_crossposter_runtime_settings",
        lambda _page_id: settings,
    )
    monkeypatch.setattr(fb_service, "_get_proxy_for_gpm_profile", lambda _profile_id: None)
    monkeypatch.setattr(fb_service, "sync_meta_calendar_preflight", calendar_preflight)

    with pytest.raises(fb_service.FBProxyRequiredError, match="nguồn YouTube channel-1"):
        fb_service.start_schedule_ahead_batch("page-1", 14)

    calendar_preflight.assert_not_called()


def test_schedule_worker_stops_after_first_proxy_configuration_error(monkeypatch):
    error = fb_service.FBProxyRequiredError("Proxy nguồn YouTube không hợp lệ")
    process_mock, updates, task = _run_worker(monkeypatch, error)

    assert process_mock.call_count == 1
    assert task["status"] == "error"
    assert task["completed_count"] == 0
    terminal_update = updates[-1][1]
    assert terminal_update["status"] == "failed"
    assert terminal_update["error"] == "Proxy nguồn YouTube không hợp lệ"


def test_schedule_worker_marks_partial_batch_as_terminal_warning(monkeypatch):
    process_mock, updates, task = _run_worker(
        monkeypatch,
        [
            {"status": "meta_scheduled"},
            RuntimeError("Meta chưa xác nhận lịch đăng"),
        ],
    )

    assert process_mock.call_count == 2
    assert task["status"] == "partial"
    assert task["completed_count"] == 1
    assert "Hoàn thành một phần: 1/2" in task["message"]
    terminal_update = updates[-1][1]
    assert terminal_update["status"] == "completed"
    assert terminal_update["error"] == "Meta chưa xác nhận lịch đăng"


def test_batch_override_is_frozen_without_mutating_campaign_settings(monkeypatch):
    settings = {
        "target_access_token": "configured-token",
        "target_fb_page_id": "page-1",
        "target_fb_page_name": "Fanpage 1",
        "source_channel_id": "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv",
        "source_gpm_profile_id": "source-profile",
        "source_download_mode": "youtube_public",
    }
    validated_modes: list[str] = []
    created_payloads: list[dict] = []

    class FakeThread:
        def __init__(self, *, target, args, **_kwargs):
            self.target = target
            self.args = args

        def start(self):
            return None

    monkeypatch.setattr(
        fb_service.db,
        "get_fb_crossposter_runtime_settings",
        lambda _page_id: settings,
    )
    monkeypatch.setattr(
        fb_service,
        "validate_schedule_ahead_source_network",
        lambda _settings, *, source_download_mode: validated_modes.append(source_download_mode) or "proxy",
    )
    monkeypatch.setattr(
        fb_service,
        "sync_meta_calendar_preflight",
        lambda *_args, **_kwargs: {"saved_count": 0, "weeks_scanned": 1, "synced_at": "now"},
    )
    monkeypatch.setattr(
        fb_service.db,
        "create_system_job",
        lambda **kwargs: created_payloads.append(kwargs["payload"]),
    )
    monkeypatch.setattr(fb_service.db, "update_system_job", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(fb_service.threading, "Thread", FakeThread)

    task = fb_service.start_schedule_ahead_batch(
        "page-1",
        14,
        source_download_mode="youtube_studio",
    )
    try:
        assert validated_modes == ["youtube_studio"]
        assert task["source_download_mode"] == "youtube_studio"
        assert created_payloads[0]["source_download_mode"] == "youtube_studio"
        assert settings["source_download_mode"] == "youtube_public"
    finally:
        fb_service._schedule_ahead_tasks.pop(task["task_id"], None)


def test_studio_item_restriction_continues_to_next_video(monkeypatch):
    error = fb_service.youtube_studio_downloader.StudioDownloadUnavailable(
        "Video đã chạm giới hạn 5 lần tải"
    )
    process_mock, _updates, task = _run_worker(
        monkeypatch,
        [error, {"status": "meta_scheduled"}],
        source_download_mode="youtube_studio",
    )

    assert process_mock.call_count == 2
    assert task["completed_count"] == 1


def test_studio_identity_error_stops_batch_immediately(monkeypatch):
    error = fb_service.youtube_studio_downloader.StudioIdentityMismatch(
        "Profile đang đăng nhập sai Channel ID"
    )
    process_mock, _updates, task = _run_worker(
        monkeypatch,
        error,
        source_download_mode="youtube_studio",
    )

    assert process_mock.call_count == 1
    assert task["status"] == "error"


def test_two_consecutive_studio_system_errors_trip_breaker(monkeypatch):
    error = fb_service.youtube_studio_downloader.StudioDownloadTimeout(
        "Studio timeout"
    )
    process_mock, _updates, task = _run_worker(
        monkeypatch,
        error,
        source_download_mode="youtube_studio",
    )

    assert process_mock.call_count == 2
    assert task["status"] == "error"


def test_two_consecutive_studio_ui_contract_errors_trip_breaker(monkeypatch):
    error = fb_service.youtube_studio_downloader.StudioUIContractError(
        "Studio editor không có menu Options"
    )
    process_mock, _updates, task = _run_worker(
        monkeypatch,
        error,
        source_download_mode="youtube_studio",
    )

    assert process_mock.call_count == 2
    assert task["status"] == "error"
    assert task["completed_count"] == 0


def test_botguard_is_not_reported_as_hourly_rate_limit(monkeypatch):
    process_mock, _updates, task = _run_worker(
        monkeypatch,
        RuntimeError("Sign in to confirm you're not a bot"),
    )

    assert process_mock.call_count == 2
    assert "BotGuard/session challenge" in task["message"]
    assert "Hourly Rate Limit" not in task["message"]


def test_youtube_403_fallback_keeps_the_same_required_proxy(monkeypatch):
    attempts: list[dict] = []

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options
            attempts.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, *, download):
            assert download is True
            if len(attempts) < 3:
                raise RuntimeError("HTTP Error 403: Forbidden")
            return {"id": "video-1"}

    monkeypatch.setattr(fb_service, "YoutubeDL", FakeYoutubeDL)
    result = fb_service.download_youtube_source_with_proxy(
        "https://youtube.com/watch?v=video-1",
        {"proxy": "http://proxy-user:proxy-pass@127.0.0.1:8080"},
    )

    assert result["id"] == "video-1"
    assert len(attempts) == 3
    assert all(attempt["proxy"] == attempts[0]["proxy"] for attempt in attempts)
    assert attempts[0]["extractor_args"]["youtube"]["player_client"] == [
        "android_creator",
        "tv_embedded",
    ]
    assert attempts[1]["extractor_args"]["youtube"]["player_client"] == [
        "web_safari",
        "mweb",
    ]
    assert "extractor_args" not in attempts[2]


def test_calendar_snapshot_reconciles_exact_submitted_item(monkeypatch):
    updates: list[tuple[int, dict]] = []
    monkeypatch.setattr(
        fb_service.db,
        "get_fb_items_for_meta_reconciliation",
        lambda _page_id, limit: [
            {
                "id": 2276,
                "status": "verifying",
                "checkpoint_phase": "CP8_SUBMITTED",
                "scheduled_publish_time": 1798344000,
                "fb_title": "Vì sao Việt Nam không phản công?",
                "meta_state_since": "",
            },
            {
                "id": 2277,
                "status": "verifying",
                "checkpoint_phase": "CP8_SUBMITTED",
                "scheduled_publish_time": 1798344000,
                "fb_title": "Một video khác",
                "meta_state_since": "",
            },
        ],
    )
    monkeypatch.setattr(
        fb_service.db,
        "update_fb_crossposter_queue_item",
        lambda item_id, fields: updates.append((item_id, fields)),
    )
    monkeypatch.setattr(fb_service.db, "utc_now", lambda: "2026-12-26T00:00:00+00:00")

    reconciled = fb_service.reconcile_submitted_fb_items_from_calendar(
        "page-1",
        [
            {
                "scheduled_publish_time": 1798344000,
                "title": "Vì sao Việt Nam không phản công? Nội dung mô tả",
            }
        ],
    )

    assert reconciled == 1
    assert updates == [
        (
            2276,
            {
                "status": "meta_scheduled",
                "can_resume": 0,
                "meta_published": 0,
                "meta_video_status": "ready",
                "meta_scheduled_publish_time": 1798344000,
                "meta_state": "meta_scheduled",
                "meta_state_since": "2026-12-26T00:00:00+00:00",
                "meta_verified_at": "2026-12-26T00:00:00+00:00",
                "error_message": "",
                "meta_error_message": "",
            },
        )
    ]


def test_periodic_reconcile_preserves_calendar_verified_submission(monkeypatch):
    item = {
        "id": 2276,
        "target_page_id": "page-1",
        "status": "verifying",
        "checkpoint_phase": "CP8_SUBMITTED",
        "scheduled_publish_time": 1798344000,
        "meta_scheduled_publish_time": 0,
        "fb_title": "Vì sao Việt Nam không phản công?",
        "fb_post_id": "",
        "upload_video_id": "",
        "meta_state_since": "",
        "error_message": "Meta chưa xác nhận đúng lịch yêu cầu",
        "meta_error_message": "Meta chưa xác nhận đúng lịch yêu cầu",
    }
    updates: list[tuple[int, dict]] = []
    fetch_meta = Mock()
    monkeypatch.setattr(
        fb_service.db,
        "get_fb_items_for_meta_reconciliation",
        lambda _page_id, limit: [item],
    )
    monkeypatch.setattr(
        fb_service.db,
        "get_fb_meta_calendar_occupancy",
        lambda _page_id, **_kwargs: [
            {
                "scheduled_publish_time": 1798344000,
                "title": "Vì sao Việt Nam không phản công? Nội dung mô tả",
            }
        ],
    )
    monkeypatch.setattr(
        fb_service.db,
        "update_fb_crossposter_queue_item",
        lambda item_id, fields: updates.append((item_id, fields)) or True,
    )
    monkeypatch.setattr(fb_service.db, "utc_now", lambda: "2026-12-26T00:00:00+00:00")
    monkeypatch.setattr(fb_service, "_fetch_meta_page_posts_index", fetch_meta)

    result = fb_service.reconcile_fb_queue("page-1")

    assert result["counts"]["meta_scheduled"] == 1
    assert result["counts"]["verifying"] == 0
    assert updates[0][0] == 2276
    assert updates[0][1]["status"] == "meta_scheduled"
    assert updates[0][1]["meta_scheduled_publish_time"] == 1798344000
    fetch_meta.assert_not_called()


def test_periodic_reconcile_does_not_downgrade_previously_verified_schedule(
    monkeypatch,
):
    item = {
        "id": 2275,
        "target_page_id": "page-1",
        "status": "meta_scheduled",
        "checkpoint_phase": "CP8_SUBMITTED",
        "scheduled_publish_time": 1798286400,
        "meta_scheduled_publish_time": 1798286400,
        "meta_verified_at": "2026-12-26T01:00:00+00:00",
        "fb_title": "Video đã xác minh",
        "fb_post_id": "",
        "upload_video_id": "",
    }
    fetch_meta = Mock()
    update_item = Mock()
    monkeypatch.setattr(
        fb_service.db,
        "get_fb_items_for_meta_reconciliation",
        lambda _page_id, limit: [item],
    )
    monkeypatch.setattr(
        fb_service.db,
        "update_fb_crossposter_queue_item",
        update_item,
    )
    monkeypatch.setattr(fb_service, "_fetch_meta_page_posts_index", fetch_meta)

    result = fb_service.reconcile_fb_queue("page-1")

    assert result["counts"]["meta_scheduled"] == 1
    assert result["counts"]["verifying"] == 0
    update_item.assert_not_called()
    fetch_meta.assert_not_called()
