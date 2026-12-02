"""Human-like browser interaction primitives for Playwright (async and sync).

Provides bounded, natural mouse trajectories (cubic Bezier with minimum-jerk
easing and off-center hitbox sampling), inertial wheel scrolling, log-normal
keystroke cadence with optional typo-and-correct simulation, and active dwell
helpers that avoid infinite loops and respect cancellation callbacks.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import math
import random
import threading
import time
from typing import Any, Callable
import weakref

logger = logging.getLogger(__name__)

MAX_BEZIER_STEPS = 36
MAX_WHEEL_STEPS = 20
MAX_SCROLL_INTO_VIEW_ATTEMPTS = 12
MAX_DWELL_ITERATIONS = 160
DEFAULT_VIEWPORT_WIDTH = 1366.0
DEFAULT_VIEWPORT_HEIGHT = 768.0

NATURAL_VIEWPORT_POOL: tuple[tuple[int, int], ...] = (
    (1366, 768),
    (1440, 900),
    (1536, 864),
    (1600, 900),
    (1920, 1080),
)

QWERTY_NEIGHBORS: dict[str, str] = {
    "a": "qwsz",
    "b": "vghn",
    "c": "xdfv",
    "d": "serfcx",
    "e": "wsdr",
    "f": "drtgvc",
    "g": "ftyhbv",
    "h": "gyujnb",
    "i": "ujko",
    "j": "huikmn",
    "k": "jiolm",
    "l": "kop",
    "m": "njk",
    "n": "bhjm",
    "o": "iklp",
    "p": "ol",
    "q": "wa",
    "r": "edft",
    "s": "awedxz",
    "t": "rfgy",
    "u": "yhji",
    "v": "cfgb",
    "w": "qase",
    "x": "zsdc",
    "y": "tghu",
    "z": "asx",
}

_cursor_lock = threading.Lock()
_cursor_positions: weakref.WeakKeyDictionary[Any, tuple[float, float]] = (
    weakref.WeakKeyDictionary()
)


def sample_human_delay(min_seconds: float, max_seconds: float) -> float:
    """Return a bounded right-skewed human reaction delay in seconds."""
    low = max(0.0, float(min_seconds))
    high = max(low, float(max_seconds))
    if high <= 0.0 or math.isclose(low, high):
        return low
    ratio = random.betavariate(2.0, 3.2)
    return round(low + (high - low) * ratio, 4)


def sample_keystroke_delay_ms(
    char: str,
    prev_char: str = "",
    *,
    min_ms: int = 38,
    max_ms: int = 125,
) -> int:
    """Return a natural inter-keystroke delay in ms based on character context."""
    low = max(5, int(min_ms))
    high = max(low, int(max_ms))
    base = low + (high - low) * random.betavariate(1.8, 3.2)

    if char in {" ", "\n", ".", ",", "!", "?", ";", ":"}:
        base *= random.uniform(1.25, 1.60)
    elif prev_char in {" ", "\n", ".", ",", "!", "?"}:
        base *= random.uniform(1.10, 1.35)
    elif char.isupper() or (not char.isalnum()):
        base *= random.uniform(1.10, 1.35)
    elif char.isascii() and char.islower() and prev_char.isascii() and prev_char.islower():
        base *= random.uniform(0.75, 0.98)

    upper_cap = max(high, int(high * 1.65))
    lower_cap = max(5, int(low * 0.65))
    return int(round(max(lower_cap, min(upper_cap, base))))


def is_valid_bounding_box(box: Any) -> bool:
    """Return True only when a Playwright bounding_box dict has positive size."""
    if not isinstance(box, dict):
        return False
    try:
        width = float(box.get("width", 0.0))
        height = float(box.get("height", 0.0))
        x = float(box.get("x", 0.0))
        y = float(box.get("y", 0.0))
    except (TypeError, ValueError):
        return False
    return (
        math.isfinite(width)
        and math.isfinite(height)
        and math.isfinite(x)
        and math.isfinite(y)
        and width > 0.0
        and height > 0.0
    )


def compute_local_click_offset(box: dict[str, Any]) -> tuple[float, float]:
    """Sample a human-like off-center click point inside an element's local hitbox."""
    width = max(1.0, float(box["width"]))
    height = max(1.0, float(box["height"]))
    if width <= 4.0:
        local_x = width * 0.5
    else:
        raw_x = random.gauss(0.5, 0.14)
        # Avoid dead-center repetition while staying comfortably inside bounds
        if abs(raw_x - 0.5) < 0.03 and width > 14.0:
            raw_x += random.choice((-0.07, 0.07))
        ratio_x = max(0.22, min(0.78, raw_x))
        local_x = max(1.0, min(width - 1.0, width * ratio_x))

    if height <= 4.0:
        local_y = height * 0.5
    else:
        raw_y = random.gauss(0.5, 0.14)
        if abs(raw_y - 0.5) < 0.03 and height > 14.0:
            raw_y += random.choice((-0.07, 0.07))
        ratio_y = max(0.22, min(0.78, raw_y))
        local_y = max(1.0, min(height - 1.0, height * ratio_y))

    return round(local_x, 2), round(local_y, 2)


