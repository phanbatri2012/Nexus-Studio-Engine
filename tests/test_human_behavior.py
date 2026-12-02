import asyncio
import math
import unittest
from unittest.mock import AsyncMock, MagicMock

from nexus_engine.services import human_behavior as hb


class TestHumanBehaviorGeometryAndTiming(unittest.TestCase):
    def test_sample_human_delay_respects_bounds(self):
        for _ in range(100):
            val = hb.sample_human_delay(0.5, 2.5)
            self.assertGreaterEqual(val, 0.5)
            self.assertLessEqual(val, 2.5)
        self.assertEqual(hb.sample_human_delay(-1.0, 0.0), 0.0)
        self.assertEqual(hb.sample_human_delay(1.2, 1.2), 1.2)

    def test_sample_keystroke_delay_bounded_and_context_aware(self):
        for _ in range(100):
            d_alpha = hb.sample_keystroke_delay_ms("a", "b", min_ms=40, max_ms=120)
            d_punct = hb.sample_keystroke_delay_ms(".", "a", min_ms=40, max_ms=120)
            self.assertGreaterEqual(d_alpha, 20)
            self.assertLessEqual(d_alpha, 200)
            self.assertGreaterEqual(d_punct, 20)
            self.assertLessEqual(d_punct, 200)

    def test_compute_click_point_stays_inside_safe_hitbox(self):
        box = {"x": 100.0, "y": 200.0, "width": 120.0, "height": 40.0}
        xs, ys = [], []
        for _ in range(50):
            gx, gy = hb.compute_click_point(box)
            self.assertGreaterEqual(gx, 100.0 + 120.0 * 0.21)
            self.assertLessEqual(gx, 100.0 + 120.0 * 0.79)
            self.assertGreaterEqual(gy, 200.0 + 40.0 * 0.21)
            self.assertLessEqual(gy, 200.0 + 40.0 * 0.79)
            xs.append(gx)
            ys.append(gy)
        self.assertGreater(len(set(xs)), 10)

    def test_generate_bezier_mouse_path_is_curved_and_bounded(self):
        path = hb.generate_bezier_mouse_path(
            50.0, 80.0, 920.0, 610.0, viewport_width=1366.0, viewport_height=768.0
        )
        self.assertGreaterEqual(len(path), 6)
        self.assertLessEqual(len(path), hb.MAX_BEZIER_STEPS + 2)
        for px, py, pause_s in path:
            self.assertGreaterEqual(px, 2.0)
            self.assertLessEqual(px, 1364.0)
            self.assertGreaterEqual(py, 2.0)
            self.assertLessEqual(py, 766.0)
            self.assertGreaterEqual(pause_s, 0.0)
        end_x, end_y, _ = path[-1]
        self.assertAlmostEqual(end_x, 920.0, places=1)
        self.assertAlmostEqual(end_y, 610.0, places=1)

        # Ensure path is non-collinear for a long move
        dx = 920.0 - 50.0
        dy = 610.0 - 80.0
        norm = math.hypot(dx, dy)
        max_perp = max(
            abs((px - 50.0) * dy - (py - 80.0) * dx) / norm for px, py, _ in path
        )
        self.assertGreater(max_perp, 2.0)

    def test_generate_wheel_deltas_splits_scroll_and_preserves_sign(self):
        ticks_down = hb.generate_wheel_deltas(420.0)
        self.assertGreaterEqual(len(ticks_down), 4)
        self.assertLessEqual(len(ticks_down), hb.MAX_WHEEL_STEPS)
        self.assertTrue(all(dy > 0 for dy, _ in ticks_down))
        self.assertAlmostEqual(sum(dy for dy, _ in ticks_down), 420.0, delta=30.0)

        ticks_up = hb.generate_wheel_deltas(-350.0)
        self.assertTrue(all(dy < 0 for dy, _ in ticks_up))
        self.assertAlmostEqual(sum(dy for dy, _ in ticks_up), -350.0, delta=30.0)

    def test_pick_natural_window_bounds_never_negative(self):
        b1 = hb.pick_natural_window_bounds("profile_a", screen_width=1920, screen_height=1080)
        b2 = hb.pick_natural_window_bounds("profile_a", screen_width=1920, screen_height=1080)
        self.assertEqual(b1, b2)
        self.assertGreaterEqual(b1["left"], 0)
        self.assertGreaterEqual(b1["top"], 0)
        self.assertGreaterEqual(b1["width"], 1280)


class TestHumanBehaviorAsyncPrimitives(unittest.IsolatedAsyncioTestCase):
    async def test_async_human_click_uses_bezier_and_offcenter_position(self):
        page = MagicMock()
        page.is_closed = MagicMock(return_value=False)
        page.viewport_size = {"width": 1366, "height": 768}
        page.mouse = MagicMock()
        page.mouse.move = AsyncMock()
        page.mouse.wheel = AsyncMock()

        target = MagicMock()
        target.bounding_box = AsyncMock(
            return_value={"x": 300.0, "y": 240.0, "width": 120.0, "height": 40.0}
        )
        target.click = AsyncMock()

        clicked = await hb.async_human_click(
            page, target, hover_range=(0.005, 0.01)
        )
        self.assertTrue(clicked)
        self.assertGreaterEqual(page.mouse.move.await_count, 5)
        target.click.assert_awaited_once()
        kwargs = target.click.call_args.kwargs
        self.assertIn("position", kwargs)
        self.assertIn("delay", kwargs)
        self.assertGreaterEqual(kwargs["position"]["x"], 1.0)
        self.assertLessEqual(kwargs["position"]["x"], 119.0)

    async def test_async_human_click_gracefully_handles_mocks_without_bbox(self):
        page = MagicMock()
        target = AsyncMock()
        clicked = await hb.async_human_click(page, target)
        self.assertTrue(clicked)
        target.click.assert_awaited_once()

    async def test_async_scroll_and_move_treat_unconfigured_asyncmock_as_open(self):
        page = AsyncMock()
        scrolled = await hb.async_human_scroll(page, 280.0)
        moved = await hb.async_move_mouse(page, 500.0, 320.0)
        self.assertGreater(scrolled, 0.0)
        self.assertGreaterEqual(page.mouse.wheel.await_count, 4)
        self.assertTrue(moved)
        self.assertGreaterEqual(page.mouse.move.await_count, 5)

    async def test_async_human_type_respects_exact_chars_when_no_typos(self):
        page = MagicMock()
        page.is_closed = MagicMock(return_value=False)
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()
        target = AsyncMock()

        await hb.async_human_type(
            page,
            target,
            "Hello world",
            min_delay_ms=5,
            max_delay_ms=10,
            hesitation_probability=0.0,
            typo_probability=0.0,
            click_first=False,
        )
        typed = "".join(call.args[0] for call in target.type.call_args_list)
        self.assertEqual(typed, "Hello world")

    async def test_async_active_dwell_respects_cancel_and_bounds(self):
        page = MagicMock()
        page.is_closed = MagicMock(return_value=False)
        page.viewport_size = {"width": 1366, "height": 768}
        page.mouse = MagicMock()
        page.mouse.move = AsyncMock()
        page.mouse.wheel = AsyncMock()

        elapsed = await hb.async_active_dwell(page, 0.05, 0.08)
        self.assertGreaterEqual(elapsed, 0.04)

        calls = 0

        def cancel_immediately():
            nonlocal calls
            calls += 1
            raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await hb.async_active_dwell(
                page, 1.0, 2.0, cancel_check=cancel_immediately
            )
        self.assertEqual(calls, 1)


if __name__ == "__main__":
    unittest.main()
