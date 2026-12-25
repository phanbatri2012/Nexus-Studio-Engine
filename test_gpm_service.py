"""Unit and integration tests for GPM-Login v3 Local API service and database mapping."""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent / "src"))

import asyncio
import json
from unittest.mock import patch, MagicMock, AsyncMock
from fastapi.testclient import TestClient

from nexus_engine.services import gpm_service, database as db, api_security
from nexus_engine.main import app

client = TestClient(app)

# Authenticate test client for loopback API
session_res = client.get("/api/security/session", headers={"Origin": "http://127.0.0.1:5173"})
if session_res.status_code == 200:
    csrf_token = session_res.json()["csrf_token"]
    client.headers.update({
        "Origin": "http://127.0.0.1:5173",
        api_security.CSRF_HEADER_NAME: csrf_token,
    })


def test_gpm_config_load_and_save(tmp_path=None):
    from pathlib import Path
    import tempfile
    with tempfile.TemporaryDirectory() as temp_dir:
        tmp_path = Path(temp_dir)
        temp_config_path = tmp_path / "gpm_config.json"
        with patch("nexus_engine.services.gpm_service.GPM_CONFIG_PATH", temp_config_path), \
             patch("nexus_engine.services.gpm_service.DATA_DIR", tmp_path):
            
            # Test default config
            cfg = gpm_service.get_gpm_config()
            assert cfg["api_url"] == gpm_service.DEFAULT_GPM_API_URL
            assert cfg["timeout_seconds"] == gpm_service.DEFAULT_TIMEOUT_SECONDS
            assert "auto_stop_on_finish" not in cfg

            # Test save config
            saved = gpm_service.save_gpm_config(
                api_url="http://127.0.0.1:19995",
                timeout_seconds=20.0,
            )
            assert saved["api_url"] == "http://127.0.0.1:19995"
            assert saved["timeout_seconds"] == 20.0

            # Verify persisted on disk
            loaded = gpm_service.get_gpm_config()
            assert loaded["api_url"] == "http://127.0.0.1:19995"
            assert "auto_stop_on_finish" not in loaded
    print("✓ test_gpm_config_load_and_save passed")


def test_gpm_check_connection_online():
    mock_response_data = {
        "success": True,
        "data": {
            "current_page": 1,
            "per_page": 1,
            "total": 5,
            "data": [{"id": "profile-1", "name": "Channel 1"}]
        },
        "sender": "GPMLogin Global v3.0.2"
    }

    with patch("nexus_engine.services.gpm_service._request_gpm_api", return_value=mock_response_data):
        res = gpm_service.check_gpm_connection("http://127.0.0.1:19995")
        assert res["online"] is True
        assert res["total_profiles"] == 5
        assert res["sender"] == "GPMLogin Global v3.0.2"
    print("✓ test_gpm_check_connection_online passed")


def test_gpm_check_connection_offline():
    with patch("nexus_engine.services.gpm_service._request_gpm_api", side_effect=gpm_service.GpmConnectionError("Offline")):
        res = gpm_service.check_gpm_connection("http://127.0.0.1:19995")
        assert res["online"] is False
        assert res["total_profiles"] == 0
    print("✓ test_gpm_check_connection_offline passed")


def test_gpm_list_profiles():
    mock_response = {
        "success": True,
        "data": {
            "current_page": 1,
            "per_page": 100,
            "total": 2,
            "last_page": 1,
            "data": [
                {
                    "id": "uuid-1",
                    "name": "Kênh Review Phim",
                    "raw_proxy": "socks5://192.0.2.10:1080",
                    "browser": {"name": "chrome", "version": "137.0"},
                    "os": "windows",
                    "note": "Dedicated IP",
                    "created_at": "2026-09-18",
                    "tags": ["review", "vn"]
                },
                {
                    "id": "uuid-2",
                    "name": "Kênh Tin Tức",
                    "raw_proxy": "http://198.51.100.20:8080",
                    "browser": {"name": "chrome", "version": "137.0"},
                    "os": "windows",
                    "note": "",
                    "created_at": "2026-09-18",
                    "tags": []
                }
            ]
        }
    }

    with patch("nexus_engine.services.gpm_service._request_gpm_api", return_value=mock_response):
        result = gpm_service.list_gpm_profiles(search="Kênh", page=1, page_size=100)
        assert result["total"] == 2
        assert len(result["items"]) == 2
        p1 = result["items"][0]
        assert p1["id"] == "uuid-1"
        assert p1["name"] == "Kênh Review Phim"
        assert p1["raw_proxy"] == "socks5://192.0.2.10:1080"
    print("✓ test_gpm_list_profiles passed")


