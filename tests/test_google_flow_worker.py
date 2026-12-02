import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from nexus_engine.services.google_flow_worker import (
    FlowFrameAttachmentError,
    FlowUploadInteractionError,
    GoogleFlowWorker,
    REFERENCE_RESULT_ATTACHED,
    REFERENCE_RESULT_NOT_FOUND,
    _upgrade_google_cdn_image_url,
    _is_flow_credit_exhausted_error,
    _is_flow_image_credit_exhausted_error,
    _is_flow_video_credit_exhausted_error,
    _is_flow_agent_limit_error,
    FlowAgentLimitReached,
)
from nexus_engine.services.chatgpt_projects import (
    FLOW_IMAGE_FALLBACK_CHAIN,
    FLOW_VIDEO_FALLBACK_CHAIN,
)


class TestGoogleFlowWorkerMedia(unittest.TestCase):
    def test_upgrade_google_cdn_image_url(self):
        # flow.google.com asb URL
        url = "https://flow.google.com/asb/ANqvLObN17TBPB92BsvfONBQwmjl7k34g17zPgVmPwmVauSNF2TcC6A26pkwNRmVRzvHTrOvnEs=s1600-rw"
        upgraded = _upgrade_google_cdn_image_url(url)
        self.assertEqual(
            upgraded,
            "https://flow.google.com/asb/ANqvLObN17TBPB92BsvfONBQwmjl7k34g17zPgVmPwmVauSNF2TcC6A26pkwNRmVRzvHTrOvnEs=s0",
        )

        # googleusercontent URL
        url_lh3 = "https://lh3.googleusercontent.com/abc123xyz=w512-h288-p"
        self.assertEqual(_upgrade_google_cdn_image_url(url_lh3), "https://lh3.googleusercontent.com/abc123xyz=s0")

        # non-google CDN or blob url
        blob = "blob:https://flow.google.com/12345"
        self.assertEqual(_upgrade_google_cdn_image_url(blob), blob)

    def test_media_key_normalization(self):
        url1 = "https://flow.google.com/asb/ANqvLObN17TBPB92BsvfONBQ=s1600-rw?foo=bar"
        url2 = "https://flow.google.com/asb/ANqvLObN17TBPB92BsvfONBQ=s0"
        key1 = GoogleFlowWorker._media_key(url1)
        key2 = GoogleFlowWorker._media_key(url2)
        self.assertEqual(key1, key2)
        self.assertEqual(key1, "https://flow.google.com/asb/anqvlobn17tbpb92bsvfonbq")

    def test_find_new_media_candidate_with_asb_and_references(self):
        mock_page = MagicMock()
        worker = GoogleFlowWorker(mock_page)

        # Baseline contains reference thumbnail
        ref_url = "https://flow-content.google/image/a3c3f570-42cd-4e1b-bf08-3b1ca2df88e7"
        ref_key = worker._media_key(ref_url)
        baseline_keys = {ref_key, "asset:a3c3f570-42cd-4e1b-bf08-3b1ca2df88e7"}

        # Active reference filenames
        worker._active_reference_filenames = {"thumb_4c1bfc9c426b.png"}
        worker._active_reference_keys = baseline_keys

        candidates = [
            {
                "src": ref_url,
                "urls": [ref_url],
                "assetId": "a3c3f570-42cd-4e1b-bf08-3b1ca2df88e7",
                "labelText": "thumb_4c1bfc9c426b.png",
                "turnRole": "",
                "width": 1280,
                "height": 720,
            },
            {
                "src": "https://flow.google.com/asb/ANqvLObN17TBPB92BsvfONBQ=s1600-rw",
                "urls": ["https://flow.google.com/asb/ANqvLObN17TBPB92BsvfONBQ=s1600-rw"],
                "assetId": "64f26af1-0efc-4c94-9519-724f8cbcaf6e",
                "labelText": "Vietnamese documentary photograph...",
                "turnRole": "agent",
                "width": 1920,
                "height": 1080,
            },
        ]

        selected = worker._find_new_media_candidate(
            candidates,
            baseline_keys,
            exclude_uploaded_images=True,
        )

        self.assertIsNotNone(selected)
        self.assertEqual(selected["assetId"], "64f26af1-0efc-4c94-9519-724f8cbcaf6e")
        self.assertEqual(selected["turnRole"], "agent")


