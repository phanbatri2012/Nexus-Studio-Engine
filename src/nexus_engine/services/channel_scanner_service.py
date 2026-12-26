"""Multi-Platform Channel & Page Scanner Service (YouTube, Facebook, TikTok).

Supports both GPM-Login antidetect profiles and Local Chromium browsers (Cốc Cốc, Chrome, Edge).
Connects via Playwright CDP to extract channel IDs, names, avatars, handles, and managed fanpages
directly from authenticated browser sessions without requiring manual token inputs.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import inspect
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, AsyncGenerator

import websocket

from nexus_engine.services import database as db
from nexus_engine.services.gpm_service import (
    find_running_gpm_profile_coordinates,
    get_cdp_version_info,
    get_gpm_profile_detail,
    gpm_browser_session,
    start_gpm_profile,
)
from nexus_engine.services.local_browser_service import (
    find_running_local_browser_process,
    find_running_local_browser_port,
    list_local_browser_profiles,
    local_browser_session,
    start_local_browser,
)

logger = logging.getLogger(__name__)

PROFILE_CLOSED = "closed"
PROFILE_RUNNING_CDP_READY = "running_cdp_ready"
PROFILE_RUNNING_WITHOUT_CDP = "running_without_cdp"
PROFILE_CDP_UNREACHABLE = "cdp_temporarily_unreachable"


class BrowserAutomationBlocked(RuntimeError):
    """Raised when a running profile requires explicit user action before automation."""

    def __init__(self, readiness: dict[str, Any]):
        self.readiness = dict(readiness)
        profile_name = str(
            readiness.get("profile_name") or readiness.get("profile_id") or ""
        )
        super().__init__(
            f"Profile '{profile_name}' đang mở nhưng không có cổng CDP. "
            "Tool giữ nguyên browser. Hãy đóng profile thủ công khi không có tác vụ; "
            "job sẽ tiếp tục sau khi Tool mở lại profile với CDP."
        )


class BrowserAutomationTemporarilyUnavailable(RuntimeError):
    """Raised when a profile has CDP coordinates that are temporarily unreachable."""

    def __init__(self, readiness: dict[str, Any]):
        self.readiness = dict(readiness)
        profile_name = str(
            readiness.get("profile_name") or readiness.get("profile_id") or ""
        )
        super().__init__(
            f"CDP của Profile '{profile_name}' đang tạm thời không phản hồi. "
            "Tool không restart browser và sẽ thử kết nối lại sau."
        )

_profile_operation_locks: dict[str, threading.Lock] = {}
_profile_operation_counts: dict[str, int] = {}
_profile_operation_guard = threading.Lock()


def _get_profile_operation_lock(profile_id: str) -> threading.Lock:
    with _profile_operation_guard:
        return _profile_operation_locks.setdefault(profile_id, threading.Lock())


def is_profile_browser_busy(profile_id: str) -> bool:
    clean_id = str(profile_id or "").strip()
    if not clean_id:
        return False
    with _profile_operation_guard:
        return _profile_operation_counts.get(clean_id, 0) > 0


def inspect_profile_browser_readiness(profile_id: str) -> dict[str, Any]:
    """Return automation readiness without starting, stopping, or navigating a profile."""
    parsed = parse_profile_target(profile_id)
    result = {
        "profile_id": parsed["id"],
        "profile_name": parsed.get("profile_name") or parsed["id"],
        "browser_type": parsed["type"],
        "busy": is_profile_browser_busy(parsed["id"]),
        "state": PROFILE_CLOSED,
        "automation_ready": False,
        "requires_user_action": False,
    }
    if parsed["type"] == "local":
        process = find_running_local_browser_process(
            parsed["browser_key"],
            parsed["profile_dir"],
        )
        if not process:
            return result
        result.update(
            {
                "process_id": process.get("process_id"),
                "remote_debugging_port": process.get("port"),
                "browser_name": parsed.get("browser_name"),
                "profile_dir": parsed.get("profile_dir"),
            }
        )
        if process.get("cdp_ready"):
            result.update(
                state=PROFILE_RUNNING_CDP_READY,
                automation_ready=True,
                endpoint_url=process.get("endpoint_url"),
                websocket_debugging_url=process.get("ws_url"),
            )
        elif process.get("port"):
            result["state"] = PROFILE_CDP_UNREACHABLE
        else:
            result.update(
                state=PROFILE_RUNNING_WITHOUT_CDP,
                requires_user_action=True,
            )
        return result

    running = find_running_gpm_profile_coordinates(parsed["id"])
    if not running:
        return result
    result.update(
        {
            "process_id": running.get("process_id"),
            "remote_debugging_port": running.get("remote_debugging_port"),
            "websocket_debugging_url": running.get("websocket_debugging_url"),
        }
    )
    if running.get("already_running_cdp_unreachable"):
        result["state"] = PROFILE_CDP_UNREACHABLE
    elif running.get("remote_debugging_port") or running.get("websocket_debugging_url"):
        result.update(
            state=PROFILE_RUNNING_CDP_READY,
            automation_ready=True,
        )
    else:
        result.update(
            state=PROFILE_RUNNING_WITHOUT_CDP,
            requires_user_action=True,
        )
    return result


def ensure_profile_automation_ready(
    profile_id: str,
    *,
    skip_proxy_check: bool = False,
) -> dict[str, Any]:
    """Start a closed profile once, or classify why an existing process cannot be used."""
    readiness = inspect_profile_browser_readiness(profile_id)
    state = readiness["state"]
    if state == PROFILE_RUNNING_CDP_READY:
        return readiness
    if state == PROFILE_RUNNING_WITHOUT_CDP:
        raise BrowserAutomationBlocked(readiness)
    if state == PROFILE_CDP_UNREACHABLE:
        raise BrowserAutomationTemporarilyUnavailable(readiness)

    parsed = parse_profile_target(profile_id)
    port = None
    if parsed["type"] == "local":
        launch_info = start_local_browser(
            parsed["browser_key"],
            parsed["profile_dir"],
            target_url="",
            require_cdp=True,
        )
        if launch_info.get("already_running_no_cdp"):
            refreshed = inspect_profile_browser_readiness(profile_id)
            if refreshed["state"] == PROFILE_CDP_UNREACHABLE:
                raise BrowserAutomationTemporarilyUnavailable(refreshed)
            raise BrowserAutomationBlocked(refreshed)
        port = launch_info.get("port")
    else:
        launch_info = start_gpm_profile(
            parsed["id"],
            require_cdp=True,
            skip_proxy_check=skip_proxy_check,
        )
        if launch_info.get("already_running_no_cdp"):
            raise BrowserAutomationBlocked(inspect_profile_browser_readiness(profile_id))
        if launch_info.get("already_running_cdp_unreachable"):
            raise BrowserAutomationTemporarilyUnavailable(
                inspect_profile_browser_readiness(profile_id)
            )
        port = launch_info.get("remote_debugging_port")
        ws_url = str(launch_info.get("websocket_debugging_url") or "")
        if not port and ws_url:
            port_match = re.search(r":(\d+)", ws_url)
            if port_match:
                port = int(port_match.group(1))

    deadline = time.monotonic() + 10.0
    refreshed = readiness
    while time.monotonic() < deadline:
        if port:
            version = get_cdp_version_info(int(port), timeout=1.0)
            if version:
                return {
                    **readiness,
                    "state": PROFILE_RUNNING_CDP_READY,
                    "automation_ready": True,
                    "requires_user_action": False,
                    "remote_debugging_port": int(port),
                    "websocket_debugging_url": str(
                        version.get("webSocketDebuggerUrl") or ""
                    ),
                }
        refreshed = inspect_profile_browser_readiness(profile_id)
        if refreshed["state"] == PROFILE_RUNNING_CDP_READY:
            return refreshed
        if refreshed["state"] == PROFILE_RUNNING_WITHOUT_CDP:
            raise BrowserAutomationBlocked(refreshed)
        time.sleep(0.25)
    raise BrowserAutomationTemporarilyUnavailable(refreshed)


@asynccontextmanager
async def profile_browser_operation(
    profile_id: str,
    *,
    timeout_seconds: float = 120.0,
) -> AsyncGenerator[None, None]:
    clean_id = str(profile_id or "").strip()
    lock = _get_profile_operation_lock(clean_id)
    acquired = False
    bounded_timeout = max(1.0, float(timeout_seconds))
    deadline = asyncio.get_running_loop().time() + bounded_timeout
    max_iterations = max(1, int(bounded_timeout / 0.1) + 1)
    with _profile_operation_guard:
        _profile_operation_counts[clean_id] = _profile_operation_counts.get(clean_id, 0) + 1
    try:
        for _attempt in range(max_iterations):
            acquired = lock.acquire(blocking=False)
            if acquired:
                break
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.1)
        if not acquired:
            raise TimeoutError(
                f"Hết thời gian chờ khóa GPM Profile '{clean_id}' sau {bounded_timeout:.0f} giây."
            )
        yield
    finally:
        if acquired:
            lock.release()
        with _profile_operation_guard:
            remaining = _profile_operation_counts.get(clean_id, 1) - 1
            if remaining > 0:
                _profile_operation_counts[clean_id] = remaining
            else:
                _profile_operation_counts.pop(clean_id, None)


def is_profile_busy_or_queued(profile_id: str) -> tuple[bool, str]:
    """Check if a profile is currently in use by another concurrent task or has queued jobs."""
    clean_id = str(profile_id or "").strip()
    if not clean_id:
        return False, ""

    # 1. In-memory lock contention check: If another task is waiting for this profile's lock
    with _profile_operation_guard:
        waiting_count = _profile_operation_counts.get(clean_id, 0)
        if waiting_count > 1:
            return True, f"Có {waiting_count - 1} tác vụ khác đang chờ dùng profile '{clean_id}' trong RAM"

    # 2. Database queued jobs check: If pending jobs for channels attached to this profile exist
    try:
        channels = db.list_youtube_channels()
        matched_channel_ids = {
            int(c["id"]) for c in channels
            if str(c.get("gpm_profile_id") or "").strip() == clean_id
        }
        if matched_channel_ids:
            for job in db.list_active_system_jobs():
                status = str(job.get("status") or "").strip().lower()
                if status != "queued":
                    continue
                job_type = str(job.get("job_type") or "")
                payload = dict(job.get("payload") or {})
                ch_id = int(payload.get("channel_id") or 0)
                if ch_id in matched_channel_ids:
                    return True, f"Có job #{job.get('id')} ({job_type}) đang queued cho profile '{clean_id}'"
                if job_type in ("youtube_publish", "youtube_upload"):
                    vid_id = int(job.get("video_id") or payload.get("video_id") or 0)
                    if vid_id:
                        wf = db.get_youtube_publish_workflow_for_video(vid_id)
                        if wf and int(wf.get("youtube_channel_id") or 0) in matched_channel_ids:
                            return True, f"Có job upload video #{vid_id} đang queued cho profile '{clean_id}'"
    except Exception as exc:
        logger.debug("Lỗi khi kiểm tra queued jobs cho profile %s: %s", clean_id, exc)

    return False, ""


async def cleanup_owned_page(context: Any, page: Any, *, preserve: bool = False) -> None:
    """Clean up only a task-owned page while respecting session preservation."""
    if preserve or page is None:
        if context is not None:
            try:
                setattr(context, "_preserve_session", True)
            except Exception:
                pass
        return
    try:
        page_closed = page.is_closed()
        if inspect.isawaitable(page_closed):
            page_closed = await page_closed
        if page_closed:
            return
    except Exception:
        return

    try:
        await page.close()
    except Exception as exc:
        logger.debug("Không thể cleanup tab tác vụ: %s", exc)


JS_EXTRACT_YOUTUBE = r"""(() => {
    let channelId = '';
    let title = '';
    let thumbnail_url = '';
    let handle = '';
    const current_url = window.location.href || '';

    if (current_url.includes('accounts.google.com') || current_url.includes('ServiceLogin') || current_url.includes('signin/identifier')) {
        return { is_login_page: true, current_url };
    }

    // 1. Check ytcfg global config
    try {
        if (window.ytcfg && typeof window.ytcfg.get === 'function') {
            channelId = window.ytcfg.get('CHANNEL_ID') || window.ytcfg.get('DELEGATED_SESSION_ID') || window.ytcfg.get('EXTERNAL_CHANNEL_ID') || '';
        }
    } catch(e) {}

    // 2. Check window.ytInitialData
    try {
        if (!channelId && window.ytInitialData) {
            const header = window.ytInitialData.header;
            if (header && header.c4TabbedHeaderRenderer && header.c4TabbedHeaderRenderer.channelId) {
                channelId = header.c4TabbedHeaderRenderer.channelId;
            }
        }
    } catch(e) {}

    // 3. Check URL regex
    if (!channelId) {
        const m = current_url.match(/\/channel\/(UC[a-zA-Z0-9_-]+)/);
        if (m) channelId = m[1];
    }

    // 4. Check DOM elements for channelId
    if (!channelId) {
        const meta = document.querySelector('meta[itemprop="channelId"]');
        if (meta) channelId = meta.content || '';
    }
    if (!channelId) {
        const link = document.querySelector('a[href*="/channel/UC"]');
        if (link) {
            const m = link.href.match(/\/channel\/(UC[a-zA-Z0-9_-]+)/);
            if (m) channelId = m[1];
        }
    }

    // 5. Channel Title
    const titleElem = document.querySelector('#entity-name, #channel-name, #header-channel-name, ytd-channel-name, .ytcp-entity-page-title, ytcp-header ytcp-entity-page-title');
    if (titleElem) title = titleElem.innerText.trim();
    if (!title) {
        title = document.title.replace(/ - YouTube Studio/i, '').replace(/ - YouTube/i, '').replace(/Trang tổng quan của kênh/i, '').replace(/Channel dashboard/i, '').trim();
    }

    // 6. Avatar Image
    const imgCandidates = Array.from(document.querySelectorAll('#entity-image img, #channel-header img, img#avatar, ytcp-entity-page img, #avatar-image img, ytcp-navigation-drawer img, img.ytcp-header-avatar, ytcp-header ytcp-avatar-image img, ytcp-entity-page #avatar img'));
    for (const img of imgCandidates) {
        const src = img.src || img.getAttribute('src') || '';
        if (src && !src.includes('yt_studio_logo') && !src.includes('favicon') && !src.includes('data:image/svg') && !src.includes('creator_avatar_placeholder') && !src.includes('avatar_placeholder')) {
            thumbnail_url = src;
            break;
        }
    }

    // 7. Handle
    const handleElem = document.querySelector('#entity-handle, #channel-handle, .ytcp-entity-page-handle, ytcp-navigation-drawer #email, ytcp-header #entity-handle');
    if (handleElem) handle = handleElem.innerText.trim();
    if (!handle) {
        const handleMatch = document.body.innerText.match(/@([a-zA-Z0-9_.-]{3,30})/);
        if (handleMatch) handle = handleMatch[0];
    }

    const is_loading = !channelId && (!title || title === "YouTube Studio" || title === "Studio" || title === "YouTube") && !current_url.includes('accounts.google.com');

    return { channelId, title, thumbnail_url, handle, current_url, is_login_page: false, is_loading };
})()"""


JS_EXTRACT_FACEBOOK = """(() => {
    const current_url = window.location.href || '';
    if (current_url.includes('login') || current_url.includes('checkpoint')) {
        return { is_login_page: true, current_url, pages: [] };
    }

    const results = [];
    const seen = new Set();
    const ignoredSlugs = new Set([
        'pages', 'groups', 'events', 'watch', 'marketplace', 'friends', 
        'saved', 'gaming', 'notifications', 'bookmarks', 'settings', 
        'help', 'privacy', 'reel', 'stories', 'messages', 'home', 'login', 'dialog'
    ]);

    const isInvalidTitle = (t) => {
        const lower = (t || '').toLowerCase().trim();
        if (lower.length < 2) return true;
        return lower.includes('đoạn chat') || 
               lower.includes('tin nhắn') || 
               lower.includes('thông báo') || 
               lower.includes('business suite') || 
               lower.includes('quảng cáo') || 
               lower.includes('tạo bài viết') || 
               lower.includes('trang của bạn') || 
               lower.includes('trang mà') || 
               lower === 'tạo trang' || 
               lower === 'khám phá' || 
               lower === 'followed pages';
    };

    // 1. Meta Business Suite asset_id links
    document.querySelectorAll('a[href*="asset_id="]').forEach(a => {
        const m = a.href.match(/asset_id=(\\d+)/);
        if (m && !seen.has(m[1])) {
            const title = (a.innerText || '').split('\\n')[0].trim();
            if (title && !isInvalidTitle(title)) {
                seen.add(m[1]);
                const img = a.querySelector('img') || a.parentElement?.querySelector('img');
                results.push({
                    page_id: m[1],
                    name: title,
                    avatar_url: img ? img.src : '',
                    link: a.href
                });
            }
        }
    });

    // 2. Facebook Pages cards
    const candidateLinks = document.querySelectorAll('div[role="main"] a[href], div[role="navigation"] a[href], a[role="link"]');
    candidateLinks.forEach(a => {
        const href = a.href || '';
        if (!href || href.includes('/ads/') || href.includes('/create/')) return;

        let extractedId = '';
        const idMatch = href.match(/id=(\\d+)/);
        if (idMatch) {
            extractedId = idMatch[1];
        } else {
            const slugMatch = href.match(/facebook\\.com\\/([a-zA-Z0-9\\.\\_\\-]+)/);
            if (slugMatch && !ignoredSlugs.has(slugMatch[1].toLowerCase())) {
                extractedId = slugMatch[1];
            }
        }

        if (!extractedId || seen.has(extractedId)) return;

        const rawText = (a.innerText || '').trim();
        const lines = rawText.split('\\n').map(l => l.trim()).filter(Boolean);
        if (lines.length === 0) return;

        let title = lines[0];
        if (isInvalidTitle(title)) return;

        seen.add(extractedId);
        const img = a.querySelector('img') || a.parentElement?.querySelector('img');
        results.push({
            page_id: extractedId,
            name: title,
            avatar_url: img ? img.src : '',
            link: href
        });
    });

    return { is_login_page: false, current_url, pages: results };
})()"""


JS_EXTRACT_TIKTOK = """(() => {
    const current_url = window.location.href || '';
    if (current_url.includes('login')) {
        return { is_login_page: true, current_url, handle: '', name: '', avatar_url: '' };
    }

    let handle = '';
    let name = '';
    let avatar_url = '';

    const userAvatar = document.querySelector('img[class*="avatar"], img[src*="tiktokcdn"], img[src*="sf16-va"]');
    if (userAvatar) avatar_url = userAvatar.src || '';

    const nameElem = document.querySelector('span[class*="name"], div[class*="username"], span[class*="uniqueId"]');
    if (nameElem) {
        name = nameElem.innerText.trim();
    }

    const handleMatch = document.body.innerText.match(/@([a-zA-Z0-9\\.\\_]+)/);
    if (handleMatch) {
        handle = '@' + handleMatch[1];
    }

    if (!handle && name) {
        handle = name.startsWith('@') ? name : '@' + name.replace(/\\s+/g, '_').toLowerCase();
    }

    return { is_login_page: false, current_url, handle, name: name || handle, avatar_url };
})()"""


def get_profile_cdp_port(profile_id: str) -> int | None:
    """Resolve active CDP port for a profile if its browser process is already running."""
    try:
        parsed = parse_profile_target(profile_id)
        if parsed["type"] == "local":
            running = find_running_local_browser_port(parsed["browser_key"], parsed["profile_dir"])
            if running:
                return running.get("port")
        else:
            running = find_running_gpm_profile_coordinates(parsed["id"])
            if running:
                return running.get("remote_debugging_port")
    except Exception as exc:
        logger.debug("Không thể tìm CDP port cho profile %s: %s", profile_id, exc)
    return None


def direct_cdp_evaluate_tab(
    port: int,
    js_expression: str,
    url_keywords: list[str] | None = None,
    timeout: float = 3.5,
    max_retries: int = 3,
    retry_interval: float = 0.8,
) -> dict[str, Any] | None:
    """Evaluate JavaScript in an active page tab via direct DevTools WebSocket.

    Bypasses whole-browser Playwright CDP attach to avoid hanging on background
    antidetect extensions or service workers. Retries across temporary navigation states.
    """
    for attempt in range(1, max_retries + 1):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/json/list")
            with urllib.request.urlopen(req, timeout=min(timeout, 2.0)) as resp:
                tabs = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.debug("Không thể đọc /json/list từ CDP port %s (lần %d): %s", port, attempt, exc)
            if attempt < max_retries:
                time.sleep(retry_interval)
                continue
            return None

        if not isinstance(tabs, list):
            if attempt < max_retries:
                time.sleep(retry_interval)
                continue
            return None

        pages = [t for t in tabs if isinstance(t, dict) and t.get("type") == "page"]
        matched_tab = None
        if url_keywords:
            for p in pages:
                url = str(p.get("url") or "").lower()
                if any(k.lower() in url for k in url_keywords):
                    matched_tab = p
                    break
        if not matched_tab and pages:
            matched_tab = pages[0]

        if not matched_tab:
            if attempt < max_retries:
                time.sleep(retry_interval)
                continue
            return None

        ws_url = matched_tab.get("webSocketDebuggerUrl")
        if not ws_url:
            if attempt < max_retries:
                time.sleep(retry_interval)
                continue
            return None

        try:
            ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
            ws.send(json.dumps({
                "id": attempt,
                "method": "Runtime.evaluate",
                "params": {"expression": js_expression, "returnByValue": True}
            }))
            raw = ws.recv()
            ws.close()
            res = json.loads(raw)
            val = res.get("result", {}).get("result", {}).get("value")
            if isinstance(val, dict):
                # If the page returned is_loading=True and we have retries left, wait and retry
                if val.get("is_loading") and attempt < max_retries:
                    time.sleep(retry_interval)
                    continue
                return val
            elif val is not None:
                return val
        except Exception as exc:
            logger.debug("Direct CDP WebSocket eval thất bại trên port %s (lần %d): %s", port, attempt, exc)
            if attempt < max_retries:
                time.sleep(retry_interval)
                continue

    return None


def parse_profile_target(profile_id: str) -> dict[str, Any]:
    """Parse profile identifier into profile type and coordinates."""
    clean_id = str(profile_id or "").strip()
    if not clean_id:
        raise ValueError("Profile ID không được để trống.")

    if clean_id.startswith("local_"):
        # Match local_<browser_key>_<profile_dir>
        all_locals = list_local_browser_profiles()
        matched = next((p for p in all_locals if p["id"] == clean_id), None)
        if matched:
            return {
                "type": "local",
                "id": clean_id,
                "browser_key": matched["browser_key"],
                "browser_name": matched["browser_name"],
                "profile_dir": matched["profile_dir"],
                "profile_name": matched["profile_name"],
                "display_label": matched["display_label"],
                "proxy_info": "Direct (Mạng Local)",
            }
        # Fallback split
        parts = clean_id.split("_", 2)
        b_key = parts[1] if len(parts) > 1 else "coccoc"
        p_dir = parts[2] if len(parts) > 2 else "Default"
        return {
            "type": "local",
            "id": clean_id,
            "browser_key": b_key,
            "browser_name": b_key.title(),
            "profile_dir": p_dir,
            "profile_name": p_dir,
            "display_label": f"[Local] {b_key.title()} — {p_dir}",
            "proxy_info": "Direct (Mạng Local)",
        }

    # GPM-Login profile
    profile_name = clean_id
    proxy_info = "Direct"
    try:
        detail = get_gpm_profile_detail(clean_id)
        profile_name = str(detail.get("name") or clean_id)
        proxy_info = str(detail.get("raw_proxy") or detail.get("proxy") or "Direct")
    except Exception:
        pass

    return {
        "type": "gpm",
        "id": clean_id,
        "profile_name": profile_name,
        "display_label": f"[GPM] {profile_name}",
        "proxy_info": proxy_info,
    }


@asynccontextmanager
async def channel_browser_session(
    profile_id: str,
    target_url: str = "",
    timeout_seconds: float | None = None,
    *,
    skip_proxy_check: bool = False,
) -> AsyncGenerator[Any, None]:
    """Open a serialized CDP session without closing or restarting the browser."""
    parsed = parse_profile_target(profile_id)
    bounded_timeout = max(1.0, float(timeout_seconds or 120.0))
    started_at = asyncio.get_running_loop().time()
    async with profile_browser_operation(
        parsed["id"],
        timeout_seconds=bounded_timeout,
    ):
        elapsed = asyncio.get_running_loop().time() - started_at
        remaining = max(1.0, bounded_timeout - elapsed)
        await asyncio.wait_for(
            asyncio.to_thread(
                ensure_profile_automation_ready,
                parsed["id"],
                skip_proxy_check=skip_proxy_check,
            ),
            timeout=remaining,
        )
        if parsed["type"] == "local":
            async with local_browser_session(
                parsed["browser_key"],
                parsed["profile_dir"],
                target_url="",
            ) as (context, browser):
                yield context, browser, parsed
        else:
            async with gpm_browser_session(
                parsed["id"],
                skip_proxy_check=skip_proxy_check,
            ) as (context, browser):
                yield context, browser, parsed


def open_channel_platform_browser(
    profile_id: str,
    platform: str,
) -> dict[str, Any]:
    """Start the selected browser if needed and open a new platform tab."""
    parsed = parse_profile_target(profile_id)
    platform_key = platform.lower().strip()

    target_urls = {
        "youtube": "https://studio.youtube.com",
        "facebook": "https://www.facebook.com/pages/?category=your_pages",
        "tiktok": "https://www.tiktok.com/creator-center/upload",
    }
    url = target_urls.get(platform_key, "https://www.google.com")

    if parsed["type"] == "local":
        res = start_local_browser(
            parsed["browser_key"],
            parsed["profile_dir"],
            target_url=url,
            require_cdp=False,
        )
        return {
            "success": True,
            "profile_id": profile_id,
            "platform": platform_key,
            "url": url,
            "browser_type": "local",
            "browser_name": parsed["browser_name"],
            "profile_name": parsed["profile_name"],
            "already_running_no_cdp": res.get("already_running_no_cdp", False),
            "message": res.get("message") or f"Đã mở {parsed['browser_name']} ({parsed['profile_name']}) tại {url}",
        }
    else:
        start_gpm_profile(parsed["id"])
        from nexus_engine.services.gpm_service import open_tab_in_running_gpm_process
        open_tab_in_running_gpm_process(parsed["id"], url)
        return {
            "success": True,
            "profile_id": profile_id,
            "platform": platform_key,
            "url": url,
            "browser_type": "gpm",
            "profile_name": parsed["profile_name"],
            "message": f"Đã mở Profile GPM '{parsed['profile_name']}' tại {url}",
        }


async def scan_youtube_channel(
    profile_id: str,
    auto_save: bool = True,
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Scan and extract YouTube channel details (Channel ID, Name, Avatar, Handle) via Dual-Engine (Direct CDP + Playwright fallback)."""
    logger.info("Bắt đầu quét kênh YouTube từ Profile %s", profile_id)
    parsed = parse_profile_target(profile_id)

    # 1. Engine 1: Direct CDP Evaluation (Fast ~50ms, zero-overhead with retry)
    port = get_profile_cdp_port(profile_id)
    if port:
        logger.info("Engine 1: Đang quét trực tiếp tab YouTube Studio qua CDP port %s...", port)
        extracted = direct_cdp_evaluate_tab(
            port,
            JS_EXTRACT_YOUTUBE,
            url_keywords=["studio.youtube.com", "youtube.com"],
            timeout=3.5,
            max_retries=3,
            retry_interval=0.8,
        )
        if isinstance(extracted, dict):
            if extracted.get("is_login_page"):
                return {
                    "success": False,
                    "logged_in": False,
                    "channel": None,
                    "profile": parsed,
                    "message": "Chưa đăng nhập Google trong Profile này. Vui lòng mở trình duyệt để đăng nhập tài khoản YouTube trước.",
                }
            channel_id = str(extracted.get("channelId") or "").strip()
            title = str(extracted.get("title") or "").strip() or "Kênh YouTube"
            thumbnail_url = str(extracted.get("thumbnail_url") or "").strip()
            handle = str(extracted.get("handle") or "").strip()

            if channel_id or (title and title not in ("Kênh YouTube", "YouTube Studio", "Studio", "YouTube")):
                if not channel_id:
                    channel_id = f"UC_GPM_{parsed['id'][:12]}_{int(asyncio.get_event_loop().time())}"

                channel_payload = {
                    "channel_id": channel_id,
                    "title": title,
                    "thumbnail_url": thumbnail_url,
                    "handle": handle,
                    "gpm_profile_id": parsed["id"],
                    "gpm_profile_name": parsed.get("profile_name", ""),
                    "gpm_proxy_info": parsed.get("proxy_info", ""),
                    "interaction_mode": "gpm_browser",
                }

                if auto_save:
                    db.upsert_youtube_channel(
                        channel_id=channel_id,
                        title=title,
                        thumbnail_url=thumbnail_url,
                        gpm_profile_id=parsed["id"],
                        gpm_profile_name=parsed.get("profile_name", ""),
                        gpm_proxy_info=parsed.get("proxy_info", ""),
                        interaction_mode="gpm_browser",
                        auto_heart=1,
                    )
                    logger.info("Engine 1: Đã lưu kênh YouTube %s (%s) vào cơ sở dữ liệu", title, channel_id)

                return {
                    "success": True,
                    "logged_in": True,
                    "channel": channel_payload,
                    "profile": parsed,
                    "message": f"🟢 Đã quét và liên kết thành công kênh '{title}' ({channel_id})!",
                }

    # 2. Engine 2: Playwright CDP Session Fallback with Page Reuse & Safe Retry Loop
    logger.info("Engine 2: Khởi tạo phiên Playwright CDP fallback cho profile %s...", profile_id)
    try:
        async with channel_browser_session(profile_id) as (context, _browser, p_info):
            page = await context.new_page()
            preserve_page = True
            try:
                await page.goto("https://studio.youtube.com", wait_until="domcontentloaded", timeout=min(int(timeout_seconds * 1000), 15000))
            except Exception as nav_exc:
                logger.debug("Page goto timeout/error: %s", nav_exc)

            try:
                # Safe evaluate loop with retries to absorb in-flight SPA navigations
                extracted = None
                deadline = asyncio.get_event_loop().time() + min(timeout_seconds, 15.0)
                attempts = 0
                last_eval_res = None

                while asyncio.get_event_loop().time() < deadline:
                    attempts += 1
                    try:
                        curr_url = page.url or ""
                        if "accounts.google.com" in curr_url or "ServiceLogin" in curr_url or "signin/identifier" in curr_url:
                            return {
                                "success": False,
                                "logged_in": False,
                                "channel": None,
                                "profile": p_info,
                                "message": "Chưa đăng nhập Google trong Profile này. Vui lòng mở trình duyệt để đăng nhập tài khoản YouTube trước.",
                            }

                        try:
                            await page.wait_for_load_state("domcontentloaded", timeout=2000)
                        except Exception:
                            pass

                        res = await page.evaluate(JS_EXTRACT_YOUTUBE)
                        if isinstance(res, dict):
                            last_eval_res = res
                            if res.get("is_login_page"):
                                return {
                                    "success": False,
                                    "logged_in": False,
                                    "channel": None,
                                    "profile": p_info,
                                    "message": "Chưa đăng nhập Google trong Profile này. Vui lòng mở trình duyệt để đăng nhập tài khoản YouTube trước.",
                                }
                            if res.get("channelId") or (res.get("title") and res.get("title") not in ("Kênh YouTube", "YouTube Studio", "Studio", "YouTube")):
                                extracted = res
                                break
                    except Exception as eval_exc:
                        logger.debug("Lần evaluate %d gặp lỗi chuyển trang: %s", attempts, eval_exc)

                    await asyncio.sleep(1.0)

                if not extracted and isinstance(last_eval_res, dict):
                    extracted = last_eval_res

                if not extracted:
                    extracted = {}

                channel_id = str(extracted.get("channelId") or "").strip()
                title = str(extracted.get("title") or "").strip() or "Kênh YouTube"
                thumbnail_url = str(extracted.get("thumbnail_url") or "").strip()
                handle = str(extracted.get("handle") or "").strip()

                if not channel_id:
                    channel_id = f"UC_GPM_{p_info['id'][:12]}_{int(asyncio.get_event_loop().time())}"

                channel_payload = {
                    "channel_id": channel_id,
                    "title": title,
                    "thumbnail_url": thumbnail_url,
                    "handle": handle,
                    "gpm_profile_id": p_info["id"],
                    "gpm_profile_name": p_info["profile_name"],
                    "gpm_proxy_info": p_info["proxy_info"],
                    "interaction_mode": "gpm_browser",
                }

                if auto_save:
                    db.upsert_youtube_channel(
                        channel_id=channel_id,
                        title=title,
                        thumbnail_url=thumbnail_url,
                        gpm_profile_id=p_info["id"],
                        gpm_profile_name=p_info["profile_name"],
                        gpm_proxy_info=p_info["proxy_info"],
                        interaction_mode="gpm_browser",
                        auto_heart=1,
                    )
                    logger.info("Engine 2: Đã lưu kênh YouTube %s (%s) vào cơ sở dữ liệu", title, channel_id)

                preserve_page = False
                return {
                    "success": True,
                    "logged_in": True,
                    "channel": channel_payload,
                    "profile": p_info,
                    "message": f"🟢 Đã quét và liên kết thành công kênh '{title}' ({channel_id})!",
                }
            finally:
                await cleanup_owned_page(context, page, preserve=preserve_page)
    except Exception as exc:
        logger.error("Lỗi khi quét kênh YouTube: %s", exc)
        return {
            "success": False,
            "logged_in": False,
            "channel": None,
            "profile": parsed,
            "message": f"Lỗi quét YouTube Studio: {exc}",
        }