def test_gpm_start_and_stop_profile():
    mock_start_data = {
        "success": True,
        "data": {
            "profile_id": "uuid-1",
            "remote_debugging_port": 40444,
            "websocket_debugging_url": "ws://127.0.0.1:40444/devtools/browser/abc",
            "driver_path": "C:\\chromedriver.exe"
        }
    }
    with patch("nexus_engine.services.gpm_service._request_gpm_api", return_value=mock_start_data):
        data = gpm_service.start_gpm_profile("uuid-1", skip_proxy_check=True)
        assert data["remote_debugging_port"] == 40444
        assert "ws://127.0.0.1:40444" in data["websocket_debugging_url"]

    mock_stop_data = {"success": True, "data": None, "message": "OK"}
    with patch("nexus_engine.services.gpm_service._request_gpm_api", return_value=mock_stop_data):
        success = gpm_service.stop_gpm_profile("uuid-1")
        assert success is True
    print("✓ test_gpm_start_and_stop_profile passed")


def test_database_gpm_channel_mapping():
    channel = db.save_youtube_channel(
        channel_id="UC_TEST_GPM_CHANNEL_1",
        title="Test GPM Channel",
        thumbnail_url="http://example.com/icon.png",
        access_token_encrypted="",
        refresh_token_encrypted="",
        token_expiry="",
        scope="",
    )
    channel_db_id = channel["id"]

    updated = db.update_youtube_channel(
        channel_db_id,
        gpm_profile_id="gpm-uuid-999",
        gpm_profile_name="Profile Kênh 1",
        gpm_proxy_info="socks5://proxy-user:proxy-pass@1.2.3.4:1080",
        interaction_mode="gpm_browser",
        auto_heart=1,
    )
    assert updated["gpm_profile_id"] == "gpm-uuid-999"
    assert updated["gpm_profile_name"] == "Profile Kênh 1"
    assert updated["gpm_proxy_info"] == "socks5://proxy-user:proxy-pass@1.2.3.4:1080"
    assert updated["interaction_mode"] == "gpm_browser"
    assert updated["auto_heart"] == 1

    fetched = db.get_youtube_channel(channel_db_id)
    assert fetched["gpm_profile_id"] == "gpm-uuid-999"
    assert fetched["gpm_profile_name"] == "Profile Kênh 1"
    assert fetched["auto_heart"] == 1
    internal = db.get_youtube_channel(channel_db_id, include_tokens=True)
    assert internal["gpm_proxy_info"] == "socks5://proxy-user:proxy-pass@1.2.3.4:1080"

    # Test toggling auto_heart to 0
    updated_off = db.update_youtube_channel(channel_db_id, auto_heart=0)
    assert updated_off["auto_heart"] == 0

    db.delete_youtube_channel(channel_db_id)
    print("✓ test_database_gpm_channel_mapping passed")


def test_fastapi_gpm_endpoints():
    # Test GET /api/gpm/config
    res = client.get("/api/gpm/config")
    assert res.status_code == 200
    assert "api_url" in res.json()

    # Test POST /api/gpm/config
    res = client.post("/api/gpm/config", json={"api_url": "http://127.0.0.1:19995"})
    assert res.status_code == 200
    assert res.json()["api_url"] == "http://127.0.0.1:19995"

    # Test GET /api/gpm/status with mock
    with patch("nexus_engine.services.gpm_service.check_gpm_connection", return_value={"online": True, "total_profiles": 3}):
        res = client.get("/api/gpm/status")
        assert res.status_code == 200
        assert res.json()["online"] is True
        assert res.json()["total_profiles"] == 3

    # Test GET /api/gpm/profiles with mock
    mock_list = {
        "total": 1,
        "items": [{"id": "p1", "name": "Profile 1", "raw_proxy": "127.0.0.1:8080:user:pass"}]
    }
    with patch("nexus_engine.services.gpm_service.list_gpm_profiles", return_value=mock_list):
        res = client.get("/api/gpm/profiles")
        assert res.status_code == 200
        assert len(res.json()["items"]) == 1
        assert "raw_proxy" not in res.json()["items"][0]
        assert res.json()["items"][0]["proxy_display"] == "127.0.0.1:8080"

    # Test POST /api/gpm/profiles/{id}/start
    mock_start = {
        "profile_id": "p1",
        "remote_debugging_port": 12345,
        "websocket_debugging_url": "ws://127.0.0.1:12345/devtools"
    }
    with patch("nexus_engine.services.gpm_service.start_gpm_profile", return_value=mock_start):
        res = client.post("/api/gpm/profiles/p1/start", json={})
        assert res.status_code == 200
        assert res.json()["remote_debugging_port"] == 12345

    # Test POST /api/gpm/profiles/{id}/stop
    with patch("nexus_engine.services.gpm_service.stop_gpm_profile", return_value=True):
        res = client.post("/api/gpm/profiles/p1/stop")
        assert res.status_code == 200
        assert res.json()["success"] is True

    # Test POST /api/gpm/profiles/{id}/open-url
    mock_open_result = {
        "success": True,
        "profile_id": "p1",
        "url": "https://accounts.google.com/o/oauth2/auth",
        "message": "Đã mở URL trong GPM Profile p1",
    }
    with patch(
        "nexus_engine.services.gpm_youtube_automation.open_url_in_gpm_profile",
        return_value=mock_open_result,
    ):
        res = client.post(
            "/api/gpm/profiles/p1/open-url",
            json={"url": "https://accounts.google.com/o/oauth2/auth"},
        )
        assert res.status_code == 200
        assert res.json()["success"] is True
        assert res.json()["url"] == "https://accounts.google.com/o/oauth2/auth"
    print("✓ test_fastapi_gpm_endpoints passed")


