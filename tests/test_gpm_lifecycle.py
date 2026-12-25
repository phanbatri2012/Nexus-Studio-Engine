import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from nexus_engine.services import database as db
from nexus_engine.services.channel_scanner_service import (
    _profile_operation_counts,
    _profile_operation_guard,
    channel_browser_session,
    ensure_profile_automation_ready,
    is_profile_busy_or_queued,
)
from nexus_engine.services.gpm_service import (
    _active_gpm_profiles,
    _tool_automated_profiles,
    GpmProfileLaunchError,
    gpm_browser_session,
    start_gpm_profile,
    stop_gpm_profile,
)


class TestGpmLifecycle(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_db_path = Path(self.temp_dir.name) / "test-gpm.db"
        self.db_patch = patch.object(db, "DB_PATH", self.temp_db_path)
        self.db_patch.start()
        db.init_db()
        self.profile_detail_patch = patch(
            "nexus_engine.services.gpm_service.get_gpm_profile_detail",
            return_value={"raw_proxy": "198.51.100.10:8080"},
        )
        self.profile_detail_patch.start()

        _tool_automated_profiles.clear()
        _active_gpm_profiles.clear()

        with _profile_operation_guard:
            _profile_operation_counts.clear()

    def tearDown(self):
        self.profile_detail_patch.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()
        _tool_automated_profiles.clear()
        _active_gpm_profiles.clear()
        with _profile_operation_guard:
            _profile_operation_counts.clear()

    def test_is_profile_busy_when_lock_contended(self):
        clean_id = "test-prof-1"
        with _profile_operation_guard:
            _profile_operation_counts[clean_id] = 2

        is_busy, reason = is_profile_busy_or_queued(clean_id)
        self.assertTrue(is_busy)
        self.assertIn("đang chờ", reason)

    def test_is_profile_busy_when_job_queued(self):
        clean_id = "test-prof-2"
        channel = db.upsert_youtube_channel(
            channel_id="UC_TEST_QUEUED",
            title="Test Queued Channel",
            gpm_profile_id=clean_id,
        )

        job = db.create_system_job(
            "job-test-queued-1",
            "comment_publish",
            "Publish comment",
            payload={"channel_id": channel["id"]},
        )
        # Ensure status is queued
        db.update_system_job(job["id"], status="queued")

        is_busy, reason = is_profile_busy_or_queued(clean_id)
        self.assertTrue(is_busy)
        self.assertIn("queued", reason)

    def test_is_profile_idle_when_no_jobs_or_contention(self):
        clean_id = "test-prof-3"
        with _profile_operation_guard:
            _profile_operation_counts[clean_id] = 1

        is_busy, reason = is_profile_busy_or_queued(clean_id)
        self.assertFalse(is_busy)
        self.assertEqual(reason, "")

    def test_gpm_browser_session_skips_stop_when_busy(self):
        clean_id = "test-prof-4"

        fake_launch = {
            "already_running": False,
            "remote_debugging_port": 12345,
            "websocket_debugging_url": "ws://127.0.0.1:12345",
        }

        mock_context = MagicMock()
        mock_context.pages = []
        mock_browser = MagicMock()
        mock_browser.contexts = [mock_context]

        mock_playwright = AsyncMock()
        mock_playwright.chromium.connect_over_cdp = AsyncMock(return_value=mock_browser)
        mock_playwright.stop = AsyncMock()

        mock_cm = AsyncMock()
        mock_cm.start = AsyncMock(return_value=mock_playwright)

        async def run_session():
            with patch("nexus_engine.services.gpm_service.start_gpm_profile", return_value=fake_launch), \
                 patch("nexus_engine.services.gpm_service.wait_for_cdp_readiness", new_callable=AsyncMock, return_value="ws://127.0.0.1:12345"), \
                 patch("playwright.async_api.async_playwright", return_value=mock_cm), \
                 patch("nexus_engine.services.gpm_service.stop_gpm_profile") as mock_stop, \
                 patch("nexus_engine.services.channel_scanner_service.is_profile_busy_or_queued", return_value=(True, "Lock contended")):
                async with gpm_browser_session(clean_id) as (ctx, browser):
                    pass
                mock_stop.assert_not_called()

        asyncio.run(run_session())

    def test_gpm_browser_session_stops_when_not_busy(self):
        clean_id = "test-prof-5"

        fake_launch = {
            "already_running": False,
            "remote_debugging_port": 12345,
            "websocket_debugging_url": "ws://127.0.0.1:12345",
        }

        mock_context = MagicMock()
        mock_context.pages = []
        mock_browser = MagicMock()
        mock_browser.contexts = [mock_context]

        mock_playwright = AsyncMock()
        mock_playwright.chromium.connect_over_cdp = AsyncMock(return_value=mock_browser)
        mock_playwright.stop = AsyncMock()

        mock_cm = AsyncMock()
        mock_cm.start = AsyncMock(return_value=mock_playwright)

        async def run_session():
            with patch("nexus_engine.services.gpm_service.start_gpm_profile", return_value=fake_launch), \
                 patch("nexus_engine.services.gpm_service.wait_for_cdp_readiness", new_callable=AsyncMock, return_value="ws://127.0.0.1:12345"), \
                 patch("playwright.async_api.async_playwright", return_value=mock_cm), \
                 patch("nexus_engine.services.gpm_service.stop_gpm_profile") as mock_stop, \
                 patch("nexus_engine.services.channel_scanner_service.is_profile_busy_or_queued", return_value=(False, "")):
                async with gpm_browser_session(clean_id) as (ctx, browser):
                    pass
                mock_stop.assert_called_once_with(clean_id, api_url=None)

        asyncio.run(run_session())

    def test_automated_start_registers_tool_ownership_and_reuses_without_already_running(self):
        clean_id = "test-prof-auto-1"
        fake_api_resp = {
            "success": True,
            "data": {
                "remote_debugging_port": 12345,
                "websocket_debugging_url": "ws://127.0.0.1:12345",
            },
        }

        # 1. Automated start: Tool sends start request
        with patch("nexus_engine.services.gpm_service._request_gpm_api", return_value=fake_api_resp), \
             patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=None):
            info = start_gpm_profile(clean_id, manual=False)
            self.assertIn(clean_id, _tool_automated_profiles)
            self.assertEqual(info.get("remote_debugging_port"), 12345)

        # 2. Subsequent call (e.g. inside gpm_browser_session after ensure_profile_automation_ready)
        running_coords = {
            "remote_debugging_port": 12345,
            "websocket_debugging_url": "ws://127.0.0.1:12345",
        }
        with patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=running_coords):
            reuse_info = start_gpm_profile(clean_id, manual=False)
            # Must NOT be marked as already_running so gpm_browser_session will auto-close it
            self.assertFalse(reuse_info.get("already_running"))

        # 3. Stop profile cleans up ownership
        with patch("nexus_engine.services.gpm_service._request_gpm_api", return_value={"success": True}):
            stop_gpm_profile(clean_id)
            self.assertNotIn(clean_id, _tool_automated_profiles)

    def test_start_fails_before_gpm_api_when_gpm_profile_has_no_proxy(self):
        for raw_proxy in ("", "direct", "host-without-port", "http://bad-host"):
            with self.subTest(raw_proxy=raw_proxy):
                clean_id = "test-prof-missing-gpm-proxy"
                with patch(
                    "nexus_engine.services.gpm_service.get_gpm_profile_detail",
                    return_value={"raw_proxy": raw_proxy},
                ), patch("nexus_engine.services.gpm_service._request_gpm_api") as mock_api:
                    with self.assertRaisesRegex(GpmProfileLaunchError, "chưa có proxy hợp lệ"):
                        start_gpm_profile(clean_id)

                mock_api.assert_not_called()

    def test_start_allows_explicit_proxy_bypass_for_non_youtube_profile(self):
        clean_id = "test-prof-direct-fanpage"
        launch_data = {
            "success": True,
            "data": {
                "profile_id": clean_id,
                "remote_debugging_port": 40444,
                "websocket_debugging_url": (
                    "ws://127.0.0.1:40444/devtools/browser/test"
                ),
            },
        }
        with (
            patch(
                "nexus_engine.services.gpm_service.get_gpm_profile_detail"
            ) as mock_profile_detail,
            patch(
                "nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates",
                return_value=None,
            ),
            patch(
                "nexus_engine.services.gpm_service._request_gpm_api",
                return_value=launch_data,
            ) as mock_api,
        ):
            info = start_gpm_profile(clean_id, skip_proxy_check=True)

        mock_profile_detail.assert_not_called()
        mock_api.assert_called_once()
        self.assertEqual(info["remote_debugging_port"], 40444)

    def test_channel_browser_session_forwards_explicit_proxy_bypass(self):
        received: dict[str, object] = {}

        @asynccontextmanager
        async def fake_gpm_browser_session(profile_id: str, **kwargs):
            received["profile_id"] = profile_id
            received.update(kwargs)
            yield "context", "browser"

        async def run_session():
            with (
                patch(
                    "nexus_engine.services.channel_scanner_service.parse_profile_target",
                    return_value={"type": "gpm", "id": "fanpage-direct"},
                ),
                patch(
                    "nexus_engine.services.channel_scanner_service.ensure_profile_automation_ready"
                ) as mock_ready,
                patch(
                    "nexus_engine.services.channel_scanner_service.gpm_browser_session",
                    side_effect=fake_gpm_browser_session,
                ),
            ):
                async with channel_browser_session(
                    "fanpage-direct",
                    skip_proxy_check=True,
                ) as session:
                    self.assertEqual(session[:2], ("context", "browser"))
                mock_ready.assert_called_once_with(
                    "fanpage-direct",
                    skip_proxy_check=True,
                )

        asyncio.run(run_session())
        self.assertEqual(received["profile_id"], "fanpage-direct")
        self.assertIs(received["skip_proxy_check"], True)

    def test_automation_readiness_forwards_explicit_proxy_bypass(self):
        closed = {
            "state": "closed",
            "automation_ready": False,
            "requires_user_action": False,
        }
        launch_info = {
            "remote_debugging_port": 40444,
            "websocket_debugging_url": (
                "ws://127.0.0.1:40444/devtools/browser/test"
            ),
        }
        with (
            patch(
                "nexus_engine.services.channel_scanner_service.inspect_profile_browser_readiness",
                return_value=closed,
            ),
            patch(
                "nexus_engine.services.channel_scanner_service.parse_profile_target",
                return_value={"type": "gpm", "id": "fanpage-direct"},
            ),
            patch(
                "nexus_engine.services.channel_scanner_service.start_gpm_profile",
                return_value=launch_info,
            ) as mock_start,
            patch(
                "nexus_engine.services.channel_scanner_service.get_cdp_version_info",
                return_value={
                    "webSocketDebuggerUrl": launch_info["websocket_debugging_url"]
                },
            ),
        ):
            ready = ensure_profile_automation_ready(
                "fanpage-direct",
                skip_proxy_check=True,
            )

        mock_start.assert_called_once_with(
            "fanpage-direct",
            require_cdp=True,
            skip_proxy_check=True,
        )
        self.assertTrue(ready["automation_ready"])

    def test_external_start_detected_as_already_running(self):
        clean_id = "test-prof-ext-1"
        running_coords = {
            "remote_debugging_port": 12345,
            "websocket_debugging_url": "ws://127.0.0.1:12345",
        }
        with patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=running_coords):
            info = start_gpm_profile(clean_id, manual=False)
            # Was NOT opened by tool -> must be marked already_running = True
            self.assertTrue(info.get("already_running"))
            self.assertNotIn(clean_id, _tool_automated_profiles)

    def test_manual_start_revokes_tool_ownership(self):
        clean_id = "test-prof-man-1"
        _tool_automated_profiles.add(clean_id)

        running_coords = {
            "remote_debugging_port": 12345,
            "websocket_debugging_url": "ws://127.0.0.1:12345",
        }
        with patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=running_coords):
            info = start_gpm_profile(clean_id, manual=True)
            # Manual start explicitly revokes tool ownership
            self.assertTrue(info.get("already_running"))
            self.assertNotIn(clean_id, _tool_automated_profiles)

    def test_gpm_browser_session_skips_stop_when_externally_running(self):
        clean_id = "test-prof-ext-session"

        fake_launch = {
            "already_running": True,
            "remote_debugging_port": 12345,
            "websocket_debugging_url": "ws://127.0.0.1:12345",
        }

        mock_context = MagicMock()
        mock_context.pages = []
        mock_browser = MagicMock()
        mock_browser.contexts = [mock_context]

        mock_playwright = AsyncMock()
        mock_playwright.chromium.connect_over_cdp = AsyncMock(return_value=mock_browser)
        mock_playwright.stop = AsyncMock()

        mock_cm = AsyncMock()
        mock_cm.start = AsyncMock(return_value=mock_playwright)

        async def run_session():
            with patch("nexus_engine.services.gpm_service.start_gpm_profile", return_value=fake_launch), \
                 patch("nexus_engine.services.gpm_service.wait_for_cdp_readiness", new_callable=AsyncMock, return_value="ws://127.0.0.1:12345"), \
                 patch("playwright.async_api.async_playwright", return_value=mock_cm), \
                 patch("nexus_engine.services.gpm_service.stop_gpm_profile") as mock_stop, \
                 patch("nexus_engine.services.channel_scanner_service.is_profile_busy_or_queued", return_value=(False, "")):
                async with gpm_browser_session(clean_id) as (ctx, browser):
                    pass
                mock_stop.assert_not_called()

        asyncio.run(run_session())

    def test_stop_gpm_profile_prefers_close_and_fallbacks_to_stop(self):
        clean_id = "test-prof-close-1"
        _tool_automated_profiles.add(clean_id)

        # 1. When /profiles/close succeeds, it should not call /profiles/stop
        with patch("nexus_engine.services.gpm_service._request_gpm_api", return_value={"success": True}) as mock_api, \
             patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=None):
            res = stop_gpm_profile(clean_id, verify_delay=0)
            self.assertTrue(res)
            mock_api.assert_called_once_with(f"/profiles/close/{clean_id}", api_url=None, timeout=15.0)
            self.assertNotIn(clean_id, _tool_automated_profiles)

        # 2. When /profiles/close fails, it falls back to /profiles/stop
        _tool_automated_profiles.add(clean_id)
        def mock_api_side_effect(endpoint, **kwargs):
            if "close" in endpoint:
                return {"success": False}
            if "stop" in endpoint:
                return {"success": True}
            return {}

        with patch("nexus_engine.services.gpm_service._request_gpm_api", side_effect=mock_api_side_effect) as mock_fallback, \
             patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=None):
            res = stop_gpm_profile(clean_id, verify_delay=0)
            self.assertTrue(res)
            self.assertEqual(mock_fallback.call_count, 2)
            self.assertNotIn(clean_id, _tool_automated_profiles)

    def test_stop_gpm_profile_fail_safe_kills_lingering_process(self):
        clean_id = "test-prof-lingering"
        running_coords = {
            "remote_debugging_port": 12345,
            "process_id": 99999,
        }

        with patch("nexus_engine.services.gpm_service._request_gpm_api", return_value={"success": True}), \
             patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=running_coords), \
             patch("nexus_engine.services.gpm_service.kill_gpm_profile_processes") as mock_kill:
            stop_gpm_profile(clean_id, verify_delay=0)
            mock_kill.assert_called_once_with(clean_id, api_url=None)