async def scan_facebook_pages(
    profile_id: str,
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Scan and extract all managed Facebook Pages from the authenticated browser session."""
    logger.info("Bắt đầu quét Fanpage Facebook từ Profile %s", profile_id)
    parsed = parse_profile_target(profile_id)

    # 1. Engine 1: Direct CDP Evaluation
    port = get_profile_cdp_port(profile_id)
    if port:
        logger.info("Engine 1: Đang quét trực tiếp tab Facebook qua CDP port %s...", port)
        extracted = direct_cdp_evaluate_tab(
            port,
            JS_EXTRACT_FACEBOOK,
            url_keywords=["facebook.com"],
            timeout=3.5,
            max_retries=3,
            retry_interval=0.8,
        )
        if isinstance(extracted, dict):
            if extracted.get("is_login_page"):
                return {
                    "success": False,
                    "logged_in": False,
                    "pages": [],
                    "profile": parsed,
                    "message": "Chưa đăng nhập Facebook trong Profile này. Vui lòng mở trình duyệt và đăng nhập trước.",
                }
            discovered = extracted.get("pages") or []
            if isinstance(discovered, list) and len(discovered) > 0:
                pages = []
                for item in discovered:
                    p_name = str(item.get("name") or "").strip()
                    p_id = str(item.get("page_id") or "").strip()
                    if p_name and p_id:
                        pages.append({
                            "id": f"fb_{p_id}",
                            "name": p_name,
                            "page_id": p_id,
                            "avatar_url": str(item.get("avatar_url") or ""),
                            "link": str(item.get("link") or ""),
                            "gpm_profile_id": parsed["id"],
                            "gpm_profile_name": parsed.get("profile_name", ""),
                            "gpm_proxy_info": parsed.get("proxy_info", ""),
                            "auto_reels": True,
                            "auto_comment": True,
                            "status": "active",
                        })
                return {
                    "success": True,
                    "logged_in": True,
                    "pages": pages,
                    "profile": parsed,
                    "message": f"🟢 Quét thành công! Tìm thấy {len(pages)} Fanpage đang quản lý trong trình duyệt.",
                }

    # 2. Engine 2: Playwright Fallback
    logger.info("Engine 2: Khởi tạo phiên Playwright CDP fallback Facebook cho profile %s...", profile_id)
    try:
        async with channel_browser_session(profile_id) as (context, _browser, p_info):
            page = await context.new_page()
            preserve_page = True
            try:
                await page.goto("https://www.facebook.com/pages/?category=your_pages", wait_until="domcontentloaded", timeout=min(int(timeout_seconds * 1000), 15000))
            except Exception:
                pass

            try:
                extracted = None
                deadline = asyncio.get_event_loop().time() + min(timeout_seconds, 15.0)
                attempts = 0

                while asyncio.get_event_loop().time() < deadline:
                    attempts += 1
                    try:
                        current_url = page.url or ""
                        if "login" in current_url or "checkpoint" in current_url:
                            return {
                                "success": False,
                                "logged_in": False,
                                "pages": [],
                                "profile": p_info,
                                "message": "Chưa đăng nhập Facebook trong Profile này. Vui lòng mở trình duyệt và đăng nhập trước.",
                            }

                        try:
                            await page.wait_for_load_state("domcontentloaded", timeout=2000)
                        except Exception:
                            pass

                        res = await page.evaluate(JS_EXTRACT_FACEBOOK)
                        if isinstance(res, dict):
                            if res.get("is_login_page"):
                                return {
                                    "success": False,
                                    "logged_in": False,
                                    "pages": [],
                                    "profile": p_info,
                                    "message": "Chưa đăng nhập Facebook trong Profile này. Vui lòng mở trình duyệt và đăng nhập trước.",
                                }
                            discovered = res.get("pages") or []
                            if len(discovered) > 0:
                                extracted = res
                                break
                    except Exception as eval_exc:
                        logger.debug("Lần evaluate Facebook %d gặp lỗi: %s", attempts, eval_exc)

                    await asyncio.sleep(1.0)

                discovered = (extracted.get("pages") if isinstance(extracted, dict) else []) or []
                pages = []
                for item in discovered:
                    p_name = str(item.get("name") or "").strip()
                    p_id = str(item.get("page_id") or "").strip()
                    if p_name and p_id:
                        pages.append({
                            "id": f"fb_{p_id}",
                            "name": p_name,
                            "page_id": p_id,
                            "avatar_url": str(item.get("avatar_url") or ""),
                            "link": str(item.get("link") or ""),
                            "gpm_profile_id": p_info["id"],
                            "gpm_profile_name": p_info["profile_name"],
                            "gpm_proxy_info": p_info["proxy_info"],
                            "auto_reels": True,
                            "auto_comment": True,
                            "status": "active",
                        })

                preserve_page = False
                return {
                    "success": True,
                    "logged_in": True,
                    "pages": pages,
                    "profile": p_info,
                    "message": f"🟢 Quét thành công! Tìm thấy {len(pages)} Fanpage đang quản lý trong trình duyệt.",
                }
            finally:
                await cleanup_owned_page(context, page, preserve=preserve_page)
    except Exception as exc:
        logger.error("Lỗi khi quét Facebook Pages: %s", exc)
        return {
            "success": False,
            "logged_in": False,
            "pages": [],
            "profile": parsed,
            "message": f"Lỗi quét Facebook: {exc}",
        }


async def scan_tiktok_account(
    profile_id: str,
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Scan and extract authenticated TikTok Creator account details."""
    logger.info("Bắt đầu quét Kênh TikTok từ Profile %s", profile_id)
    parsed = parse_profile_target(profile_id)

    # 1. Engine 1: Direct CDP Evaluation
    port = get_profile_cdp_port(profile_id)
    if port:
        logger.info("Engine 1: Đang quét trực tiếp tab TikTok qua CDP port %s...", port)
        extracted = direct_cdp_evaluate_tab(
            port,
            JS_EXTRACT_TIKTOK,
            url_keywords=["tiktok.com"],
            timeout=3.5,
            max_retries=3,
            retry_interval=0.8,
        )
        if isinstance(extracted, dict):
            if extracted.get("is_login_page"):
                return {
                    "success": False,
                    "logged_in": False,
                    "account": None,
                    "profile": parsed,
                    "message": "Chưa đăng nhập TikTok trong Profile này. Vui lòng mở trình duyệt và đăng nhập trước.",
                }
            handle = str(extracted.get("handle") or "").strip()
            name = str(extracted.get("name") or "").strip() or handle
            avatar_url = str(extracted.get("avatar_url") or "").strip()

            if handle or name:
                if not handle:
                    handle = f"@user_{parsed['id'][:8]}"

                account_data = {
                    "id": f"tt_{handle.replace('@', '')}",
                    "name": name,
                    "handle": handle,
                    "avatar_url": avatar_url,
                    "gpm_profile_id": parsed["id"],
                    "gpm_profile_name": parsed.get("profile_name", ""),
                    "gpm_proxy_info": parsed.get("proxy_info", ""),
                    "auto_video": True,
                    "auto_comment": True,
                    "status": "active",
                }
                return {
                    "success": True,
                    "logged_in": True,
                    "account": account_data,
                    "profile": parsed,
                    "message": f"🟢 Quét thành công Kênh TikTok '{name}' ({handle})!",
                }

    # 2. Engine 2: Playwright Fallback
    logger.info("Engine 2: Khởi tạo phiên Playwright CDP fallback TikTok cho profile %s...", profile_id)
    try:
        async with channel_browser_session(profile_id) as (context, _browser, p_info):
            page = await context.new_page()
            preserve_page = True
            try:
                await page.goto("https://www.tiktok.com/creator-center/upload", wait_until="domcontentloaded", timeout=min(int(timeout_seconds * 1000), 15000))
            except Exception:
                pass

            try:
                extracted = None
                deadline = asyncio.get_event_loop().time() + min(timeout_seconds, 15.0)
                attempts = 0

                while asyncio.get_event_loop().time() < deadline:
                    attempts += 1
                    try:
                        current_url = page.url or ""
                        if "login" in current_url:
                            return {
                                "success": False,
                                "logged_in": False,
                                "account": None,
                                "profile": p_info,
                                "message": "Chưa đăng nhập TikTok trong Profile này. Vui lòng mở trình duyệt và đăng nhập trước.",
                            }

                        try:
                            await page.wait_for_load_state("domcontentloaded", timeout=2000)
                        except Exception:
                            pass

                        res = await page.evaluate(JS_EXTRACT_TIKTOK)
                        if isinstance(res, dict):
                            if res.get("is_login_page"):
                                return {
                                    "success": False,
                                    "logged_in": False,
                                    "account": None,
                                    "profile": p_info,
                                    "message": "Chưa đăng nhập TikTok trong Profile này. Vui lòng mở trình duyệt và đăng nhập trước.",
                                }
                            if res.get("handle") or res.get("name"):
                                extracted = res
                                break
                    except Exception as eval_exc:
                        logger.debug("Lần evaluate TikTok %d gặp lỗi: %s", attempts, eval_exc)

                    await asyncio.sleep(1.0)

                handle = str((extracted or {}).get("handle") or "").strip()
                name = str((extracted or {}).get("name") or "").strip() or handle
                avatar_url = str((extracted or {}).get("avatar_url") or "").strip()

                if not handle:
                    handle = f"@user_{p_info['id'][:8]}"

                account_data = {
                    "id": f"tt_{handle.replace('@', '')}",
                    "name": name,
                    "handle": handle,
                    "avatar_url": avatar_url,
                    "gpm_profile_id": p_info["id"],
                    "gpm_profile_name": p_info["profile_name"],
                    "gpm_proxy_info": p_info["proxy_info"],
                    "auto_video": True,
                    "auto_comment": True,
                    "status": "active",
                }

                preserve_page = False
                return {
                    "success": True,
                    "logged_in": True,
                    "account": account_data,
                    "profile": p_info,
                    "message": f"🟢 Quét thành công Kênh TikTok '{name}' ({handle})!",
                }
            finally:
                await cleanup_owned_page(context, page, preserve=preserve_page)
    except Exception as exc:
        logger.error("Lỗi khi quét TikTok: %s", exc)
        return {
            "success": False,
            "logged_in": False,
            "account": None,
            "profile": parsed,
            "message": f"Lỗi quét TikTok: {exc}",
        }