def test_gpm_already_open_handling():
    """Test start_gpm_profile handles ALREADY_OPEN gracefully."""
    mock_resp = {"success": False, "data": None, "message": "ALREADY_OPEN"}
    with patch("nexus_engine.services.gpm_service._request_gpm_api", return_value=mock_resp), \
         patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=None):
        info = gpm_service.start_gpm_profile(
            "p_already_open",
            require_cdp=False,
            skip_proxy_check=True,
        )
        assert info["success"] is True
        assert info["status"] == "already_open"
        assert info["already_running_no_cdp"] is True

    # Operational code preserves an already-open non-CDP profile.
    with patch("nexus_engine.services.gpm_service._request_gpm_api", return_value=mock_resp) as request_api, \
         patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=None), \
         patch("nexus_engine.services.gpm_service.kill_gpm_profile_processes") as kill_processes:
        cdp_info = gpm_service.start_gpm_profile(
            "p_preserve",
            require_cdp=True,
            skip_proxy_check=True,
        )
        assert cdp_info["already_running_no_cdp"] is True
        assert request_api.call_count == 1
        kill_processes.assert_not_called()

    print("✓ test_gpm_already_open_handling passed")


def test_gpm_running_profile_with_unreachable_cdp_is_not_treated_as_closed():
    process_result = MagicMock()
    process_result.stdout = json.dumps(
        [
            {
                "ProcessId": 7654,
                "CommandLine": (
                    'chrome.exe --user-data-dir="C:\\Profiles\\profile-unreachable" '
                    "--remote-debugging-port=18889"
                ),
            }
        ]
    )
    with patch("nexus_engine.services.gpm_service.sys.platform", "win32"), patch(
        "nexus_engine.services.gpm_service.get_gpm_profile_detail",
        return_value={
            "id": "profile-unreachable",
            "profile_path": r"C:\Profiles\profile-unreachable",
        },
    ), patch(
        "nexus_engine.services.gpm_service.subprocess.run",
        return_value=process_result,
    ), patch(
        "nexus_engine.services.gpm_service.urllib.request.urlopen",
        side_effect=OSError("CDP is not ready"),
    ):
        result = gpm_service.find_running_gpm_profile_coordinates(
            "profile-unreachable"
        )

    assert result["already_running_cdp_unreachable"] is True
    assert result["remote_debugging_port"] == 18889
    assert result["process_id"] == 7654


