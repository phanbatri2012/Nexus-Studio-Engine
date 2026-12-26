"""Download channel-owned videos through an authenticated YouTube Studio tab."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Coroutine

from nexus_engine.services.channel_scanner_service import (
    channel_browser_session,
    cleanup_owned_page,
)
from nexus_engine.services.gpm_youtube_automation import verify_youtube_login


logger = logging.getLogger(__name__)

CHANNEL_ID_PATTERN = re.compile(r"(?<![A-Za-z0-9_-])(UC[A-Za-z0-9_-]{22})(?![A-Za-z0-9_-])")
VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")
STUDIO_NAVIGATION_TIMEOUT_MS = 45_000
STUDIO_DOWNLOAD_EVENT_TIMEOUT_MS = 60_000
STUDIO_DOWNLOAD_SAVE_TIMEOUT_SECONDS = 30 * 60
MIN_VIDEO_BYTES = 1_024


class YouTubeStudioDownloadError(RuntimeError):
    """Structured Studio failure used by the batch circuit breaker."""

    code = "YT_STUDIO_DOWNLOAD_ERROR"
    systemic = False
    fatal_batch = False


class StudioAuthenticationRequired(YouTubeStudioDownloadError):
    code = "YT_STUDIO_AUTH_REQUIRED"
    systemic = True
    fatal_batch = True


class StudioIdentityMismatch(YouTubeStudioDownloadError):
    code = "YT_STUDIO_IDENTITY_MISMATCH"
    systemic = True
    fatal_batch = True


class StudioAutomationUnavailable(YouTubeStudioDownloadError):
    code = "YT_STUDIO_CDP_UNAVAILABLE"
    systemic = True
    fatal_batch = True


class StudioUIContractError(YouTubeStudioDownloadError):
    """Studio loaded, but its expected editor controls were unavailable."""

    code = "YT_STUDIO_UI_CONTRACT"
    systemic = True


class StudioVideoNotFound(YouTubeStudioDownloadError):
    code = "YT_STUDIO_VIDEO_NOT_FOUND"


class StudioDownloadUnavailable(YouTubeStudioDownloadError):
    code = "YT_STUDIO_DOWNLOAD_UNAVAILABLE"


class StudioDownloadTimeout(YouTubeStudioDownloadError):
    code = "YT_STUDIO_DOWNLOAD_TIMEOUT"
    systemic = True


class StudioDownloadInvalid(YouTubeStudioDownloadError):
    code = "YT_STUDIO_DOWNLOAD_INVALID"


def extract_canonical_channel_id(value: str) -> str:
    """Return a canonical UC channel id or an empty string."""
    match = CHANNEL_ID_PATTERN.search(str(value or "").strip())
    return match.group(1) if match else ""


def _run_sync(coroutine: Coroutine[Any, Any, Any]) -> Any:
    """Run one bounded browser coroutine from synchronous worker code."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)

    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, coroutine).result()


