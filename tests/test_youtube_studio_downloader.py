from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import ANY

import pytest

from nexus_engine.services import youtube_studio_downloader as studio


CHANNEL_ID = "UCabcdefghijklmnopqrstuv"
VIDEO_ID = "abcdefghijk"


class FakeLocator:
    def __init__(self):
        self.filled_values = []

    def locator(self, *_args, **_kwargs):
        return self

    def get_by_role(self, *_args, **_kwargs):
        return self

    def filter(self, *_args, **_kwargs):
        return self

    async def fill(self, value, *_args, **_kwargs):
        self.filled_values.append(value)
        return None

    async def press(self, *_args, **_kwargs):
        return None

    async def hover(self, *_args, **_kwargs):
        return None

    async def click(self, *_args, **_kwargs):
        return None


class FakeDownload:
    def __init__(self, payload: bytes = b"studio-mp4"):
        self.payload = payload

    async def save_as(self, destination: str):
        from pathlib import Path

        Path(destination).write_bytes(self.payload)


class FakeDownloadContext:
    def __init__(self, download):
        self.download = download

    async def __aenter__(self):
        async def resolve_download():
            return self.download

        return SimpleNamespace(value=resolve_download())

    async def __aexit__(self, *_args):
        return False


class FakePage:
    def __init__(self, download=None):
        self.url = f"https://studio.youtube.com/channel/{CHANNEL_ID}/videos/upload"
        self.download = download or FakeDownload()
        self.generic = FakeLocator()
        self.visited_urls = []
        self.locator_selectors = []

    async def bring_to_front(self):
        return None

    async def goto(self, url, **_kwargs):
        self.visited_urls.append(url)
        self.url = url

    async def wait_for_timeout(self, _milliseconds):
        return None

    def locator(self, selector, *_args, **_kwargs):
        self.locator_selectors.append(selector)
        return self.generic

    def get_by_role(self, *_args, **_kwargs):
        return self.generic

    def expect_download(self, **_kwargs):
        return FakeDownloadContext(self.download)


class FakeContext:
    def __init__(self, page):
        self.page = page

    async def new_page(self):
        return self.page


def _install_browser_fakes(monkeypatch, page, locator_results):
    context = FakeContext(page)
    cleanup_calls = []

    @asynccontextmanager
    async def fake_session(*_args, **_kwargs):
        yield context, object(), {}

    async def fake_verify(*_args, **_kwargs):
        return {"logged_in": True, "identity_verified": True, "channel_id": CHANNEL_ID}

    results = iter(locator_results)

    async def fake_first_visible(_candidates):
        try:
            return next(results)
        except StopIteration:
            return None

    async def fake_cleanup(cleanup_context, cleanup_page, *, preserve=False):
        cleanup_calls.append((cleanup_context, cleanup_page, preserve))

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(studio, "channel_browser_session", fake_session)
    monkeypatch.setattr(studio, "verify_studio_source", fake_verify)
    monkeypatch.setattr(studio, "_first_visible", fake_first_visible)
    monkeypatch.setattr(studio, "cleanup_owned_page", fake_cleanup)
    monkeypatch.setattr(studio.asyncio, "sleep", no_sleep)
    return cleanup_calls


def test_studio_download_success_uses_owned_tab_and_finalizes_file(tmp_path, monkeypatch):
    page = FakePage()
    locator = FakeLocator()
    cleanup_calls = _install_browser_fakes(
        monkeypatch,
        page,
        [locator, locator],
    )
    monkeypatch.setattr(
        studio,
        "validate_downloaded_video",
        lambda path: {"size_bytes": path.stat().st_size, "streams": [{"codec_type": "video"}]},
    )
    destination = tmp_path / "video.mp4"

    result = asyncio.run(
        studio.download_video_from_studio(
            profile_id="gpm-profile",
            expected_channel_id=CHANNEL_ID,
            youtube_id=VIDEO_ID,
            destination=destination,
        )
    )

    assert result["path"] == str(destination)
    assert result["strategy"] == "direct_editor_v2"
    assert destination.read_bytes() == b"studio-mp4"
    assert page.visited_urls == [f"https://studio.youtube.com/video/{VIDEO_ID}/edit"]
    assert "[test-id='VIDEO_DOWNLOAD']" in page.locator_selectors
    assert locator.filled_values == []
    assert not destination.with_suffix(".mp4.partial").exists()
    assert cleanup_calls == [(ANY, page, False)]