def test_open_url_preserves_query_parameters_in_cdp_json_new():
    """Test that open_url_in_gpm_profile fully encodes URLs with query params for /json/new."""
    import asyncio
    import urllib.parse
    from nexus_engine.services import gpm_youtube_automation

    complex_url = (
        "https://accounts.google.com/o/oauth2/v2/auth?"
        "client_id=123.apps.googleusercontent.com&"
        "redirect_uri=http%3A%2F%2F127.0.0.1%3A8080%2Fapi%2Fyoutube-comments%2Foauth%2Fcallback&"
        "response_type=code&"
        "scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fyoutube.force-ssl&"
        "access_type=offline&state=xyz"
    )

    recorded_urls = []

    class DummyResponse:
        def __init__(self, data):
            self.data = data
            self.status = 200
        def read(self):
            return self.data
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    def dummy_urlopen(req, timeout=5.0):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        recorded_urls.append(url)
        if "/json/version" in url:
            return DummyResponse(json.dumps({"webSocketDebuggerUrl": "ws://127.0.0.1:19999/devtools/browser/tab-123"}).encode("utf-8"))
        if "/json/new" in url:
            return DummyResponse(json.dumps({"id": "tab-123"}).encode("utf-8"))
        return DummyResponse(b"")

    mock_launch = {"remote_debugging_port": 19999}
    with patch("nexus_engine.services.gpm_youtube_automation.start_gpm_profile", return_value=mock_launch), \
         patch("urllib.request.urlopen", side_effect=dummy_urlopen):
        result = asyncio.run(gpm_youtube_automation.open_url_in_gpm_profile("p1", complex_url))
        assert result["success"] is True
        assert result["url"] == complex_url

        # Verify that the URL sent to /json/new has the entire target_url percent-encoded
        new_tab_calls = [u for u in recorded_urls if "/json/new?" in u]
        assert len(new_tab_calls) >= 1
        assert not any("/json/list" in u for u in recorded_urls)
        expected_encoded = urllib.parse.quote(complex_url, safe="")
        assert f"/json/new?{expected_encoded}" in new_tab_calls[0]
        # Crucial invariant: there should be NO unencoded '&' in the /json/new URL (only 1 query param)
        query_part = new_tab_calls[0].split("/json/new?")[1]
        assert "&" not in query_part, "Query parameters must be percent-encoded to prevent DevTools parameter splitting"
    print("✓ test_open_url_preserves_query_parameters_in_cdp_json_new passed")


def test_open_tab_in_running_gpm_process_preserves_query_parameters():
    """Test that open_tab_in_running_gpm_process encodes complex URLs for /json/new properly."""
    import urllib.parse
    complex_url = "https://accounts.google.com/o/oauth2/v2/auth?client_id=abc&response_type=code&scope=yt"
    recorded_urls = []

    class DummyResponse:
        def __init__(self, data):
            self.data = data
            self.status = 200
        def read(self):
            return self.data
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    def dummy_urlopen(req, timeout=3.0):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        recorded_urls.append(url)
        if "/json/version" in url:
            return DummyResponse(json.dumps({"webSocketDebuggerUrl": "ws://127.0.0.1:18888/devtools/browser/tab-456"}).encode("utf-8"))
        if "/json/new" in url:
            return DummyResponse(json.dumps({"id": "tab-456"}).encode("utf-8"))
        return DummyResponse(b"")

    mock_process_output = json.dumps([{
        "CommandLine": r'"C:\chrome.exe" --remote-debugging-port=18888 --user-data-dir="C:\Profiles\p1"',
        "ExecutablePath": r"C:\chrome.exe",
        "ProcessId": 1234
    }])
    mock_run_result = MagicMock(stdout=mock_process_output)

    with patch("subprocess.run", return_value=mock_run_result), \
         patch("urllib.request.urlopen", side_effect=dummy_urlopen):
        result = gpm_service.open_tab_in_running_gpm_process("p1", complex_url)
        assert result["success"] is True
        assert result["method"] == "cdp_http"

        new_tab_calls = [u for u in recorded_urls if "/json/new?" in u]
        assert len(new_tab_calls) >= 1
        expected_encoded = urllib.parse.quote(complex_url, safe="")
        assert f"/json/new?{expected_encoded}" in new_tab_calls[0]
        query_part = new_tab_calls[0].split("/json/new?")[1]
        assert "&" not in query_part
    print("✓ test_open_tab_in_running_gpm_process_preserves_query_parameters passed")


