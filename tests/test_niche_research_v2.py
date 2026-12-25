import io
import datetime as dt
import json
import sqlite3
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError
from fastapi import Response

from nexus_engine import main
from nexus_engine.services import database as db
from nexus_engine.services import niche_research_v2 as niche


class TestNicheOpportunityFormula(unittest.TestCase):
    def test_score_is_gated_until_all_minimums_are_met(self):
        hidden = niche.calculate_opportunity_score(
            demand=0.8,
            supply_gap=0.7,
            newcomer_proof=0.9,
            demand_gate=1.0,
            confidence=0.9,
            approved=False,
            breakout_channels=5,
            verified_videos=30,
            anchor_videos=30,
        )
        self.assertIsNone(hidden["score"])
        self.assertIn("audit approval", hidden["scoreHiddenReason"])

        published = niche.calculate_opportunity_score(
            demand=0.8,
            supply_gap=0.7,
            newcomer_proof=0.9,
            demand_gate=1.0,
            confidence=0.9,
            approved=True,
            breakout_channels=5,
            verified_videos=30,
            anchor_videos=30,
        )
        self.assertIsNotNone(published["score"])
        self.assertGreater(published["rawScore"], published["score"])
        self.assertEqual(published["confidence"], 90.0)

    def test_each_evidence_gate_hides_score(self):
        cases = (
            ({"breakout_channels": 2, "verified_videos": 30, "anchor_videos": 30}, "breakout"),
            ({"breakout_channels": 3, "verified_videos": 14, "anchor_videos": 30}, "video"),
            ({"breakout_channels": 3, "verified_videos": 20, "anchor_videos": 19}, "anchor"),
        )
        for values, reason in cases:
            with self.subTest(reason=reason):
                result = niche.calculate_opportunity_score(
                    demand=0.8, supply_gap=0.8, newcomer_proof=0.8,
                    demand_gate=1.0, confidence=0.8, approved=True, **values,
                )
                self.assertIsNone(result["score"])
                self.assertIn(reason, result["scoreHiddenReason"].casefold())

    def test_trend_requires_twenty_videos_in_both_windows(self):
        self.assertEqual(
            niche.classify_trend([100] * 19, [50] * 20, newcomer_share=0.5, top_three_share=0.2),
            "Insufficient data",
        )
        self.assertEqual(
            niche.classify_trend([100] * 20, [50] * 20, newcomer_share=0.5, top_three_share=0.2),
            "Growing",
        )
        self.assertEqual(
            niche.classify_trend([30] * 20, [50] * 20, newcomer_share=0.5, top_three_share=0.2),
            "Cooling",
        )

    def test_topic_key_is_stable_and_market_specific(self):
        first = niche.stable_topic_key(
            ["roman history", "ancient empire"], region_code="VN", language_code="vi", content_format="long"
        )
        reordered = niche.stable_topic_key(
            ["ancient empire", "roman history"], region_code="VN", language_code="vi", content_format="long"
        )
        other_market = niche.stable_topic_key(
            ["ancient empire", "roman history"], region_code="US", language_code="en", content_format="long"
        )
        self.assertEqual(first, reordered)
        self.assertNotEqual(first, other_market)

    def test_cluster_requires_three_distinct_channels(self):
        videos = [
            {"title": "Ancient Roman history documentary empire", "channel_id": "UC1", "tags": []},
            {"title": "Ancient Roman history documentary battles", "channel_id": "UC2", "tags": []},
            {"title": "Ancient Roman history documentary emperors", "channel_id": "UC3", "tags": []},
        ]
        clusters = niche.cluster_breakout_videos(videos)
        self.assertEqual(len(clusters), 1)
        self.assertEqual(len(clusters[0]["channels"]), 3)
        self.assertEqual(niche.cluster_breakout_videos(videos[:2]), [])

    def test_ai_labels_cannot_change_score_or_cluster_membership(self):
        original = [
            (
                {
                    "id": "op-1", "topicKey": "stable-topic", "label": "Deterministic",
                    "summary": "", "score": 72.5, "sampleVideoCount": 20,
                },
                [{"videoId": "video-1"}],
            )
        ]
        response = """
        {"labels":[
          {"id":"op-1","label":"Lịch sử La Mã","summary":"Tư liệu lịch sử dạng dài."},
          {"id":"unknown","label":"Injected","summary":"Should be ignored","score":100}
        ]}
        """
        enriched, count = niche.apply_ai_labels(original, response)
        self.assertEqual(count, 1)
        self.assertEqual(enriched[0][0]["label"], "Lịch sử La Mã")
        self.assertEqual(enriched[0][0]["summary"], "Tư liệu lịch sử dạng dài.")
        self.assertEqual(enriched[0][0]["score"], 72.5)
        self.assertEqual(enriched[0][0]["topicKey"], "stable-topic")
        self.assertEqual(enriched[0][1], [{"videoId": "video-1"}])


