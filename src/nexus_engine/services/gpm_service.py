"""GPM-Login Local API (v3 & v1 compatible) Client and Playwright CDP integration.

This module provides complete management of GPM-Login antidetect browser profiles,
enabling isolated proxy IPs, browser fingerprints, and independent sessions per YouTube channel.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, AsyncGenerator

from nexus_engine.paths import DATA_DIR
from nexus_engine.services.proxy_utils import parse_proxy_url

logger = logging.getLogger(__name__)

_active_gpm_profiles: dict[str, dict[str, Any]] = {}
_tool_automated_profiles: set[str] = set()
def get_cdp_version_info(port: int | None, timeout: float = 1.5) -> dict[str, Any] | None:
    """Query Chromium /json/version endpoint and return JSON dictionary if responsive."""
    if not port or port <= 0:
        return None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as vresp:
            if vresp.status == 200:
                raw = vresp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
    except Exception:
        pass
    return None


def is_cdp_port_live(port: int | None) -> bool:
    """Check if the given Chromium remote debugging port is active and responding."""
    return get_cdp_version_info(port) is not None


async def wait_for_cdp_readiness(
    port: int | None = None,
    ws_url: str = "",
    *,
    max_wait_seconds: float = 25.0,
    poll_interval: float = 0.5,
) -> str:
    """Poll Chromium CDP endpoint until socket binds and responds, returning valid WebSocket or HTTP URL.

    Prevents WSAECONNREFUSED / ECONNREFUSED race conditions during asynchronous browser spawn.
    """
    clean_ws = str(ws_url or "").strip()
    target_port = port
    if not target_port and clean_ws:
        port_match = re.search(r":(\d+)", clean_ws)
        if port_match:
            try:
                target_port = int(port_match.group(1))
            except ValueError:
                pass

    start_time = time.monotonic()
    while (time.monotonic() - start_time) < max_wait_seconds:
        if target_port and target_port > 0:
            version_data = await asyncio.to_thread(get_cdp_version_info, target_port, 1.5)
            if version_data:
                resolved_ws = str(version_data.get("webSocketDebuggerUrl") or "").strip()
                if resolved_ws:
                    return resolved_ws
                return f"http://127.0.0.1:{target_port}"
        elif clean_ws:
            return clean_ws
        await asyncio.sleep(poll_interval)

    # Final attempt
    if target_port and target_port > 0:
        version_data = await asyncio.to_thread(get_cdp_version_info, target_port, 1.5)
        if version_data:
            resolved_ws = str(version_data.get("webSocketDebuggerUrl") or "").strip()
            if resolved_ws:
                return resolved_ws
            return f"http://127.0.0.1:{target_port}"

    if clean_ws:
        return clean_ws

    raise GpmConnectionError(
        f"Cổng kết nối CDP ({target_port or 'N/A'}) không phản hồi sau {max_wait_seconds:.1f}s. "
        "Trình duyệt GPM có thể chưa khởi động xong hoặc bị đóng bất ngờ."
    )

DEFAULT_GPM_API_URL = "http://127.0.0.1:19995"
GPM_CONFIG_PATH = DATA_DIR / "gpm_config.json"
DEFAULT_TIMEOUT_SECONDS = 15.0


class GpmError(RuntimeError):
    """Base exception for all GPM-Login operations."""


class GpmConnectionError(GpmError):
    """Raised when GPM-Login Local API server is unreachable or offline."""


class GpmProfileNotFoundError(GpmError):
    """Raised when a specified GPM profile ID does not exist."""


class GpmProfileLaunchError(GpmError):
    """Raised when GPM fails to start a profile browser."""


def get_gpm_config() -> dict[str, Any]:
    """Load GPM configuration from disk or return safe defaults."""
    if not GPM_CONFIG_PATH.exists():
        return {
            "api_url": DEFAULT_GPM_API_URL,
            "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
        }
    try:
        data = json.loads(GPM_CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, json.JSONDecodeError):
        data = {}

    api_url = str(data.get("api_url") or "").strip().rstrip("/")
    if not api_url:
        api_url = DEFAULT_GPM_API_URL

    return {
        "api_url": api_url,
        "timeout_seconds": float(data.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS),
    }


def save_gpm_config(
    api_url: str | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Save updated GPM configuration atomically to disk."""
    config = get_gpm_config()
    if api_url is not None:
        cleaned_url = str(api_url).strip().rstrip("/")
        if not cleaned_url.startswith("http://") and not cleaned_url.startswith("https://"):
            raise ValueError("GPM API URL phải bắt đầu bằng http:// hoặc https://")
        config["api_url"] = cleaned_url
    if timeout_seconds is not None:
        config["timeout_seconds"] = max(2.0, min(float(timeout_seconds), 120.0))

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp_path = GPM_CONFIG_PATH.with_suffix(".tmp")
    try:
        temp_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_path.replace(GPM_CONFIG_PATH)
    except OSError as exc:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise GpmError(f"Không thể lưu file cấu hình GPM: {exc}") from exc

    return config