def test_post_comment_reply_via_gpm_with_auto_heart():
    """Test post_comment_reply_via_gpm targets linked comment, clicks heart and submits reply."""
    from nexus_engine.services import gpm_youtube_automation

    class AsyncMockObject:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    mock_heart_btn = AsyncMock()
    mock_heart_btn.get_attribute = AsyncMock(side_effect=lambda attr: "false" if attr == "aria-pressed" else "Thả tim")
    mock_heart_btn.click = AsyncMock()

    mock_reply_btn = AsyncMock()
    mock_reply_btn.click = AsyncMock()

    mock_thread = AsyncMock()
    async def thread_query_selector(sel):
        if "heart" in sel or "tim" in sel:
            return mock_heart_btn
        if "reply" in sel or "Trả lời" in sel or "Phản hồi" in sel:
            return mock_reply_btn
        return None
    mock_thread.query_selector = AsyncMock(side_effect=thread_query_selector)

    mock_editable = AsyncMock()
    mock_editable.fill = AsyncMock()

    mock_submit_btn = AsyncMock()
    mock_submit_btn.click = AsyncMock()

    mock_page = AsyncMock()
    mock_page.goto = AsyncMock()
    mock_page.evaluate = AsyncMock()
    mock_page.wait_for_function = AsyncMock(return_value=True)
    async def page_wait_for_selector(sel, **kwargs):
        if "comment-thread" in sel:
            return mock_thread
        if "contenteditable" in sel:
            return mock_editable
        if "submit-button" in sel:
            return mock_submit_btn
        return None
    mock_page.wait_for_selector = AsyncMock(side_effect=page_wait_for_selector)
    mock_page.close = AsyncMock()

    mock_context = AsyncMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.pages = [mock_page]
    mock_page.is_closed = MagicMock(return_value=False)

    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def dummy_session(profile_id):
        yield (mock_context, AsyncMock(), {"id": profile_id})

    with patch("nexus_engine.services.gpm_youtube_automation.channel_browser_session", side_effect=dummy_session):
        res = asyncio.run(
            gpm_youtube_automation.post_comment_reply_via_gpm(
                profile_id="p1",
                video_url="https://www.youtube.com/watch?v=TEST_VID_1",
                comment_text="Cảm ơn bạn đã theo dõi!",
                comment_id="Ugx_TEST_CMT_1",
                auto_heart=True,
            )
        )
        assert res["success"] is True
        assert res["comment_id"] == "Ugx_TEST_CMT_1"
        assert res["hearted"] is True
        assert "lc=Ugx_TEST_CMT_1" in res["video_url"]
        mock_heart_btn.click.assert_called_once()
        mock_reply_btn.click.assert_called_once()
        mock_editable.fill.assert_called_once_with("Cảm ơn bạn đã theo dõi!")
        mock_submit_btn.click.assert_called_once()

    print("✓ test_post_comment_reply_via_gpm_with_auto_heart passed")


def test_wait_for_target_comment_thread_waits_for_layout_before_scrolling():
    """The comments placeholder must settle below the player before lazy-load scrolling."""
    from nexus_engine.services import gpm_youtube_automation

    events = []
    target_thread = AsyncMock()

    class FakePage:
        async def wait_for_selector(self, selector, **kwargs):
            events.append(("selector", selector))
            if "lc=Ugx_TARGET_1" in selector:
                return target_thread
            return AsyncMock()

        async def wait_for_function(self, expression, **kwargs):
            events.append(("layout", expression))
            return True

        async def evaluate(self, expression, *args):
            events.append(("evaluate", expression))
            return None

    result = asyncio.run(
        gpm_youtube_automation._wait_for_target_comment_thread(
            FakePage(),
            "Ugx_TARGET_1",
            timeout_seconds=5.0,
        )
    )

    assert result is target_thread
    layout_index = next(i for i, event in enumerate(events) if event[0] == "layout")
    scroll_index = next(i for i, event in enumerate(events) if event[0] == "evaluate")
    target_index = next(
        i for i, event in enumerate(events)
        if event[0] == "selector" and "lc=Ugx_TARGET_1" in event[1]
    )
    assert layout_index < scroll_index < target_index
    assert "documentTop" in events[layout_index][1]
    print("✓ test_wait_for_target_comment_thread_waits_for_layout_before_scrolling passed")


def test_wait_for_target_comment_thread_fails_closed_when_target_is_missing():
    """Never fall back to the first visible comment when the target permalink is absent."""
    from nexus_engine.services import gpm_youtube_automation

    first_thread = AsyncMock()

    class FakePage:
        async def wait_for_selector(self, selector, **kwargs):
            if "lc=Ugx_MISSING_1" in selector:
                return None
            if "ytd-comment-thread-renderer" in selector:
                return first_thread
            return AsyncMock()

        async def wait_for_function(self, expression, **kwargs):
            return True

        async def evaluate(self, expression, *args):
            return None

    try:
        asyncio.run(
            gpm_youtube_automation._wait_for_target_comment_thread(
                FakePage(),
                "Ugx_MISSING_1",
                timeout_seconds=5.0,
            )
        )
    except gpm_youtube_automation.GpmAutomationError as exc:
        assert "bình luận mục tiêu" in str(exc)
    else:
        raise AssertionError("Missing target comment must fail closed")

    first_thread.query_selector.assert_not_called()
    print("✓ test_wait_for_target_comment_thread_fails_closed_when_target_is_missing passed")