class TestNicheV2Persistence(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self.temp_dir.name) / "niche-v2.db"
        self.db_patch = patch.object(db, "DB_PATH", self.db_path)
        self.db_patch.start()
        db.init_db()
        now = db.utc_now()
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                """
                INSERT INTO youtube_channels (
                    channel_id, title, status, access_token_encrypted, gpm_profile_id,
                    gpm_proxy_info, oauth_client_id, created_at, updated_at
                ) VALUES (?, ?, 'connected', 'encrypted', 'gpm-1', 'http://127.0.0.1:9000', 'client-123.apps.googleusercontent.com', ?, ?)
                """,
                ("UC1234567890123456789012", "Target", now, now),
            )
            self.channel_id = int(cursor.lastrowid)

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def _create_scan(self, *, mode="validate", seeds=None):
        ready = {
            "oauth": {"status": "complete"}, "proxy": {"status": "complete"},
            "gpm": {"status": "complete"}, "youtubeData": {"status": "complete"},
        }
        with patch.object(niche, "capabilities", return_value=ready), patch.object(niche, "start_scan", return_value=True):
            return niche.create_scan(
                channel_id=self.channel_id, mode=mode, region_code="JP", language_code="ko",
                market_timezone="Asia/Tokyo", formats=["long"], seeds=seeds or ["travel"],
                published_within_days=120, new_channel_max_age_days=365,
                small_channel_max_subscribers=100_000,
            )

    def test_approval_uses_only_v2_settings(self):
        with sqlite3.connect(self.db_path) as conn:
            legacy_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'niche_research_settings'"
            ).fetchone()
        self.assertIsNone(legacy_table)
        self.assertFalse(niche.get_settings()["analyticsApproved"])
        with self.assertRaises(niche.NicheV2Error):
            niche.update_settings(
                analytics_approved=True,
                audit_reference="case-123",
                confirmation_text="I_READ_THE_POLICY",
            )
        approved = niche.update_settings(
            analytics_approved=True,
            audit_reference="case-123",
            confirmation_text=niche.APPROVAL_CONFIRMATION,
        )
        self.assertTrue(approved["analyticsApproved"])

    def test_legacy_schema_removal_is_idempotent(self):
        legacy_tables = {
            "niche_research_sessions",
            "niche_research_candidates",
            "niche_research_evidence",
            "niche_research_channel_snapshots",
            "niche_research_settings",
        }
        with sqlite3.connect(self.db_path) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            marker = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = ?",
                (db.NICHE_LEGACY_REMOVAL_V1_MIGRATION,),
            ).fetchone()
        self.assertTrue(legacy_tables.isdisjoint(tables))
        self.assertIsNotNone(marker)

        db.init_db()
        with sqlite3.connect(self.db_path) as conn:
            marker_count = conn.execute(
                "SELECT COUNT(*) FROM schema_migrations WHERE name = ?",
                (db.NICHE_LEGACY_REMOVAL_V1_MIGRATION,),
            ).fetchone()[0]
            v2_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'niche_v2_scans'"
            ).fetchone()
        self.assertEqual(marker_count, 1)
        self.assertIsNotNone(v2_table)

    def test_legacy_schema_removal_fails_closed_when_history_exists(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "DELETE FROM schema_migrations WHERE name = ?",
                (db.NICHE_LEGACY_REMOVAL_V1_MIGRATION,),
            )
            conn.execute("CREATE TABLE niche_research_sessions (id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO niche_research_sessions (id) VALUES ('legacy-session')")

        with self.assertRaisesRegex(RuntimeError, "niche_research_sessions=1"):
            db.init_db()

        with sqlite3.connect(self.db_path) as conn:
            preserved = conn.execute(
                "SELECT id FROM niche_research_sessions"
            ).fetchone()
            marker = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = ?",
                (db.NICHE_LEGACY_REMOVAL_V1_MIGRATION,),
            ).fetchone()
        self.assertEqual(preserved[0], "legacy-session")
        self.assertIsNone(marker)

    def test_single_format_migration_removes_safe_terminal_scan_and_children(self):
        now = db.utc_now()
        db.create_system_job(
            job_id="job-multi-format",
            job_type="niche_research_v2_scan",
            payload={"scanId": "scan-multi-format"},
            status="failed",
            title="Old multi-format scan",
        )
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "DELETE FROM schema_migrations WHERE name = ?",
                (db.NICHE_SINGLE_FORMAT_V1_MIGRATION,),
            )
            conn.execute(
                """
                INSERT INTO niche_v2_scans (
                    id, job_id, channel_id, mode, formats_json, status,
                    created_at, updated_at
                ) VALUES ('scan-multi-format', 'job-multi-format', ?, 'discover',
                          '["long","shorts"]', 'failed', ?, ?)
                """,
                (self.channel_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO niche_v2_sources (
                    scan_id, source_type, source_key, captured_at, expires_at
                ) VALUES ('scan-multi-format', 'mostPopular', 'market-anchor', ?, ?)
                """,
                (now, "2099-01-01T00:00:00+00:00"),
            )
            conn.execute(
                """
                INSERT INTO niche_v2_opportunities (
                    id, scan_id, topic_key, label, content_format,
                    captured_at, expires_at, created_at, updated_at
                ) VALUES ('op-multi-format', 'scan-multi-format', 'topic', 'Topic',
                          'long', ?, '2099-01-01T00:00:00+00:00', ?, ?)
                """,
                (now, now, now),
            )
            conn.execute(
                """
                INSERT INTO niche_v2_evidence (
                    opportunity_id, source, evidence_type, captured_at, expires_at
                ) VALUES ('op-multi-format', 'youtube_data', 'video', ?,
                          '2099-01-01T00:00:00+00:00')
                """,
                (now,),
            )
            conn.execute(
                """
                INSERT INTO niche_v2_credential_quota_ledger (
                    period_key, credential_key, used_units, reserved_units, updated_at
                ) VALUES ('2026-12-03', 'credential-key', 704, 0, ?)
                """,
                (now,),
            )

        db.init_db()

        with sqlite3.connect(self.db_path) as conn:
            scan_count = conn.execute(
                "SELECT COUNT(*) FROM niche_v2_scans WHERE id = 'scan-multi-format'"
            ).fetchone()[0]
            source_count = conn.execute(
                "SELECT COUNT(*) FROM niche_v2_sources WHERE scan_id = 'scan-multi-format'"
            ).fetchone()[0]
            opportunity_count = conn.execute(
                "SELECT COUNT(*) FROM niche_v2_opportunities WHERE id = 'op-multi-format'"
            ).fetchone()[0]
            evidence_count = conn.execute(
                "SELECT COUNT(*) FROM niche_v2_evidence WHERE opportunity_id = 'op-multi-format'"
            ).fetchone()[0]
            ledger = conn.execute(
                "SELECT used_units FROM niche_v2_credential_quota_ledger "
                "WHERE period_key = '2026-12-03' AND credential_key = 'credential-key'"
            ).fetchone()
            marker = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = ?",
                (db.NICHE_SINGLE_FORMAT_V1_MIGRATION,),
            ).fetchone()
        self.assertEqual((scan_count, source_count, opportunity_count, evidence_count), (0, 0, 0, 0))
        self.assertEqual(ledger[0], 704)
        self.assertIsNotNone(marker)
        self.assertIsNone(db.get_system_job("job-multi-format"))

    def test_single_format_migration_fails_closed_for_active_or_user_owned_scan(self):
        now = db.utc_now()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "DELETE FROM schema_migrations WHERE name = ?",
                (db.NICHE_SINGLE_FORMAT_V1_MIGRATION,),
            )
            for scan_id, status in (("scan-active", "running"), ("scan-notes", "failed")):
                conn.execute(
                    """
                    INSERT INTO niche_v2_scans (
                        id, job_id, channel_id, mode, formats_json, status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, 'discover', '["long","shorts"]', ?, ?, ?)
                    """,
                    (scan_id, f"job-{scan_id}", self.channel_id, status, now, now),
                )
            conn.execute(
                """
                INSERT INTO niche_v2_opportunities (
                    id, scan_id, topic_key, label, content_format, notes,
                    captured_at, expires_at, created_at, updated_at
                ) VALUES ('op-notes', 'scan-notes', 'topic-notes', 'Topic', 'long',
                          'keep this', ?, '2099-01-01T00:00:00+00:00', ?, ?)
                """,
                (now, now, now),
            )

        with self.assertRaisesRegex(RuntimeError, "scan-active:active|scan-notes:user_data"):
            db.init_db()

        with sqlite3.connect(self.db_path) as conn:
            preserved = conn.execute(
                "SELECT COUNT(*) FROM niche_v2_scans WHERE id IN ('scan-active', 'scan-notes')"
            ).fetchone()[0]
            marker = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = ?",
                (db.NICHE_SINGLE_FORMAT_V1_MIGRATION,),
            ).fetchone()
        self.assertEqual(preserved, 2)
        self.assertIsNone(marker)

    def test_disabling_approval_requires_explicit_purge(self):
        niche.update_settings(
            analytics_approved=True,
            audit_reference="case-123",
            confirmation_text=niche.APPROVAL_CONFIRMATION,
        )
        with self.assertRaises(niche.NicheV2Error):
            niche.update_settings(analytics_approved=False)
        now = db.utc_now()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO niche_v2_scans (
                    id, job_id, channel_id, mode, region_code, language_code,
                    market_timezone, formats_json, seeds_json, created_at, updated_at
                ) VALUES ('scan-purge', 'job-purge', ?, 'validate', 'VN', 'vi',
                          'Asia/Ho_Chi_Minh', '["long"]', '["test"]', ?, ?)
                """,
                (self.channel_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO niche_v2_opportunities (
                    id, scan_id, topic_key, label, content_format, score, raw_score,
                    confidence, breakdown_json, captured_at, expires_at, created_at, updated_at
                ) VALUES ('op-purge', 'scan-purge', 'topic', 'Topic', 'long', 75, 85,
                          90, '{"signals":{"demand":80}}', ?, '2028-01-01T00:00:00+00:00', ?, ?)
                """,
                (now, now, now),
            )
        disabled = niche.update_settings(analytics_approved=False, purge_derived=True)
        self.assertFalse(disabled["analyticsApproved"])
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT score, raw_score, breakdown_json FROM niche_v2_opportunities WHERE id = 'op-purge'"
            ).fetchone()
        self.assertIsNone(row[0])
        self.assertIsNone(row[1])
        self.assertEqual(row[2], "{}")

    def test_scan_reserves_quota_and_never_auto_starts_in_test(self):
        ready = {
            "oauth": {"status": "complete"}, "proxy": {"status": "complete"},
            "gpm": {"status": "complete"}, "youtubeData": {"status": "complete"},
        }
        with patch.object(niche, "capabilities", return_value=ready), patch.object(niche, "start_scan", return_value=True):
            scan = niche.create_scan(
                channel_id=self.channel_id, mode="validate", region_code="VN", language_code="vi",
                market_timezone="Asia/Ho_Chi_Minh", formats=["long"], seeds=["roman history"],
                published_within_days=120, new_channel_max_age_days=365,
                small_channel_max_subscribers=100_000,
            )
        self.assertEqual(scan["status"], "queued")
        self.assertEqual(scan["quotaReserved"], 380)
        self.assertEqual(niche.quota_status(self.channel_id)["reservedUnits"], 380)
        self.assertNotIn("checkpoint", scan)

    def test_create_scan_service_requires_exactly_one_valid_format(self):
        for formats in ([], ["long", "shorts"], ["unknown"], ["long", "unknown"]):
            with self.subTest(formats=formats), self.assertRaisesRegex(
                niche.NicheV2Error, "đúng một format"
            ):
                niche.create_scan(
                    channel_id=self.channel_id, mode="discover", region_code="VN",
                    language_code="vi", market_timezone="Asia/Ho_Chi_Minh",
                    formats=formats, seeds=[], published_within_days=120,
                    new_channel_max_age_days=365, small_channel_max_subscribers=100_000,
                )

    def test_quota_reservation_fails_closed_above_daily_limit(self):
        _channel, credential_key = niche._quota_context(self.channel_id)
        niche._reserve_quota(credential_key, 1_900)
        with self.assertRaises(niche.NicheV2Error):
            niche._reserve_quota(credential_key, 101)

    def test_preflight_probes_proxy_gpm_mapping_and_oauth_through_proxy(self):
        channel = {
            "id": self.channel_id,
            "status": "connected",
            "scope": "https://www.googleapis.com/auth/youtube.readonly",
            "access_token_encrypted": "encrypted",
            "refresh_token_encrypted": "refresh-encrypted",
            "gpm_profile_id": "gpm-1",
            "gpm_proxy_info": "http://user:pass@127.0.0.1:9000",
        }

        class ProbeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b""

        class ProbeOpener:
            def open(self, request, timeout):
                self.request = request
                self.timeout = timeout
                return ProbeResponse()

        opener = ProbeOpener()
        with patch.object(niche, "create_proxy_opener", return_value=opener), patch.object(
            niche.gpm_service,
            "get_gpm_profile_detail",
            return_value={"id": "gpm-1", "raw_proxy": "127.0.0.1:9000:user:pass"},
        ), patch.object(
            niche.youtube_comments, "access_token_for_channel", return_value="access-token"
        ) as refresh:
            result = niche._probe_preflight(channel)

        self.assertEqual(result["proxy"]["status"], "complete")
        self.assertEqual(result["gpm"]["status"], "complete")
        self.assertEqual(result["oauth"]["status"], "complete")
        self.assertEqual(opener.timeout, 10)
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.kwargs["proxy"], channel["gpm_proxy_info"])

    def test_preflight_fails_closed_for_proxy_or_gpm_mismatch(self):
        channel = {
            "id": self.channel_id,
            "status": "connected",
            "scope": "https://www.googleapis.com/auth/youtube.readonly",
            "access_token_encrypted": "encrypted",
            "gpm_profile_id": "gpm-1",
            "gpm_proxy_info": "http://127.0.0.1:9000",
        }
        with patch.object(
            niche, "create_proxy_opener", side_effect=OSError("secret proxy detail")
        ), patch.object(
            niche.gpm_service,
            "get_gpm_profile_detail",
            return_value={"id": "gpm-1", "raw_proxy": "127.0.0.1:9001:user:pass"},
        ), patch.object(niche.youtube_comments, "access_token_for_channel") as refresh:
            result = niche._probe_preflight(channel)

        self.assertEqual(result["proxy"]["reason"], "proxy_probe_failed")
        self.assertEqual(result["gpm"]["reason"], "gpm_proxy_mismatch")
        self.assertEqual(result["oauth"]["status"], "unavailable")
        self.assertNotIn("secret", json.dumps(result))
        refresh.assert_not_called()

    def test_interrupted_scans_are_paused_and_quota_is_released(self):
        ready = {
            "oauth": {"status": "complete"}, "proxy": {"status": "complete"},
            "gpm": {"status": "complete"}, "youtubeData": {"status": "complete"},
        }
        with patch.object(niche, "capabilities", return_value=ready), patch.object(niche, "start_scan", return_value=True):
            scan = niche.create_scan(
                channel_id=self.channel_id, mode="validate", region_code="VN", language_code="vi",
                market_timezone="Asia/Ho_Chi_Minh", formats=["long"], seeds=["roman history"],
                published_within_days=120, new_channel_max_age_days=365,
                small_channel_max_subscribers=100_000,
            )
        self.assertEqual(niche.pause_interrupted_scans(), 1)
        paused = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["quotaReserved"], 0)

    def test_optional_category_404_is_recorded_and_discovery_continues(self):
        scan = self._create_scan(mode="discover", seeds=[])
        detailed_scan = niche.get_scan(scan["id"], include_opportunities=False, include_checkpoint=True)
        categories = [
            {"id": value, "snippet": {"title": f"category-{value}", "assignable": True}}
            for value in ("1", "2", "10", "15", "17", "19")
        ]
        anchor = {
            "id": "anchor-video", "snippet": {"channelId": "UCanchor", "title": "Tokyo travel guide", "categoryId": "19"},
            "statistics": {"viewCount": "1000"}, "contentDetails": {"duration": "PT10M"},
        }

        def fake_api(_scan_id, endpoint, params, **_kwargs):
            if endpoint == "videoCategories":
                return {"items": categories}
            if endpoint == "videos" and not params.get("videoCategoryId"):
                return {"items": [anchor]}
            if endpoint == "videos" and params.get("videoCategoryId") == "19":
                raise niche.UpstreamAPIError(
                    "videos", status=404, reason="videoChartNotFound", attempts=1, retryable=False
                )
            return {"items": []}

        with patch.object(niche, "_cached_api_json", side_effect=fake_api):
            items, _groups, _sources = niche._discover_sources(
                detailed_scan, token="secret", proxy="http://127.0.0.1:9000",
                deadline=time.monotonic() + 10,
            )
        self.assertEqual([item["id"] for item in items], ["anchor-video"])
        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["warningCount"], 1)
        self.assertEqual(refreshed["warnings"][0]["httpStatus"], 404)
        self.assertEqual(refreshed["warnings"][0]["sourceKey"], "category:category-19")

    def test_failed_and_retried_requests_are_charged_before_network(self):
        scan = self._create_scan()

        class SuccessResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b'{"items": []}'

        class RetryOpener:
            def __init__(self):
                self.calls = 0

            def open(self, request, timeout):
                self.calls += 1
                if self.calls < 3:
                    body = io.BytesIO(json.dumps({"error": {"errors": [{"reason": "backendError"}]}}).encode())
                    raise urllib.error.HTTPError(request.full_url, 503, "unavailable", None, body)
                return SuccessResponse()

        opener = RetryOpener()
        with patch.object(niche, "create_proxy_opener", return_value=opener), patch.object(niche, "_bounded_backoff"):
            niche._cached_api_json(
                scan["id"], "videos", {"part": "snippet", "id": "retry-test"},
                token="secret", proxy="http://127.0.0.1:9000", deadline=time.monotonic() + 10,
            )
        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["quotaSpent"], 3)
        self.assertEqual(refreshed["callLedger"]["standardCalls"], 3)
        self.assertEqual(refreshed["callLedger"]["failedCalls"], 2)
        self.assertEqual(refreshed["callLedger"]["retryCalls"], 2)

    def test_cache_hit_does_not_charge_quota_or_call_limits(self):
        scan = self._create_scan()
        params = {"part": "snippet", "id": "cached-video"}
        now = db.utc_now()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO niche_v2_api_cache
                    (cache_key, endpoint, response_json, captured_at, expires_at)
                VALUES (?, 'videos', '{"items":[]}', ?, '2099-01-01T00:00:00+00:00')
                """,
                (niche._cache_key("videos", params), now),
            )
        with patch.object(niche, "create_proxy_opener") as opener:
            result = niche._cached_api_json(
                scan["id"], "videos", params, token="secret",
                proxy="http://127.0.0.1:9000", deadline=time.monotonic() + 10,
            )
        self.assertEqual(result, {"items": []})
        opener.assert_not_called()
        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["quotaSpent"], 0)
        self.assertEqual(refreshed["callLedger"]["attempts"], 0)
        self.assertEqual(refreshed["callLedger"]["cacheHits"], 1)

    def test_expired_deadline_does_not_charge_or_start_network(self):
        scan = self._create_scan()
        with patch.object(niche, "create_proxy_opener") as opener:
            with self.assertRaises(niche.ScanDeadlineExceeded):
                niche._cached_api_json(
                    scan["id"],
                    "videos",
                    {"part": "snippet", "id": "deadline-video"},
                    token="secret",
                    proxy="http://127.0.0.1:9000",
                    deadline=time.monotonic() - 1,
                )
        opener.assert_not_called()
        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["quotaSpent"], 0)
        self.assertEqual(refreshed["callLedger"]["attempts"], 0)

    def test_non_retryable_404_is_charged_once_and_safely_structured(self):
        scan = self._create_scan()

        class NotFoundOpener:
            def open(self, request, timeout):
                body = io.BytesIO(
                    json.dumps({"error": {"errors": [{"reason": "video chart/not found"}]}}).encode()
                )
                raise urllib.error.HTTPError(request.full_url, 404, "not found", None, body)

        with patch.object(niche, "create_proxy_opener", return_value=NotFoundOpener()):
            with self.assertRaises(niche.UpstreamAPIError) as raised:
                niche._cached_api_json(
                    scan["id"], "videos", {"part": "snippet", "chart": "mostPopular"},
                    token="secret-token-must-not-leak", proxy="http://127.0.0.1:9000",
                    deadline=time.monotonic() + 10,
                )
        self.assertEqual(raised.exception.status, 404)
        self.assertEqual(raised.exception.attempts, 1)
        self.assertEqual(raised.exception.reason, "video_chart_not_found")
        self.assertNotIn("secret-token-must-not-leak", str(raised.exception))
        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["quotaSpent"], 1)
        self.assertEqual(refreshed["callLedger"]["failedCalls"], 1)
        self.assertEqual(refreshed["callLedger"]["retryCalls"], 0)

    def test_auth_errors_do_not_retry_and_rate_limit_retries_twice(self):
        class ErrorOpener:
            def __init__(self, status, reason):
                self.status = status
                self.reason = reason

            def open(self, request, timeout):
                body = io.BytesIO(
                    json.dumps({"error": {"errors": [{"reason": self.reason}]}}).encode()
                )
                raise urllib.error.HTTPError(request.full_url, self.status, self.reason, None, body)

        for status, reason, expected_attempts in ((401, "authError", 1), (403, "forbidden", 1), (429, "rateLimitExceeded", 3)):
            with self.subTest(status=status):
                scan = self._create_scan(seeds=[f"status-{status}"])
                with patch.object(
                    niche, "create_proxy_opener", return_value=ErrorOpener(status, reason)
                ), patch.object(niche, "_bounded_backoff"):
                    with self.assertRaises(niche.UpstreamAPIError) as raised:
                        niche._cached_api_json(
                            scan["id"], "videos", {"part": "snippet", "id": f"status-{status}"},
                            token="secret", proxy="http://127.0.0.1:9000",
                            deadline=time.monotonic() + 10,
                        )
                self.assertEqual(raised.exception.attempts, expected_attempts)
                refreshed = niche.get_scan(scan["id"], include_opportunities=False)
                self.assertEqual(refreshed["quotaSpent"], expected_attempts)
                self.assertEqual(refreshed["callLedger"]["failedCalls"], expected_attempts)
                self.assertEqual(refreshed["callLedger"]["retryCalls"], expected_attempts - 1)
                niche._release_quota(scan["id"])

    def test_per_scan_call_limits_block_before_an_extra_charge(self):
        scan = self._create_scan()
        ledger = dict(scan["callLedger"])
        ledger["searchCalls"] = niche.MAX_SEARCH_CALLS
        niche._update_scan(scan["id"], callLedger=ledger)
        with self.assertRaisesRegex(niche.NicheV2Error, "8 search.list"):
            niche._consume_api_attempt(scan["id"], "search", 100, is_retry=False)
        ledger["standardCalls"] = niche.MAX_STANDARD_CALLS
        niche._update_scan(scan["id"], callLedger=ledger)
        with self.assertRaisesRegex(niche.NicheV2Error, "80 standard"):
            niche._consume_api_attempt(scan["id"], "videos", 1, is_retry=False)
        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["quotaSpent"], 0)

    def test_quota_period_resets_at_pacific_midnight(self):
        before = dt.datetime(2026, 1, 2, 7, 59, tzinfo=dt.timezone.utc)
        after = dt.datetime(2026, 1, 2, 8, 1, tzinfo=dt.timezone.utc)
        self.assertEqual(niche._quota_period(before), "2026-01-01")
        self.assertEqual(niche._quota_period(after), "2026-01-02")

    def test_deadline_and_cancel_before_pipeline_start_are_bounded(self):
        scan = self._create_scan()
        with self.assertRaisesRegex(niche.NicheV2Error, "deadline"):
            niche._check_runtime(scan["id"], time.monotonic() - 1)
        niche._update_scan(scan["id"], cancel_requested=True)
        with niche._active_lock:
            niche._active_scans.add(scan["id"])
        niche._run_pipeline(scan["id"])
        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["status"], "cancelled")
        self.assertEqual(refreshed["stage"], "cancelled")
        self.assertEqual(refreshed["quotaReserved"], 0)
        self.assertEqual(refreshed["sourceStatus"]["youtubeData"], "not_run")
        self.assertEqual(refreshed["sourceStatus"]["formatVerification"], "not_run")
        with niche._active_lock:
            self.assertNotIn(scan["id"], niche._active_scans)

    def test_video_without_view_count_remains_unknown_instead_of_zero(self):
        self.assertIsNone(
            niche._video_from_api(
                {
                    "id": "missingview1",
                    "snippet": {
                        "channelId": "UC0000000000000000000001",
                        "title": "Missing upstream statistics",
                        "publishedAt": "2026-01-01T00:00:00Z",
                    },
                    "statistics": {},
                },
                content_format="long",
                source_groups=["query:test"],
                is_anchor=False,
            )
        )

    def test_verification_budget_exhaustion_reuses_checkpoint_as_partial(self):
        scan = self._create_scan(seeds=["travel"])
        checkpoint = {
            "verification": {
                "format": "long",
                "processedChannels": ["UC0000000000000000000001"],
                "successfulChannels": ["UC0000000000000000000001"],
                "verifiedFormatById": {"video-one01": "long"},
                "verificationSource": {"video-one01": "proxy_html"},
                "candidateVideos": 1,
                "unknownVideos": 0,
                "failures": 0,
                "proxyFailures": 0,
                "gpmFallbacks": 0,
                "capturedAt": db.utc_now(),
            }
        }
        niche._update_scan(scan["id"], checkpoint=checkpoint)
        scan = niche.get_scan(
            scan["id"], include_opportunities=False, include_checkpoint=True
        )
        source_items = [
            {
                "id": "video-one01",
                "snippet": {"channelId": "UC0000000000000000000001"},
                "statistics": {"viewCount": "1000"},
            },
            {
                "id": "video-two02",
                "snippet": {"channelId": "UC0000000000000000000002"},
                "statistics": {"viewCount": "900"},
            },
        ]
        groups = {
            "video-one01": {"query:travel"},
            "video-two02": {"query:travel"},
        }
        channel_items = [
            {
                "id": channel_id,
                "snippet": {"title": channel_id, "publishedAt": "2025-01-01T00:00:00Z"},
                "statistics": {"subscriberCount": "1000", "videoCount": "20", "viewCount": "50000"},
            }
            for channel_id in ("UC0000000000000000000001", "UC0000000000000000000002")
        ]
        video_items = [
            {
                "id": "video-one01",
                "snippet": {
                    "channelId": "UC0000000000000000000001",
                    "title": "Tokyo travel guide",
                    "publishedAt": "2026-11-01T00:00:00Z",
                    "liveBroadcastContent": "none",
                    "categoryId": "19",
                    "defaultLanguage": "ko",
                },
                "contentDetails": {"duration": "PT10M"},
                "statistics": {"viewCount": "1000"},
            }
        ]

        def batch_items(_scan_id, endpoint, _ids, _part, **_kwargs):
            return channel_items if endpoint == "channels" else video_items

        with patch.object(niche, "_batch_api_items", side_effect=batch_items), patch.object(
            niche.competitor_radar, "discover_videos"
        ) as radar:
            videos, channels, result = niche._collect_verified_videos(
                scan,
                source_items,
                groups,
                token="secret",
                proxy="http://127.0.0.1:9000",
                gpm_profile_id="gpm-1",
                deadline=time.monotonic() + 10,
                verification_deadline=time.monotonic() - 1,
            )

        radar.assert_not_called()
        self.assertEqual([item["video_id"] for item in videos], ["video-one01"])
        self.assertEqual(len(channels), 2)
        self.assertEqual(result["formatVerification"], "partial")
        self.assertEqual(result["budgetExhausted"], "1")
        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["callLedger"]["verification"]["verifiedVideos"], 1)
        self.assertEqual(refreshed["warnings"][0]["code"], "verification_budget_exhausted")

    def test_pipeline_classifies_missing_verified_format_evidence(self):
        scan = self._create_scan(seeds=["travel"])
        with patch.object(
            niche.youtube_comments, "access_token_for_channel", return_value="token"
        ), patch.object(
            niche,
            "_discover_sources",
            return_value=([{"id": "source-video"}], {"source-video": {"query:travel"}}, []),
        ), patch.object(
            niche,
            "_collect_verified_videos",
            return_value=([], [], {"formatVerification": "unavailable"}),
        ):
            niche._run_pipeline(scan["id"])

        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["status"], "failed")
        self.assertEqual(refreshed["failureCode"], "no_verified_format_evidence")
        self.assertEqual(refreshed["failedStage"], "format_verification")
        self.assertTrue(refreshed["retryable"])
        self.assertEqual(refreshed["sourceStatus"]["youtubeData"], "complete")
        self.assertEqual(refreshed["sourceStatus"]["formatVerification"], "failed")
        self.assertEqual(refreshed["sourceStatus"]["aiLabels"], "disabled_basic_mode")
        self.assertEqual(refreshed["quotaReserved"], 0)

    def test_pipeline_finalize_persists_result_json_and_completes(self):
        scan = self._create_scan(seeds=["travel"])
        verified_videos = [{"video_id": "source-video"}]
        with patch.object(
            niche.youtube_comments, "access_token_for_channel", return_value="token"
        ), patch.object(
            niche,
            "_discover_sources",
            return_value=([{"id": "source-video"}], {"source-video": {"query:travel"}}, []),
        ), patch.object(
            niche,
            "_collect_verified_videos",
            return_value=(verified_videos, [], {"formatVerification": "complete"}),
        ), patch.object(niche, "_persist_collection") as persist_collection, patch.object(
            niche, "_analyze", return_value=[]
        ):
            niche._run_pipeline(scan["id"])

        persist_collection.assert_called_once()
        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["status"], "completed")
        self.assertEqual(refreshed["stage"], "completed")
        self.assertEqual(refreshed["completionKind"], "complete")
        self.assertEqual(refreshed["quotaReserved"], 0)
        job = db.get_system_job(scan["jobId"])
        self.assertEqual(job["status"], "completed")
        self.assertEqual(
            job["result"],
            {
                "scan_id": scan["id"],
                "opportunity_count": 0,
                "completion_kind": "complete",
            },
        )

    def test_retry_rollback_keeps_terminal_state_user_data_and_warnings(self):
        scan = self._create_scan()
        niche._release_quota(scan["id"])
        now = db.utc_now()
        opportunity_id = "op-retry"
        niche._save_opportunity(
            {
                "id": opportunity_id, "scanId": scan["id"], "topicKey": "stable-topic",
                "label": "Travel", "contentFormat": "long", "groupingSource": "category",
                "score": None, "rawScore": None, "confidence": 0, "breakdown": {},
                "capturedAt": now, "expiresAt": "2099-01-01T00:00:00+00:00",
            },
            [],
        )
        niche.update_opportunity(
            opportunity_id, shortlisted=True, user_label="Keep me", notes="Do not lose this"
        )
        niche._record_source(
            scan["id"], source_type="mostPopular", source_key="category:19",
            status="unavailable",
            payload={"httpStatus": 404, "reason": "videoChartNotFound", "attempts": 1},
        )
        niche._update_scan(
            scan["id"], status="failed", stage="failed", progress=15,
            error="Nguồn tùy chọn lỗi", failure_code="videoChartNotFound",
            failure_retryable=1,
            sourceStatus={
                "youtubeData": "failed", "formatVerification": "not_run",
                "aiLabels": "disabled_basic_mode",
            },
        )
        ready = {
            "oauth": {"status": "complete"}, "proxy": {"status": "complete"},
            "gpm": {"status": "complete"}, "youtubeData": {"status": "complete"},
        }
        with patch.object(niche, "capabilities", return_value=ready), patch.object(
            niche, "start_scan", side_effect=RuntimeError("thread start failed")
        ):
            with self.assertRaisesRegex(RuntimeError, "thread start failed"):
                niche.resume_scan(scan["id"])
        refreshed = niche.get_scan(scan["id"], include_opportunities=True)
        self.assertEqual(refreshed["id"], scan["id"])
        self.assertEqual(refreshed["status"], "failed")
        self.assertEqual(refreshed["stage"], "failed")
        self.assertEqual(refreshed["quotaReserved"], 0)
        self.assertEqual(refreshed["warningCount"], 1)
        saved = refreshed["opportunities"][0]
        self.assertTrue(saved["shortlisted"])
        self.assertEqual(saved["userLabel"], "Keep me")
        self.assertEqual(saved["notes"], "Do not lose this")

    def test_retry_success_reuses_scan_id_reruns_preflight_and_keeps_user_data(self):
        scan = self._create_scan()
        niche._release_quota(scan["id"])
        now = db.utc_now()
        niche._save_opportunity(
            {
                "id": "op-retry-success", "scanId": scan["id"], "topicKey": "retry-topic",
                "label": "Retry topic", "contentFormat": "long", "groupingSource": "query",
                "score": None, "rawScore": None, "confidence": 0, "breakdown": {},
                "capturedAt": now, "expiresAt": "2099-01-01T00:00:00+00:00",
            },
            [],
        )
        niche.update_opportunity(
            "op-retry-success", shortlisted=True, user_label="Pinned", notes="Keep"
        )
        niche._record_source(
            scan["id"], source_type="search", source_key="query:travel",
            status="unavailable", payload={"httpStatus": 400, "reason": "badRequest", "attempts": 1},
        )
        niche._update_scan(
            scan["id"], status="failed", stage="failed", progress=15, error="Old error",
            failure_code="badRequest", failure_retryable=1,
            sourceStatus={
                "youtubeData": "failed", "formatVerification": "not_run",
                "aiLabels": "disabled_basic_mode",
            },
        )
        ready = {
            "oauth": {"status": "complete"}, "proxy": {"status": "complete"},
            "gpm": {"status": "complete"}, "youtubeData": {"status": "complete"},
        }
        with patch.object(niche, "capabilities", return_value=ready) as preflight, patch.object(
            niche, "start_scan", return_value=True
        ) as starter:
            retried = niche.resume_scan(scan["id"])
        self.assertEqual(retried["id"], scan["id"])
        self.assertEqual(retried["status"], "queued")
        self.assertEqual(retried["stage"], "resume")
        self.assertEqual(retried["quotaReserved"], 380)
        self.assertEqual(retried["warningCount"], 0)
        self.assertEqual(retried["opportunities"][0]["notes"], "Keep")
        self.assertTrue(retried["opportunities"][0]["shortlisted"])
        preflight.assert_called_once_with(self.channel_id)
        starter.assert_called_once_with(scan["id"], already_claimed=True)
        niche._release_quota(scan["id"])
        with niche._active_lock:
            niche._active_scans.discard(scan["id"])

    def test_failed_non_retryable_scan_cannot_be_resumed(self):
        scan = self._create_scan()
        niche._release_quota(scan["id"])
        niche._update_scan(
            scan["id"], status="failed", stage="failed", failed_stage="preflight",
            failure_code="proxy_isolation_failed", failure_retryable=0,
        )
        with self.assertRaises(niche.NicheV2Error) as raised:
            niche.resume_scan(scan["id"])
        self.assertEqual(raised.exception.code, "scan_not_retryable")
        self.assertEqual(raised.exception.stage, "preflight")
        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["status"], "failed")
        self.assertEqual(refreshed["quotaReserved"], 0)
        history = next(item for item in niche.list_scans() if item["id"] == scan["id"])
        self.assertFalse(history["retryable"])

    def test_approved_scan_cannot_retry_after_approval_is_disabled(self):
        scan = self._create_scan()
        niche._release_quota(scan["id"])
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                UPDATE niche_v2_scans
                SET analytics_mode = 'approved', status = 'failed', stage = 'failed',
                    failed_stage = 'format_verification', failure_retryable = 1
                WHERE id = ?
                """,
                (scan["id"],),
            )
        with patch.object(niche, "capabilities") as preflight:
            with self.assertRaises(niche.NicheV2Error) as raised:
                niche.resume_scan(scan["id"])
        self.assertEqual(raised.exception.code, "approval_disabled")
        self.assertEqual(raised.exception.stage, "preflight")
        preflight.assert_not_called()
        refreshed = niche.get_scan(scan["id"], include_opportunities=False)
        self.assertEqual(refreshed["quotaReserved"], 0)

    def test_basic_scan_remains_masked_after_global_approval_is_enabled(self):
        scan = self._create_scan()
        now = db.utc_now()
        niche._save_opportunity(
            {
                "id": "op-basic-mask", "scanId": scan["id"], "topicKey": "basic-topic",
                "label": "Basic topic", "summary": "AI label", "contentFormat": "long",
                "groupingSource": "query", "score": 88, "rawScore": 92, "band": "High",
                "confidence": 90, "trend": "Growing",
                "breakdown": {"signals": {"demand": 90}, "rawEvidence": {"totalViews": 1234}},
                "capturedAt": now, "expiresAt": "2099-01-01T00:00:00+00:00",
            },
            [],
        )
        niche.update_settings(
            analytics_approved=True,
            audit_reference="audit-case",
            confirmation_text=niche.APPROVAL_CONFIRMATION,
        )
        masked = niche.get_opportunity("op-basic-mask", include_evidence=False)
        self.assertIsNone(masked["score"])
        self.assertIsNone(masked["rawScore"])
        self.assertIsNone(masked["confidence"])
        self.assertEqual(masked["trend"], "")
        self.assertEqual(masked["summary"], "")
        self.assertNotIn("signals", masked["breakdown"])
        self.assertEqual(masked["breakdown"]["rawEvidence"]["totalViews"], 1234)

    def test_channels_with_same_oauth_identity_share_quota(self):
        now = db.utc_now()
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                """
                INSERT INTO youtube_channels (
                    channel_id, title, status, access_token_encrypted, gpm_profile_id,
                    gpm_proxy_info, oauth_client_id, created_at, updated_at
                ) VALUES (?, 'Second', 'connected', 'encrypted', 'gpm-2',
                          'http://127.0.0.1:9001', 'client-123.apps.googleusercontent.com', ?, ?)
                """,
                ("UC9999999999999999999999", now, now),
            )
            second_id = int(cursor.lastrowid)
        _channel, credential_key = niche._quota_context(self.channel_id)
        niche._reserve_quota(credential_key, 500)
        self.assertEqual(niche.quota_status(second_id)["reservedUnits"], 500)

    def test_api_contract_and_routes(self):
        payload = main.NicheV2ScanCreate.model_validate(
            {
                "channelId": self.channel_id,
                "mode": "seed",
                "seeds": ["one", "two"],
                "regionCode": "VN",
                "languageCode": "vi",
                "marketTimezone": "Asia/Ho_Chi_Minh",
                "formats": ["long"],
            }
        )
        self.assertEqual(payload.channel_id, self.channel_id)
        self.assertEqual(payload.new_channel_max_age_days, 365)
        with self.assertRaises(ValidationError):
            main.NicheV2ScanCreate.model_validate(
                {"channelId": 1, "mode": "discover", "formats": ["long", "shorts"]}
            )
        with self.assertRaises(ValidationError):
            main.NicheV2ScanCreate.model_validate(
                {"channelId": 1, "mode": "discover", "formats": []}
            )
        with self.assertRaises(ValidationError):
            main.NicheV2ScanCreate.model_validate(
                {"channelId": 1, "mode": "seed", "seeds": [str(i) for i in range(6)], "formats": ["long"]}
            )
        paths = {route.path for route in main.app.routes if hasattr(route, "path")}
        expected = {
            "/api/niche-research/v2/capabilities",
            "/api/niche-research/v2/settings",
            "/api/niche-research/v2/scans",
            "/api/niche-research/v2/scans/{scan_id}/opportunities",
            "/api/niche-research/v2/opportunities/{opportunity_id}/handoff",
            "/api/niche-research/v2/watchlists/{watchlist_id}/refresh",
        }
        self.assertTrue(expected.issubset(paths))
        legacy_paths = {
            path
            for path in paths
            if path.startswith("/api/niche-research/")
            and not path.startswith("/api/niche-research/v2/")
        }
        self.assertEqual(legacy_paths, set())
        response = Response()
        with patch.object(niche, "capabilities", return_value={"ok": True}):
            self.assertEqual(main.get_niche_v2_capabilities(response, self.channel_id), {"ok": True})
        self.assertEqual(response.headers["cache-control"], "no-store")


if __name__ == "__main__":
    unittest.main()
