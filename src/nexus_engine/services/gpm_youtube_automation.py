"""YouTube Studio web automation helpers executed inside dedicated GPM-Login profile sessions.

All operations execute strictly via Playwright CDP connected to the GPM profile,
guaranteeing 100% traffic isolation over the profile's dedicated proxy IP.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from pathlib import Path
from typing import Any, Callable
import urllib.parse
import urllib.request

from nexus_engine.services import human_behavior as hb
from nexus_engine.services.gpm_service import (
    open_tab_in_running_gpm_process,
    start_gpm_profile,
    wait_for_cdp_readiness,
)
from nexus_engine.services.channel_scanner_service import (
    BrowserAutomationBlocked,
    channel_browser_session,
    cleanup_owned_page,
)
from nexus_engine.services.browser_diagnostics import capture_browser_diagnostics_async

logger = logging.getLogger(__name__)


class GpmAutomationError(RuntimeError):
    """Raised when an automation action fails inside a GPM browser session."""


class GpmAutomationIdentityError(GpmAutomationError):
    """Raised when the assigned profile is not logged into the expected channel."""


class GpmAutomationBlocked(GpmAutomationError):
    """Raised when YouTube shows a terminal blocker that requires user action."""


_COMMENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_COMMENTS_ROOT_SELECTOR = "ytd-comments, ytd-watch-flexy #comments"
_COMMENT_RENDERER_SELECTOR = "ytd-comment-thread-renderer, ytd-comment-view-model"


def _validate_comment_id(comment_id: str) -> str:
    clean_id = str(comment_id or "").strip()
    if clean_id and not _COMMENT_ID_PATTERN.fullmatch(clean_id):
        raise ValueError("comment_id YouTube không hợp lệ.")
    return clean_id


async def _wait_for_target_comment_thread(
    page: Any,
    comment_id: str,
    *,
    timeout_seconds: float,
) -> Any:
    """Trigger comment lazy-loading and return only the verified target thread."""
    clean_comment_id = _validate_comment_id(comment_id)
    if not clean_comment_id:
        raise GpmAutomationError("Thiếu comment_id để xác minh bình luận mục tiêu.")

    target_selector = (
        f'ytd-comment-thread-renderer:has(a[href*="lc={clean_comment_id}"]), '
        f'ytd-comment-view-model:has(a[href*="lc={clean_comment_id}"])'
    )
    total_timeout = max(3.0, min(float(timeout_seconds), 60.0))
    deadline = time.monotonic() + total_timeout
    max_iterations = max(4, min(40, int(total_timeout / 0.5) + 1))
    last_error: Exception | None = None

    # The responsive one-column layout can keep ytd-comments at zero height until
    # the viewport crosses the recommendations feed. Always make bounded scroll
    # progress instead of waiting for a height change that itself requires scroll.
    for _iteration in range(max_iterations):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        selector_timeout_ms = max(100, min(750, int(remaining * 1000)))
        try:
            target_thread = await page.wait_for_selector(
                target_selector,
                state="visible",
                timeout=selector_timeout_ms,
            )
            if target_thread:
                return target_thread
        except Exception as exc:
            last_error = exc

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            scroll_delta = await asyncio.wait_for(
                page.evaluate(
                    """(targetSelector) => {
                        const target = document.querySelector(targetSelector);
                        const comments = document.querySelector('ytd-comments')
                            || document.querySelector('ytd-watch-flexy #comments');
                        const viewport = Math.max(window.innerHeight || 0, 600);
                        if (target && target.closest(
                            'ytd-comment-thread-renderer, ytd-comment-view-model'
                        )) {
                            const rect = target.getBoundingClientRect();
                            if (rect.top >= viewport * 0.15 && rect.top <= viewport * 0.75) {
                                return 0;
                            }
                            return Math.round(rect.top - viewport * 0.35);
                        }
                        if (comments) {
                            const rect = comments.getBoundingClientRect();
                            if (rect.width > 0 && rect.height > 0) {
                                if (rect.top >= 0 && rect.top <= viewport * 0.65) {
                                    return Math.max(260, Math.floor(viewport * 0.45));
                                }
                                return Math.round(rect.top - viewport * 0.25);
                            }
                        }
                        return Math.max(420, Math.floor(viewport * 0.72));
                    }""",
                    target_selector,
                ),
                timeout=max(0.1, min(2.0, remaining)),
            )
            if isinstance(scroll_delta, (int, float)) and abs(float(scroll_delta)) > 5.0:
                await hb.async_human_scroll(page, float(scroll_delta))
        except Exception as exc:
            last_error = exc

        remaining = deadline - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(min(hb.sample_human_delay(0.25, 0.55), remaining))

    page_state = await _collect_comment_page_state(page)
    markers = [str(marker) for marker in page_state.get("markers") or [] if marker]
    if markers:
        raise GpmAutomationBlocked(
            "YouTube đang chặn phần bình luận: " + ", ".join(markers)
        )
    renderer_count = int(page_state.get("thread_count") or 0) + int(
        page_state.get("view_model_count") or 0
    )
    if renderer_count > 0:
        message = (
            f"YouTube đã tải danh sách nhưng chưa hiển thị bình luận mục tiêu "
            f"'{clean_comment_id}' trong {total_timeout:.0f} giây."
        )
    elif page_state.get("comments_attached"):
        message = (
            "Phần bình luận YouTube vẫn ở trạng thái lazy-load/skeleton sau "
            f"{total_timeout:.0f} giây."
        )
    else:
        message = (
            "YouTube chưa gắn phần bình luận vào trang sau "
            f"{total_timeout:.0f} giây."
        )
    if last_error is not None:
        raise GpmAutomationError(message) from last_error
    raise GpmAutomationError(message)


async def _collect_comment_page_state(page: Any) -> dict[str, Any]:
    """Collect non-sensitive DOM state for failure logs."""
    try:
        state = await asyncio.wait_for(
            page.evaluate(
                """() => {
                    const comments = document.querySelector('ytd-comments')
                        || document.querySelector('ytd-watch-flexy #comments');
                    const rect = comments ? comments.getBoundingClientRect() : null;
                    const body = (document.body?.innerText || '').toLowerCase();
                    const markers = [
                        'comments are turned off', 'comments are disabled',
                        'restricted mode has hidden comments',
                        'chế độ hạn chế đã ẩn bình luận', 'bình luận bị tắt',
                        'confirm your age', 'xác nhận tuổi',
                        'unusual traffic', 'lưu lượng truy cập bất thường'
                    ];
                    return {
                        ready_state: document.readyState,
                        viewport_height: window.innerHeight,
                        scroll_y: window.scrollY,
                        scroll_height: document.documentElement.scrollHeight,
                        comments_attached: Boolean(comments),
                        comments_document_top: rect ? rect.top + window.scrollY : null,
                        comments_width: rect ? rect.width : null,
                        comments_height: rect ? rect.height : null,
                        thread_count: document.querySelectorAll('ytd-comment-thread-renderer').length,
                        view_model_count: document.querySelectorAll('ytd-comment-view-model').length,
                        highlighted_count: document.querySelectorAll(
                            'ytd-comment-thread-renderer[is-highlighted], ytd-comment-view-model[is-highlighted]'
                        ).length,
                        skeleton_count: document.querySelectorAll(
                            'ytd-comments tp-yt-paper-spinner, ytd-comments #placeholder-area'
                        ).length,
                        markers: markers.filter(marker => body.includes(marker)),
                    };
                }"""
            ),
            timeout=2.0,
        )
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


async def verify_youtube_login(
    profile_id: str,
    timeout_seconds: float = 20.0,
    expected_channel_id: str = "",
) -> dict[str, Any]:
    """Check the Studio session and, when supplied, verify its assigned channel."""
    logger.info("Kiểm tra đăng nhập YouTube trên GPM profile %s", profile_id)
    async with channel_browser_session(profile_id) as (context, _browser, _profile_meta):
        page = await context.new_page()
        await page.bring_to_front()
        preserve_page = True
        try:
            await page.goto("https://studio.youtube.com", wait_until="domcontentloaded", timeout=int(timeout_seconds * 1000))
            await asyncio.sleep(2.0)
            current_url = page.url

            # If redirected to Google login page
            if "accounts.google.com" in current_url:
                return {
                    "logged_in": False,
                    "identity_verified": False,
                    "channel_title": "",
                    "channel_id": "",
                    "url": current_url,
                    "message": "Chưa đăng nhập Google trong Profile này. Vui lòng mở Profile trên GPM để đăng nhập.",
                }

            # Check if Studio loaded
            if "studio.youtube.com" in current_url:
                title = await page.title()
                channel_name = ""
                channel_id = ""
                try:
                    name_elem = await page.query_selector("#entity-name, #channel-name, #header-channel-name")
                    if name_elem:
                        channel_name = (await name_elem.inner_text()).strip()
                except Exception:
                    pass

                match = re.search(r"/channel/(UC[\w-]+)", current_url)
                if match:
                    channel_id = match.group(1)
                if not channel_id:
                    try:
                        channel_link = await page.query_selector('a[href*="/channel/UC"]')
                        href = await channel_link.get_attribute("href") if channel_link else ""
                        match = re.search(r"/channel/(UC[\w-]+)", str(href or ""))
                        channel_id = match.group(1) if match else ""
                    except Exception:
                        channel_id = ""

                expected = str(expected_channel_id or "").strip()
                identity_verified = bool(channel_id) and (not expected or channel_id == expected)
                if expected and not channel_id:
                    message = "Studio đã đăng nhập nhưng chưa đọc được Channel ID để đối chiếu."
                elif expected and channel_id != expected:
                    message = "Profile đang đăng nhập một kênh khác với kênh được gán."
                else:
                    message = "Đã đăng nhập và xác minh đúng YouTube Studio."

                preserve_page = False
                return {
                    "logged_in": True,
                    "identity_verified": identity_verified,
                    "channel_title": channel_name or title,
                    "channel_id": channel_id,
                    "url": current_url,
                    "message": message,
                }

            return {
                "logged_in": False,
                "identity_verified": False,
                "channel_title": "",
                "channel_id": "",
                "url": current_url,
                "message": f"Trang hiện tại: {current_url}",
            }
        except Exception as exc:
            logger.error("Lỗi khi kiểm tra đăng nhập YouTube trên GPM: %s", exc)
            return {
                "logged_in": False,
                "identity_verified": False,
                "channel_title": "",
                "channel_id": "",
                "url": "",
                "message": f"Không thể kết nối YouTube Studio: {exc}",
            }
        finally:
            await cleanup_owned_page(context, page, preserve=preserve_page)


async def human_type_text(
    page: Any,
    element: Any,
    text: str,
    *,
    min_delay_ms: int = 45,
    max_delay_ms: int = 120,
    hesitation_probability: float = 0.08,
    typo_probability: float = 0.0,
    review_pause_range: tuple[float, float] = (1.2, 3.4),
) -> None:
    """Type text into an editable element with human-like keystroke variance and pauses."""
    clean_text = str(text or "").strip()
    if not clean_text or element is None:
        return

    await hb.async_human_type(
        page,
        element,
        clean_text,
        min_delay_ms=min_delay_ms,
        max_delay_ms=max_delay_ms,
        hesitation_probability=hesitation_probability,
        typo_probability=typo_probability,
        clear_existing=False,
        click_first=True,
        review_pause_range=review_pause_range,
    )


async def _is_page_closed(page: Any) -> bool:
    if page is None:
        return True
    try:
        check = getattr(page, "is_closed", None)
        if callable(check):
            res = check()
            if asyncio.iscoroutine(res):
                res = await res
            return bool(res)
    except Exception:
        return True
    return False


async def simulate_pre_comment_dwell(
    page: Any,
    *,
    min_seconds: float = 10.0,
    max_seconds: float = 60.0,
    progress_callback: Callable[[str], None] | None = None,
) -> float:
    """Simulate realistic reading and browsing dwell time before interacting with comments."""
    if await _is_page_closed(page):
        return 0.0

    target_dwell = hb.sample_human_delay(max(1.0, min_seconds), max(min_seconds, max_seconds))
    logger.info("Chờ tự nhiên trước khi bình luận: %.1f giây", target_dwell)
    if progress_callback:
        try:
            progress_callback(f"Đang xem video và đọc bình luận ({int(target_dwell)}s)...")
        except Exception:
            pass

    start_time = time.monotonic()
    deadline = start_time + target_dwell + 5.0
    max_iterations = int(target_dwell / 1.5) + 20
    iteration = 0

    while time.monotonic() - start_time < target_dwell and iteration < max_iterations:
        iteration += 1
        if time.monotonic() >= deadline:
            break
        if await _is_page_closed(page):
            break

        slice_duration = min(hb.sample_human_delay(2.2, 4.8), max(0.4, target_dwell - (time.monotonic() - start_time)))
        if slice_duration <= 0.2:
            break

        try:
            action_roll = random.random()
            if action_roll < 0.35:
                x = random.randint(250, 750)
                y = random.randint(250, 550)
                await hb.async_move_mouse(page, x, y)
            elif action_roll < 0.60:
                delta_y = random.choice([random.randint(80, 220), -random.randint(60, 160)])
                await hb.async_human_scroll(page, delta_y)
        except Exception:
            pass

        await asyncio.sleep(slice_duration)

    elapsed = round(time.monotonic() - start_time, 1)
    return elapsed


async def simulate_post_comment_retention(
    page: Any,
    *,
    min_seconds: float = 60.0,
    max_seconds: float = 120.0,
    progress_callback: Callable[[str], None] | None = None,
) -> float:
    """Linger on the video page after commenting to accumulate natural session retention and watch time."""
    if await _is_page_closed(page):
        return 0.0

    target_retention = hb.sample_human_delay(max(5.0, min_seconds), max(min_seconds, max_seconds))
    logger.info("Lưu lại trang và xem tiếp video sau khi bình luận: %.1f giây", target_retention)
    if progress_callback:
        try:
            progress_callback(
                f"Đã gửi bình luận thành công; đang xem tiếp video ({int(target_retention)}s) trước khi đóng tab..."
            )
        except Exception:
            pass

    start_time = time.monotonic()
    deadline = start_time + target_retention + 10.0
    max_iterations = int(target_retention / 3.0) + 30
    iteration = 0
    last_report_time = start_time

    try:
        if random.random() < 0.78:
            await hb.async_human_scroll(page, -random.randint(280, 580))
            await asyncio.sleep(hb.sample_human_delay(0.7, 1.5))
    except Exception:
        pass

    while time.monotonic() - start_time < target_retention and iteration < max_iterations:
        iteration += 1
        if time.monotonic() >= deadline:
            break
        if await _is_page_closed(page):
            break

        now = time.monotonic()
        remaining = max(0, int(target_retention - (now - start_time)))
        if progress_callback and (now - last_report_time >= 25.0) and remaining > 5:
            last_report_time = now
            try:
                progress_callback(
                    f"Đã bình luận thành công; đang xem tiếp video (còn {remaining}s) trước khi đóng tab..."
                )
            except Exception:
                pass

        slice_duration = min(hb.sample_human_delay(3.5, 7.5), max(0.5, target_retention - (now - start_time)))
        if slice_duration <= 0.3:
            break

        try:
            action_roll = random.random()
            if action_roll < 0.40:
                x = random.randint(300, 900)
                y = random.randint(200, 500)
                await hb.async_move_mouse(page, x, y)
            elif action_roll < 0.65:
                delta_y = random.choice([random.randint(40, 120), -random.randint(40, 120)])
                await hb.async_human_scroll(page, delta_y)
        except Exception:
            pass

        await asyncio.sleep(slice_duration)

    elapsed = round(time.monotonic() - start_time, 1)
    return elapsed


async def post_comment_reply_via_gpm(
    profile_id: str,
    video_url: str,
    comment_text: str,
    comment_id: str = "",
    auto_heart: bool = True,
    timeout_seconds: float = 30.0,
    *,
    pre_comment_dwell: bool = True,
    post_comment_dwell: bool = True,
    min_pre_dwell: float = 10.0,
    max_pre_dwell: float = 60.0,
    min_post_dwell: float = 60.0,
    max_post_dwell: float = 120.0,
    progress_callback: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Post a comment reply (and optionally give Creator Heart) to a video watch page using the channel's GPM profile."""
    clean_comment_id = _validate_comment_id(comment_id)
    target_url = str(video_url or "").strip()
    if clean_comment_id and f"lc={clean_comment_id}" not in target_url:
        delimiter = "&" if "?" in target_url else "?"
        target_url = f"{target_url}{delimiter}lc={clean_comment_id}"

    logger.info(
        "Đăng bình luận qua GPM profile %s trên URL %s (comment_id=%s, auto_heart=%s)",
        profile_id,
        target_url,
        clean_comment_id,
        auto_heart,
    )
    hearted = False
    failed = False
    async with channel_browser_session(profile_id) as (context, _browser, _profile_meta):
        page = await context.new_page()
        await page.bring_to_front()
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=int(timeout_seconds * 1000))

            pre_dwell_time = 0.0
            if pre_comment_dwell:
                pre_dwell_time = await simulate_pre_comment_dwell(
                    page,
                    min_seconds=min_pre_dwell,
                    max_seconds=max_pre_dwell,
                    progress_callback=progress_callback,
                )

            # If replying to a specific linked comment
            if clean_comment_id:
                # 1. Wait for YouTube's deferred layout, trigger lazy loading,
                # and prove the selected thread owns the target permalink.
                target_thread = await _wait_for_target_comment_thread(
                    page,
                    clean_comment_id,
                    timeout_seconds=timeout_seconds,
                )

                # 2. Perform Creator Heart if auto_heart is requested
                if auto_heart and target_thread:
                    try:
                        heart_btn = await target_thread.query_selector(
                            "#creator-heart-button button, ytd-creator-heart-renderer button, button[aria-label*='tim' i], button[aria-label*='heart' i]"
                        )
                        if heart_btn:
                            aria_label = str(await heart_btn.get_attribute("aria-label") or "").casefold()
                            aria_pressed = str(await heart_btn.get_attribute("aria-pressed") or "").casefold()
                            # If not already hearted (e.g. not "Bỏ thả tim" / "Remove heart")
                            if aria_pressed != "true" and "bỏ" not in aria_label and "remove" not in aria_label and "unheart" not in aria_label:
                                await hb.async_human_click(page, heart_btn)
                                await asyncio.sleep(hb.sample_human_delay(0.45, 1.15))
                                hearted = True
                                logger.info("Đã thả tim cho bình luận %s qua GPM CDP", clean_comment_id)
                            else:
                                hearted = True
                                logger.info("Bình luận %s đã được thả tim trước đó", clean_comment_id)
                    except Exception as heart_exc:
                        logger.warning("Không thể thả tim cho bình luận %s: %s", clean_comment_id, heart_exc)

                # 3. Click Reply button on the target thread
                reply_btn = None
                if target_thread:
                    reply_btn = await target_thread.query_selector(
                        "#reply-button-end button, ytd-button-renderer#reply-button-end button, button[aria-label*='Trả lời' i], button[aria-label*='Phản hồi' i], button[aria-label*='Reply' i]"
                    )
                if reply_btn:
                    await hb.async_human_click(page, reply_btn)
                    await asyncio.sleep(hb.sample_human_delay(0.45, 1.05))
                else:
                    raise GpmAutomationError(
                        "Không tìm thấy nút Trả lời trong bình luận mục tiêu đã xác minh."
                    )

                # 4. Find editable reply box in the active reply dialog or page
                editable = await page.wait_for_selector(
                    "ytd-comment-reply-dialog-renderer #contenteditable-root[contenteditable='true'], #reply-dialog #contenteditable-root[contenteditable='true'], #contenteditable-root[contenteditable='true']",
                    timeout=5000,
                )
                if not editable:
                    raise GpmAutomationError("Không kích hoạt được ô soạn thảo câu trả lời bình luận.")

                if progress_callback:
                    try:
                        progress_callback("Đang soạn câu trả lời theo tốc độ người thật...")
                    except Exception:
                        pass
                review_range = (0.8, 2.0) if len(comment_text) < 60 else (1.4, 3.6)
                await human_type_text(
                    page,
                    editable,
                    comment_text,
                    typo_probability=0.015,
                    review_pause_range=review_range,
                )

                submit_button = await page.wait_for_selector(
                    "ytd-comment-reply-dialog-renderer #submit-button button, #reply-dialog #submit-button button, #submit-button button, ytd-button-renderer#submit-button",
                    timeout=5000,
                )
                if not submit_button:
                    raise GpmAutomationError("Không tìm thấy nút gửi câu trả lời bình luận.")

                await hb.async_human_click(page, submit_button)
                await asyncio.sleep(hb.sample_human_delay(1.6, 3.2))

            else:
                # Top-level comment fallback when comment_id is empty
                input_box = await page.wait_for_selector(
                    "#simplebox-placeholder, #contenteditable-root",
                    timeout=10000,
                )
                if not input_box:
                    raise GpmAutomationError("Không tìm thấy ô nhập bình luận trên trang YouTube.")

                await hb.async_human_click(page, input_box)
                await asyncio.sleep(hb.sample_human_delay(0.45, 1.05))

                editable = await page.wait_for_selector("#contenteditable-root[contenteditable='true']", timeout=5000)
                if not editable:
                    raise GpmAutomationError("Không kích hoạt được ô soạn thảo bình luận.")

                if progress_callback:
                    try:
                        progress_callback("Đang soạn bình luận theo tốc độ người thật...")
                    except Exception:
                        pass
                review_range = (0.8, 2.0) if len(comment_text) < 60 else (1.4, 3.6)
                await human_type_text(
                    page,
                    editable,
                    comment_text,
                    typo_probability=0.015,
                    review_pause_range=review_range,
                )

                submit_button = await page.wait_for_selector("#submit-button button, ytd-button-renderer#submit-button", timeout=5000)
                if not submit_button:
                    raise GpmAutomationError("Không tìm thấy nút gửi bình luận.")

                await hb.async_human_click(page, submit_button)
                await asyncio.sleep(hb.sample_human_delay(1.6, 3.2))

            post_dwell_time = 0.0
            if post_comment_dwell:
                post_dwell_time = await simulate_post_comment_retention(
                    page,
                    min_seconds=min_post_dwell,
                    max_seconds=max_post_dwell,
                    progress_callback=progress_callback,
                )

            return {
                "success": True,
                "video_url": target_url,
                "comment_text": comment_text,
                "comment_id": clean_comment_id,
                "hearted": hearted,
                "pre_dwell_seconds": pre_dwell_time,
                "post_dwell_seconds": post_dwell_time,
                "message": "Đã đăng câu trả lời và thả tim thành công qua Profile GPM." if hearted else "Đã đăng câu trả lời thành công qua Profile GPM.",
            }
        except Exception as exc:
            failed = True
            page_state = await _collect_comment_page_state(page)
            logger.error(
                "Lỗi khi đăng bình luận qua GPM: %s (page_state=%s)",
                exc,
                page_state,
            )
            diagnostic_name = ""
            try:
                diagnostic = await capture_browser_diagnostics_async(
                    page=page,
                    service="youtube_comment_reply",
                    job_id=clean_comment_id or None,
                    error=exc,
                    action_name="post_comment_reply_via_gpm",
                )
                diagnostic_path = str(diagnostic.get("dom_path") or diagnostic.get("screenshot_path") or "")
                diagnostic_name = Path(diagnostic_path).name if diagnostic_path else ""
            except Exception as diagnostic_exc:
                logger.warning("Không thể lưu chẩn đoán lỗi bình luận: %s", diagnostic_exc)
            diagnostic_hint = f" Chẩn đoán: {diagnostic_name}." if diagnostic_name else ""
            raise GpmAutomationError(
                f"Không thể đăng bình luận qua GPM: {exc}.{diagnostic_hint}"
            ) from exc
        finally:
            await cleanup_owned_page(context, page, preserve=failed)