def test_post_comment_reply_via_gpm_rejects_unsafe_comment_id():
    """Untrusted comment IDs must not be interpolated into a CSS selector."""
    from nexus_engine.services import gpm_youtube_automation

    try:
        asyncio.run(
            gpm_youtube_automation.post_comment_reply_via_gpm(
                profile_id="p1",
                video_url="https://www.youtube.com/watch?v=TEST_VID_1",
                comment_text="Cảm ơn bạn!",
                comment_id='Ugx_bad\"]:has(*)',
            )
        )
    except ValueError as exc:
        assert "comment_id" in str(exc)
    else:
        raise AssertionError("Unsafe comment_id must be rejected before browser use")
    print("✓ test_post_comment_reply_via_gpm_rejects_unsafe_comment_id passed")


def test_post_comment_reply_via_gpm_captures_diagnostics_before_failing_closed():
    """A missing target produces redacted diagnostics and never touches another thread."""
    from contextlib import asynccontextmanager
    from nexus_engine.services import gpm_youtube_automation

    first_thread = AsyncMock()
    mock_page = AsyncMock()
    mock_page.url = "https://www.youtube.com/watch?v=TEST_VID_1&lc=Ugx_MISSING_1"
    mock_page.goto = AsyncMock()
    mock_page.bring_to_front = AsyncMock()
    mock_page.wait_for_function = AsyncMock(return_value=True)
    mock_page.evaluate = AsyncMock(side_effect=[None, {"thread_count": 1}])

    async def page_wait_for_selector(selector, **kwargs):
        if "lc=Ugx_MISSING_1" in selector:
            return None
        if "ytd-comment-thread-renderer" in selector:
            return first_thread
        return AsyncMock()

    mock_page.wait_for_selector = AsyncMock(side_effect=page_wait_for_selector)
    mock_context = AsyncMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)

    @asynccontextmanager
    async def dummy_session(profile_id):
        yield (mock_context, AsyncMock(), {"id": profile_id})

    diagnostics = AsyncMock(
        return_value={"dom_path": "debug_youtube_comment_reply_safe.html"}
    )
    cleanup = AsyncMock()
    with (
        patch(
            "nexus_engine.services.gpm_youtube_automation.channel_browser_session",
            side_effect=dummy_session,
        ),
        patch(
            "nexus_engine.services.gpm_youtube_automation.capture_browser_diagnostics_async",
            diagnostics,
        ),
        patch(
            "nexus_engine.services.gpm_youtube_automation.cleanup_owned_page",
            cleanup,
        ),
    ):
        try:
            asyncio.run(
                gpm_youtube_automation.post_comment_reply_via_gpm(
                    profile_id="p1",
                    video_url="https://www.youtube.com/watch?v=TEST_VID_1",
                    comment_text="Cảm ơn bạn!",
                    comment_id="Ugx_MISSING_1",
                    auto_heart=True,
                    timeout_seconds=5.0,
                )
            )
        except gpm_youtube_automation.GpmAutomationError as exc:
            assert "debug_youtube_comment_reply_safe.html" in str(exc)
        else:
            raise AssertionError("Missing target must fail after diagnostics capture")

    diagnostics.assert_awaited_once()
    first_thread.query_selector.assert_not_called()
    cleanup.assert_awaited_once_with(mock_context, mock_page, preserve=True)
    print("✓ test_post_comment_reply_via_gpm_captures_diagnostics_before_failing_closed passed")