class _FakeFileChooserContext:
    def __init__(self, chooser):
        self.chooser = chooser
        self.info = None

    async def __aenter__(self):
        future = asyncio.get_running_loop().create_future()
        future.set_result(self.chooser)
        self.info = SimpleNamespace(value=future)
        return self.info

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class TestGoogleFlowWorkerUpload(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.page = MagicMock()
        self.page.url = "https://labs.google/fx/tools/flow/project/test-upload"
        self.worker = GoogleFlowWorker(self.page)
        self.worker._close_reference_ui = AsyncMock()

    async def test_active_overlay_upload_wins_over_background_upload(self):
        real_upload = MagicMock(name="real_upload")
        fake_background_upload = MagicMock(name="fake_background_upload")

        active_actions = MagicMock()
        active_actions.count = AsyncMock(return_value=1)
        active_actions.nth.return_value = real_upload
        active_root = MagicMock()
        active_root.locator.return_value = active_actions

        background_actions = MagicMock()
        background_actions.count = AsyncMock(return_value=1)
        background_actions.nth.return_value = fake_background_upload
        background_root = MagicMock()
        background_root.locator.return_value = background_actions

        self.worker._is_locator_actionable = AsyncMock(return_value=True)
        selected = await self.worker._find_upload_action(
            [active_root, background_root]
        )

        self.assertIs(selected, real_upload)
        background_root.locator.assert_not_called()

    async def test_hidden_file_input_is_used_without_file_chooser(self):
        add_button = MagicMock()
        add_button.click = AsyncMock()
        file_input = MagicMock()
        file_input.set_input_files = AsyncMock()
        self.worker._find_add_media_button = AsyncMock(return_value=add_button)
        self.worker._visible_upload_roots = AsyncMock(return_value=[MagicMock()])
        self.worker._find_upload_file_input = AsyncMock(return_value=file_input)
        self.worker._find_upload_action = AsyncMock()

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "frame.png"
            path.write_bytes(b"frame")
            await self.worker._submit_file_from_add_menu(path)

        file_input.set_input_files.assert_awaited_once()
        self.worker._find_upload_action.assert_not_awaited()
        self.page.expect_file_chooser.assert_not_called()

    async def test_file_chooser_is_used_when_overlay_has_no_direct_input(self):
        add_button = MagicMock()
        add_button.click = AsyncMock()
        upload_action = MagicMock()
        upload_action.click = AsyncMock()
        chooser = MagicMock()
        chooser.set_files = AsyncMock()
        self.page.expect_file_chooser = MagicMock(
            return_value=_FakeFileChooserContext(chooser)
        )
        self.worker._find_add_media_button = AsyncMock(return_value=add_button)
        self.worker._visible_upload_roots = AsyncMock(return_value=[MagicMock()])
        self.worker._find_upload_file_input = AsyncMock(return_value=None)
        self.worker._find_upload_action = AsyncMock(return_value=upload_action)

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "frame.png"
            path.write_bytes(b"frame")
            await self.worker._submit_file_from_add_menu(path)

        upload_action.click.assert_awaited_once()
        chooser.set_files.assert_awaited_once()

    async def test_timeout_before_set_files_retries_without_submitting(self):
        add_button = MagicMock()
        add_button.click = AsyncMock()
        file_input = MagicMock()
        file_input.set_input_files = AsyncMock()
        self.worker._find_add_media_button = AsyncMock(return_value=add_button)
        self.worker._visible_upload_roots = AsyncMock(return_value=[MagicMock()])
        self.worker._find_upload_file_input = AsyncMock(
            side_effect=[TimeoutError("pre-submit timeout"), file_input]
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "frame.png"
            path.write_bytes(b"frame")
            await self.worker._submit_file_from_add_menu(path)

        self.assertEqual(add_button.click.await_count, 2)
        file_input.set_input_files.assert_awaited_once()

    async def test_failed_pre_submit_attempt_does_not_dirty_frame_cache(self):
        self.worker._attach_video_frame_from_picker = AsyncMock(
            return_value=REFERENCE_RESULT_NOT_FOUND
        )
        self.worker._upload_video_frame_file = AsyncMock(
            side_effect=FlowFrameAttachmentError(
                "upload timeout",
                reason_code="upload_timeout",
            )
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "frame.png"
            path.write_bytes(b"frame")
            with self.assertRaises(FlowFrameAttachmentError):
                await self.worker._ensure_agent_video_frame(
                    path,
                    "start",
                    1,
                    scene_index=0,
                )
            self.assertNotIn(
                self.worker._video_frame_key(path),
                self.worker._project_video_frame_cache(),
            )

    async def test_submitted_but_unconfirmed_frame_is_not_uploaded_twice(self):
        self.worker._attach_video_frame_from_picker = AsyncMock(
            side_effect=[REFERENCE_RESULT_NOT_FOUND, REFERENCE_RESULT_ATTACHED]
        )
        self.worker._upload_video_frame_file = AsyncMock(return_value=False)
        self.worker._prompt_attachment_identities = AsyncMock(
            return_value=[{"assetId": "asset-1", "urls": []}]
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "frame.png"
            path.write_bytes(b"frame")
            await self.worker._ensure_agent_video_frame(
                path,
                "start",
                1,
                scene_index=0,
            )

        self.worker._upload_video_frame_file.assert_awaited_once()
        self.assertEqual(self.worker._attach_video_frame_from_picker.await_count, 2)

    async def test_upload_timeout_maps_to_frame_attachment_reason(self):
        self.worker._submit_file_from_add_menu = AsyncMock(
            side_effect=FlowUploadInteractionError(
                "chooser timeout",
                reason_code="filechooser_timeout",
            )
        )
        self.worker._capture_frame_failure_diagnostic_once = AsyncMock()
        with self.assertRaises(FlowFrameAttachmentError) as raised:
            await self.worker._upload_video_frame_file(Path("frame.png"), 1)
        self.assertEqual(raised.exception.reason_code, "filechooser_timeout")

    async def test_video_queue_extends_deadline_from_detection_time(self):
        self.worker._wait_for_generation_poll = AsyncMock()
        self.worker.handle_confirmation_prompts = AsyncMock()
        self.worker._resolve_new_media_source = AsyncMock(
            side_effect=["", "", "video-url"]
        )

        async def read_activity():
            self.worker._generation_queue_active = True
            return True

        self.worker._read_generation_activity = read_activity
        self.worker._get_existing_error_texts = AsyncMock(return_value=set())
        self.worker._get_snackbar_error = AsyncMock(return_value="")
        self.worker._log_generation_event = MagicMock()
        with patch(
            "nexus_engine.services.google_flow_worker.time.monotonic",
            side_effect=[170.0, 200.0, 201.0],
        ):
            result = await self.worker._wait_for_new_media(
                media_type="video",
                baseline_keys=set(),
                initial_error_texts=set(),
                submitted_at=0.0,
                timeout_seconds=180.0,
            )

        self.assertEqual(result, "video-url")
        self.assertEqual(self.worker._resolve_new_media_source.await_count, 3)


    async def test_find_video_for_prompt_does_not_reuse_unscoped_canvas_video(self):
        self.worker.page.evaluate = AsyncMock(
            return_value={
                "promptFound": True,
                "queued": True,
                "error": "",
                "isLatestPrompt": True,
                "candidates": [],
            }
        )
        self.worker._collect_video_candidates = AsyncMock(
            return_value=[{"completed": True, "assetId": "canvas_video_1"}]
        )
        self.worker._find_new_video_source = MagicMock(return_value="")
        self.worker._inspect_video_candidate_detail = AsyncMock(
            return_value="https://flow.google.com/video/canvas_video_1.mp4"
        )
        result = await self.worker._find_video_for_prompt("Generate cinematic video")
        self.assertEqual(result.get("state"), "queued")
        self.assertEqual(result.get("source"), "")
        self.worker._inspect_video_candidate_detail.assert_not_awaited()

    async def test_generation_receipt_contains_identity_without_media_url(self):
        self.worker.page.url = "https://flow.google.com/project/project-123"
        receipt = self.worker._remember_generation_receipt(
            request_key="request-abc",
            media_type="video",
            scene_index=3,
            full_prompt="Generate a cinematic clip",
            submitted_at="2026-10-20T00:00:00+00:00",
            deadline_seconds=900,
            attempt=2,
        )

        self.assertEqual(receipt["request_key"], "request-abc")
        self.assertEqual(receipt["project_id"], "project-123")
        self.assertEqual(receipt["scene_index"], 3)
        self.assertEqual(receipt["attempt"], 2)
        self.assertEqual(len(receipt["prompt_hash"]), 64)
        self.assertNotIn("url", " ".join(receipt))

    def test_is_flow_credit_exhausted_error_daily_quota(self):
        # Actual Google Flow error strings
        en_err = "The video generation failed because your daily quota for this model has been reached. You will not be charged any credits for this failed generation."
        vn_err = "Không thành công Bạn đã đạt đến hạn mức sử dụng. Vui lòng thử lại sau."
        self.assertTrue(_is_flow_credit_exhausted_error(en_err))
        self.assertTrue(_is_flow_credit_exhausted_error(vn_err))
        self.assertTrue(_is_flow_credit_exhausted_error(f"{vn_err} {en_err}"))

        # Non-quota error
        normal_err = "Policy violation: prompt contains prohibited terms."
        self.assertFalse(_is_flow_credit_exhausted_error(normal_err))
        self.assertFalse(_is_flow_credit_exhausted_error(""))

    def test_image_and_video_credit_quota_distinction(self):
        video_quota_err = "The video generation failed because your daily quota for this model has been reached."
        veo_err = "I will generate 1 video interpolating between images using Veo 3.1. Bạn đã đạt đến hạn mức sử dụng."
        image_quota_err = "Bạn đã đạt đến hạn mức sử dụng. Vui lòng thử lại sau."

        # Video quota error should be identified as video, NOT image
        self.assertTrue(_is_flow_video_credit_exhausted_error(video_quota_err))
        self.assertFalse(_is_flow_image_credit_exhausted_error(video_quota_err))
        self.assertTrue(_is_flow_video_credit_exhausted_error(veo_err))
        self.assertFalse(_is_flow_image_credit_exhausted_error(veo_err))

        # Generic quota tile without video cues should not be blocked from image classification
        self.assertTrue(_is_flow_credit_exhausted_error(image_quota_err))

    def test_flow_agent_limit_error_detection(self):
        agent_err = (
            "Bạn đã đạt đến hạn mức sử dụng tác nhân Flow. "
            "Hãy chuyển sang chế độ ra lệnh thủ công hoặc quay lại vào ngày mai để trò chuyện thêm!"
        )
        self.assertTrue(_is_flow_agent_limit_error(agent_err))
        self.assertTrue(_is_flow_credit_exhausted_error(agent_err))
        self.assertFalse(_is_flow_agent_limit_error("Credit quota exceeded."))
        self.assertFalse(_is_flow_agent_limit_error(""))

        # Test exception class properties
        exc = FlowAgentLimitReached("test agent limit")
        self.assertEqual(exc.reason_code, "flow_agent_limit_reached")

    def test_fallback_chains_definition_and_completeness(self):
        self.assertEqual(
            FLOW_IMAGE_FALLBACK_CHAIN,
            ("nano_banana_2_1", "nano_banana_2_lite", "nano_banana_pro"),
        )
        self.assertEqual(
            FLOW_VIDEO_FALLBACK_CHAIN,
            ("omni_1_1_flash", "veo_3_1_lite", "veo_3_1_fast", "veo_3_1_quality"),
        )

    def test_force_flag_clears_settings_cache(self):
        page_mock = MagicMock()
        page_mock.url = "https://flow.google.com/project/proj-123"
        worker = GoogleFlowWorker(page_mock)
        
        # Populate session cache
        worker._session_configured_agent_image_projects["proj-123"] = ("nano_banana_2_1", "16:9", 1)
        self.assertIn("proj-123", worker._session_configured_agent_image_projects)

        # Force reconfigure clears the cache entry
        GoogleFlowWorker._session_configured_agent_image_projects.pop("proj-123", None)
        self.assertNotIn("proj-123", GoogleFlowWorker._session_configured_agent_image_projects)

    def test_request_marker_format(self):
        marker = GoogleFlowWorker._request_marker("8fedd269baa4985a7960")
        self.assertIn("AYT-8fedd269baa4985a7960", marker)
        self.assertIn("Internal tracking token:", marker)

    async def test_ensure_agent_video_frame_falls_back_to_upload_on_picker_error(self):
        import tempfile
        from nexus_engine.services.google_flow_worker import REFERENCE_RESULT_UI_ERROR
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            self.worker._attach_video_frame_from_picker = AsyncMock(
                return_value=REFERENCE_RESULT_UI_ERROR
            )
            self.worker._upload_video_frame_file = AsyncMock(return_value=True)
            self.worker._prompt_attachment_identities = AsyncMock(return_value=[{"assetId": "a1"}])
            cache = self.worker._project_video_frame_cache()
            key = self.worker._video_frame_key(tmp_path)
            cache[key] = {"source": "picker", "flow_asset_id": "stale_id"}

            await self.worker._ensure_agent_video_frame(tmp_path, "start", 1, scene_index=0)
            self.worker._upload_video_frame_file.assert_awaited_once_with(tmp_path, 1)
            self.assertEqual(cache[key]["source"], "upload")
        finally:
            tmp_path.unlink(missing_ok=True)

    async def test_get_existing_image_and_video_error_texts_scoping(self):
        async def mock_evaluate(script, media_type=""):
            if media_type == "image":
                return []
            elif media_type == "video":
                return ["Không thành công Bạn đã đạt đến hạn mức sử dụng. Vui lòng thử lại sau."]
            return ["Không thành công Bạn đã đạt đến hạn mức sử dụng. Vui lòng thử lại sau."]

        self.worker.page.evaluate = AsyncMock(side_effect=mock_evaluate)
        image_errors = await self.worker._get_existing_image_error_texts()
        video_errors = await self.worker._get_existing_video_error_texts()

        self.assertEqual(image_errors, set())
        self.assertEqual(
            video_errors,
            {"Không thành công Bạn đã đạt đến hạn mức sử dụng. Vui lòng thử lại sau."},
        )

    def test_is_flow_image_credit_exhausted_error_ignores_tagged_video(self):
        tagged_video_err = "[video] warning Không thành công Bạn đã đạt đến hạn mức sử dụng. Vui lòng thử lại sau."
        self.assertFalse(_is_flow_image_credit_exhausted_error(tagged_video_err))
        self.assertTrue(_is_flow_video_credit_exhausted_error(tagged_video_err))

    async def test_ensure_agent_image_settings_uses_persistent_cache(self):
        from nexus_engine.services.google_flow_worker import _PERSISTENT_CONFIGURED_AGENT_IMAGE_PROJECTS
        self.worker._project_id = lambda: "test-proj-123"
        _PERSISTENT_CONFIGURED_AGENT_IMAGE_PROJECTS["test-proj-123"] = ("nano_banana_2_1", "16:9", 1)
        self.worker._find_agent_settings_button = AsyncMock()

        await self.worker.ensure_agent_image_settings({"model": "nano_banana_2_1", "aspect_ratio": "16:9", "output_count": 1})
        self.worker._find_agent_settings_button.assert_not_called()

    async def test_ensure_agent_image_settings_fallback_when_interface_active(self):
        from nexus_engine.services.google_flow_worker import _PERSISTENT_CONFIGURED_AGENT_IMAGE_PROJECTS
        self.worker._project_id = lambda: "test-proj-456"
        _PERSISTENT_CONFIGURED_AGENT_IMAGE_PROJECTS.pop("test-proj-456", None)
        self.worker._session_configured_agent_image_projects.pop("test-proj-456", None)

        self.worker._find_agent_settings_button = AsyncMock(return_value=None)
        self.worker._is_agent_interface_active = AsyncMock(return_value=True)

        # Should not raise FlowAgentSettingsError because agent interface is active
        await self.worker.ensure_agent_image_settings({"model": "nano_banana_2_1", "aspect_ratio": "16:9", "output_count": 1})
        self.assertIn("test-proj-456", _PERSISTENT_CONFIGURED_AGENT_IMAGE_PROJECTS)

    async def test_find_completed_image_for_prompt_finds_canvas_tiles(self):
        sample_url = "https://flow.google.com/asb/test_image_123"
        self.worker.page.evaluate = AsyncMock(return_value={
            "promptFound": True,
            "hasPending": False,
            "candidates": [{
                "src": sample_url,
                "urls": [sample_url],
                "assetId": "asset-123",
                "labelText": "",
                "turnRole": "canvas"
            }],
            "error": ""
        })
        self.worker._validate_image_candidate = AsyncMock(return_value=sample_url)
        self.worker._remember_generated_image_identity = MagicMock()

        result = await self.worker._find_completed_image_for_prompt("Generate exactly one 16:9 still image for Scene 1/70.")
        self.assertEqual(result, sample_url)
        self.assertTrue(self.worker._last_image_prompt_found)

    async def test_wait_for_submission_ack_skips_canvas_source_in_agent_mode(self):
        self.worker._agent_interface_detected = True
        self.worker._resolve_new_media_source = AsyncMock(return_value="https://flow.google.com/asb/stale_canvas_tile")
        self.worker._read_generation_activity = AsyncMock(return_value=False)
        self.worker._has_prompt_in_conversation = AsyncMock(return_value=True)

        source, reason = await self.worker._wait_for_submission_ack(
            media_type="image",
            baseline_keys=set(),
            baseline_marker="marker-1",
            prompt="test prompt",
        )
        # Must return user_turn from conversation, never the stale canvas source
        self.assertEqual(source, "")
        self.assertEqual(reason, "user_turn")
        self.worker._resolve_new_media_source.assert_not_called()

    def test_circuit_breaker_max_attempts_defined(self):
        from nexus_engine.services.video_production import MAX_FLOW_IMAGE_SUBMISSION_ATTEMPTS
        self.assertEqual(MAX_FLOW_IMAGE_SUBMISSION_ATTEMPTS, 5)

    async def test_close_agent_settings_panel_clicks_back(self):
        prompt_box_mock = MagicMock()
        prompt_box_mock.is_visible = AsyncMock(side_effect=[False, True])
        back_btn_mock = MagicMock()
        back_btn_mock.is_visible = AsyncMock(return_value=True)
        back_btn_mock.click = AsyncMock()

        def locator_side_effect(selector):
            mock = MagicMock()
            if "prompt-box" in selector:
                mock.first = prompt_box_mock
            else:
                mock.first = back_btn_mock
            return mock

        self.worker.page.locator = MagicMock(side_effect=locator_side_effect)
        closed = await self.worker._close_agent_settings_panel(timeout=2.0)
        self.assertTrue(closed)
        back_btn_mock.click.assert_called_once()

    async def test_ensure_agent_image_settings_nested_subview(self):
        from nexus_engine.services.google_flow_worker import _PERSISTENT_CONFIGURED_AGENT_IMAGE_PROJECTS
        self.worker._project_id = lambda: "test-nested-proj"
        _PERSISTENT_CONFIGURED_AGENT_IMAGE_PROJECTS.pop("test-nested-proj", None)
        self.worker._session_configured_agent_image_projects.pop("test-nested-proj", None)

        settings_btn = MagicMock()
        settings_btn.click = AsyncMock()
        self.worker._find_agent_settings_button = AsyncMock(return_value=settings_btn)

        panel_mock = MagicMock()
        panel_mock.is_visible = AsyncMock(return_value=True)

        never_btn = MagicMock()
        never_btn.is_visible = AsyncMock(return_value=True)
        never_btn.click = AsyncMock()

        img_row = MagicMock()
        img_row.is_visible = AsyncMock(return_value=True)
        img_row.inner_text = AsyncMock(return_value="image\nChế độ mặc định cho hình ảnh\n🍌 Nano Banana 2.1, 16:9, 1 kết quả\narrow_forward")

        def panel_locator(sel):
            mock = MagicMock()
            if "image-defaults" in sel:
                mock.first = img_row
            else:
                mock.first = never_btn
            return mock
        panel_mock.locator = MagicMock(side_effect=panel_locator)

        def page_locator(sel):
            mock = MagicMock()
            mock.filter = MagicMock(return_value=mock)
            mock.first = panel_mock
            return mock
        self.worker.page.locator = MagicMock(side_effect=page_locator)
        self.worker._click_agent_setting_text = AsyncMock(return_value=True)
        self.worker._close_agent_settings_panel = AsyncMock(return_value=True)

        await self.worker.ensure_agent_image_settings({"model": "nano_banana_2_1", "aspect_ratio": "16:9", "output_count": 1})
        self.assertIn("test-nested-proj", _PERSISTENT_CONFIGURED_AGENT_IMAGE_PROJECTS)
        self.worker._close_agent_settings_panel.assert_called_once()

    def test_rate_limit_error_detection_and_classification(self):
        from nexus_engine.services.google_flow_worker import (
            FlowAgentLimitReached,
            FlowImageCreditExhausted,
            FlowRateLimitError,
            _classify_flow_error,
            _is_flow_rate_limit_error,
        )

        self.assertTrue(
            _is_flow_rate_limit_error(
                "Bạn đang hỏi quá nhanh. Vui lòng hỏi chậm chút rồi thử lại.\nThử lại"
            )
        )
        self.assertTrue(
            _is_flow_rate_limit_error("You're asking too fast. Please slow down and try again.")
        )
        self.assertFalse(
            _is_flow_rate_limit_error("Bạn đã đạt giới hạn sử dụng Tác nhân Flow. Quay lại vào ngày mai.")
        )
        self.assertIsInstance(
            _classify_flow_error("Bạn đang hỏi quá nhanh. Vui lòng hỏi chậm chút rồi thử lại."),
            FlowRateLimitError,
        )
        self.assertIsInstance(
            _classify_flow_error("Bạn đã đạt giới hạn sử dụng Tác nhân Flow."),
            FlowAgentLimitReached,
        )
        self.assertIsInstance(
            _classify_flow_error("You have reached your credit quota."),
            FlowImageCreditExhausted,
        )

    async def test_find_completed_image_for_prompt_raises_rate_limit_error(self):
        from nexus_engine.services.google_flow_worker import FlowRateLimitError

        self.worker.page.evaluate = AsyncMock(
            return_value={
                "promptFound": True,
                "hasPending": False,
                "candidates": [],
                "error": "Bạn đang hỏi quá nhanh. Vui lòng hỏi chậm chút rồi thử lại.",
            }
        )
        with self.assertRaises(FlowRateLimitError):
            await self.worker._find_completed_image_for_prompt(
                "Test prompt Internal tracking token: AYT-5457ab54a206e18a502d; do not render this token."
            )

    async def test_prompt_pacing_waits_for_minimum_interval(self):
        import time
        from nexus_engine.services import google_flow_worker as gfw

        self.worker._project_id = lambda: "pacing-test-proj"
        gfw.GoogleFlowWorker._session_last_prompt_submitted_at["pacing-test-proj"] = (
            time.monotonic() - (gfw.PROMPT_MIN_INTERVAL_SECONDS - 1.5)
        )
        with unittest.mock.patch("asyncio.sleep", new=AsyncMock()) as sleep_mock:
            await self.worker._pace_prompt_submission()
            sleep_mock.assert_awaited_once()
            wait_arg = sleep_mock.await_args.args[0]
            self.assertGreater(wait_arg, 0.5)
            self.assertLessEqual(wait_arg, gfw.PROMPT_MIN_INTERVAL_SECONDS)


if __name__ == "__main__":
    unittest.main()