async def _comment_thread_is_pinned(thread: Any) -> bool:
    badge = await thread.query_selector(
        "#pinned-comment-badge, ytd-pinned-comment-badge-renderer, "
        "[aria-label*='Pinned' i], [aria-label*='Đã ghim' i]"
    )
    if badge:
        return True
    try:
        text = str(await thread.inner_text() or "").casefold()
    except Exception:
        return False
    return any(
        marker in text
        for marker in (
            "pinned by",
            "được ghim bởi",
            "đã ghim",
        )
    )


async def _visible_pin_menu_action(page: Any) -> tuple[str, Any | None]:
    items = page.locator(
        "tp-yt-iron-dropdown:not([aria-hidden='true']) ytd-menu-service-item-renderer, "
        "tp-yt-iron-dropdown:not([aria-hidden='true']) tp-yt-paper-item, "
        "ytd-popup-container ytd-menu-service-item-renderer"
    )
    for index in range(await items.count()):
        item = items.nth(index)
        try:
            if not await item.is_visible():
                continue
            label = re.sub(r"\s+", " ", str(await item.inner_text() or "")).strip().casefold()
        except Exception:
            continue
        if label in {"unpin", "bỏ ghim"}:
            return "unpin", item
        if label in {"pin", "ghim"}:
            return "pin", item
    return "", None