def test_gpm_session_reuses_running_profile_without_duplicate_window():
    """Verify that if a profile is already open, gpm_browser_session reuses it and never kills it on exit."""
    mock_running_coords = {
        "remote_debugging_port": 19998,
        "websocket_debugging_url": "ws://127.0.0.1:19998/devtools/browser/xyz",
        "selenium_remote_debug_address": "127.0.0.1:19998",
        "profile_id": "gkvs-profile",
        "status": "already_open",
        "already_running": True,
    }

    mock_browser = AsyncMock()
    mock_context = AsyncMock()
    mock_playwright = AsyncMock()
    mock_playwright.chromium.connect_over_cdp = AsyncMock(return_value=mock_browser)
    mock_browser.contexts = [mock_context]

    api_calls = []
    def fake_request_api(endpoint, *args, **kwargs):
        api_calls.append(endpoint)
        return {"success": True, "data": {}}

    with patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=mock_running_coords), \
         patch("nexus_engine.services.gpm_service._request_gpm_api", side_effect=fake_request_api), \
         patch("nexus_engine.services.gpm_service.wait_for_cdp_readiness", AsyncMock(return_value="ws://127.0.0.1:19998/devtools/browser/xyz")), \
         patch("playwright.async_api.async_playwright") as mock_pw_factory:

        mock_pw_cm = MagicMock()
        mock_pw_cm.start = AsyncMock(return_value=mock_playwright)
        mock_pw_factory.return_value = mock_pw_cm

        async def run_session():
            async with gpm_service.gpm_browser_session("gkvs-profile") as (ctx, br):
                assert ctx is mock_context

        asyncio.run(run_session())

        # Assert no /profiles/start and no /profiles/stop API calls were made to GPM
        assert not any("start" in call for call in api_calls), f"Unexpected start call in {api_calls}"
        assert not any("stop" in call for call in api_calls), f"Unexpected stop call in {api_calls}"
        # Assert browser was NOT closed because it was already running before
        mock_browser.close.assert_not_called()

    print("✓ test_gpm_session_reuses_running_profile_without_duplicate_window passed")


def test_gpm_session_stops_profile_when_started_by_session_on_success():
    """A profile started by Nexus is automatically stopped on success when it was originally closed."""
    mock_launch_data = {
        "success": True,
        "data": {
            "remote_debugging_port": 19997,
            "websocket_debugging_url": "ws://127.0.0.1:19997/devtools/browser/abc",
            "selenium_remote_debug_address": "127.0.0.1:19997",
            "profile_id": "temp-profile",
        }
    }

    mock_browser = AsyncMock()
    mock_context = AsyncMock()
    mock_playwright = AsyncMock()
    mock_playwright.chromium.connect_over_cdp = AsyncMock(return_value=mock_browser)
    mock_browser.contexts = [mock_context]

    api_calls = []
    def fake_request_api(endpoint, *args, **kwargs):
        api_calls.append(endpoint)
        if "start" in endpoint:
            return mock_launch_data
        return {"success": True, "data": {}}

    with patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=None), \
         patch("nexus_engine.services.gpm_service._request_gpm_api", side_effect=fake_request_api), \
         patch("nexus_engine.services.gpm_service.wait_for_cdp_readiness", AsyncMock(return_value="ws://127.0.0.1:19997/devtools/browser/abc")), \
         patch("playwright.async_api.async_playwright") as mock_pw_factory:

        mock_pw_cm = MagicMock()
        mock_pw_cm.start = AsyncMock(return_value=mock_playwright)
        mock_pw_factory.return_value = mock_pw_cm

        async def run_session():
            async with gpm_service.gpm_browser_session("temp-profile") as (ctx, br):
                assert ctx is mock_context

        asyncio.run(run_session())

        # The session starts once, disconnects Playwright, and closes the profile on success.
        assert any("start" in call for call in api_calls), f"Expected start call in {api_calls}"
        assert any("close" in call for call in api_calls), f"Expected close call in {api_calls}"
        mock_playwright.stop.assert_called_once()

    print("✓ test_gpm_session_stops_profile_when_started_by_session_on_success passed")


def test_gpm_session_preserves_profile_when_started_by_session_on_error():
    """A profile started by Nexus is preserved (Option B) if an error occurs during the session."""
    mock_launch_data = {
        "success": True,
        "data": {
            "remote_debugging_port": 19997,
            "websocket_debugging_url": "ws://127.0.0.1:19997/devtools/browser/abc",
            "selenium_remote_debug_address": "127.0.0.1:19997",
            "profile_id": "temp-profile-err",
        }
    }

    mock_browser = AsyncMock()
    mock_context = AsyncMock()
    mock_playwright = AsyncMock()
    mock_playwright.chromium.connect_over_cdp = AsyncMock(return_value=mock_browser)
    mock_browser.contexts = [mock_context]

    api_calls = []
    def fake_request_api(endpoint, *args, **kwargs):
        api_calls.append(endpoint)
        if "start" in endpoint:
            return mock_launch_data
        return {"success": True, "data": {}}

    with patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=None), \
         patch("nexus_engine.services.gpm_service._request_gpm_api", side_effect=fake_request_api), \
         patch("nexus_engine.services.gpm_service.wait_for_cdp_readiness", AsyncMock(return_value="ws://127.0.0.1:19997/devtools/browser/abc")), \
         patch("playwright.async_api.async_playwright") as mock_pw_factory:

        mock_pw_cm = MagicMock()
        mock_pw_cm.start = AsyncMock(return_value=mock_playwright)
        mock_pw_factory.return_value = mock_pw_cm

        async def run_session():
            async with gpm_service.gpm_browser_session("temp-profile-err") as (ctx, br):
                raise RuntimeError("Upload network failure simulation")

        try:
            asyncio.run(run_session())
            assert False, "Should have raised RuntimeError"
        except RuntimeError:
            pass

        # The session started, had an error, Playwright stopped, but GPM stop was NEVER called.
        assert any("start" in call for call in api_calls), f"Expected start call in {api_calls}"
        assert not any("stop" in call for call in api_calls), f"Unexpected stop call in {api_calls}"
        mock_playwright.stop.assert_called_once()

    print("✓ test_gpm_session_preserves_profile_when_started_by_session_on_error passed")


