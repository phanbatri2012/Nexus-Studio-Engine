import json
import unittest
from unittest.mock import patch, MagicMock

from nexus_engine import main
from nexus_engine.services import database as db, vieneu_tts_worker


class TestVieNeuJobCenterIntegration(unittest.TestCase):
    def test_audio_job_center_item_vieneu_display(self):
        task = {
            "video_id": 99991,
            "tts_provider_id": "vieneu",
            "status": "processing",
            "title": "Video #99991 - Test VieNeu",
            "segments_json": json.dumps([
                {"index": 0, "status": "completed"},
                {"index": 1, "status": "completed"},
                {"index": 2, "status": "processing"},
            ]),
        }
        item = main._audio_job_center_item(task)
        self.assertEqual(item["id"], "audio:99991")
        self.assertEqual(item["type"], "audio")
        self.assertEqual(item["status"], "running")
        self.assertIn("VieNeu-TTS đang tạo audio (2/3 đoạn)", item["progress"])
        self.assertTrue(item["can_cancel"])
        self.assertFalse(item["can_retry"])

    def test_audio_job_center_item_error_state(self):
        task = {
            "video_id": 99992,
            "tts_provider_id": "vieneu",
            "status": "failed",
            "error": "Lỗi kết nối GPU",
            "segments_json": "[]",
        }
        item = main._audio_job_center_item(task)
        self.assertEqual(item["status"], "error")
        self.assertIn("Tạo audio thất bại", item["progress"])
        self.assertFalse(item["can_cancel"])
        self.assertTrue(item["can_retry"])

    def test_collect_job_center_items_excludes_vieneu_sub_jobs(self):
        db.create_system_job(
            job_id="test-vieneu-subjob-1",
            job_type="vieneu_tts_generation",
            payload={"text": "Câu 1"},
            status="running",
            title="Tạo audio · Ngọc Linh",
        )
        try:
            items = main._collect_job_center_items(job_type="", status="all", include_json=False)
            sub_job_ids = [item["id"] for item in items if item.get("id") == "test-vieneu-subjob-1"]
            self.assertEqual(sub_job_ids, [], "VieNeu chunk sub-job must not appear in top-level Job Center list")
        finally:
            conn = db.sqlite3.connect(str(db.DB_PATH))
            conn.execute("DELETE FROM system_jobs WHERE id = ?", ("test-vieneu-subjob-1",))
            conn.commit()
            conn.close()

    def test_summary_counts_excludes_vieneu_sub_jobs(self):
        db.create_system_job(
            job_id="test-vieneu-subjob-2",
            job_type="vieneu_tts_generation",
            payload={"text": "Câu 2"},
            status="running",
            title="Tạo audio · Ngọc Linh",
        )
        try:
            counts_before = db.get_system_jobs_summary_counts("")
            conn = db.sqlite3.connect(str(db.DB_PATH))
            conn.execute("DELETE FROM system_jobs WHERE id = ?", ("test-vieneu-subjob-2",))
            conn.commit()
            conn.close()
            counts_after = db.get_system_jobs_summary_counts("")
            self.assertEqual(counts_before["active"], counts_after["active"])
        finally:
            pass

    def test_audio_job_center_cancel_action(self):
        video_id = 99993
        task = {
            "video_id": video_id,
            "tts_provider_id": "vieneu",
            "status": "processing",
            "segments_json": json.dumps([{"task_id": "vieneu:sub-1", "status": "processing"}]),
            "task_id": "batch-test",
            "request_hash": "hash-test",
        }
        with patch.object(db, "get_audio_task", return_value=task), \
             patch.object(main, "cancel_audio_for_video") as mock_cancel:
            res = main._run_system_job_center_action(f"audio:{video_id}", "cancel", kick_queues=False)
            mock_cancel.assert_called_once_with(video_id)
            self.assertEqual(res["id"], f"audio:{video_id}")


if __name__ == "__main__":
    unittest.main()