def _execute_raw_request(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> tuple[int, str]:
    headers = {
        "Accept": "application/json",
        "User-Agent": "Nexus-Studio-Engine-GPMClient/1.0",
    }
    body_bytes = None
    if payload is not None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        return resp.status, data.decode("utf-8", errors="replace")


def _request_gpm_api(
    endpoint: str,
    *,
    api_url: str | None = None,
    method: str = "GET",
    params: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Execute an HTTP request against the GPM-Login Local API with automatic v3/v1 fallback."""
    config = get_gpm_config()
    base_url = (api_url or config["api_url"]).strip().rstrip("/")
    timeout_val = timeout or config["timeout_seconds"]

    clean_endpoint = endpoint if endpoint.startswith("/") else f"/{endpoint}"

    query_str = ""
    if params:
        query_str = urllib.parse.urlencode({k: str(v) for k, v in params.items() if v is not None})
        if query_str:
            query_str = f"?{query_str}"

    # Priority 1: If endpoint already has explicit prefix, try as-is
    candidate_endpoints = []
    if clean_endpoint.startswith("/api/v3") or clean_endpoint.startswith("/api/v1"):
        candidate_endpoints.append(clean_endpoint)
    else:
        # Try /api/v3 first (standard GPM 3.x), then /api/v1 (older GPM)
        candidate_endpoints.append(f"/api/v3{clean_endpoint}")
        candidate_endpoints.append(f"/api/v1{clean_endpoint}")

    last_error: Exception | None = None
    for candidate in candidate_endpoints:
        url = f"{base_url}{candidate}{query_str}"
        try:
            status, text = _execute_raw_request(url, method=method, payload=payload, timeout=timeout_val)
            trimmed = text.strip()
            # GPM returns plain "GPM-Login" if route not matched
            if trimmed == "GPM-Login":
                continue
            parsed = json.loads(trimmed)
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"success": True, "data": parsed, "message": "OK"}
        except urllib.error.HTTPError as exc:
            error_body = ""
            try:
                error_body = exc.read().decode("utf-8", errors="replace")
                parsed_err = json.loads(error_body)
                if isinstance(parsed_err, dict) and parsed_err.get("message"):
                    error_body = str(parsed_err["message"])
            except Exception:
                pass
            if exc.code == 404:
                last_error = GpmProfileNotFoundError(f"GPM không tìm thấy tài nguyên: {error_body or f'HTTP 404 ({url})'}")
            else:
                last_error = GpmError(f"GPM API HTTP {exc.code}: {error_body or exc.reason}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise GpmConnectionError(
                f"Không kết nối được tới GPM-Login tại {base_url}. "
                "Hãy đảm bảo ứng dụng GPM-Login đang bật và Local API được kích hoạt."
            ) from exc
        except json.JSONDecodeError as exc:
            last_error = GpmError(f"GPM API trả về dữ liệu không phải JSON: {exc}")

    if last_error:
        raise last_error
    raise GpmError(f"Không tìm thấy endpoint hợp lệ trên GPM cho {endpoint}")


def check_gpm_connection(api_url: str | None = None) -> dict[str, Any]:
    """Test connection to GPM-Login Local API and return diagnostic info."""
    config = get_gpm_config()
    target_url = (api_url or config["api_url"]).strip().rstrip("/")
    try:
        profiles_info = list_gpm_profiles(page_size=200, api_url=target_url)
        total = profiles_info.get("total", 0)
        sender = str(profiles_info.get("sender") or "GPM-Login v3")
        return {
            "online": True,
            "api_url": target_url,
            "total_profiles": total,
            "sender": sender,
            "message": f"Kết nối GPM-Login thành công. Tìm thấy {total} profiles.",
        }
    except GpmConnectionError as exc:
        return {
            "online": False,
            "api_url": target_url,
            "total_profiles": 0,
            "sender": "",
            "message": str(exc),
        }
    except Exception as exc:
        return {
            "online": False,
            "api_url": target_url,
            "total_profiles": 0,
            "sender": "",
            "message": f"Lỗi kiểm tra GPM: {exc}",
        }


def list_gpm_profiles(
    search: str = "",
    page: int = 1,
    page_size: int = 200,
    sort: int = 0,
    api_url: str | None = None,
) -> dict[str, Any]:
    """Retrieve list of profiles from GPM-Login with search support."""
    resp = _request_gpm_api("/profiles", api_url=api_url)
    data = resp.get("data")
    items = []

    raw_items = []
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict):
        raw_items = data.get("data") or []

    search_lower = str(search or "").strip().lower()

    for item in raw_items:
        if isinstance(item, dict):
            name = str(item.get("name") or "")
            profile_id = str(item.get("id") or "")
            raw_proxy = str(item.get("raw_proxy") or "")
            browser_info = item.get("browser")
            browser_name = str(item.get("browser_type") or (browser_info.get("name") if isinstance(browser_info, dict) else "Chrome"))
            browser_version = str(item.get("browser_version") or (browser_info.get("version") if isinstance(browser_info, dict) else ""))

            if search_lower and (search_lower not in name.lower() and search_lower not in raw_proxy.lower()):
                continue

            items.append({
                "id": profile_id,
                "name": name,
                "group_id": str(item.get("group_id") or ""),
                "raw_proxy": raw_proxy,
                "browser_name": browser_name,
                "browser_version": browser_version,
                "os": str(item.get("os") or "windows"),
                "note": str(item.get("note") or ""),
                "created_at": str(item.get("created_at") or ""),
                "tags": item.get("tags") or [],
            })

    total = data.get("total") if isinstance(data, dict) and "total" in data and not search_lower else len(items)
    return {
        "current_page": page,
        "per_page": page_size,
        "total": total,
        "last_page": 1,
        "items": items,
        "sender": str(resp.get("sender") or "GPM-Login v3"),
    }


def find_running_gpm_profile_coordinates(
    profile_id: str, api_url: str | None = None
) -> dict[str, Any] | None:
    """Detect CDP coordinates of an already running GPM profile on Windows."""
    clean_id = str(profile_id).strip()
    if not clean_id:
        return None

    profile_path = ""
    try:
        detail = get_gpm_profile_detail(clean_id, api_url=api_url)
        profile_path = str(detail.get("profile_path") or detail.get("id") or "").strip()
    except Exception:
        profile_path = clean_id

    if sys.platform == "win32":
        try:
            ps_cmd = (
                "$ErrorActionPreference='SilentlyContinue'; "
                "Get-CimInstance Win32_Process | "
                "Where-Object { $_.Name -like '*chrome*' -or $_.Name -like '*gpm*' -or $_.Name -like '*msedge*' -or $_.Name -like '*coccoc*' } | "
                "Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=6.0,
            )
            stdout = res.stdout.strip()
            if stdout:
                parsed = json.loads(stdout)
                proc_list = [parsed] if isinstance(parsed, dict) else parsed
                matching_non_cdp_proc = None
                matching_unreachable_cdp_proc = None
                for proc in proc_list:
                    cmdline = str(proc.get("CommandLine") or "")
                    if (profile_path and profile_path in cmdline) or (clean_id in cmdline):
                        port_match = re.search(r"--remote-debugging-port=(\d+)", cmdline)
                        if port_match:
                            port = int(port_match.group(1))
                            try:
                                with urllib.request.urlopen(
                                    f"http://127.0.0.1:{port}/json/version", timeout=2.0
                                ) as vresp:
                                    vdata = json.loads(vresp.read().decode("utf-8"))
                                    info = {
                                        "remote_debugging_port": port,
                                        "selenium_remote_debug_address": f"127.0.0.1:{port}",
                                        "websocket_debugging_url": str(
                                            vdata.get("webSocketDebuggerUrl") or ""
                                        ).strip(),
                                        "profile_id": clean_id,
                                        "profile_path": profile_path,
                                        "process_id": proc.get("ProcessId"),
                                        "status": "already_open",
                                        "already_running": True,
                                    }
                                    _active_gpm_profiles[clean_id] = info
                                    return info
                            except Exception:
                                if "--type=" not in cmdline:
                                    matching_unreachable_cdp_proc = {
                                        "remote_debugging_port": port,
                                        "profile_id": clean_id,
                                        "profile_path": profile_path,
                                        "process_id": proc.get("ProcessId"),
                                        "status": "cdp_unreachable",
                                        "already_running": True,
                                        "already_running_cdp_unreachable": True,
                                    }
                        elif not matching_non_cdp_proc and "--type=" not in cmdline:
                            matching_non_cdp_proc = proc

                if matching_unreachable_cdp_proc:
                    return matching_unreachable_cdp_proc
                if matching_non_cdp_proc:
                    return {
                        "profile_id": clean_id,
                        "profile_path": profile_path,
                        "process_id": matching_non_cdp_proc.get("ProcessId"),
                        "status": "no_cdp",
                        "already_running_no_cdp": True,
                    }
        except Exception as exc:
            logger.debug("Lỗi khi quét tiến trình GPM profile đang chạy: %s", exc)
    return None


def open_tab_in_running_gpm_process(
    profile_id: str,
    url: str,
    api_url: str | None = None,
) -> dict[str, Any]:
    """Open a URL in a new tab within an already running GPM profile on Windows.

    Supports both CDP-enabled browsers and manually opened browsers (via Chromium Single-Instance IPC).
    """
    clean_id = str(profile_id).strip()
    target_url = str(url).strip()
    if not clean_id or not target_url:
        raise ValueError("Profile ID và URL không được để trống.")

    profile_path = ""
    try:
        detail = get_gpm_profile_detail(clean_id, api_url=api_url)
        profile_path = str(detail.get("profile_path") or detail.get("id") or "").strip()
    except Exception:
        profile_path = clean_id

    if sys.platform != "win32":
        raise GpmError("Mở tab trên profile đang chạy chỉ hỗ trợ trên môi trường Windows.")

    # Fast path: always create a new tab. Existing user tabs are never focused or navigated.
    cached = _active_gpm_profiles.get(clean_id)
    cached_port = cached.get("remote_debugging_port") if cached else None
    if cached_port and is_cdp_port_live(cached_port):
        try:
            encoded_url = urllib.parse.quote(target_url, safe="")
            new_tab_url = f"http://127.0.0.1:{cached_port}/json/new?{encoded_url}"
            req = urllib.request.Request(new_tab_url, method="PUT")
            try:
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    tab_data = json.loads(resp.read().decode("utf-8"))
                    tab_id = tab_data.get("id")
                    if tab_id:
                        activate_url = f"http://127.0.0.1:{cached_port}/json/activate/{tab_id}"
                        with urllib.request.urlopen(activate_url, timeout=3.0):
                            pass
                    return {
                        "success": True,
                        "profile_id": clean_id,
                        "url": target_url,
                        "method": "cdp_http",
                        "message": f"Đã mở tab mới trong Profile GPM {clean_id}",
                    }
            except Exception:
                get_req = urllib.request.Request(new_tab_url, method="GET")
                with urllib.request.urlopen(get_req, timeout=3.0) as resp:
                    tab_data = json.loads(resp.read().decode("utf-8"))
                    tab_id = tab_data.get("id")
                    if tab_id:
                        activate_url = f"http://127.0.0.1:{cached_port}/json/activate/{tab_id}"
                        with urllib.request.urlopen(activate_url, timeout=3.0):
                            pass
                    return {
                        "success": True,
                        "profile_id": clean_id,
                        "url": target_url,
                        "method": "cdp_http",
                        "message": f"Đã mở tab mới trong Profile GPM {clean_id}",
                    }
        except Exception as exc:
            logger.debug("Fast path mở tab qua cached CDP port %s thất bại: %s", cached_port, exc)

    ps_cmd = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.CommandLine -like '*--user-data-dir=*' -and ($_.Name -like '*chrome*' -or $_.Name -like '*gpm*') } | "
        "Select-Object ProcessId, ExecutablePath, CommandLine | ConvertTo-Json -Compress"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        timeout=6.0,
    )
    stdout = res.stdout.strip()
    if not stdout:
        raise GpmError(f"Không tìm thấy tiến trình GPM Profile {clean_id} đang chạy.")

    try:
        data = json.loads(stdout)
        proc_list = [data] if isinstance(data, dict) else data

        matching_proc = None
        for proc in proc_list:
            cmdline = str(proc.get("CommandLine") or "")
            if (profile_path and profile_path in cmdline) or (clean_id in cmdline):
                matching_proc = proc
                if "--type=" not in cmdline:
                    break

        if not matching_proc:
            raise GpmError(f"Không tìm thấy cửa sổ trình duyệt cho GPM Profile {clean_id}.")

        cmdline = str(matching_proc.get("CommandLine") or "")
        exe_path = str(matching_proc.get("ExecutablePath") or "").strip()
        if not exe_path:
            match_exe = re.match(r'^\s*"([^"]+)"', cmdline) or re.match(r'^\s*([^\s]+)', cmdline)
            if match_exe:
                exe_path = match_exe.group(1)

        # 1. If CDP port exists, try /json/new
        port_match = re.search(r"--remote-debugging-port=(\d+)", cmdline)
        if port_match:
            port = int(port_match.group(1))
            try:
                encoded_url = urllib.parse.quote(target_url, safe="")
                new_tab_url = f"http://127.0.0.1:{port}/json/new?{encoded_url}"
                req = urllib.request.Request(new_tab_url, method="PUT")
                try:
                    with urllib.request.urlopen(req, timeout=3.0) as resp:
                        tab_data = json.loads(resp.read().decode("utf-8"))
                        tab_id = tab_data.get("id")
                        if tab_id:
                            activate_url = f"http://127.0.0.1:{port}/json/activate/{tab_id}"
                            with urllib.request.urlopen(activate_url, timeout=3.0):
                                pass
                        return {
                            "success": True,
                            "profile_id": clean_id,
                            "url": target_url,
                            "method": "cdp_http",
                            "message": f"Đã mở tab mới trong Profile GPM {clean_id}",
                        }
                except Exception:
                    get_req = urllib.request.Request(new_tab_url, method="GET")
                    with urllib.request.urlopen(get_req, timeout=3.0) as resp:
                        tab_data = json.loads(resp.read().decode("utf-8"))
                        tab_id = tab_data.get("id")
                        if tab_id:
                            activate_url = f"http://127.0.0.1:{port}/json/activate/{tab_id}"
                            with urllib.request.urlopen(activate_url, timeout=3.0):
                                pass
                        return {
                            "success": True,
                            "profile_id": clean_id,
                            "url": target_url,
                            "method": "cdp_http",
                            "message": f"Đã mở tab mới trong Profile GPM {clean_id}",
                        }
            except Exception as exc:
                logger.debug("Mở qua CDP port %s không thành công (%s), chuyển sang IPC...", port, exc)

        # 2. Open via Chromium single-instance IPC
        udd_match = re.search(r'--user-data-dir="([^"]+)"', cmdline) or re.search(r"--user-data-dir=([^\s]+)", cmdline)
        if exe_path and udd_match:
            user_data_dir = udd_match.group(1)
            subprocess.Popen(
                [exe_path, f"--user-data-dir={user_data_dir}", target_url],
                shell=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return {
                "success": True,
                "profile_id": clean_id,
                "url": target_url,
                "method": "chromium_ipc",
                "message": f"Đã mở tab mới trong Profile GPM {clean_id}",
            }

        raise GpmError(f"Không thể xác định đường dẫn thực thi trình duyệt cho Profile {clean_id}.")
    except Exception as exc:
        if isinstance(exc, GpmError):
            raise
        raise GpmError(f"Lỗi khi mở tab trong profile GPM đang chạy: {exc}") from exc


def get_gpm_profile_detail(profile_id: str, api_url: str | None = None) -> dict[str, Any]:
    """Get full details of a single GPM profile."""
    clean_id = str(profile_id).strip()
    if not clean_id:
        raise ValueError("Profile ID không được để trống.")
    resp = _request_gpm_api(f"/profiles/{clean_id}", api_url=api_url)
    data = resp.get("data") or {}
    if not isinstance(data, dict):
        raise GpmProfileNotFoundError(f"Không tìm thấy profile {clean_id}")
    return data


# Backwards compatibility alias
get_gpm_profile = get_gpm_profile_detail


def _ensure_profile_proxy_ready(
    profile_id: str,
    api_url: str | None = None,
) -> dict[str, Any] | None:
    """Validate the proxy configured directly on the live GPM profile."""
    profile_detail = get_gpm_profile_detail(profile_id, api_url=api_url)
    raw_profile_proxy = str(
        profile_detail.get("raw_proxy") or profile_detail.get("proxy") or ""
    ).strip()
    proxy_url = parse_proxy_url(raw_profile_proxy)
    if not proxy_url:
        raise GpmProfileLaunchError(
            f"GPM Profile {str(profile_id).strip()} chưa có proxy hợp lệ; "
            "profile chưa được mở. Hãy cấu hình proxy trực tiếp trong GPM-Login."
        )
    return {"profile_id": str(profile_id).strip(), "proxy_url": proxy_url}


def kill_gpm_profile_processes(profile_id: str, api_url: str | None = None) -> int:
    """Force terminate all browser processes belonging to a GPM profile and remove stale locks."""
    clean_id = str(profile_id).strip()
    if not clean_id or sys.platform != "win32":
        return 0
    _active_gpm_profiles.pop(clean_id, None)
    _tool_automated_profiles.discard(clean_id)
    profile_path = ""
    try:
        detail = get_gpm_profile_detail(clean_id, api_url=api_url)
        profile_path = str(detail.get("profile_path") or detail.get("id") or "").strip()
    except Exception:
        profile_path = clean_id

    killed = 0
    user_data_dirs: set[str] = set()
    try:
        ps_cmd = (
            "$ErrorActionPreference='SilentlyContinue'; "
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -like '*chrome*' -or $_.Name -like '*gpm*' } | "
            "Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=6.0,
        )
        stdout = res.stdout.strip()
        if stdout:
            parsed = json.loads(stdout)
            proc_list = [parsed] if isinstance(parsed, dict) else parsed
            pids_to_kill: list[int] = []
            for proc in proc_list:
                cmdline = str(proc.get("CommandLine") or "")
                pid = proc.get("ProcessId")
                if pid and ((profile_path and profile_path in cmdline) or (clean_id in cmdline)):
                    pids_to_kill.append(int(pid))
                    udd_match = re.search(r'--user-data-dir="([^"]+)"', cmdline) or re.search(r"--user-data-dir=([^\s]+)", cmdline)
                    if udd_match:
                        user_data_dirs.add(udd_match.group(1))

            if pids_to_kill:
                cmd = ["taskkill", "/F"]
                for p in pids_to_kill:
                    cmd.extend(["/PID", str(p)])
                subprocess.run(cmd, capture_output=True, timeout=5.0)
                killed = len(pids_to_kill)

        # Cleanup SingletonLock files if any
        for udd in user_data_dirs:
            try:
                udd_path = Path(udd)
                for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                    lock_file = udd_path / lock_name
                    if lock_file.exists():
                        try:
                            lock_file.unlink(missing_ok=True)
                        except OSError:
                            pass
            except Exception:
                pass

    except Exception as exc:
        logger.debug("Lỗi khi quét dọn tiến trình GPM profile %s: %s", clean_id, exc)
    return killed


def start_gpm_profile(
    profile_id: str,
    *,
    remote_debugging_port: int | None = None,
    window_scale: float | None = None,
    window_pos: str | None = None,
    window_size: str | None = None,
    skip_proxy_check: bool = False,
    addition_args: str | None = None,
    require_cdp: bool = True,
    api_url: str | None = None,
    market_timezone: str | None = None,
    manual: bool = False,
) -> dict[str, Any]:
    """Start a GPM profile browser or reuse an existing running instance, returning CDP coordinates."""
    clean_id = str(profile_id).strip()
    if not clean_id:
        raise ValueError("Profile ID không được để trống.")

    if manual:
        _tool_automated_profiles.discard(clean_id)

    if not skip_proxy_check:
        _ensure_profile_proxy_ready(clean_id, api_url=api_url)

    # Reuse an existing profile process. Operational code must never stop or
    # restart a browser in order to obtain a new CDP endpoint.
    running_info = find_running_gpm_profile_coordinates(clean_id, api_url=api_url)
    if running_info and (running_info.get("remote_debugging_port") or running_info.get("websocket_debugging_url")):
        logger.info("Phát hiện GPM Profile %s đang mở sẵn với port %s, tái sử dụng cửa sổ hiện tại", clean_id, running_info.get("remote_debugging_port"))
        running_info["already_running"] = (clean_id not in _tool_automated_profiles)
        _active_gpm_profiles[clean_id] = running_info
        return running_info
    if running_info and running_info.get("already_running_no_cdp"):
        logger.info(
            "GPM Profile %s đang chạy nhưng không có CDP; giữ nguyên tiến trình hiện tại.",
            clean_id,
        )
        return running_info

    if market_timezone:
        try:
            patch_gpm_profile_language(clean_id, market_timezone, api_url=api_url)
        except Exception as exc:
            logger.debug("Lỗi khi patch Preferences language cho GPM %s: %s", clean_id, exc)

    final_addition_args = addition_args or ""
    if market_timezone:
        lang_config = resolve_market_language_config(market_timezone)
        primary_lang = lang_config.get("primary_lang")
        if primary_lang and "--lang=" not in final_addition_args:
            final_addition_args = f"{final_addition_args} --lang={primary_lang}".strip()

    params: dict[str, Any] = {}
    if remote_debugging_port is not None and remote_debugging_port > 0:
        params["remote_debugging_port"] = remote_debugging_port
    if window_scale is not None:
        params["window_scale"] = window_scale
        params["win_scale"] = window_scale
    if window_pos:
        params["window_pos"] = window_pos
        params["win_pos"] = window_pos
    if window_size:
        params["window_size"] = window_size
        params["win_size"] = window_size
    if skip_proxy_check:
        params["skip_proxy_check"] = "true"
    if final_addition_args:
        params["addition_args"] = final_addition_args
        params["add_args"] = final_addition_args

    logger.info("Khởi chạy GPM Profile %s (params=%s)", clean_id, params)
    resp = _request_gpm_api(f"/profiles/start/{clean_id}", api_url=api_url, params=params, timeout=45.0)
    data = resp.get("data") or {}
    if not isinstance(data, dict):
        data = {}

    def _normalize_coords(d: dict[str, Any]) -> dict[str, Any]:
        raw_addr = str(
            d.get("selenium_remote_debug_address")
            or d.get("remote_debugging_address")
            or ""
        ).strip()
        raw_port = d.get("remote_debugging_port") or d.get("remote_port") or d.get("port")
        if not raw_port and ":" in raw_addr:
            try:
                raw_port = int(raw_addr.split(":")[-1])
            except (ValueError, IndexError):
                pass
        elif raw_port:
            try:
                raw_port = int(raw_port)
            except (ValueError, TypeError):
                pass

        raw_ws = str(
            d.get("websocket_debugging_url")
            or d.get("wsUrl")
            or d.get("webSocketDebuggerUrl")
            or ""
        ).strip()

        if raw_port:
            d["remote_debugging_port"] = raw_port
        if raw_ws:
            d["websocket_debugging_url"] = raw_ws
        if raw_addr:
            d["selenium_remote_debug_address"] = raw_addr
        return d

    data = _normalize_coords(data)

    if not (data.get("websocket_debugging_url") or data.get("remote_debugging_port") or data.get("selenium_remote_debug_address")):
        running_info = find_running_gpm_profile_coordinates(clean_id, api_url=api_url)
        if running_info and (running_info.get("remote_debugging_port") or running_info.get("websocket_debugging_url")):
            logger.info("Phát hiện GPM Profile %s đang mở sẵn với port %s", clean_id, running_info.get("remote_debugging_port"))
            running_info["already_running"] = (clean_id not in _tool_automated_profiles)
            _active_gpm_profiles[clean_id] = running_info
            return running_info

        if str(resp.get("message") or "") == "ALREADY_OPEN" or (running_info and running_info.get("already_running_no_cdp")):
            return {
                "success": True,
                "profile_id": clean_id,
                "status": "already_open",
                "already_running_no_cdp": True,
                "message": "Profile GPM đã mở sẵn",
            }
        msg = resp.get("message", "Unknown error")
        if not require_cdp:
            return {
                "success": True,
                "profile_id": clean_id,
                "status": "already_open",
                "already_running_no_cdp": True,
                "message": "Profile GPM đã mở sẵn",
            }
        raise GpmProfileLaunchError(f"GPM không thể mở profile với cổng CDP: {msg}")

    if not manual:
        _tool_automated_profiles.add(clean_id)
    else:
        _tool_automated_profiles.discard(clean_id)
    _active_gpm_profiles[clean_id] = data
    return data


def stop_gpm_profile(
    profile_id: str,
    api_url: str | None = None,
    *,
    verify_process: bool = True,
    verify_delay: float = 1.0,
) -> bool:
    """Stop/close a running GPM profile browser using GPM v3 /close/ with fallback and fail-safe process cleanup."""
    clean_id = str(profile_id).strip()
    if not clean_id:
        return False
    _active_gpm_profiles.pop(clean_id, None)
    _tool_automated_profiles.discard(clean_id)
    logger.info("Đóng GPM Profile %s", clean_id)

    closed_via_api = False
    # Priority 1: GPM v3 uses /profiles/close/{id}
    try:
        resp = _request_gpm_api(f"/profiles/close/{clean_id}", api_url=api_url, timeout=15.0)
        closed_via_api = bool(resp.get("success", False))
    except Exception as exc:
        logger.debug("Gọi API close GPM profile %s không thành công (%s), thử fallback...", clean_id, exc)

    # Priority 2: Fallback to /profiles/stop/{id} for older GPM versions
    if not closed_via_api:
        try:
            resp = _request_gpm_api(f"/profiles/stop/{clean_id}", api_url=api_url, timeout=15.0)
            closed_via_api = bool(resp.get("success", False))
        except Exception as exc:
            logger.warning("Lỗi khi đóng GPM profile %s qua API: %s", clean_id, exc)

    # Fail-safe check: verify if the browser process actually terminated
    if verify_process and sys.platform == "win32":
        try:
            if verify_delay > 0:
                time.sleep(verify_delay)
            running_info = find_running_gpm_profile_coordinates(clean_id, api_url=api_url)
            if running_info and (running_info.get("remote_debugging_port") or running_info.get("process_id")):
                logger.warning(
                    "Tiến trình GPM Profile %s vẫn đang chạy sau lệnh đóng API, kích hoạt dọn dẹp cưỡng bức...",
                    clean_id,
                )
                kill_gpm_profile_processes(clean_id, api_url=api_url)
        except Exception as proc_err:
            logger.debug("Lỗi khi kiểm tra tiến trình sau khi đóng profile %s: %s", clean_id, proc_err)

    return closed_via_api or True


@asynccontextmanager
async def gpm_browser_session(
    profile_id: str,
    *,
    auto_stop: bool | None = None,
    skip_proxy_check: bool = False,
    addition_args: str | None = None,
    api_url: str | None = None,
    market_timezone: str | None = None,
) -> AsyncGenerator[Any, None]:
    """Async context manager that starts a GPM profile (or connects to an existing running one),

    connects Playwright via CDP, and disconnects without closing the browser.
    The profile remains running whether this session started it or reused it.
    """
    from playwright.async_api import async_playwright

    clean_id = str(profile_id).strip()
    if not clean_id:
        raise ValueError("Profile ID không được để trống.")

    launch_info = await asyncio.to_thread(
        start_gpm_profile,
        clean_id,
        skip_proxy_check=skip_proxy_check,
        addition_args=addition_args,
        require_cdp=True,
        api_url=api_url,
        market_timezone=market_timezone,
    )

    if launch_info.get("already_running_no_cdp"):
        raise GpmProfileLaunchError(
            f"Profile GPM '{clean_id}' đang chạy nhưng không có cổng CDP. "
            "Hãy đóng profile thủ công khi không có tác vụ, sau đó mở lại bằng Tool. "
            "Tool sẽ không tự đóng hoặc khởi động lại profile đang chạy."
        )

    was_already_running = bool(launch_info.get("already_running"))
    ws_url = str(launch_info.get("websocket_debugging_url") or "").strip()
    remote_port = launch_info.get("remote_debugging_port")

    endpoint_url = ""
    try:
        endpoint_url = await wait_for_cdp_readiness(
            port=remote_port,
            ws_url=ws_url,
            max_wait_seconds=15.0 if was_already_running else 25.0,
            poll_interval=0.5,
        )
    except Exception as probe_err:
        logger.warning(
            "CDP của Profile GPM %s không phản hồi (%s). Dò lại endpoint mà không restart profile...",
            clean_id,
            probe_err,
        )
        _active_gpm_profiles.pop(clean_id, None)
        refreshed = await asyncio.to_thread(
            find_running_gpm_profile_coordinates,
            clean_id,
            api_url=api_url,
        )
        if not refreshed or refreshed.get("already_running_no_cdp"):
            raise GpmConnectionError(
                f"Không thể kết nối CDP cho Profile GPM '{clean_id}'. "
                "Tool giữ nguyên browser và không tự restart profile."
            ) from probe_err
        ws_url = str(refreshed.get("websocket_debugging_url") or "").strip()
        remote_port = refreshed.get("remote_debugging_port")
        endpoint_url = await wait_for_cdp_readiness(
            port=remote_port,
            ws_url=ws_url,
            max_wait_seconds=10.0,
            poll_interval=0.5,
        )

    if not endpoint_url:
        raise GpmProfileLaunchError(
            f"Không thể kết nối cổng CDP cho Profile GPM '{clean_id}'. "
            "Tool giữ nguyên browser và không tự restart profile."
        )

    playwright_cm = async_playwright()
    playwright = await playwright_cm.start()
    browser = None
    context = None
    has_error = False
    try:
        last_conn_err = None
        for attempt in range(1, 4):
            try:
                conn_target = f"http://127.0.0.1:{remote_port}" if remote_port else endpoint_url
                browser = await playwright.chromium.connect_over_cdp(conn_target, timeout=30000)
                break
            except Exception as conn_exc:
                last_conn_err = conn_exc
                if attempt < 3:
                    logger.warning(
                        "Kết nối CDP lần %d tới Profile %s gặp lỗi (%s). Thử kết nối lại...",
                        attempt,
                        clean_id,
                        conn_exc,
                    )
                    await asyncio.sleep(1.5)
                else:
                    raise last_conn_err

        contexts = browser.contexts
        context = contexts[0] if contexts else await browser.new_context()
        try:
            yield context, browser
        except Exception:
            has_error = True
            raise
    except Exception:
        has_error = True
        raise
    finally:
        try:
            await playwright.stop()
        except Exception:
            pass

        should_preserve = has_error or (context is not None and getattr(context, "_preserve_session", None) is True)
        is_busy = False
        busy_reason = ""
        if not should_preserve and auto_stop is not False and not was_already_running:
            try:
                from nexus_engine.services.channel_scanner_service import is_profile_busy_or_queued
                is_busy, busy_reason = is_profile_busy_or_queued(clean_id)
            except Exception as check_err:
                logger.debug("Không thể kiểm tra trạng thái bận của profile %s: %s", clean_id, check_err)

        if auto_stop is not False and not was_already_running and not should_preserve and not is_busy:
            logger.info("Tác vụ thành công & Profile GPM %s được mở mới (không có job chờ) -> Tự động đóng profile", clean_id)
            await asyncio.to_thread(stop_gpm_profile, clean_id, api_url=api_url)
            _active_gpm_profiles.pop(clean_id, None)
        else:
            if should_preserve:
                logger.warning(
                    "Tác vụ gặp lỗi hoặc yêu cầu giữ phiên -> GIỮ NGUYÊN Profile GPM %s để người dùng đối soát",
                    clean_id,
                )
            elif is_busy:
                logger.info(
                    "GIỮ NGUYÊN Profile GPM %s vì: %s",
                    clean_id,
                    busy_reason,
                )
            else:
                logger.info(
                    "Profile GPM %s đã mở sẵn từ trước -> Giữ nguyên profile",
                    clean_id,
                )


TIMEZONE_LANGUAGE_CONFIG: dict[str, dict[str, str]] = {
    # Vietnam
    "Asia/Ho_Chi_Minh": {"primary_lang": "vi-VN", "accept_languages": "vi-VN,vi,en-US,en", "lang_code": "vi"},
    # North America
    "America/New_York": {"primary_lang": "en-US", "accept_languages": "en-US,en", "lang_code": "en"},
    "America/Chicago": {"primary_lang": "en-US", "accept_languages": "en-US,en", "lang_code": "en"},
    "America/Denver": {"primary_lang": "en-US", "accept_languages": "en-US,en", "lang_code": "en"},
    "America/Los_Angeles": {"primary_lang": "en-US", "accept_languages": "en-US,en", "lang_code": "en"},
    "America/Anchorage": {"primary_lang": "en-US", "accept_languages": "en-US,en", "lang_code": "en"},
    "Pacific/Honolulu": {"primary_lang": "en-US", "accept_languages": "en-US,en", "lang_code": "en"},
    "America/Toronto": {"primary_lang": "en-CA", "accept_languages": "en-CA,en,fr-CA,fr", "lang_code": "en"},
    "America/Vancouver": {"primary_lang": "en-CA", "accept_languages": "en-CA,en", "lang_code": "en"},
    "America/Mexico_City": {"primary_lang": "es-MX", "accept_languages": "es-MX,es,en-US,en", "lang_code": "es"},
    # Europe
    "Europe/London": {"primary_lang": "en-GB", "accept_languages": "en-GB,en,en-US", "lang_code": "en"},
    "Europe/Madrid": {"primary_lang": "es-ES", "accept_languages": "es-ES,es,en-US,en", "lang_code": "es"},
    "Europe/Berlin": {"primary_lang": "de-DE", "accept_languages": "de-DE,de,en-US,en", "lang_code": "de"},
    "Europe/Paris": {"primary_lang": "fr-FR", "accept_languages": "fr-FR,fr,en-US,en", "lang_code": "fr"},
    "Europe/Rome": {"primary_lang": "it-IT", "accept_languages": "it-IT,it,en-US,en", "lang_code": "it"},
    "Europe/Amsterdam": {"primary_lang": "nl-NL", "accept_languages": "nl-NL,nl,en-US,en", "lang_code": "nl"},
    "Europe/Warsaw": {"primary_lang": "pl-PL", "accept_languages": "pl-PL,pl,en-US,en", "lang_code": "pl"},
    "Europe/Stockholm": {"primary_lang": "sv-SE", "accept_languages": "sv-SE,sv,en-US,en", "lang_code": "sv"},
    "Europe/Zurich": {"primary_lang": "de-CH", "accept_languages": "de-CH,de,fr-CH,fr,en-US,en", "lang_code": "de"},
    "Europe/Moscow": {"primary_lang": "ru-RU", "accept_languages": "ru-RU,ru,en-US,en", "lang_code": "ru"},
    # Asia - Pacific
    "Asia/Tokyo": {"primary_lang": "ja-JP", "accept_languages": "ja-JP,ja,en-US,en", "lang_code": "ja"},
    "Asia/Seoul": {"primary_lang": "ko-KR", "accept_languages": "ko-KR,ko,en-US,en", "lang_code": "ko"},
    "Asia/Taipei": {"primary_lang": "zh-TW", "accept_languages": "zh-TW,zh,en-US,en", "lang_code": "zh"},
    "Asia/Singapore": {"primary_lang": "en-SG", "accept_languages": "en-SG,en,zh-SG,zh", "lang_code": "en"},
    "Asia/Bangkok": {"primary_lang": "th-TH", "accept_languages": "th-TH,th,en-US,en", "lang_code": "th"},
    "Asia/Jakarta": {"primary_lang": "id-ID", "accept_languages": "id-ID,id,en-US,en", "lang_code": "id"},
    "Asia/Manila": {"primary_lang": "en-PH", "accept_languages": "en-PH,en,tl-PH,tl", "lang_code": "en"},
    "Asia/Kolkata": {"primary_lang": "en-IN", "accept_languages": "en-IN,en,hi-IN,hi", "lang_code": "en"},
    "Australia/Sydney": {"primary_lang": "en-AU", "accept_languages": "en-AU,en,en-US", "lang_code": "en"},
    "Australia/Perth": {"primary_lang": "en-AU", "accept_languages": "en-AU,en,en-US", "lang_code": "en"},
    "Pacific/Auckland": {"primary_lang": "en-NZ", "accept_languages": "en-NZ,en,en-US", "lang_code": "en"},
    # Latin America & Middle East
    "America/Sao_Paulo": {"primary_lang": "pt-BR", "accept_languages": "pt-BR,pt,en-US,en", "lang_code": "pt"},
    "America/Argentina/Buenos_Aires": {"primary_lang": "es-AR", "accept_languages": "es-AR,es,en-US,en", "lang_code": "es"},
    "Asia/Dubai": {"primary_lang": "ar-AE", "accept_languages": "ar-AE,ar,en-US,en", "lang_code": "ar"},
    "Asia/Riyadh": {"primary_lang": "ar-SA", "accept_languages": "ar-SA,ar,en-US,en", "lang_code": "ar"},
    "Africa/Johannesburg": {"primary_lang": "en-ZA", "accept_languages": "en-ZA,en", "lang_code": "en"},
}


def resolve_market_language_config(timezone_name: str | None) -> dict[str, str]:
    """Resolve primary UI language, HTTP Accept-Language, and ISO lang code for a timezone."""
    tz = str(timezone_name or "").strip()
    if tz in TIMEZONE_LANGUAGE_CONFIG:
        return TIMEZONE_LANGUAGE_CONFIG[tz]
    if tz.startswith("Europe/"):
        return {"primary_lang": "en-GB", "accept_languages": "en-GB,en,en-US", "lang_code": "en"}
    if tz.startswith("America/"):
        return {"primary_lang": "en-US", "accept_languages": "en-US,en", "lang_code": "en"}
    if tz.startswith("Asia/"):
        if "Ho_Chi_Minh" in tz:
            return {"primary_lang": "vi-VN", "accept_languages": "vi-VN,vi,en-US,en", "lang_code": "vi"}
        return {"primary_lang": "en-US", "accept_languages": "en-US,en", "lang_code": "en"}
    return {"primary_lang": "en-US", "accept_languages": "en-US,en", "lang_code": "en"}


def patch_gpm_profile_language(
    profile_id: str,
    timezone_name: str,
    *,
    api_url: str | None = None,
    custom_profile_dir: Path | str | None = None,
) -> bool:
    """Permanently patch Chromium preferences for the given GPM profile to match market language.

    Safely creates Preferences.bak before writing atomically.
    """
    clean_id = str(profile_id or "").strip()
    if not clean_id or clean_id.startswith("local_"):
        return False
    lang_config = resolve_market_language_config(timezone_name)
    accept_languages = lang_config["accept_languages"]

    # 1. Resolve profile directory on disk
    profile_dir: Path | None = None
    if custom_profile_dir:
        profile_dir = Path(custom_profile_dir)
    else:
        try:
            detail = get_gpm_profile_detail(clean_id, api_url=api_url)
            profile_path_name = str(detail.get("profile_path") or "").strip()
            if profile_path_name:
                candidates = [
                    Path("D:/GPM/Profiles") / profile_path_name,
                    Path.home() / "AppData/Roaming/gpm/Profiles" / profile_path_name,
                    Path("C:/GPM/Profiles") / profile_path_name,
                ]
                for cand in candidates:
                    if cand.is_dir():
                        profile_dir = cand
                        break
        except Exception as exc:
            logger.debug("Không thể lấy profile detail qua API để patch language: %s", exc)

    if not profile_dir or not profile_dir.is_dir():
        logger.debug("Không tìm thấy thư mục profile GPM trên đĩa cho ID %s", clean_id)
        return False
    prefs_path = profile_dir / "Default" / "Preferences"
    if not prefs_path.is_file():
        prefs_path = profile_dir / "Preferences"
    if not prefs_path.is_file():
        logger.debug("Không tìm thấy file Preferences trong profile GPM %s", clean_id)
        return False

    # 2. Read existing preferences
    try:
        raw_text = prefs_path.read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            return False
    except Exception as exc:
        logger.warning("Lỗi đọc file Preferences profile GPM %s: %s", clean_id, exc)
        return False

    # 3. Create .bak backup safely
    bak_path = prefs_path.with_suffix(".bak")
    try:
        bak_path.write_text(raw_text, encoding="utf-8")
    except Exception:
        pass

    # 4. Modify intl settings
    intl = data.setdefault("intl", {})
    if not isinstance(intl, dict):
        intl = {}
        data["intl"] = intl

    intl["selected_languages"] = accept_languages
    intl["accept_languages"] = accept_languages

    # 5. Write back atomically
    temp_path = prefs_path.with_suffix(".tmp")
    try:
        temp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_path.replace(prefs_path)
        logger.info(
            "Đã cập nhật vĩnh viễn ngôn ngữ profile GPM %s thành '%s' (Preferences patched)",
            clean_id,
            accept_languages,
        )
        return True
    except Exception as exc:
        logger.error("Lỗi ghi file Preferences profile GPM %s: %s", clean_id, exc)
        if temp_path.is_file():
            try:
                temp_path.unlink()
            except Exception:
                pass
        return False