def test_gpm_session_cdp_failure_never_restarts_profile():
    launch_info = {
        "remote_debugging_port": 19996,
        "websocket_debugging_url": "ws://127.0.0.1:19996/devtools/browser/stale",
    }

    with patch("nexus_engine.services.gpm_service.start_gpm_profile", return_value=launch_info) as start_profile, \
         patch("nexus_engine.services.gpm_service.wait_for_cdp_readiness", AsyncMock(side_effect=RuntimeError("CDP down"))), \
         patch("nexus_engine.services.gpm_service.find_running_gpm_profile_coordinates", return_value=None), \
         patch("nexus_engine.services.gpm_service.stop_gpm_profile") as stop_profile, \
         patch("nexus_engine.services.gpm_service.kill_gpm_profile_processes") as kill_processes:
        async def run_session():
            async with gpm_service.gpm_browser_session("stale-profile"):
                raise AssertionError("Session must not connect")

        try:
            asyncio.run(run_session())
        except gpm_service.GpmConnectionError:
            pass
        else:
            raise AssertionError("Expected GpmConnectionError")

        start_profile.assert_called_once()
        stop_profile.assert_not_called()
        kill_processes.assert_not_called()


def test_wait_for_cdp_readiness():
    """Verify that wait_for_cdp_readiness polls /json/version and returns wsUrl successfully."""
    mock_version = {
        "Browser": "Chrome/124.0.6367.29",
        "webSocketDebuggerUrl": "ws://127.0.0.1:60587/devtools/browser/test-uuid"
    }
    with patch("nexus_engine.services.gpm_service.get_cdp_version_info", return_value=mock_version):
        res = asyncio.run(gpm_service.wait_for_cdp_readiness(port=60587, max_wait_seconds=2.0))
        assert res == "ws://127.0.0.1:60587/devtools/browser/test-uuid"

    # Test fallback to ws_url
    with patch("nexus_engine.services.gpm_service.get_cdp_version_info", return_value=None):
        res = asyncio.run(gpm_service.wait_for_cdp_readiness(ws_url="ws://127.0.0.1:55555/devtools/browser/direct", max_wait_seconds=0.1))
        assert res == "ws://127.0.0.1:55555/devtools/browser/direct"
    print("✓ test_wait_for_cdp_readiness passed")


if __name__ == "__main__":
    test_gpm_config_load_and_save()
    test_gpm_check_connection_online()
    test_gpm_check_connection_offline()
    test_gpm_list_profiles()
    test_gpm_start_and_stop_profile()
    test_gpm_already_open_handling()
    test_gpm_running_profile_with_unreachable_cdp_is_not_treated_as_closed()
    test_open_url_preserves_query_parameters_in_cdp_json_new()
    test_open_tab_in_running_gpm_process_preserves_query_parameters()
    test_database_gpm_channel_mapping()
    test_fastapi_gpm_endpoints()
    test_post_comment_reply_via_gpm_with_auto_heart()
    test_wait_for_target_comment_thread_waits_for_layout_before_scrolling()
    test_wait_for_target_comment_thread_fails_closed_when_target_is_missing()
    test_post_comment_reply_via_gpm_rejects_unsafe_comment_id()
    test_post_comment_reply_via_gpm_captures_diagnostics_before_failing_closed()
    test_gpm_session_reuses_running_profile_without_duplicate_window()
    test_gpm_session_stops_profile_when_started_by_session_on_success()
    test_gpm_session_preserves_profile_when_started_by_session_on_error()
    test_gpm_session_cdp_failure_never_restarts_profile()
    test_wait_for_cdp_readiness()
    print("\n🎉 ALL GPM TESTS PASSED SUCCESSFULLY!")