def test_studio_missing_download_is_item_error_and_cleans_partial(tmp_path, monkeypatch):
    page = FakePage()
    locator = FakeLocator()
    cleanup_calls = _install_browser_fakes(
        monkeypatch,
        page,
        [locator, None],
    )
    destination = tmp_path / "video.mp4"

    with pytest.raises(studio.StudioDownloadUnavailable):
        asyncio.run(
            studio.download_video_from_studio(
                profile_id="gpm-profile",
                expected_channel_id=CHANNEL_ID,
                youtube_id=VIDEO_ID,
                destination=destination,
            )
        )

    assert not destination.exists()
    assert not destination.with_suffix(".mp4.partial").exists()
    assert cleanup_calls[0][1:] == (page, False)


def test_studio_timeout_is_systemic_but_not_immediately_fatal(tmp_path, monkeypatch):
    class TimeoutDownload:
        async def save_as(self, _destination):
            raise asyncio.TimeoutError

    page = FakePage(download=TimeoutDownload())
    locator = FakeLocator()
    _install_browser_fakes(monkeypatch, page, [locator, locator])

    with pytest.raises(studio.StudioDownloadTimeout) as caught:
        asyncio.run(
            studio.download_video_from_studio(
                profile_id="gpm-profile",
                expected_channel_id=CHANNEL_ID,
                youtube_id=VIDEO_ID,
                destination=tmp_path / "video.mp4",
            )
        )

    assert caught.value.systemic is True
    assert caught.value.fatal_batch is False


def test_studio_missing_editor_menu_is_systemic_but_uses_two_error_breaker(
    tmp_path, monkeypatch
):
    page = FakePage()
    _install_browser_fakes(monkeypatch, page, [None])

    with pytest.raises(studio.StudioUIContractError) as caught:
        asyncio.run(
            studio.download_video_from_studio(
                profile_id="gpm-profile",
                expected_channel_id=CHANNEL_ID,
                youtube_id=VIDEO_ID,
                destination=tmp_path / "video.mp4",
            )
        )

    assert caught.value.code == "YT_STUDIO_UI_CONTRACT"
    assert caught.value.systemic is True
    assert caught.value.fatal_batch is False


def test_studio_login_redirect_is_fatal_and_cleans_owned_tab(tmp_path, monkeypatch):
    class LoginRedirectPage(FakePage):
        async def goto(self, url, **_kwargs):
            self.visited_urls.append(url)
            self.url = "https://accounts.google.com/ServiceLogin"

    page = LoginRedirectPage()
    cleanup_calls = _install_browser_fakes(monkeypatch, page, [])

    with pytest.raises(studio.StudioAuthenticationRequired) as caught:
        asyncio.run(
            studio.download_video_from_studio(
                profile_id="gpm-profile",
                expected_channel_id=CHANNEL_ID,
                youtube_id=VIDEO_ID,
                destination=tmp_path / "video.mp4",
            )
        )

    assert caught.value.fatal_batch is True
    assert cleanup_calls == [(ANY, page, False)]