def compute_click_point(box: dict[str, Any]) -> tuple[float, float]:
    """Return global (x, y) coordinates inside a bounding box."""
    lx, ly = compute_local_click_offset(box)
    return round(float(box["x"]) + lx, 2), round(float(box["y"]) + ly, 2)


def generate_bezier_mouse_path(
    start_x: float,
    start_y: float,
    end_x: float,
    end_y: float,
    *,
    viewport_width: float = DEFAULT_VIEWPORT_WIDTH,
    viewport_height: float = DEFAULT_VIEWPORT_HEIGHT,
) -> list[tuple[float, float, float]]:
    """Build a bounded cubic Bezier mouse path with minimum-jerk speed profile."""
    max_w = max(20.0, float(viewport_width))
    max_h = max(20.0, float(viewport_height))
    sx = max(2.0, min(max_w - 2.0, float(start_x)))
    sy = max(2.0, min(max_h - 2.0, float(start_y)))
    ex = max(2.0, min(max_w - 2.0, float(end_x)))
    ey = max(2.0, min(max_h - 2.0, float(end_y)))

    dx = ex - sx
    dy = ey - sy
    dist = math.hypot(dx, dy)
    if dist < 4.0:
        return [(round(ex, 2), round(ey, 2), sample_human_delay(0.01, 0.025))]

    ux = dx / dist
    uy = dy / dist
    px = -uy
    py = ux

    arc_scale = min(115.0, dist * random.uniform(0.08, 0.24))
    sign_1 = random.choice((-1.0, 1.0))
    sign_2 = sign_1 if random.random() < 0.72 else -sign_1

    t1 = random.uniform(0.22, 0.42)
    t2 = random.uniform(0.58, 0.82)
    c1x = sx + dx * t1 + px * arc_scale * sign_1 * random.uniform(0.5, 1.0)
    c1y = sy + dy * t1 + py * arc_scale * sign_1 * random.uniform(0.5, 1.0)
    c2x = sx + dx * t2 + px * arc_scale * sign_2 * random.uniform(0.35, 0.85)
    c2y = sy + dy * t2 + py * arc_scale * sign_2 * random.uniform(0.35, 0.85)

    steps = max(6, min(MAX_BEZIER_STEPS, int(dist / random.uniform(18.0, 32.0))))
    points: list[tuple[float, float, float]] = []

    for idx in range(1, steps + 1):
        s = idx / steps
        # Minimum-jerk polynomial easing u(s) = 10s^3 - 15s^4 + 6s^5
        t = (10.0 * (s ** 3)) - (15.0 * (s ** 4)) + (6.0 * (s ** 5))
        mt = 1.0 - t
        bx = (mt ** 3) * sx + 3.0 * (mt ** 2) * t * c1x + 3.0 * mt * (t ** 2) * c2x + (t ** 3) * ex
        by = (mt ** 3) * sy + 3.0 * (mt ** 2) * t * c1y + 3.0 * mt * (t ** 2) * c2y + (t ** 3) * ey

        if idx < steps:
            tremor = min(1.8, dist * 0.008)
            bx += random.uniform(-tremor, tremor)
            by += random.uniform(-tremor, tremor)

        bx = max(2.0, min(max_w - 2.0, bx))
        by = max(2.0, min(max_h - 2.0, by))
        # Slower at start/end, faster mid-flight
        edge_factor = 1.0 + 0.65 * abs(s - 0.5)
        step_pause = random.uniform(0.006, 0.016) * edge_factor
        points.append((round(bx, 2), round(by, 2), round(step_pause, 4)))

    # Occasional subtle overshoot on long trajectories
    if dist > 300.0 and random.random() < 0.22 and len(points) < MAX_BEZIER_STEPS + 2:
        over = random.uniform(4.0, 11.0)
        ox = max(2.0, min(max_w - 2.0, ex + ux * over + px * random.uniform(-3.0, 3.0)))
        oy = max(2.0, min(max_h - 2.0, ey + uy * over + py * random.uniform(-3.0, 3.0)))
        points[-1] = (round(ox, 2), round(oy, 2), round(random.uniform(0.025, 0.055), 4))
        points.append((round(ex, 2), round(ey, 2), round(random.uniform(0.020, 0.045), 4)))

    return points