async def verify_studio_source(
    profile_id: str,
    expected_channel_id: str,
    *,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Fail closed unless the assigned profile is logged into the exact channel."""
    clean_profile_id = str(profile_id or "").strip()
    clean_channel_id = extract_canonical_channel_id(expected_channel_id)
    if not clean_profile_id or clean_profile_id.startswith("local_"):
        raise StudioAutomationUnavailable(
            "YouTube Studio cần GPM Profile có CDP và proxy riêng."
        )
    if not clean_channel_id:
        raise StudioIdentityMismatch(
            "Chế độ YouTube Studio yêu cầu Channel ID chuẩn dạng UC... trong Channel Hub."
        )
    try:
        result = await verify_youtube_login(
            clean_profile_id,
            timeout_seconds=timeout_seconds,
            expected_channel_id=clean_channel_id,
        )
    except Exception as exc:
        raise StudioAutomationUnavailable(
            f"Không thể kết nối CDP của GPM Profile để kiểm tra YouTube Studio: {exc}"
        ) from exc
    if not result.get("logged_in"):
        raise StudioAuthenticationRequired(
            str(result.get("message") or "GPM Profile chưa đăng nhập YouTube Studio.")
        )
    actual_channel_id = str(result.get("channel_id") or "").strip()
    if not result.get("identity_verified") or actual_channel_id != clean_channel_id:
        raise StudioIdentityMismatch(
            "GPM Profile đang đăng nhập sai kênh hoặc Studio không đọc được đúng Channel ID "
            f"{clean_channel_id}."
        )
    return result


def verify_studio_source_sync(profile_id: str, expected_channel_id: str) -> dict[str, Any]:
    return _run_sync(verify_studio_source(profile_id, expected_channel_id))


async def _first_visible(locator_candidates: list[Any]) -> Any | None:
    """Select the first visible locator from a fixed, bounded candidate list."""
    for locator in locator_candidates:
        try:
            if await locator.count() > 0 and await locator.first.is_visible():
                return locator.first
        except Exception:
            continue
    return None


async def _wait_first_visible(
    locator_candidates: list[Any],
    *,
    timeout_ms: int,
    poll_interval_ms: int = 500,
) -> Any | None:
    """Wait a bounded amount of time for asynchronously rendered Studio rows."""
    bounded_timeout_ms = max(0, int(timeout_ms))
    bounded_interval_ms = max(100, int(poll_interval_ms))
    max_attempts = max(1, (bounded_timeout_ms // bounded_interval_ms) + 1)
    for attempt in range(max_attempts):
        visible = await _first_visible(locator_candidates)
        if visible is not None:
            return visible
        if attempt + 1 < max_attempts:
            await asyncio.sleep(bounded_interval_ms / 1_000)
    return None


async def _read_page_text(page: Any) -> str:
    try:
        return str(await page.locator("body").inner_text(timeout=5_000) or "").lower()
    except Exception:
        return ""


def _download_unavailable_message(body_text: str) -> str:
    restricted_markers = (
        "copyright strike",
        "cảnh cáo bản quyền",
        "pre-approved audio",
        "âm thanh được phê duyệt trước",
        "downloaded this video 5 times",
        "tải video này xuống 5 lần",
        "removed from youtube",
        "đã bị xóa khỏi youtube",
    )
    if any(marker in body_text for marker in restricted_markers):
        return (
            "YouTube Studio không cho tải video này (video bị gỡ/strike, dùng âm thanh "
            "được duyệt trước hoặc đã chạm giới hạn 5 lần tải trong 24 giờ)."
        )
    return "Không tìm thấy quyền Download/Tải xuống cho video này trong YouTube Studio."


def validate_downloaded_video(path: Path) -> dict[str, Any]:
    """Require a non-empty MP4 with at least one readable video stream."""
    if not path.is_file() or path.stat().st_size < MIN_VIDEO_BYTES:
        raise StudioDownloadInvalid("File tải từ YouTube Studio bị rỗng hoặc quá nhỏ.")

    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if result.returncode != 0:
            raise StudioDownloadInvalid("ffprobe không đọc được file tải từ YouTube Studio.")
        try:
            streams = json.loads(result.stdout or "{}").get("streams") or []
        except json.JSONDecodeError as exc:
            raise StudioDownloadInvalid("Metadata MP4 tải từ Studio không hợp lệ.") from exc
    else:
        try:
            import av

            with av.open(str(path)) as container:
                streams = [
                    {"codec_type": stream.type, "codec_name": stream.codec_context.name}
                    for stream in container.streams
                ]
        except Exception as exc:
            raise StudioDownloadInvalid("Không đọc được stream trong MP4 tải từ Studio.") from exc

    if not any(stream.get("codec_type") == "video" for stream in streams):
        raise StudioDownloadInvalid("File tải từ Studio không có video stream hợp lệ.")
    return {"size_bytes": path.stat().st_size, "streams": streams}


async def download_video_from_studio(
    *,
    profile_id: str,
    expected_channel_id: str,
    youtube_id: str,
    destination: Path,
) -> dict[str, Any]:
    """Download one owned video from its direct Studio editor URL."""
    clean_video_id = str(youtube_id or "").strip()
    clean_channel_id = extract_canonical_channel_id(expected_channel_id)
    clean_profile_id = str(profile_id or "").strip()
    if not VIDEO_ID_PATTERN.fullmatch(clean_video_id):
        raise StudioVideoNotFound("YouTube Video ID không hợp lệ.")
    if not clean_channel_id:
        raise StudioIdentityMismatch("Thiếu Channel ID chuẩn UC... cho nguồn YouTube Studio.")
    if not clean_profile_id or clean_profile_id.startswith("local_"):
        raise StudioAutomationUnavailable("Nguồn YouTube Studio chưa có GPM Profile hợp lệ.")

    destination = Path(destination)
    partial_path = destination.with_suffix(destination.suffix + ".partial")
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial_path.unlink(missing_ok=True)
    destination.unlink(missing_ok=True)
    page = None
    context = None
    try:
        await verify_studio_source(
            clean_profile_id,
            clean_channel_id,
            timeout_seconds=30.0,
        )
        async with channel_browser_session(
            clean_profile_id,
            timeout_seconds=60.0,
        ) as (context, _browser, _profile_meta):
            page = await context.new_page()
            await page.bring_to_front()
            editor_url = f"https://studio.youtube.com/video/{clean_video_id}/edit"
            try:
                logger.info(
                    "Studio download stage=editor_navigation video=%s channel=%s",
                    clean_video_id,
                    clean_channel_id,
                )
                await page.goto(
                    editor_url,
                    wait_until="domcontentloaded",
                    timeout=STUDIO_NAVIGATION_TIMEOUT_MS,
                )
                await page.wait_for_timeout(2_000)
            except Exception as exc:
                raise StudioDownloadTimeout("YouTube Studio không tải xong trang editor đúng hạn.") from exc

            current_url = str(page.url or "")
            if "accounts.google.com" in current_url:
                raise StudioAuthenticationRequired(
                    "GPM Profile đã bị chuyển tới trang đăng nhập Google; hãy đăng nhập lại Studio."
                )
            expected_editor_path = f"/video/{clean_video_id}/edit"
            if expected_editor_path not in current_url:
                raise StudioVideoNotFound(
                    f"Studio không mở đúng editor của video {clean_video_id}; video có thể không thuộc kênh hoặc đã bị xóa."
                )

            menu_button = await _wait_first_visible(
                [
                    page.locator("#overflow-menu-button"),
                    page.get_by_role("button", name=re.compile(r"^(options|tùy chọn)$", re.I)),
                ],
                timeout_ms=30_000,
            )
            if menu_button is None:
                raise StudioUIContractError(
                    "Studio editor đã mở nhưng không tìm thấy nút Tùy chọn/Options."
                )
            try:
                await menu_button.click(timeout=5_000)
            except Exception as exc:
                try:
                    await menu_button.click(timeout=5_000, force=True)
                except Exception as force_exc:
                    raise StudioUIContractError(
                        "Studio editor không mở được menu Tùy chọn/Options."
                    ) from force_exc

            download_item = await _wait_first_visible(
                [
                    page.locator("[test-id='VIDEO_DOWNLOAD']"),
                    page.get_by_role("menuitem", name=re.compile(r"^(download|tải xuống)$", re.I)),
                    page.locator("ytcp-text-menu tp-yt-paper-item").filter(
                        has_text=re.compile(r"download|tải xuống", re.I)
                    ),
                ],
                timeout_ms=5_000,
            )
            if download_item is None:
                raise StudioDownloadUnavailable(_download_unavailable_message(await _read_page_text(page)))

            try:
                logger.info(
                    "Studio download stage=download_event video=%s strategy=direct_editor_v2",
                    clean_video_id,
                )
                async with page.expect_download(timeout=STUDIO_DOWNLOAD_EVENT_TIMEOUT_MS) as download_info:
                    await download_item.click(timeout=10_000)
                download = await download_info.value
                await asyncio.wait_for(
                    download.save_as(str(partial_path)),
                    timeout=STUDIO_DOWNLOAD_SAVE_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError as exc:
                raise StudioDownloadTimeout("YouTube Studio tải MP4 quá thời hạn 30 phút.") from exc
            except YouTubeStudioDownloadError:
                raise
            except Exception as exc:
                raise StudioDownloadTimeout(f"Không nhận được file tải từ YouTube Studio: {exc}") from exc

            validation = await asyncio.to_thread(validate_downloaded_video, partial_path)
            partial_path.replace(destination)
            logger.info(
                "Đã tải video %s từ Studio kênh %s (%d bytes)",
                clean_video_id,
                clean_channel_id,
                destination.stat().st_size,
            )
            return {
                "path": str(destination),
                "youtube_id": clean_video_id,
                "channel_id": clean_channel_id,
                "strategy": "direct_editor_v2",
                **validation,
            }
    except YouTubeStudioDownloadError:
        raise
    except Exception as exc:
        raise StudioAutomationUnavailable(
            f"Không thể dùng CDP của GPM Profile để tải video từ Studio: {exc}"
        ) from exc
    finally:
        partial_path.unlink(missing_ok=True)
        if page is not None:
            await cleanup_owned_page(context, page, preserve=False)


def download_video_from_studio_sync(**kwargs: Any) -> dict[str, Any]:
    return _run_sync(download_video_from_studio(**kwargs))