def test_studio_direct_editor_is_repeatable_without_persisted_filter_state(
    tmp_path, monkeypatch
):
    pages = [FakePage() for _ in range(4)]
    page_iter = iter(pages)
    locator = FakeLocator()
    cleanup_calls = []

    @asynccontextmanager
    async def fake_session(*_args, **_kwargs):
        page = next(page_iter)
        yield FakeContext(page), object(), {}

    async def fake_verify(*_args, **_kwargs):
        return {"logged_in": True, "identity_verified": True, "channel_id": CHANNEL_ID}

    async def fake_first_visible(_candidates):
        return locator

    async def fake_cleanup(cleanup_context, cleanup_page, *, preserve=False):
        cleanup_calls.append((cleanup_context, cleanup_page, preserve))

    monkeypatch.setattr(studio, "channel_browser_session", fake_session)
    monkeypatch.setattr(studio, "verify_studio_source", fake_verify)
    monkeypatch.setattr(studio, "_first_visible", fake_first_visible)
    monkeypatch.setattr(studio, "cleanup_owned_page", fake_cleanup)
    monkeypatch.setattr(
        studio,
        "validate_downloaded_video",
        lambda path: {"size_bytes": path.stat().st_size, "streams": [{"codec_type": "video"}]},
    )

    for index in range(4):
        destination = tmp_path / f"video-{index}.mp4"
        result = asyncio.run(
            studio.download_video_from_studio(
                profile_id="gpm-profile",
                expected_channel_id=CHANNEL_ID,
                youtube_id=VIDEO_ID,
                destination=destination,
            )
        )
        assert result["strategy"] == "direct_editor_v2"

    assert len(cleanup_calls) == 4
    assert all(
        page.visited_urls == [f"https://studio.youtube.com/video/{VIDEO_ID}/edit"]
        for page in pages
    )
    assert all(
        not any("filter" in selector.lower() or "text-input" in selector.lower() for selector in page.locator_selectors)
        for page in pages
    )


def test_validate_download_rejects_empty_or_invalid_file(tmp_path, monkeypatch):
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    with pytest.raises(studio.StudioDownloadInvalid):
        studio.validate_downloaded_video(empty)

    invalid = tmp_path / "invalid.mp4"
    invalid.write_bytes(b"x" * 2048)
    monkeypatch.setattr(studio.shutil, "which", lambda _name: "ffprobe")
    monkeypatch.setattr(
        studio.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"streams": [{"codec_type": "audio"}]}),
        ),
    )
    with pytest.raises(studio.StudioDownloadInvalid, match="video stream"):
        studio.validate_downloaded_video(invalid)


def test_wait_first_visible_allows_delayed_studio_results(monkeypatch):
    attempts = 0

    async def fake_first_visible(_candidates):
        nonlocal attempts
        attempts += 1
        return "row" if attempts == 3 else None

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(studio, "_first_visible", fake_first_visible)
    monkeypatch.setattr(studio.asyncio, "sleep", no_sleep)

    result = studio._run_sync(
        studio._wait_first_visible([object()], timeout_ms=2_000, poll_interval_ms=500)
    )

    assert result == "row"
    assert attempts == 3


def test_wait_first_visible_has_bounded_attempts(monkeypatch):
    attempts = 0

    async def fake_first_visible(_candidates):
        nonlocal attempts
        attempts += 1
        return None

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(studio, "_first_visible", fake_first_visible)
    monkeypatch.setattr(studio.asyncio, "sleep", no_sleep)

    result = studio._run_sync(
        studio._wait_first_visible([object()], timeout_ms=1_000, poll_interval_ms=500)
    )

    assert result is None
    assert attempts == 3


def test_verify_studio_source_classifies_login_and_identity(monkeypatch):
    async def not_logged_in(*_args, **_kwargs):
        return {"logged_in": False, "identity_verified": False, "message": "login required"}

    monkeypatch.setattr(studio, "verify_youtube_login", not_logged_in)
    with pytest.raises(studio.StudioAuthenticationRequired):
        asyncio.run(studio.verify_studio_source("gpm-profile", CHANNEL_ID))

    async def wrong_channel(*_args, **_kwargs):
        return {
            "logged_in": True,
            "identity_verified": False,
            "channel_id": "UCzzzzzzzzzzzzzzzzzzzzzz",
        }

    monkeypatch.setattr(studio, "verify_youtube_login", wrong_channel)
    with pytest.raises(studio.StudioIdentityMismatch):
        asyncio.run(studio.verify_studio_source("gpm-profile", CHANNEL_ID))