def generate_wheel_deltas(total_delta_y: float) -> list[tuple[float, float]]:
    """Decompose a scroll distance into inertial mouse-wheel ticks."""
    target = float(total_delta_y)
    if abs(target) < 1.0:
        return []
    sign = 1.0 if target > 0 else -1.0
    magnitude = abs(target)
    if magnitude <= 45.0:
        return [(round(target, 1), round(random.uniform(0.02, 0.045), 4))]

    tick_count = max(4, min(MAX_WHEEL_STEPS, int(round(magnitude / random.uniform(42.0, 72.0)))))
    weights = [math.sin(math.pi * (idx + 0.5) / tick_count) * random.uniform(0.8, 1.25) for idx in range(tick_count)]
    weight_sum = sum(weights) or 1.0
    ticks: list[tuple[float, float]] = []
    accumulated = 0.0
    for idx, weight in enumerate(weights):
        if idx == tick_count - 1:
            step_mag = max(5.0, magnitude - accumulated)
        else:
            step_mag = max(5.0, (magnitude * weight) / weight_sum)
            accumulated += step_mag
        delay = random.uniform(0.015, 0.048) * (1.25 if idx in {0, tick_count - 1} else 0.9)
        ticks.append((round(sign * step_mag, 1), round(delay, 4)))
    return ticks