async def _open_comment_action_menu(thread: Any, page: Any = None) -> None:
    menu_button = await thread.query_selector(
        "#action-menu button, ytd-menu-renderer yt-icon-button button, "
        "button[aria-label*='Action menu' i], button[aria-label*='Thao tác' i], "
        "button[aria-label*='Hành động' i]"
    )
    if not menu_button:
        raise GpmAutomationError("Không tìm thấy menu thao tác của bình luận mục tiêu.")
    await hb.async_human_click(page, menu_button)
    await asyncio.sleep(hb.sample_human_delay(0.35, 0.85))


async def pin_top_level_comment_via_gpm(
    profile_id: str,
    *,
    video_url: str,
    comment_id: str,
    expected_channel_id: str,
    timeout_seconds: float = 30.0,
    post_pin_dwell: bool = True,
    min_post_dwell: float = 15.0,
    max_post_dwell: float = 40.0,
    progress_callback: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Pin one verified top-level comment in the assigned channel profile."""
    clean_comment_id = _validate_comment_id(comment_id)
    if not clean_comment_id:
        raise ValueError("Thiếu Comment ID để ghim bình luận.")
    identity = await verify_youtube_login(
        profile_id,
        timeout_seconds=min(timeout_seconds, 20.0),
        expected_channel_id=expected_channel_id,
    )
    if not identity.get("logged_in") or not identity.get("identity_verified"):
        raise GpmAutomationIdentityError(
            str(identity.get("message") or "GPM profile không đăng nhập đúng kênh YouTube.")
        )

    target_url = str(video_url or "").strip()
    delimiter = "&" if "?" in target_url else "?"
    if f"lc={clean_comment_id}" not in target_url:
        target_url = f"{target_url}{delimiter}lc={clean_comment_id}"

    failed = False
    async with channel_browser_session(profile_id) as (context, _browser, _profile_meta):
        page = await context.new_page()
        await page.bring_to_front()
        try:
            await page.goto(
                target_url,
                wait_until="domcontentloaded",
                timeout=int(timeout_seconds * 1000),
            )
            thread = await _wait_for_target_comment_thread(
                page,
                clean_comment_id,
                timeout_seconds=timeout_seconds,
            )
            if await _comment_thread_is_pinned(thread):
                return {
                    "success": True,
                    "comment_id": clean_comment_id,
                    "pinned": True,
                    "already_pinned": True,
                }

            if not hb._is_mock_object(page):
                await simulate_pre_comment_dwell(
                    page,
                    min_seconds=3.5,
                    max_seconds=8.5,
                    progress_callback=progress_callback,
                )

            await _open_comment_action_menu(thread, page=page)
            action, menu_item = await _visible_pin_menu_action(page)
            if action == "unpin":
                return {
                    "success": True,
                    "comment_id": clean_comment_id,
                    "pinned": True,
                    "already_pinned": True,
                }
            if action != "pin" or menu_item is None:
                raise GpmAutomationError(
                    "Menu bình luận mục tiêu không có thao tác Ghim/Pin."
                )
            await hb.async_human_click(page, menu_item)
            await asyncio.sleep(hb.sample_human_delay(0.45, 1.10))

            dialogs = page.locator(
                "yt-confirm-dialog-renderer, ytd-confirm-dialog-renderer, tp-yt-paper-dialog"
            )
            for index in range(await dialogs.count()):
                dialog = dialogs.nth(index)
                try:
                    if not await dialog.is_visible():
                        continue
                    dialog_text = str(await dialog.inner_text() or "").casefold()
                except Exception:
                    continue
                if "pin" not in dialog_text and "ghim" not in dialog_text:
                    continue
                confirm = dialog.locator(
                    "#confirm-button button, #confirm-button, "
                    "button[aria-label*='Pin' i], button[aria-label*='Ghim' i]"
                ).first
                if await confirm.count() and await confirm.is_visible():
                    await hb.async_human_click(page, confirm)
                break

            await asyncio.sleep(hb.sample_human_delay(1.6, 2.8))
            thread = await _wait_for_target_comment_thread(
                page,
                clean_comment_id,
                timeout_seconds=timeout_seconds,
            )
            pinned = await _comment_thread_is_pinned(thread)
            if not pinned:
                await _open_comment_action_menu(thread, page=page)
                action, _ = await _visible_pin_menu_action(page)
                pinned = action == "unpin"
            if not pinned:
                raise GpmAutomationError(
                    "YouTube chưa xác nhận bình luận mục tiêu đã được ghim."
                )
            if post_pin_dwell:
                await simulate_post_comment_retention(
                    page,
                    min_seconds=min_post_dwell,
                    max_seconds=max_post_dwell,
                    progress_callback=progress_callback,
                )
            return {
                "success": True,
                "comment_id": clean_comment_id,
                "pinned": True,
                "already_pinned": False,
            }
        except GpmAutomationIdentityError:
            failed = True
            raise
        except Exception as exc:
            failed = True
            page_state = await _collect_comment_page_state(page)
            logger.error(
                "Lỗi khi ghim bình luận qua GPM: %s (page_state=%s)",
                exc,
                page_state,
            )
            diagnostic_name = ""
            try:
                diagnostic = await capture_browser_diagnostics_async(
                    page=page,
                    service="youtube_pinned_comment",
                    job_id=clean_comment_id,
                    error=exc,
                    action_name="pin_top_level_comment_via_gpm",
                )
                diagnostic_path = str(
                    diagnostic.get("dom_path") or diagnostic.get("screenshot_path") or ""
                )
                diagnostic_name = Path(diagnostic_path).name if diagnostic_path else ""
            except Exception as diagnostic_exc:
                logger.warning("Không thể lưu chẩn đoán lỗi ghim bình luận: %s", diagnostic_exc)
            hint = f" Chẩn đoán: {diagnostic_name}." if diagnostic_name else ""
            if isinstance(exc, (BrowserAutomationBlocked, GpmAutomationBlocked)):
                raise
            if isinstance(exc, GpmAutomationError):
                raise GpmAutomationError(f"{exc}{hint}") from exc
            raise GpmAutomationError(
                f"Không thể ghim bình luận qua GPM: {exc}.{hint}"
            ) from exc
        finally:
            await cleanup_owned_page(context, page, preserve=failed)


async def open_url_in_gpm_profile(
    profile_id: str,
    url: str,
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Open a URL in a new tab within the specified GPM profile browser.

    The browser remains open so the user can interact with the page (e.g. Google OAuth or YouTube Studio).
    If the profile is already running, opens a new tab in the running session without error.
    """
    clean_id = str(profile_id).strip()
    target_url = str(url).strip()
    if not clean_id:
        raise ValueError("Profile ID không được để trống.")
    if not target_url:
        raise ValueError("URL không được để trống.")

    if clean_id.startswith("local_"):
        from nexus_engine.services.channel_scanner_service import open_channel_platform_browser
        platform = "facebook" if "facebook" in target_url else ("tiktok" if "tiktok" in target_url else "youtube")
        return open_channel_platform_browser(profile_id=clean_id, platform=platform)

    logger.info("Mở URL %s trong GPM profile %s", target_url, clean_id)

    # 1. Start the profile or obtain connection coordinates
    try:
        launch_info = await asyncio.to_thread(start_gpm_profile, clean_id)
    except Exception as exc:
        logger.warning("start_gpm_profile thông báo: %s. Thử mở qua tiến trình đang chạy...", exc)
        return await asyncio.to_thread(open_tab_in_running_gpm_process, clean_id, target_url)

    if launch_info.get("already_running_no_cdp"):
        return await asyncio.to_thread(open_tab_in_running_gpm_process, clean_id, target_url)

    remote_port = launch_info.get("remote_debugging_port")
    ws_url = str(launch_info.get("websocket_debugging_url") or "").strip()
    if not remote_port and not ws_url:
        addr = str(
            launch_info.get("selenium_remote_debug_address")
            or launch_info.get("remote_debugging_address")
            or ""
        ).strip()
        if ":" in addr:
            try:
                remote_port = int(addr.split(":")[-1])
            except ValueError:
                pass

    # 2. Try HTTP DevTools /json/new first if remote_port or ws_url exists
    if remote_port or ws_url:
        try:
            endpoint_url = await wait_for_cdp_readiness(
                port=remote_port,
                ws_url=ws_url,
                max_wait_seconds=10.0,
                poll_interval=0.5,
            )
            # If resolved port is available, try /json/new
            port_to_use = remote_port
            if not port_to_use and "127.0.0.1:" in endpoint_url:
                m = re.search(r":(\d+)", endpoint_url)
                if m:
                    port_to_use = int(m.group(1))

            if port_to_use:
                try:
                    encoded_url = urllib.parse.quote(target_url, safe="")
                    new_tab_url = f"http://127.0.0.1:{port_to_use}/json/new?{encoded_url}"
                    req = urllib.request.Request(new_tab_url, method="PUT")
                    try:
                        with urllib.request.urlopen(req, timeout=5.0) as resp:
                            tab_data = json.loads(resp.read().decode("utf-8"))
                            tab_id = tab_data.get("id")
                            if tab_id:
                                activate_url = f"http://127.0.0.1:{port_to_use}/json/activate/{tab_id}"
                                with urllib.request.urlopen(activate_url, timeout=5.0) as act_resp:
                                    pass
                            return {
                                "success": True,
                                "profile_id": clean_id,
                                "url": target_url,
                                "message": f"Đã mở URL trong GPM Profile {clean_id}",
                            }
                    except Exception:
                        get_req = urllib.request.Request(new_tab_url, method="GET")
                        with urllib.request.urlopen(get_req, timeout=5.0) as resp:
                            tab_data = json.loads(resp.read().decode("utf-8"))
                            tab_id = tab_data.get("id")
                            if tab_id:
                                activate_url = f"http://127.0.0.1:{port_to_use}/json/activate/{tab_id}"
                                with urllib.request.urlopen(activate_url, timeout=5.0) as act_resp:
                                    pass
                            return {
                                "success": True,
                                "profile_id": clean_id,
                                "url": target_url,
                                "message": f"Đã mở URL trong GPM Profile {clean_id}",
                            }
                except Exception as http_exc:
                    logger.debug("Không thể mở qua HTTP /json/new: %s. Chuyển sang Playwright CDP...", http_exc)

            # Fallback to Playwright CDP with endpoint_url
            from playwright.async_api import async_playwright
            playwright_cm = async_playwright()
            playwright = await playwright_cm.start()
            try:
                browser = await playwright.chromium.connect_over_cdp(endpoint_url, timeout=10000)
                contexts = browser.contexts
                context = contexts[0] if contexts else await browser.new_context()
                page = await context.new_page()
                await page.goto(target_url, wait_until="domcontentloaded", timeout=int(timeout_seconds * 1000))
                await page.bring_to_front()
                return {
                    "success": True,
                    "profile_id": clean_id,
                    "url": target_url,
                    "message": f"Đã mở URL trong GPM Profile {clean_id}",
                }
            except Exception as exc:
                logger.warning("CDP mở tab thất bại: %s. Chuyển sang IPC...", exc)
            finally:
                try:
                    await playwright.stop()
                except Exception:
                    pass
        except Exception as probe_exc:
            logger.debug("CDP readiness probe thất bại: %s. Chuyển sang IPC...", probe_exc)

    # 4. Fallback to opening tab via running process IPC
    return await asyncio.to_thread(open_tab_in_running_gpm_process, clean_id, target_url)