def pick_natural_window_bounds(
    seed_key: str = "",
    *,
    screen_width: int = 1920,
    screen_height: int = 1080,
) -> dict[str, int]:
    """Select realistic, on-screen desktop browser bounds (never off-screen -32000)."""
    sw = max(1024, int(screen_width or 1920))
    sh = max(720, int(screen_height or 1080))
    candidates = [
        (w, h)
        for (w, h) in NATURAL_VIEWPORT_POOL
        if w <= sw - 40 and h <= sh - 60
    ]
    if not candidates:
        candidates = [(min(1280, sw - 40), min(760, sh - 60))]

    if seed_key:
        digest = hashlib.sha256(seed_key.encode("utf-8", errors="ignore")).digest()
        width, height = candidates[digest[0] % len(candidates)]
        jitter_x = (digest[1] % 51) - 25
        jitter_y = (digest[2] % 35) - 17
    else:
        width, height = random.choice(candidates)
        jitter_x = random.randint(-24, 24)
        jitter_y = random.randint(-16, 16)

    max_left = max(0, sw - width)
    max_top = max(0, sh - height - 40)
    left = max(0, min(max_left, ((sw - width) // 2) + jitter_x))
    top = max(0, min(max_top, ((sh - height) // 2) + jitter_y))
    return {"left": left, "top": top, "width": width, "height": height}


def _get_cursor(
    page: Any,
    viewport_width: float = DEFAULT_VIEWPORT_WIDTH,
    viewport_height: float = DEFAULT_VIEWPORT_HEIGHT,
) -> tuple[float, float]:
    with _cursor_lock:
        try:
            pos = _cursor_positions.get(page)
            if pos is not None:
                return pos
        except TypeError:
            pass
        init_x = round(viewport_width * random.uniform(0.28, 0.68), 2)
        init_y = round(viewport_height * random.uniform(0.20, 0.52), 2)
        try:
            _cursor_positions[page] = (init_x, init_y)
        except TypeError:
            pass
        return init_x, init_y


def _set_cursor(page: Any, x: float, y: float) -> None:
    with _cursor_lock:
        try:
            _cursor_positions[page] = (float(x), float(y))
        except TypeError:
            pass


def _is_mock_object(obj: Any) -> bool:
    if obj is None:
        return True
    module_name = getattr(type(obj), "__module__", "")
    return module_name.startswith("unittest.mock")


def _viewport_from_page_sync(page: Any) -> tuple[float, float]:
    try:
        vp = getattr(page, "viewport_size", None)
        if isinstance(vp, dict) and vp.get("width") and vp.get("height"):
            return float(vp["width"]), float(vp["height"])
        if not _is_mock_object(page):
            dims = page.evaluate("() => ({w: window.innerWidth || 1366, h: window.innerHeight || 768})")
            if isinstance(dims, dict) and dims.get("w") and dims.get("h"):
                return float(dims["w"]), float(dims["h"])
    except Exception:
        pass
    return DEFAULT_VIEWPORT_WIDTH, DEFAULT_VIEWPORT_HEIGHT


async def _viewport_from_page_async(page: Any) -> tuple[float, float]:
    try:
        vp = getattr(page, "viewport_size", None)
        if isinstance(vp, dict) and vp.get("width") and vp.get("height"):
            return float(vp["width"]), float(vp["height"])
        if not _is_mock_object(page):
            dims = await _maybe_await(
                page.evaluate("() => ({w: window.innerWidth || 1366, h: window.innerHeight || 768})")
            )
            if isinstance(dims, dict) and dims.get("w") and dims.get("h"):
                return float(dims["w"]), float(dims["h"])
    except Exception:
        pass
    return DEFAULT_VIEWPORT_WIDTH, DEFAULT_VIEWPORT_HEIGHT


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _is_page_closed_async(page: Any) -> bool:
    if page is None:
        return True
    try:
        check = getattr(page, "is_closed", None)
        if callable(check):
            result = await _maybe_await(check())
            if _is_mock_object(result):
                return False
            return bool(result)
    except Exception:
        return True
    return False


def _is_page_closed_sync(page: Any) -> bool:
    if page is None:
        return True
    try:
        check = getattr(page, "is_closed", None)
        if callable(check):
            result = check()
            if _is_mock_object(result):
                return False
            return bool(result)
    except Exception:
        return True
    return False


# ---------------------------------------------------------------------------
# Async Human Primitives
# ---------------------------------------------------------------------------


async def async_human_pause(
    min_seconds: float,
    max_seconds: float,
    *,
    cancel_check: Callable[[], Any] | None = None,
) -> float:
    """Sleep for a right-skewed human delay with optional cancellation polling."""
    delay = sample_human_delay(min_seconds, max_seconds)
    if delay <= 0.0:
        return 0.0
    if cancel_check is None or delay <= 0.6:
        await asyncio.sleep(delay)
        return delay

    start = time.monotonic()
    deadline = start + delay
    max_iterations = int(delay / 0.25) + 15
    for _ in range(max_iterations):
        cancel_check()
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        await asyncio.sleep(min(0.5, remaining))
    return round(time.monotonic() - start, 3)


async def async_move_mouse(page: Any, target_x: float, target_y: float) -> bool:
    """Glide the cursor along a Bezier trajectory to (target_x, target_y)."""
    if page is None or await _is_page_closed_async(page):
        return False
    mouse = getattr(page, "mouse", None)
    move_fn = getattr(mouse, "move", None)
    if not callable(move_fn):
        return False

    vw, vh = await _viewport_from_page_async(page)
    sx, sy = _get_cursor(page, vw, vh)
    path = generate_bezier_mouse_path(sx, sy, target_x, target_y, viewport_width=vw, viewport_height=vh)
    if not path:
        return False

    try:
        for px, py, pause_s in path:
            await _maybe_await(move_fn(px, py))
            _set_cursor(page, px, py)
            if pause_s > 0.0:
                await asyncio.sleep(pause_s)
        return True
    except Exception as exc:
        logger.debug("async_move_mouse fallback: %s", exc)
        return False


async def async_human_scroll(
    page: Any,
    delta_y: float,
    *,
    cancel_check: Callable[[], Any] | None = None,
) -> float:
    """Scroll vertically using inertial wheel ticks instead of a single jump."""
    if page is None or await _is_page_closed_async(page):
        return 0.0
    mouse = getattr(page, "mouse", None)
    wheel_fn = getattr(mouse, "wheel", None)
    if not callable(wheel_fn):
        return 0.0

    ticks = generate_wheel_deltas(delta_y)
    scrolled = 0.0
    for step_dy, pause_s in ticks:
        if cancel_check:
            cancel_check()
        await _maybe_await(wheel_fn(0, step_dy))
        scrolled += step_dy
        if pause_s > 0.0:
            await asyncio.sleep(pause_s)
    return round(scrolled, 1)


async def async_scroll_element_into_view(
    page: Any,
    target: Any,
    *,
    timeout_seconds: float = 4.0,
) -> dict[str, Any] | None:
    """Gradually bring target into the comfortable middle of the viewport."""
    if target is None:
        return None
    bbox_fn = getattr(target, "bounding_box", None)
    if not callable(bbox_fn):
        return None

    try:
        box = await _maybe_await(bbox_fn())
    except Exception:
        box = None

    if not is_valid_bounding_box(box):
        try:
            scroll_fn = getattr(target, "scroll_into_view_if_needed", None)
            if callable(scroll_fn):
                await _maybe_await(scroll_fn())
                box = await _maybe_await(bbox_fn())
        except Exception:
            pass
        return box if is_valid_bounding_box(box) else None

    vw, vh = await _viewport_from_page_async(page)
    deadline = time.monotonic() + max(0.5, float(timeout_seconds))
    top_margin = vh * 0.14
    bottom_margin = vh * 0.84

    for _ in range(MAX_SCROLL_INTO_VIEW_ATTEMPTS):
        if time.monotonic() >= deadline or await _is_page_closed_async(page):
            break
        center_y = float(box["y"]) + (float(box["height"]) * 0.5)
        if top_margin <= center_y <= bottom_margin and 0.0 <= float(box["x"]) < vw:
            return box

        desired_y = vh * random.uniform(0.32, 0.58)
        diff = center_y - desired_y
        step = max(-vh * 0.75, min(vh * 0.75, diff))
        await async_human_scroll(page, step)
        await asyncio.sleep(sample_human_delay(0.08, 0.22))

        try:
            new_box = await _maybe_await(bbox_fn())
        except Exception:
            break
        if not is_valid_bounding_box(new_box):
            break
        # If page did not scroll (e.g., element inside an inner overflow container),
        # fall back to Playwright's native container-aware scroll.
        if abs(float(new_box["y"]) - float(box["y"])) < 2.0:
            try:
                scroll_fn = getattr(target, "scroll_into_view_if_needed", None)
                if callable(scroll_fn):
                    await _maybe_await(scroll_fn())
                    new_box = await _maybe_await(bbox_fn())
            except Exception:
                pass
            return new_box if is_valid_bounding_box(new_box) else box
        box = new_box

    return box if is_valid_bounding_box(box) else None


async def async_human_click(
    page: Any,
    target: Any,
    *,
    timeout_ms: int = 5000,
    force: bool = False,
    allow_js_fallback: bool = False,
    hover_range: tuple[float, float] = (0.06, 0.20),
) -> bool:
    """Move cursor naturally to an off-center point on target and click with press dwell."""
    if target is None:
        return False

    box = await async_scroll_element_into_view(
        page,
        target,
        timeout_seconds=min(3.5, max(0.8, timeout_ms / 1000.0)),
    )

    if is_valid_bounding_box(box):
        local_x, local_y = compute_local_click_offset(box)
        global_x = float(box["x"]) + local_x
        global_y = float(box["y"]) + local_y
        await async_move_mouse(page, global_x, global_y)
        await async_human_pause(hover_range[0], hover_range[1])

        click_fn = getattr(target, "click", None)
        if callable(click_fn):
            press_delay = random.randint(45, 130)
            try:
                await _maybe_await(
                    click_fn(
                        position={"x": local_x, "y": local_y},
                        delay=press_delay,
                        timeout=timeout_ms,
                    )
                )
                _set_cursor(page, global_x, global_y)
                return True
            except Exception:
                if force:
                    try:
                        await _maybe_await(
                            click_fn(
                                position={"x": local_x, "y": local_y},
                                delay=press_delay,
                                force=True,
                                timeout=min(1500, timeout_ms),
                            )
                        )
                        _set_cursor(page, global_x, global_y)
                        return True
                    except Exception:
                        pass
                if allow_js_fallback:
                    eval_fn = getattr(target, "evaluate", None)
                    if callable(eval_fn):
                        try:
                            await _maybe_await(eval_fn("el => { el.click(); return true; }"))
                            return True
                        except Exception:
                            pass
                raise

    # Mock or headless fallback when bounding_box is unavailable
    scroll_fn = getattr(target, "scroll_into_view_if_needed", None)
    if callable(scroll_fn):
        try:
            await _maybe_await(scroll_fn())
        except Exception:
            pass

    click_fn = getattr(target, "click", None)
    if callable(click_fn):
        try:
            await _maybe_await(click_fn())
            return True
        except Exception:
            if force:
                try:
                    await _maybe_await(click_fn(force=True, timeout=min(1500, timeout_ms)))
                    return True
                except Exception:
                    pass
            if allow_js_fallback:
                eval_fn = getattr(target, "evaluate", None)
                if callable(eval_fn):
                    try:
                        await _maybe_await(eval_fn("el => { el.click(); return true; }"))
                        return True
                    except Exception:
                        pass
            raise
    return False


async def async_human_type(
    page: Any,
    target: Any,
    text: str,
    *,
    min_delay_ms: int = 42,
    max_delay_ms: int = 122,
    hesitation_probability: float = 0.08,
    typo_probability: float = 0.0,
    clear_existing: bool = False,
    click_first: bool = True,
    review_pause_range: tuple[float, float] = (0.0, 0.0),
    cancel_check: Callable[[], Any] | None = None,
) -> None:
    """Type text character-by-character with natural cadence and bounded iterations."""
    content = str(text or "")
    if not content or target is None:
        return

    if click_first:
        try:
            await async_human_click(page, target)
        except Exception:
            pass
        await async_human_pause(0.20, 0.52)

    if clear_existing and page is not None:
        kbd = getattr(page, "keyboard", None)
        if kbd is not None:
            try:
                await _maybe_await(kbd.press("Control+A"))
                await async_human_pause(0.06, 0.16)
                await _maybe_await(kbd.press("Backspace"))
                await async_human_pause(0.08, 0.22)
            except Exception:
                pass

    type_fn = getattr(target, "type", None)
    kbd = getattr(page, "keyboard", None) if page is not None else None
    kbd_type_fn = getattr(kbd, "type", None) if kbd is not None else None
    kbd_press_fn = getattr(kbd, "press", None) if kbd is not None else None

    max_keystrokes = len(content) + 40
    keystroke_count = 0
    prev_char = ""
    typos_left = max(0, min(3, len(content) // 18)) if typo_probability > 0.0 else 0

    for idx, char in enumerate(content):
        if cancel_check:
            cancel_check()
        keystroke_count += 1
        if keystroke_count > max_keystrokes:
            break

        # Optional human typo + Backspace on mid-word ASCII letters
        if (
            typos_left > 0
            and idx > 1
            and idx < len(content) - 1
            and char.isascii()
            and char.isalpha()
            and char.lower() in QWERTY_NEIGHBORS
            and random.random() < typo_probability
        ):
            neighbors = QWERTY_NEIGHBORS[char.lower()]
            wrong = random.choice(neighbors)
            if char.isupper():
                wrong = wrong.upper()
            wrong_delay = sample_keystroke_delay_ms(wrong, prev_char, min_ms=min_delay_ms, max_ms=max_delay_ms)
            if callable(type_fn):
                await _maybe_await(type_fn(wrong, delay=wrong_delay))
            elif callable(kbd_type_fn):
                await _maybe_await(kbd_type_fn(wrong, delay=wrong_delay))
            await async_human_pause(0.09, 0.24)
            if callable(kbd_press_fn):
                await _maybe_await(kbd_press_fn("Backspace"))
            elif callable(getattr(target, "press", None)):
                await _maybe_await(target.press("Backspace"))
            await async_human_pause(0.07, 0.19)
            typos_left -= 1

        delay = sample_keystroke_delay_ms(char, prev_char, min_ms=min_delay_ms, max_ms=max_delay_ms)
        if callable(type_fn):
            await _maybe_await(type_fn(char, delay=delay))
        elif callable(kbd_type_fn):
            await _maybe_await(kbd_type_fn(char, delay=delay))

        if hesitation_probability > 0.0 and random.random() < hesitation_probability:
            await async_human_pause(0.18, 0.58)
        prev_char = char

    pause_min, pause_max = review_pause_range
    if pause_max > 0.0:
        await async_human_pause(max(0.05, pause_min), max(pause_min, pause_max))


async def async_human_input_text(
    page: Any,
    target: Any,
    text: str,
    *,
    mode: str = "auto",
    clear_existing: bool = True,
    click_first: bool = True,
    typo_probability: float = 0.0,
    cancel_check: Callable[[], Any] | None = None,
) -> bool:
    """Populate text naturally: keystroke-by-keystroke for short text, chunked paste for long text."""
    value = str(text or "")
    if target is None:
        return False

    resolved_mode = mode
    if resolved_mode == "auto":
        resolved_mode = "type" if (len(value) <= 130 and "\n" not in value) else "hybrid_paste"

    if click_first:
        try:
            await async_human_click(page, target)
        except Exception:
            pass
        await async_human_pause(0.18, 0.42)

    kbd = getattr(page, "keyboard", None) if page is not None else None
    if clear_existing and kbd is not None:
        try:
            await _maybe_await(kbd.press("Control+A"))
            await async_human_pause(0.05, 0.14)
            await _maybe_await(kbd.press("Backspace"))
            await async_human_pause(0.08, 0.20)
        except Exception:
            pass

    if not value:
        return True

    if resolved_mode == "type":
        await async_human_type(
            page,
            target,
            value,
            clear_existing=False,
            click_first=False,
            typo_probability=typo_probability,
            cancel_check=cancel_check,
        )
        return True

    # Hybrid paste: realistic clipboard/chunk insertion with natural pauses between paragraphs
    chunks = value.splitlines(keepends=True)
    if len(chunks) > 25:
        # Group lines so long prompts do not take dozens of pauses
        grouped: list[str] = []
        buf: list[str] = []
        for line in chunks:
            buf.append(line)
            if sum(len(item) for item in buf) >= 400:
                grouped.append("".join(buf))
                buf.clear()
        if buf:
            grouped.append("".join(buf))
        chunks = grouped

    insert_fn = getattr(kbd, "insert_text", None) if kbd is not None else None
    if callable(insert_fn):
        try:
            for chunk in chunks:
                if cancel_check:
                    cancel_check()
                await _maybe_await(insert_fn(chunk))
                if len(chunks) > 1:
                    await async_human_pause(0.08, 0.24)
            await async_human_pause(0.20, 0.55)
            return True
        except Exception:
            pass

    fill_fn = getattr(target, "fill", None)
    if callable(fill_fn):
        try:
            await _maybe_await(fill_fn(value))
            await async_human_pause(0.20, 0.50)
            return True
        except Exception:
            pass
    return False


async def async_active_dwell(
    page: Any,
    min_seconds: float,
    max_seconds: float,
    *,
    cancel_check: Callable[[], Any] | None = None,
    progress_callback: Callable[[float], None] | None = None,
    allow_scroll: bool = True,
) -> float:
    """Wait naturally for a bounded dwell duration with subtle cursor/scroll activity."""
    if await _is_page_closed_async(page):
        return 0.0

    target_dwell = sample_human_delay(max(0.1, min_seconds), max(min_seconds, max_seconds))
    start = time.monotonic()
    deadline = start + target_dwell + 5.0
    max_iterations = min(MAX_DWELL_ITERATIONS, max(4, int(target_dwell / 1.2) + 20))
    vw, vh = await _viewport_from_page_async(page)

    for _ in range(max_iterations):
        now = time.monotonic()
        if now >= deadline:
            break
        remaining = target_dwell - (now - start)
        if remaining <= 0.05:
            break
        if cancel_check:
            cancel_check()
        if await _is_page_closed_async(page):
            break
        if progress_callback:
            try:
                progress_callback(remaining)
            except Exception:
                pass

        slice_s = min(sample_human_delay(1.8, 4.8), remaining)
        if slice_s <= 0.15:
            await asyncio.sleep(max(0.0, remaining))
            break

        try:
            roll = random.random()
            if roll < 0.36:
                cur_x, cur_y = _get_cursor(page, vw, vh)
                nx = max(40.0, min(vw - 40.0, cur_x + random.uniform(-220.0, 220.0)))
                ny = max(50.0, min(vh - 50.0, cur_y + random.uniform(-160.0, 160.0)))
                await async_move_mouse(page, nx, ny)
            elif allow_scroll and roll < 0.56:
                delta = random.choice((random.randint(70, 210), -random.randint(55, 160)))
                await async_human_scroll(page, delta, cancel_check=cancel_check)
        except Exception:
            pass

        elapsed_now = time.monotonic() - start
        left_after_action = target_dwell - elapsed_now
        if left_after_action > 0.0:
            await asyncio.sleep(min(slice_s, left_after_action))

    return round(time.monotonic() - start, 2)


# ---------------------------------------------------------------------------
# Sync Playwright Primitives (for ChatGPT worker & sync CDP clients)
# ---------------------------------------------------------------------------


def sync_human_pause(min_seconds: float, max_seconds: float) -> float:
    """Sleep synchronously for a right-skewed human delay."""
    delay = sample_human_delay(min_seconds, max_seconds)
    if delay > 0.0:
        time.sleep(delay)
    return delay


def sync_move_mouse(page: Any, target_x: float, target_y: float) -> bool:
    """Synchronous cubic Bezier cursor movement."""
    if _is_page_closed_sync(page):
        return False
    mouse = getattr(page, "mouse", None)
    move_fn = getattr(mouse, "move", None)
    if not callable(move_fn):
        return False

    vw, vh = _viewport_from_page_sync(page)
    sx, sy = _get_cursor(page, vw, vh)
    path = generate_bezier_mouse_path(sx, sy, target_x, target_y, viewport_width=vw, viewport_height=vh)
    try:
        for px, py, pause_s in path:
            move_fn(px, py)
            _set_cursor(page, px, py)
            if pause_s > 0.0:
                time.sleep(pause_s)
        return True
    except Exception:
        return False


def sync_human_scroll(page: Any, delta_y: float) -> float:
    """Synchronous inertial mouse-wheel scroll."""
    if _is_page_closed_sync(page):
        return 0.0
    mouse = getattr(page, "mouse", None)
    wheel_fn = getattr(mouse, "wheel", None)
    if not callable(wheel_fn):
        return 0.0
    scrolled = 0.0
    for step_dy, pause_s in generate_wheel_deltas(delta_y):
        wheel_fn(0, step_dy)
        scrolled += step_dy
        if pause_s > 0.0:
            time.sleep(pause_s)
    return round(scrolled, 1)


def sync_scroll_element_into_view(
    page: Any,
    target: Any,
    *,
    timeout_seconds: float = 3.5,
) -> dict[str, Any] | None:
    """Synchronously scroll target into comfortable viewport bounds."""
    if target is None:
        return None
    bbox_fn = getattr(target, "bounding_box", None)
    if not callable(bbox_fn):
        return None
    try:
        box = bbox_fn()
    except Exception:
        box = None

    if not is_valid_bounding_box(box):
        try:
            scroll_fn = getattr(target, "scroll_into_view_if_needed", None)
            if callable(scroll_fn):
                scroll_fn()
                box = bbox_fn()
        except Exception:
            pass
        return box if is_valid_bounding_box(box) else None

    vw, vh = _viewport_from_page_sync(page)
    deadline = time.monotonic() + max(0.5, float(timeout_seconds))
    for _ in range(MAX_SCROLL_INTO_VIEW_ATTEMPTS):
        if time.monotonic() >= deadline:
            break
        center_y = float(box["y"]) + float(box["height"]) * 0.5
        if (vh * 0.14) <= center_y <= (vh * 0.84) and 0.0 <= float(box["x"]) < vw:
            return box
        step = max(-vh * 0.75, min(vh * 0.75, center_y - (vh * random.uniform(0.32, 0.58))))
        sync_human_scroll(page, step)
        time.sleep(sample_human_delay(0.08, 0.20))
        try:
            new_box = bbox_fn()
        except Exception:
            break
        if not is_valid_bounding_box(new_box):
            break
        if abs(float(new_box["y"]) - float(box["y"])) < 2.0:
            try:
                scroll_fn = getattr(target, "scroll_into_view_if_needed", None)
                if callable(scroll_fn):
                    scroll_fn()
                    new_box = bbox_fn()
            except Exception:
                pass
            return new_box if is_valid_bounding_box(new_box) else box
        box = new_box
    return box if is_valid_bounding_box(box) else None


def sync_human_click(
    page: Any,
    target: Any,
    *,
    timeout_ms: int = 5000,
    force: bool = False,
    hover_range: tuple[float, float] = (0.06, 0.18),
) -> bool:
    """Synchronous natural mouse glide + off-center click with hold duration."""
    if target is None:
        return False

    box = sync_scroll_element_into_view(
        page,
        target,
        timeout_seconds=min(3.5, max(0.8, timeout_ms / 1000.0)),
    )
    if is_valid_bounding_box(box):
        local_x, local_y = compute_local_click_offset(box)
        global_x = float(box["x"]) + local_x
        global_y = float(box["y"]) + local_y
        sync_move_mouse(page, global_x, global_y)
        sync_human_pause(hover_range[0], hover_range[1])

        click_fn = getattr(target, "click", None)
        if callable(click_fn):
            press_delay = random.randint(45, 130)
            try:
                click_fn(
                    position={"x": local_x, "y": local_y},
                    delay=press_delay,
                    timeout=timeout_ms,
                )
                _set_cursor(page, global_x, global_y)
                return True
            except Exception:
                if force:
                    click_fn(
                        position={"x": local_x, "y": local_y},
                        delay=press_delay,
                        force=True,
                        timeout=min(1500, timeout_ms),
                    )
                    _set_cursor(page, global_x, global_y)
                    return True
                raise

    click_fn = getattr(target, "click", None)
    if callable(click_fn):
        click_fn()
        return True
    return False


def sync_human_type(
    page: Any,
    target: Any,
    text: str,
    *,
    min_delay_ms: int = 40,
    max_delay_ms: int = 115,
    clear_existing: bool = False,
    click_first: bool = True,
) -> None:
    """Synchronously type text character-by-character with human cadence."""
    content = str(text or "")
    if not content or target is None:
        return
    if click_first:
        try:
            sync_human_click(page, target)
        except Exception:
            pass
        sync_human_pause(0.15, 0.40)

    kbd = getattr(page, "keyboard", None) if page is not None else None
    if clear_existing and kbd is not None:
        try:
            kbd.press("Control+A")
            sync_human_pause(0.05, 0.14)
            kbd.press("Backspace")
            sync_human_pause(0.08, 0.18)
        except Exception:
            pass

    type_fn = getattr(target, "type", None)
    kbd_type_fn = getattr(kbd, "type", None) if kbd is not None else None
    prev_char = ""
    max_keystrokes = len(content) + 30
    for idx, char in enumerate(content):
        if idx >= max_keystrokes:
            break
        delay = sample_keystroke_delay_ms(char, prev_char, min_ms=min_delay_ms, max_ms=max_delay_ms)
        if callable(type_fn):
            type_fn(char, delay=delay)
        elif callable(kbd_type_fn):
            kbd_type_fn(char, delay=delay)
        if random.random() < 0.06:
            sync_human_pause(0.14, 0.42)
        prev_char = char
