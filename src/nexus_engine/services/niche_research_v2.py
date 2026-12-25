"""Evidence-first, on-demand YouTube niche research v2.

The service deliberately separates public YouTube evidence from custom derived
analytics. Derived clusters and scores are only produced after an operator has
recorded an external YouTube audit approval. Every network request uses the
selected channel's proxy and every job is explicitly started by a user action.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import re
import sqlite3
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter, defaultdict
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from nexus_engine.services import competitor_radar, database as db, gpm_service, security_logging
from nexus_engine.services import youtube_comments
from nexus_engine.services.proxy_utils import create_proxy_opener, parse_proxy_url


logger = logging.getLogger(__name__)

YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
FORMULA_VERSION = "niche-opportunity-v1"
JOB_DEADLINE_SECONDS = 15 * 60
PREFLIGHT_BUDGET_SECONDS = 60
DISCOVERY_BUDGET_SECONDS = 5 * 60
VERIFICATION_BUDGET_SECONDS = 7 * 60
FINALIZATION_RESERVE_SECONDS = 2 * 60
CHANNEL_VERIFICATION_BUDGET_SECONDS = 45
VERIFICATION_METADATA_RESERVE_SECONDS = 60
PERSISTENCE_RESERVE_SECONDS = 10
MAX_AMBIGUOUS_WATCH_PAGES = 3
HTTP_TIMEOUT_SECONDS = 20
MAX_HTTP_RETRIES = 2
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_SEARCH_CALLS = 8
MAX_STANDARD_CALLS = 80
MAX_DAILY_UNITS = 2_000
MAX_CHANNELS = 30
MAX_CHANNELS_PER_FORMAT = 15
MAX_UPLOADS_PER_CHANNEL_FORMAT = 20
MAX_CLUSTER_VIDEOS = 500
EVIDENCE_TTL_DAYS = 30
DERIVED_TTL_DAYS = 36 * 31
SEARCH_CACHE_HOURS = 24
MIN_BASELINE_VIDEOS = 5
MIN_BREAKOUT_CHANNELS = 3
MIN_VERIFIED_VIDEOS = 15
MIN_ANCHOR_VIDEOS = 20
BREAKOUT_MULTIPLIER = 3.0
STRONG_BREAKOUT_MULTIPLIER = 5.0
CLUSTER_SIMILARITY_THRESHOLD = 0.40
APPROVAL_CONFIRMATION = "I_HAVE_YOUTUBE_AUDIT_APPROVAL"
ALLOWED_ENDPOINTS = {"videoCategories", "videos", "channels", "search"}

_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "cho", "cua", "của",
    "for", "from", "full", "how", "in", "is", "it", "la", "là", "mot", "một",
    "new", "nhung", "những", "of", "official", "on", "or", "short", "shorts",
    "tap", "tập", "that", "the", "this", "to", "trong", "tu", "từ", "va", "và",
    "video", "videos", "voi", "với", "what", "when", "why", "with", "youtube",
}

_active_lock = threading.Lock()
_active_scans: set[str] = set()


class NicheV2Error(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "niche_error",
        retryable: bool = False,
        stage: str = "",
    ) -> None:
        self.code = re.sub(r"[^A-Za-z0-9_.-]", "_", str(code or "niche_error"))[:80]
        self.retryable = bool(retryable)
        self.stage = str(stage or "")[:80]
        super().__init__(str(message))


class UpstreamAPIError(NicheV2Error):
    def __init__(
        self,
        endpoint: str,
        *,
        status: int = 0,
        reason: str = "upstream_unavailable",
        attempts: int = 1,
        retryable: bool = False,
    ) -> None:
        self.endpoint = str(endpoint)
        self.status = max(0, int(status or 0))
        self.reason = re.sub(r"[^A-Za-z0-9_.-]", "_", str(reason or "unknown"))[:80]
        self.attempts = max(1, int(attempts or 1))
        self.retryable = bool(retryable)
        status_text = f"HTTP {self.status}" if self.status else self.reason
        super().__init__(
            f"YouTube Data API {self.endpoint} không khả dụng sau "
            f"{self.attempts} lần thử ({status_text}; {self.reason}).",
            code=self.reason,
            retryable=self.retryable,
            stage="source_discovery",
        )

    def warning(self, *, source_type: str, source_key: str) -> dict:
        return {
            "source": str(source_type),
            "sourceKey": str(source_key),
            "status": "unavailable" if self.status in {400, 404} else "failed",
            "httpStatus": self.status or None,
            "reason": self.reason,
            "attempts": self.attempts,
        }


class ScanCanceled(NicheV2Error):
    def __init__(self, message: str = "Scan đã được hủy theo yêu cầu.") -> None:
        super().__init__(message, code="cancelled", retryable=True)


class ScanDeadlineExceeded(NicheV2Error):
    def __init__(self, *, stage: str = "") -> None:
        super().__init__(
            "Niche Research đã vượt deadline 15 phút.",
            code="deadline_exceeded",
            retryable=True,
            stage=stage,
        )


def _connect(*, immediate: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(db.DB_PATH), timeout=30, isolation_level=None if immediate else "DEFERRED"
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _json(value: Any, fallback: Any) -> Any:
    try:
        decoded = json.loads(value or "")
    except (TypeError, json.JSONDecodeError):
        return fallback
    return decoded if isinstance(decoded, type(fallback)) else fallback


def _parse_time(value: Any) -> dt.datetime | None:
    cleaned = str(value or "").strip()
    if not cleaned:
        return None
    try:
        parsed = dt.datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _iso_after(*, days: int = 0, hours: int = 0) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days, hours=hours)).isoformat()


def _age_days(value: Any, *, now: dt.datetime | None = None) -> float:
    parsed = _parse_time(value)
    if not parsed:
        return 0.0
    current = now or dt.datetime.now(dt.timezone.utc)
    return max(0.0, (current - parsed).total_seconds() / 86400.0)


def _percentile(values: Iterable[float], percentile: float) -> float:
    clean = sorted(float(value) for value in values if math.isfinite(float(value)))
    if not clean:
        return 0.0
    if len(clean) == 1:
        return clean[0]
    position = max(0.0, min(1.0, percentile)) * (len(clean) - 1)
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return clean[lower]
    weight = position - lower
    return clean[lower] * (1.0 - weight) + clean[upper] * weight


def percentile_rank(values: Iterable[float], value: float) -> float:
    clean = sorted(float(item) for item in values if math.isfinite(float(item)))
    if not clean:
        return 0.0
    below = sum(1 for item in clean if item < value)
    equal = sum(1 for item in clean if item == value)
    return max(0.0, min(1.0, (below + 0.5 * equal) / len(clean)))


def _clamp(value: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
    return max(minimum, min(maximum, float(value)))


def score_catalog() -> dict:
    return {
        "name": "Niche Opportunity",
        "formulaVersion": FORMULA_VERSION,
        "policyUrl": "https://developers.google.com/youtube/terms/derived-metrics-policy",
        "weights": {"demand": 45, "supplyGap": 35, "newcomerProof": 20},
        "confidenceWeights": {
            "sampleSize": 25,
            "baselineCompleteness": 20,
            "formatVerification": 20,
            "languageEvidence": 15,
            "sourceDiversity": 10,
            "temporalHistory": 10,
        },
        "thresholds": {
            "breakout": BREAKOUT_MULTIPLIER,
            "strongBreakout": STRONG_BREAKOUT_MULTIPLIER,
            "breakoutChannels": MIN_BREAKOUT_CHANNELS,
            "verifiedVideos": MIN_VERIFIED_VIDEOS,
            "anchorVideos": MIN_ANCHOR_VIDEOS,
            "confidence": 60,
        },
        "bands": [
            {"minimum": 75, "label": "High"},
            {"minimum": 55, "label": "Promising"},
            {"minimum": 40, "label": "Watch"},
            {"minimum": 0, "label": "Weak"},
        ],
        "basicMode": (
            "Chỉ hiển thị evidence gốc và thống kê đơn giản. Custom score, trend, "
            "outlier label và AI naming bị khóa cho đến khi có audit approval."
        ),
    }


def calculate_opportunity_score(
    *,
    demand: float,
    supply_gap: float,
    newcomer_proof: float,
    demand_gate: float,
    confidence: float,
    approved: bool,
    breakout_channels: int,
    verified_videos: int,
    anchor_videos: int,
) -> dict:
    components = {
        "demand": _clamp(demand),
        "supplyGap": _clamp(supply_gap),
        "newcomerProof": _clamp(newcomer_proof),
    }
    if any(value <= 0 for value in components.values()):
        geometric = 0.0
    else:
        geometric = (
            components["demand"] ** 0.45
            * components["supplyGap"] ** 0.35
            * components["newcomerProof"] ** 0.20
        )
    raw_score = round(100.0 * geometric * _clamp(demand_gate), 2)
    confidence_value = _clamp(confidence)
    hidden_reasons: list[str] = []
    if not approved:
        hidden_reasons.append("Chưa xác nhận YouTube audit approval")
    if breakout_channels < MIN_BREAKOUT_CHANNELS:
        hidden_reasons.append(f"Cần ít nhất {MIN_BREAKOUT_CHANNELS} breakout channels")
    if verified_videos < MIN_VERIFIED_VIDEOS:
        hidden_reasons.append(f"Cần ít nhất {MIN_VERIFIED_VIDEOS} video đã xác minh")
    if anchor_videos < MIN_ANCHOR_VIDEOS:
        hidden_reasons.append(f"Cần ít nhất {MIN_ANCHOR_VIDEOS} anchor videos")
    if confidence_value < 0.60:
        hidden_reasons.append("Confidence dưới 60%")
    score = None if hidden_reasons else round(raw_score * confidence_value, 2)
    band = ""
    if score is not None:
        band = "High" if score >= 75 else "Promising" if score >= 55 else "Watch" if score >= 40 else "Weak"
    return {
        "score": score,
        "rawScore": raw_score if approved else None,
        "band": band,
        "confidence": round(confidence_value * 100.0, 2) if approved else 0.0,
        "scoreHiddenReason": "; ".join(hidden_reasons),
        "components": {key: round(value * 100.0, 2) for key, value in components.items()} if approved else {},
    }


def classify_trend(
    recent_views_per_day: Iterable[float],
    prior_views_per_day: Iterable[float],
    *,
    newcomer_share: float,
    top_three_share: float,
) -> str:
    recent = [float(value) for value in recent_views_per_day]
    prior = [float(value) for value in prior_views_per_day]
    if len(recent) < 20 or len(prior) < 20:
        return "Insufficient data"
    prior_median = statistics.median(prior)
    if prior_median <= 0:
        return "Insufficient data"
    ratio = statistics.median(recent) / prior_median
    if ratio <= 0.80:
        return "Cooling"
    if ratio >= 1.20 and newcomer_share >= 0.20:
        return "Growing"
    if newcomer_share < 0.10 and top_three_share >= 0.65:
        return "Saturated"
    return "Stable"


def stable_topic_key(
    terms: Iterable[str], *, region_code: str, language_code: str, content_format: str
) -> str:
    normalized = sorted({term.strip().casefold() for term in terms if term.strip()})[:12]
    raw = "|".join([region_code.upper(), language_code.casefold(), content_format, *normalized])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _tokens(value: str) -> list[str]:
    words = re.findall(r"[\wÀ-ỹ]+", str(value or "").casefold(), flags=re.UNICODE)
    clean = [word for word in words if len(word) >= 3 and word not in _STOPWORDS and not word.isdigit()]
    grams = list(clean)
    for size in (2, 3):
        grams.extend(" ".join(clean[index : index + size]) for index in range(max(0, len(clean) - size + 1)))
    return grams[:80]


def cluster_breakout_videos(videos: list[dict]) -> list[dict]:
    bounded = videos[:MAX_CLUSTER_VIDEOS]
    if len(bounded) < MIN_BREAKOUT_CHANNELS:
        return []
    documents = [Counter(_tokens(f"{item.get('title', '')} {' '.join(item.get('tags') or [])}")) for item in bounded]
    document_frequency: Counter[str] = Counter()
    for document in documents:
        document_frequency.update(document.keys())
    vectors: list[dict[str, float]] = []
    for document in documents:
        vector: dict[str, float] = {}
        for term, frequency in document.items():
            inverse = math.log((1 + len(documents)) / (1 + document_frequency[term])) + 1.0
            vector[term] = (1.0 + math.log(frequency)) * inverse
        norm = math.sqrt(sum(value * value for value in vector.values())) or 1.0
        vectors.append({term: value / norm for term, value in vector.items()})

    parent = list(range(len(bounded)))

    def find(index: int) -> int:
        for _ in range(len(parent) + 1):
            if parent[index] == index:
                return index
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for left in range(len(vectors)):
        for right in range(left + 1, len(vectors)):
            shared = set(vectors[left]).intersection(vectors[right])
            similarity = sum(vectors[left][term] * vectors[right][term] for term in shared)
            if similarity >= CLUSTER_SIMILARITY_THRESHOLD:
                union(left, right)

    grouped: dict[int, list[dict]] = defaultdict(list)
    for index, video in enumerate(bounded):
        grouped[find(index)].append(video)
    clusters: list[dict] = []
    for members in grouped.values():
        channels = {str(item.get("channel_id") or "") for item in members if item.get("channel_id")}
        if len(channels) < MIN_BREAKOUT_CHANNELS:
            continue
        term_channels: dict[str, set[str]] = defaultdict(set)
        for item in members:
            channel_id = str(item.get("channel_id") or "")
            for term in set(_tokens(str(item.get("title") or ""))):
                term_channels[term].add(channel_id)
        shared_terms = [
            term for term, term_channel_ids in sorted(
                term_channels.items(), key=lambda pair: (-len(pair[1]), -len(pair[0]), pair[0])
            )
            if len(term_channel_ids) >= MIN_BREAKOUT_CHANNELS
        ][:8]
        if not shared_terms:
            continue
        clusters.append({"videos": members, "channels": sorted(channels), "terms": shared_terms})
    return sorted(clusters, key=lambda item: (-len(item["channels"]), -len(item["videos"]), item["terms"]))


def _decode_scan(row: sqlite3.Row | None) -> dict | None:
    if not row:
        return None
    item = dict(row)
    for column, target, fallback in (
        ("formats_json", "formats", []),
        ("seeds_json", "seeds", []),
        ("source_status_json", "sourceStatus", {}),
        ("call_ledger_json", "callLedger", {}),
        ("checkpoint_json", "checkpoint", {}),
    ):
        item[target] = _json(item.pop(column, None), fallback)
    item["cancelRequested"] = bool(item.pop("cancel_requested", 0))
    item["retryable"] = bool(item.pop("failure_retryable", 0))
    item.pop("quota_credential_key", None)
    for source, target in (
        ("job_id", "jobId"), ("channel_id", "channelId"), ("region_code", "regionCode"),
        ("language_code", "languageCode"), ("market_timezone", "marketTimezone"),
        ("published_within_days", "publishedWithinDays"),
        ("new_channel_max_age_days", "newChannelMaxAgeDays"),
        ("small_channel_max_subscribers", "smallChannelMaxSubscribers"),
        ("analytics_mode", "analyticsMode"), ("formula_version", "formulaVersion"),
        ("quota_reserved", "quotaReserved"), ("quota_spent", "quotaSpent"),
        ("failure_code", "failureCode"), ("failed_stage", "failedStage"),
        ("completion_kind", "completionKind"),
        ("started_at", "startedAt"), ("finished_at", "finishedAt"),
        ("expires_at", "expiresAt"), ("created_at", "createdAt"), ("updated_at", "updatedAt"),
    ):
        item[target] = item.pop(source, None)
    return item


def _decode_opportunity(row: sqlite3.Row | None, *, include_evidence: bool = False) -> dict | None:
    if not row:
        return None
    item = dict(row)
    item["breakdown"] = _json(item.pop("breakdown_json", None), {})
    item["handoff"] = _json(item.pop("handoff_json", None), {})
    item["shortlisted"] = bool(item.get("shortlisted"))
    for source, target in (
        ("scan_id", "scanId"), ("topic_key", "topicKey"), ("content_format", "contentFormat"),
        ("grouping_source", "groupingSource"), ("raw_score", "rawScore"),
        ("score_hidden_reason", "scoreHiddenReason"),
        ("sample_video_count", "sampleVideoCount"), ("sample_channel_count", "sampleChannelCount"),
        ("user_label", "userLabel"), ("captured_at", "capturedAt"),
        ("expires_at", "expiresAt"), ("created_at", "createdAt"), ("updated_at", "updatedAt"),
    ):
        item[target] = item.pop(source, None)
    if include_evidence:
        conn = _connect()
        rows = conn.execute(
            "SELECT * FROM niche_v2_evidence WHERE opportunity_id = ? ORDER BY id", (item["id"],)
        ).fetchall()
        conn.close()
        evidence = []
        for evidence_row in rows:
            value = dict(evidence_row)
            value["payload"] = _json(value.pop("payload_json", None), {})
            for source, target in (("opportunity_id", "opportunityId"), ("evidence_type", "evidenceType"), ("video_id", "videoId"), ("channel_id", "channelId"), ("captured_at", "capturedAt"), ("expires_at", "expiresAt")):
                value[target] = value.pop(source, None)
            evidence.append(value)
        item["evidence"] = evidence
    return _mask_derived_if_unapproved(item)


def _mask_derived_if_unapproved(item: dict) -> dict:
    scan_id = str(item.get("scanId") or "")
    conn = _connect()
    scan_row = conn.execute(
        "SELECT analytics_mode FROM niche_v2_scans WHERE id = ?", (scan_id,)
    ).fetchone() if scan_id else None
    conn.close()
    scan_approved = bool(scan_row and str(scan_row["analytics_mode"]) == "approved")
    if scan_approved and get_settings().get("analyticsApproved"):
        return item
    masked = dict(item)
    masked.update(
        {
            "score": None,
            "rawScore": None,
            "band": "",
            "confidence": None,
            "trend": "",
            "scoreHiddenReason": "Chế độ Basic: chưa xác nhận YouTube audit approval",
        }
    )
    breakdown = dict(masked.get("breakdown") or {})
    masked["breakdown"] = {"rawEvidence": breakdown.get("rawEvidence") or {}}
    masked["summary"] = ""
    return masked


def get_settings() -> dict:
    conn = _connect()
    row = conn.execute("SELECT * FROM niche_v2_settings WHERE id = 1").fetchone()
    conn.close()
    if not row:
        raise NicheV2Error("Niche Research v2 chưa được khởi tạo database.")
    item = dict(row)
    return {
        "analyticsApproved": bool(item.get("analytics_approved")),
        "auditReference": str(item.get("audit_reference") or ""),
        "confirmedAt": str(item.get("confirmed_at") or ""),
        "aiLabelsEnabled": bool(item.get("ai_labels_enabled")),
        "defaultRegionCode": str(item.get("default_region_code") or "VN"),
        "defaultLanguageCode": str(item.get("default_language_code") or "vi"),
        "defaultMarketTimezone": str(item.get("default_market_timezone") or "Asia/Ho_Chi_Minh"),
        "policyUrl": "https://developers.google.com/youtube/terms/derived-metrics-policy",
        "approvalConfirmation": APPROVAL_CONFIRMATION,
        "updatedAt": str(item.get("updated_at") or ""),
    }


def update_settings(
    *,
    analytics_approved: bool | None = None,
    audit_reference: str | None = None,
    confirmation_text: str = "",
    purge_derived: bool = False,
    ai_labels_enabled: bool | None = None,
    default_region_code: str | None = None,
    default_language_code: str | None = None,
    default_market_timezone: str | None = None,
) -> dict:
    current = get_settings()
    requested_approved = current["analyticsApproved"] if analytics_approved is None else bool(analytics_approved)
    reference = current["auditReference"] if audit_reference is None else str(audit_reference or "").strip()[:240]
    if requested_approved and not current["analyticsApproved"]:
        if confirmation_text != APPROVAL_CONFIRMATION or not reference:
            raise NicheV2Error(
                "Cần nhập audit reference và xác nhận chính xác rằng YouTube đã phê duyệt custom analytics."
            )
    if current["analyticsApproved"] and not requested_approved and not purge_derived:
        raise NicheV2Error(
            "Tắt approval cần purgeDerived=true để xóa derived metrics; notes và watchlist vẫn được giữ."
        )
    region = str(default_region_code or current["defaultRegionCode"]).strip().upper()
    language = str(default_language_code or current["defaultLanguageCode"]).strip().casefold()
    timezone_name = str(default_market_timezone or current["defaultMarketTimezone"]).strip()
    if not re.fullmatch(r"[A-Z]{2}", region):
        raise NicheV2Error("regionCode phải là mã quốc gia ISO gồm 2 ký tự.")
    if not re.fullmatch(r"[a-z]{2,8}(?:-[a-z0-9]{2,8})?", language):
        raise NicheV2Error("languageCode không hợp lệ.")
    try:
        ZoneInfo(timezone_name)
    except Exception as exc:
        raise NicheV2Error("marketTimezone không phải IANA timezone hợp lệ.") from exc
    now = db.utc_now()
    conn = _connect(immediate=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        confirmed_at = current["confirmedAt"]
        if requested_approved and not current["analyticsApproved"]:
            confirmed_at = now
        if not requested_approved:
            confirmed_at = ""
            reference = ""
        conn.execute(
            """
            UPDATE niche_v2_settings
            SET analytics_approved = ?, audit_reference = ?, confirmed_at = ?,
                ai_labels_enabled = ?, default_region_code = ?, default_language_code = ?,
                default_market_timezone = ?, updated_at = ?
            WHERE id = 1
            """,
            (
                1 if requested_approved else 0,
                reference,
                confirmed_at,
                1 if (current["aiLabelsEnabled"] if ai_labels_enabled is None else ai_labels_enabled) else 0,
                region,
                language,
                timezone_name,
                now,
            ),
        )
        if current["analyticsApproved"] and not requested_approved:
            conn.execute(
                """
                UPDATE niche_v2_opportunities
                SET score = NULL, raw_score = NULL, band = '', confidence = 0,
                    trend = '', summary = '', breakdown_json = '{}',
                    score_hidden_reason = ?, updated_at = ?
                """,
                ("Chế độ Basic: approval đã bị tắt", now),
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return get_settings()


def _quota_period(now: dt.datetime | None = None) -> str:
    current = now or dt.datetime.now(dt.timezone.utc)
    return current.astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat()


def _credential_key(channel: dict) -> str:
    identity = str(channel.get("oauth_client_id") or "").strip().casefold()
    if not identity or identity == "none":
        raise NicheV2Error("Kênh chưa có OAuth client identity; hãy kết nối lại kênh trước khi scan.")
    return hashlib.sha256(f"youtube-oauth-client:{identity}".encode("utf-8")).hexdigest()


def _ensure_credential_ledger(channel: dict, credential_key: str) -> None:
    period = _quota_period()
    identity = str(channel.get("oauth_client_id") or "").strip().casefold()
    conn = _connect(immediate=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT 1 FROM niche_v2_credential_quota_ledger WHERE period_key = ? AND credential_key = ?",
            (period, credential_key),
        ).fetchone()
        if not existing:
            legacy = conn.execute(
                """
                SELECT COALESCE(SUM(q.used_units), 0) AS used_units
                FROM niche_v2_quota_ledger q
                JOIN youtube_channels c ON c.id = q.channel_id
                WHERE q.period_key = ? AND LOWER(TRIM(c.oauth_client_id)) = ?
                """,
                (period, identity),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO niche_v2_credential_quota_ledger
                    (period_key, credential_key, used_units, reserved_units, updated_at)
                VALUES (?, ?, ?, 0, ?)
                """,
                (period, credential_key, int(legacy["used_units"] or 0), db.utc_now()),
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _quota_context(channel_id: int) -> tuple[dict, str]:
    channel = db.get_youtube_channel(int(channel_id), include_tokens=True)
    if not channel:
        raise NicheV2Error("Không tìm thấy kênh YouTube.")
    credential_key = _credential_key(channel)
    _ensure_credential_ledger(channel, credential_key)
    return channel, credential_key


def quota_status(channel_id: int) -> dict:
    _channel, credential_key = _quota_context(channel_id)
    period = _quota_period()
    conn = _connect()
    row = conn.execute(
        "SELECT used_units, reserved_units FROM niche_v2_credential_quota_ledger "
        "WHERE period_key = ? AND credential_key = ?",
        (period, credential_key),
    ).fetchone()
    conn.close()
    used = int(row["used_units"] or 0) if row else 0
    reserved = int(row["reserved_units"] or 0) if row else 0
    return {
        "period": period,
        "usedUnits": used,
        "reservedUnits": reserved,
        "remainingUnits": max(0, MAX_DAILY_UNITS - used - reserved),
        "dailyLimit": MAX_DAILY_UNITS,
    }


def _estimated_reservation(mode: str, seeds: list[str]) -> int:
    logical_calls = MAX_SEARCH_CALLS if mode == "discover" else max(1, len(seeds))
    search_calls = min(MAX_SEARCH_CALLS, logical_calls * (MAX_HTTP_RETRIES + 1))
    return min(MAX_DAILY_UNITS, search_calls * 100 + MAX_STANDARD_CALLS)


def _reserve_quota(credential_key: str, units: int) -> None:
    period = _quota_period()
    now = db.utc_now()
    conn = _connect(immediate=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT used_units, reserved_units FROM niche_v2_credential_quota_ledger "
            "WHERE period_key = ? AND credential_key = ?",
            (period, credential_key),
        ).fetchone()
        used = int(row["used_units"] or 0) if row else 0
        reserved = int(row["reserved_units"] or 0) if row else 0
        if used + reserved + units > MAX_DAILY_UNITS:
            raise NicheV2Error(
                f"Quota Niche còn {max(0, MAX_DAILY_UNITS - used - reserved)} unit, không đủ reserve {units} unit."
            )
        conn.execute(
            """
            INSERT INTO niche_v2_credential_quota_ledger
                (period_key, credential_key, used_units, reserved_units, updated_at)
            VALUES (?, ?, 0, ?, ?)
            ON CONFLICT(period_key, credential_key) DO UPDATE SET
                reserved_units = reserved_units + excluded.reserved_units,
                updated_at = excluded.updated_at
            """,
            (period, credential_key, int(units), now),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _consume_api_attempt(scan_id: str, endpoint: str, units: int, *, is_retry: bool) -> None:
    period = _quota_period()
    conn = _connect(immediate=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        scan = conn.execute(
            "SELECT quota_credential_key, quota_reserved, call_ledger_json FROM niche_v2_scans WHERE id = ?",
            (scan_id,),
        ).fetchone()
        if not scan:
            raise NicheV2Error("Không tìm thấy scan để ghi quota.")
        credential_key = str(scan["quota_credential_key"] or "")
        if not credential_key:
            raise NicheV2Error("Scan chưa được gắn OAuth credential quota key.")
        ledger = _json(scan["call_ledger_json"], {})
        counter = "searchCalls" if endpoint == "search" else "standardCalls"
        limit = MAX_SEARCH_CALLS if endpoint == "search" else MAX_STANDARD_CALLS
        if int(ledger.get(counter) or 0) >= limit:
            raise NicheV2Error(
                "Đã dùng hết giới hạn 8 search.list calls của scan."
                if endpoint == "search" else "Đã dùng hết giới hạn 80 standard API calls của scan."
            )
        row = conn.execute(
            "SELECT used_units, reserved_units FROM niche_v2_credential_quota_ledger "
            "WHERE period_key = ? AND credential_key = ?",
            (period, credential_key),
        ).fetchone()
        if (
            not row
            or int(row["used_units"] or 0) + int(units) > MAX_DAILY_UNITS
            or int(scan["quota_reserved"] or 0) < int(units)
        ):
            raise NicheV2Error("Đã chạm trần 2.000 quota unit/ngày của Niche Research.")
        ledger[counter] = int(ledger.get(counter) or 0) + 1
        ledger["attempts"] = int(ledger.get("attempts") or 0) + 1
        if is_retry:
            ledger["retryCalls"] = int(ledger.get("retryCalls") or 0) + 1
        endpoints = dict(ledger.get("endpoints") or {})
        endpoints[endpoint] = int(endpoints.get(endpoint) or 0) + 1
        ledger["endpoints"] = endpoints
        conn.execute(
            """
            UPDATE niche_v2_credential_quota_ledger
            SET used_units = used_units + ?, reserved_units = reserved_units - ?, updated_at = ?
            WHERE period_key = ? AND credential_key = ?
            """,
            (int(units), int(units), db.utc_now(), period, credential_key),
        )
        conn.execute(
            """
            UPDATE niche_v2_scans
            SET quota_spent = quota_spent + ?, quota_reserved = quota_reserved - ?,
                call_ledger_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (int(units), int(units), json.dumps(ledger), db.utc_now(), scan_id),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _record_failed_attempt(scan_id: str) -> None:
    conn = _connect(immediate=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT call_ledger_json FROM niche_v2_scans WHERE id = ?", (scan_id,)
        ).fetchone()
        if row:
            ledger = _json(row["call_ledger_json"], {})
            ledger["failedCalls"] = int(ledger.get("failedCalls") or 0) + 1
            conn.execute(
                "UPDATE niche_v2_scans SET call_ledger_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(ledger), db.utc_now(), scan_id),
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _record_cache_hit(scan_id: str) -> None:
    conn = _connect(immediate=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT call_ledger_json FROM niche_v2_scans WHERE id = ?", (scan_id,)
        ).fetchone()
        if row:
            ledger = _json(row["call_ledger_json"], {})
            ledger["cacheHits"] = int(ledger.get("cacheHits") or 0) + 1
            conn.execute(
                "UPDATE niche_v2_scans SET call_ledger_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(ledger), db.utc_now(), scan_id),
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _release_quota(scan_id: str) -> None:
    scan = get_scan(scan_id, include_opportunities=False, include_checkpoint=True)
    if not scan:
        return
    reserved = int(scan.get("quotaReserved") or 0)
    if reserved <= 0:
        return
    period = _quota_period()
    conn = _connect(immediate=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT quota_credential_key FROM niche_v2_scans WHERE id = ?", (scan_id,)
        ).fetchone()
        credential_key = str(row["quota_credential_key"] or "") if row else ""
        if not credential_key:
            raise NicheV2Error("Scan chưa được gắn OAuth credential quota key.")
        conn.execute(
            """
            UPDATE niche_v2_credential_quota_ledger
            SET reserved_units = MAX(0, reserved_units - ?), updated_at = ?
            WHERE period_key = ? AND credential_key = ?
            """,
            (reserved, db.utc_now(), period, credential_key),
        )
        conn.execute(
            "UPDATE niche_v2_scans SET quota_reserved = 0, updated_at = ? WHERE id = ?",
            (db.utc_now(), scan_id),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _proxy_endpoint(raw_proxy: Any) -> tuple[str, str, int] | None:
    normalized = parse_proxy_url(str(raw_proxy or ""))
    if not normalized:
        return None
    try:
        parsed = urllib.parse.urlsplit(normalized)
        if not parsed.hostname or not parsed.port:
            return None
        return parsed.scheme.casefold(), parsed.hostname.casefold(), int(parsed.port)
    except ValueError:
        return None


def _gpm_proxy_value(profile: dict) -> str:
    for key in ("raw_proxy", "proxy"):
        value = profile.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            host = str(value.get("host") or value.get("ip") or "").strip()
            port = str(value.get("port") or "").strip()
            user = str(value.get("username") or value.get("user") or "").strip()
            password = str(value.get("password") or value.get("pass") or "").strip()
            if host and port:
                return ":".join(part for part in (host, port, user, password) if part)
    host = str(profile.get("proxy_host") or profile.get("proxy_ip") or "").strip()
    port = str(profile.get("proxy_port") or "").strip()
    user = str(profile.get("proxy_user") or profile.get("proxy_username") or "").strip()
    password = str(profile.get("proxy_password") or "").strip()
    return ":".join(part for part in (host, port, user, password) if part) if host and port else ""


def _probe_preflight(channel: dict) -> dict[str, dict]:
    proxy = str(channel.get("gpm_proxy_info") or "").strip()
    profile_id = str(channel.get("gpm_profile_id") or "").strip()
    proxy_status = {"status": "unavailable", "required": True, "reason": "proxy_not_configured"}
    gpm_status = {"status": "unavailable", "required": True, "reason": "gpm_profile_not_configured"}
    oauth_status = {"status": "unavailable", "required": True, "reason": "oauth_not_connected"}

    proxy_endpoint = _proxy_endpoint(proxy)
    if proxy_endpoint:
        try:
            opener = create_proxy_opener(proxy, require_proxy=True)
            request = urllib.request.Request(
                "https://www.youtube.com/generate_204",
                headers={"Accept": "*/*", "User-Agent": "Nexus-Niche-Preflight/1.0"},
            )
            with opener.open(request, timeout=10) as response:
                response.read(1)
            proxy_status = {"status": "complete", "required": True, "reason": ""}
        except Exception:
            proxy_status["reason"] = "proxy_probe_failed"

    if profile_id:
        try:
            profile = gpm_service.get_gpm_profile_detail(profile_id)
            profile_endpoint = _proxy_endpoint(_gpm_proxy_value(profile))
            if not profile_endpoint:
                gpm_status["reason"] = "gpm_profile_proxy_missing"
            elif proxy_endpoint and profile_endpoint[1:] == proxy_endpoint[1:]:
                gpm_status = {"status": "complete", "required": True, "reason": ""}
            else:
                gpm_status["reason"] = "gpm_proxy_mismatch"
        except Exception:
            gpm_status["reason"] = "gpm_profile_unavailable"

    scope = str(channel.get("scope") or "")
    scope_ready = any(
        value.startswith("https://www.googleapis.com/auth/youtube")
        for value in re.split(r"[\s,]+", scope.strip())
        if value
    )
    token_configured = str(channel.get("status") or "") == "connected" and bool(
        channel.get("access_token_encrypted") or channel.get("refresh_token_encrypted")
    )
    if not scope_ready:
        oauth_status["reason"] = "youtube_scope_missing"
    elif token_configured and proxy_status["status"] == "complete":
        try:
            youtube_comments.access_token_for_channel(
                channel,
                _persist_refreshed_token,
                proxy=proxy,
            )
            oauth_status = {"status": "complete", "required": True, "reason": ""}
        except Exception:
            oauth_status["reason"] = "oauth_refresh_failed"

    return {"oauth": oauth_status, "proxy": proxy_status, "gpm": gpm_status}


def capabilities(channel_id: int) -> dict:
    channel = db.get_youtube_channel(int(channel_id), include_tokens=True)
    if not channel:
        raise NicheV2Error("Không tìm thấy kênh YouTube.")
    preflight = _probe_preflight(channel)
    try:
        _credential_key(channel)
        credential_ready = True
    except NicheV2Error:
        credential_ready = False
    settings = get_settings()
    quota = quota_status(int(channel_id)) if credential_ready else {
        "period": _quota_period(), "usedUnits": 0, "reservedUnits": 0,
        "remainingUnits": 0, "dailyLimit": MAX_DAILY_UNITS,
    }
    quota["reservationEstimates"] = {
        "discover": _estimated_reservation("discover", []),
        "validate": _estimated_reservation("validate", ["seed"]),
        "seedByCount": {
            str(count): _estimated_reservation("seed", ["seed"] * count)
            for count in range(1, 6)
        },
    }
    return {
        "channelId": int(channel_id),
        "oauth": preflight["oauth"] if credential_ready else {
            "status": "unavailable", "required": True, "reason": "oauth_client_identity_missing"
        },
        "proxy": preflight["proxy"],
        "gpm": preflight["gpm"],
        "youtubeData": {
            "status": "complete" if (
                credential_ready
                and preflight["oauth"]["status"] == "complete"
                and preflight["proxy"]["status"] == "complete"
            ) else "unavailable",
            "required": True,
            "reason": "" if (
                credential_ready
                and preflight["oauth"]["status"] == "complete"
                and preflight["proxy"]["status"] == "complete"
            ) else "youtube_data_preflight_failed",
        },
        "analytics": {
            "status": "complete" if settings["analyticsApproved"] else "basic",
            "required": False,
            "mode": "approved" if settings["analyticsApproved"] else "basic",
        },
        "aiLabels": {"status": "optional", "required": False},
        "quota": quota,
        "limits": {
            "searchCalls": MAX_SEARCH_CALLS,
            "standardCalls": MAX_STANDARD_CALLS,
            "channels": MAX_CHANNELS,
            "uploadsPerChannelFormat": MAX_UPLOADS_PER_CHANNEL_FORMAT,
            "deadlineSeconds": JOB_DEADLINE_SECONDS,
            "formatsPerScan": 1,
            "preflightBudgetSeconds": PREFLIGHT_BUDGET_SECONDS,
            "discoveryBudgetSeconds": DISCOVERY_BUDGET_SECONDS,
            "verificationBudgetSeconds": VERIFICATION_BUDGET_SECONDS,
            "finalizationReserveSeconds": FINALIZATION_RESERVE_SECONDS,
            "httpRetries": MAX_HTTP_RETRIES,
        },
        "checkedAt": db.utc_now(),
    }


def create_scan(
    *,
    channel_id: int,
    mode: str,
    region_code: str,
    language_code: str,
    market_timezone: str,
    formats: list[str],
    seeds: list[str],
    published_within_days: int,
    new_channel_max_age_days: int,
    small_channel_max_subscribers: int,
) -> dict:
    if mode not in {"discover", "seed", "validate"}:
        raise NicheV2Error("mode phải là discover, seed hoặc validate.")
    clean_formats = list(dict.fromkeys(str(value) for value in formats if value in {"long", "shorts"}))
    if len(clean_formats) != 1 or len(formats) != 1:
        raise NicheV2Error(
            "Mỗi scan phải chọn đúng một format Long-form hoặc Shorts.",
            code="invalid_format_selection",
        )
    clean_seeds = list(dict.fromkeys(str(value).strip() for value in seeds if str(value).strip()))[:5]
    if mode in {"seed", "validate"} and not clean_seeds:
        raise NicheV2Error("Seed/Validate cần ít nhất một keyword hoặc channel URL.")
    if mode == "validate":
        clean_seeds = clean_seeds[:1]
    region = str(region_code or "VN").upper()
    language = str(language_code or "vi").casefold()
    if not re.fullmatch(r"[A-Z]{2}", region):
        raise NicheV2Error("regionCode không hợp lệ.")
    try:
        ZoneInfo(str(market_timezone))
    except Exception as exc:
        raise NicheV2Error("marketTimezone không hợp lệ.") from exc
    preflight = capabilities(int(channel_id))
    unavailable = [
        key for key in ("oauth", "proxy", "gpm", "youtubeData")
        if preflight[key]["status"] != "complete"
    ]
    if unavailable:
        raise NicheV2Error(
            f"Preflight chưa đạt: {', '.join(unavailable)}.",
            code="preflight_failed",
            stage="preflight",
        )
    _channel, credential_key = _quota_context(int(channel_id))
    reservation = _estimated_reservation(mode, clean_seeds)
    _reserve_quota(credential_key, reservation)
    scan_id = uuid.uuid4().hex
    job_id = f"niche-research-v2-{scan_id}"
    now = db.utc_now()
    settings = get_settings()
    source_status = {
        "youtubeData": "pending",
        "formatVerification": "pending",
        "aiLabels": "pending" if settings["analyticsApproved"] else "disabled_basic_mode",
    }
    call_ledger = {
        "searchCalls": 0, "standardCalls": 0, "attempts": 0,
        "failedCalls": 0, "retryCalls": 0, "cacheHits": 0, "endpoints": {},
        "verification": {
            "channelsPlanned": 0, "channelsProcessed": 0, "channelsSucceeded": 0,
            "candidateVideos": 0, "verifiedVideos": 0, "unknownVideos": 0,
            "proxyFailures": 0, "gpmFallbacks": 0, "lastHeartbeatAt": "",
        },
    }
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO niche_v2_scans (
                id, job_id, channel_id, mode, region_code, language_code, market_timezone,
                formats_json, seeds_json, published_within_days, new_channel_max_age_days,
                small_channel_max_subscribers, analytics_mode, formula_version, status, stage,
                progress, source_status_json, call_ledger_json, checkpoint_json, quota_reserved,
                quota_credential_key,
                expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'preflight', 0, ?, ?, '{}', ?, ?, ?, ?, ?)
            """,
            (
                scan_id, job_id, int(channel_id), mode, region, language, str(market_timezone),
                json.dumps(clean_formats), json.dumps(clean_seeds, ensure_ascii=False),
                max(30, min(365, int(published_within_days))),
                max(30, min(730, int(new_channel_max_age_days))),
                max(1_000, min(10_000_000, int(small_channel_max_subscribers))),
                "approved" if settings["analyticsApproved"] else "basic", FORMULA_VERSION,
                json.dumps(source_status), json.dumps(call_ledger),
                reservation, credential_key, _iso_after(days=EVIDENCE_TTL_DAYS), now, now,
            ),
        )
        conn.commit()
    except Exception:
        conn.close()
        # The scan row does not exist, so return its reservation directly.
        period = _quota_period()
        release_conn = _connect()
        release_conn.execute(
            "UPDATE niche_v2_credential_quota_ledger SET reserved_units = MAX(0, reserved_units - ?), "
            "updated_at = ? WHERE period_key = ? AND credential_key = ?",
            (reservation, db.utc_now(), period, credential_key),
        )
        release_conn.commit()
        release_conn.close()
        raise
    finally:
        if conn:
            conn.close()
    db.create_system_job(
        job_id=job_id,
        job_type="niche_research_v2",
        title=f"Niche Research v2 · {mode} · {region}/{language}",
        payload={"scan_id": scan_id, "channel_id": int(channel_id)},
        status="queued",
    )
    start_scan(scan_id)
    return get_scan(scan_id, include_opportunities=True) or {}


def _update_scan(scan_id: str, **changes: Any) -> dict | None:
    scalar = {
        "status", "stage", "progress", "error", "started_at", "finished_at", "expires_at",
        "cancel_requested", "quota_reserved", "quota_spent",
        "failure_code", "failure_retryable", "failed_stage", "completion_kind",
        "quota_credential_key",
    }
    json_fields = {"sourceStatus": "source_status_json", "callLedger": "call_ledger_json", "checkpoint": "checkpoint_json"}
    assignments: list[str] = []
    values: list[Any] = []
    for key, value in changes.items():
        if key in scalar:
            assignments.append(f"{key} = ?")
            values.append(1 if key == "cancel_requested" and value else 0 if key == "cancel_requested" else value)
        elif key in json_fields:
            assignments.append(f"{json_fields[key]} = ?")
            values.append(json.dumps(value or {}, ensure_ascii=False))
    if not assignments:
        return get_scan(scan_id, include_opportunities=False)
    assignments.append("updated_at = ?")
    values.extend([db.utc_now(), scan_id])
    conn = _connect()
    conn.execute(f"UPDATE niche_v2_scans SET {', '.join(assignments)} WHERE id = ?", values)
    conn.commit()
    conn.close()
    return get_scan(scan_id, include_opportunities=False)


def _record_source(
    scan_id: str,
    *,
    source_type: str,
    source_key: str,
    status: str,
    payload: dict | None = None,
) -> None:
    safe_payload = dict(payload or {})
    safe_payload.pop("rawError", None)
    safe_payload.pop("url", None)
    now = db.utc_now()
    conn = _connect(immediate=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM niche_v2_sources WHERE scan_id = ? AND source_type = ? AND source_key = ?",
            (scan_id, str(source_type), str(source_key)),
        )
        conn.execute(
            """
            INSERT INTO niche_v2_sources
                (scan_id, source_type, source_key, status, payload_json, captured_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scan_id, str(source_type), str(source_key), str(status),
                json.dumps(safe_payload, ensure_ascii=False), now,
                _iso_after(days=EVIDENCE_TTL_DAYS),
            ),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _source_warnings(scan_id: str) -> list[dict]:
    conn = _connect()
    rows = conn.execute(
        """
        SELECT source_type, source_key, status, payload_json
        FROM niche_v2_sources
        WHERE scan_id = ? AND status IN ('unavailable', 'unknown', 'failed')
        ORDER BY id
        """,
        (scan_id,),
    ).fetchall()
    conn.close()
    warnings: list[dict] = []
    for row in rows:
        payload = _json(row["payload_json"], {})
        warnings.append(
            {
                "source": str(row["source_type"]),
                "sourceKey": str(row["source_key"]),
                "status": str(row["status"]),
                "httpStatus": payload.get("httpStatus"),
                "code": str(payload.get("code") or payload.get("reason") or "source_unavailable")[:80],
                "reason": str(payload.get("reason") or "source_unavailable")[:80],
                "attempts": max(1, int(payload.get("attempts") or 1)),
            }
        )
    return warnings


def get_scan(
    scan_id: str, *, include_opportunities: bool = True, include_checkpoint: bool = False
) -> dict | None:
    conn = _connect()
    row = conn.execute("SELECT * FROM niche_v2_scans WHERE id = ?", (scan_id,)).fetchone()
    conn.close()
    item = _decode_scan(row)
    if not item:
        return None
    if not include_checkpoint:
        item.pop("checkpoint", None)
    warnings = _source_warnings(scan_id)
    item["warnings"] = warnings
    item["warningCount"] = len(warnings)
    if include_opportunities:
        item["opportunities"] = list_opportunities(scan_id)
    return item


def list_scans(*, limit: int = 50) -> list[dict]:
    purge_expired_data()
    conn = _connect()
    rows = conn.execute(
        "SELECT * FROM niche_v2_scans ORDER BY created_at DESC LIMIT ?", (max(1, min(200, int(limit))),)
    ).fetchall()
    conn.close()
    items = []
    for row in rows:
        value = _decode_scan(row) or {}
        value.pop("checkpoint", None)
        value["warningCount"] = len(_source_warnings(str(value.get("id") or "")))
        value.pop("warnings", None)
        items.append(value)
    return items


def list_opportunities(scan_id: str) -> list[dict]:
    conn = _connect()
    rows = conn.execute(
        """
        SELECT * FROM niche_v2_opportunities
        WHERE scan_id = ?
        ORDER BY score IS NULL, score DESC, sample_channel_count DESC, label
        """,
        (scan_id,),
    ).fetchall()
    conn.close()
    return [_decode_opportunity(row, include_evidence=False) or {} for row in rows]


def get_opportunity(opportunity_id: str, *, include_evidence: bool = True) -> dict | None:
    conn = _connect()
    row = conn.execute("SELECT * FROM niche_v2_opportunities WHERE id = ?", (opportunity_id,)).fetchone()
    conn.close()
    return _decode_opportunity(row, include_evidence=include_evidence)


def update_opportunity(
    opportunity_id: str, *, shortlisted: bool | None = None, user_label: str | None = None, notes: str | None = None
) -> dict:
    if not get_opportunity(opportunity_id, include_evidence=False):
        raise NicheV2Error("Không tìm thấy opportunity.")
    assignments: list[str] = []
    values: list[Any] = []
    if shortlisted is not None:
        assignments.append("shortlisted = ?")
        values.append(1 if shortlisted else 0)
    if user_label is not None:
        assignments.append("user_label = ?")
        values.append(str(user_label)[:120])
    if notes is not None:
        assignments.append("notes = ?")
        values.append(str(notes)[:4000])
    if assignments:
        assignments.append("updated_at = ?")
        values.extend([db.utc_now(), opportunity_id])
        conn = _connect()
        conn.execute(f"UPDATE niche_v2_opportunities SET {', '.join(assignments)} WHERE id = ?", values)
        conn.commit()
        conn.close()
    return get_opportunity(opportunity_id, include_evidence=True) or {}


def _save_opportunity(opportunity: dict, evidence: list[dict]) -> None:
    now = db.utc_now()
    conn = _connect()
    conn.execute(
        """
        INSERT INTO niche_v2_opportunities (
            id, scan_id, topic_key, label, summary, content_format, grouping_source,
            score, raw_score, band, confidence, trend, score_hidden_reason, breakdown_json,
            sample_video_count, sample_channel_count, captured_at, expires_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            label = excluded.label, summary = excluded.summary, score = excluded.score,
            raw_score = excluded.raw_score, band = excluded.band, confidence = excluded.confidence,
            trend = excluded.trend, score_hidden_reason = excluded.score_hidden_reason,
            breakdown_json = excluded.breakdown_json,
            sample_video_count = excluded.sample_video_count,
            sample_channel_count = excluded.sample_channel_count,
            captured_at = excluded.captured_at, expires_at = excluded.expires_at,
            updated_at = excluded.updated_at
        """,
        (
            opportunity["id"], opportunity["scanId"], opportunity["topicKey"], opportunity["label"],
            opportunity.get("summary", ""), opportunity["contentFormat"], opportunity.get("groupingSource", ""),
            opportunity.get("score"), opportunity.get("rawScore"), opportunity.get("band", ""),
            opportunity.get("confidence", 0), opportunity.get("trend", ""),
            opportunity.get("scoreHiddenReason", ""), json.dumps(opportunity.get("breakdown") or {}, ensure_ascii=False),
            int(opportunity.get("sampleVideoCount") or 0), int(opportunity.get("sampleChannelCount") or 0),
            opportunity["capturedAt"], opportunity["expiresAt"], now, now,
        ),
    )
    conn.execute("DELETE FROM niche_v2_evidence WHERE opportunity_id = ?", (opportunity["id"],))
    for item in evidence[:200]:
        conn.execute(
            """
            INSERT INTO niche_v2_evidence (
                opportunity_id, source, evidence_type, video_id, channel_id, title, url,
                payload_json, captured_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                opportunity["id"], str(item.get("source") or "youtube_data"),
                str(item.get("evidenceType") or "video"), str(item.get("videoId") or ""),
                str(item.get("channelId") or ""), str(item.get("title") or "")[:500],
                str(item.get("url") or "")[:2048], json.dumps(item.get("payload") or {}, ensure_ascii=False),
                opportunity["capturedAt"], opportunity["expiresAt"],
            ),
        )
    conn.commit()
    conn.close()


def add_watchlist(opportunity_id: str) -> dict:
    opportunity = get_opportunity(opportunity_id, include_evidence=False)
    if not opportunity:
        raise NicheV2Error("Không tìm thấy opportunity để theo dõi.")
    scan = get_scan(str(opportunity["scanId"]), include_opportunities=False)
    if not scan:
        raise NicheV2Error("Không tìm thấy scan nguồn.")
    watch_id = uuid.uuid4().hex
    now = db.utc_now()
    conn = _connect()
    conn.execute(
        """
        INSERT INTO niche_v2_watchlists (
            id, opportunity_id, topic_key, label, content_format, region_code,
            language_code, last_refresh_scan_id, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(topic_key, content_format, region_code, language_code) DO UPDATE SET
            opportunity_id = excluded.opportunity_id, label = excluded.label, updated_at = excluded.updated_at
        """,
        (
            watch_id, opportunity_id, opportunity["topicKey"], opportunity["label"],
            opportunity["contentFormat"], scan["regionCode"], scan["languageCode"], scan["id"], now, now,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM niche_v2_watchlists WHERE topic_key = ? AND content_format = ? AND region_code = ? AND language_code = ?",
        (opportunity["topicKey"], opportunity["contentFormat"], scan["regionCode"], scan["languageCode"]),
    ).fetchone()
    conn.close()
    return _decode_watchlist(row)


def _decode_watchlist(row: sqlite3.Row | None) -> dict:
    if not row:
        return {}
    item = dict(row)
    for source, target in (
        ("opportunity_id", "opportunityId"), ("topic_key", "topicKey"),
        ("content_format", "contentFormat"), ("region_code", "regionCode"),
        ("language_code", "languageCode"), ("user_label", "userLabel"),
        ("last_refresh_scan_id", "lastRefreshScanId"), ("created_at", "createdAt"),
        ("updated_at", "updatedAt"),
    ):
        item[target] = item.pop(source, None)
    return item


def list_watchlists() -> list[dict]:
    conn = _connect()
    rows = conn.execute("SELECT * FROM niche_v2_watchlists ORDER BY updated_at DESC").fetchall()
    conn.close()
    return [_decode_watchlist(row) for row in rows]


def update_watchlist(watchlist_id: str, *, user_label: str | None = None, notes: str | None = None) -> dict:
    assignments: list[str] = []
    values: list[Any] = []
    if user_label is not None:
        assignments.append("user_label = ?")
        values.append(str(user_label)[:120])
    if notes is not None:
        assignments.append("notes = ?")
        values.append(str(notes)[:4000])
    if assignments:
        assignments.append("updated_at = ?")
        values.extend([db.utc_now(), watchlist_id])
        conn = _connect()
        conn.execute(f"UPDATE niche_v2_watchlists SET {', '.join(assignments)} WHERE id = ?", values)
        conn.commit()
        conn.close()
    conn = _connect()
    row = conn.execute("SELECT * FROM niche_v2_watchlists WHERE id = ?", (watchlist_id,)).fetchone()
    conn.close()
    if not row:
        raise NicheV2Error("Không tìm thấy watchlist.")
    return _decode_watchlist(row)


def delete_watchlist(watchlist_id: str) -> bool:
    conn = _connect()
    cursor = conn.execute("DELETE FROM niche_v2_watchlists WHERE id = ?", (watchlist_id,))
    conn.commit()
    conn.close()
    return cursor.rowcount > 0


def refresh_watchlist(watchlist_id: str, *, channel_id: int) -> dict:
    conn = _connect()
    row = conn.execute("SELECT * FROM niche_v2_watchlists WHERE id = ?", (watchlist_id,)).fetchone()
    conn.close()
    watch = _decode_watchlist(row)
    if not watch:
        raise NicheV2Error("Không tìm thấy watchlist.")
    settings = get_settings()
    scan = create_scan(
        channel_id=channel_id,
        mode="validate",
        region_code=watch["regionCode"],
        language_code=watch["languageCode"],
        market_timezone=settings["defaultMarketTimezone"],
        formats=[watch["contentFormat"]],
        seeds=[watch["label"]],
        published_within_days=120,
        new_channel_max_age_days=365,
        small_channel_max_subscribers=100_000,
    )
    conn = _connect()
    conn.execute(
        "UPDATE niche_v2_watchlists SET last_refresh_scan_id = ?, updated_at = ? WHERE id = ?",
        (scan["id"], db.utc_now(), watchlist_id),
    )
    conn.commit()
    conn.close()
    return scan


def purge_expired_data(*, now: str | None = None) -> dict:
    cutoff = now or db.utc_now()
    conn = _connect()
    cache = conn.execute("DELETE FROM niche_v2_api_cache WHERE expires_at <= ?", (cutoff,)).rowcount
    evidence = conn.execute("DELETE FROM niche_v2_evidence WHERE expires_at <= ?", (cutoff,)).rowcount
    videos = conn.execute("DELETE FROM niche_v2_videos WHERE expires_at <= ?", (cutoff,)).rowcount
    channels = conn.execute("DELETE FROM niche_v2_channels WHERE expires_at <= ?", (cutoff,)).rowcount
    sources = conn.execute("DELETE FROM niche_v2_sources WHERE expires_at <= ?", (cutoff,)).rowcount
    conn.execute(
        """
        UPDATE niche_v2_opportunities
        SET score = NULL, raw_score = NULL, band = '', confidence = 0, trend = '',
            summary = '', score_hidden_reason = 'Evidence đã hết hạn; hãy refresh watchlist',
            breakdown_json = '{}', updated_at = ?
        WHERE expires_at <= ?
        """,
        (db.utc_now(), cutoff),
    )
    conn.commit()
    conn.close()
    return {"cache": cache, "evidence": evidence, "videos": videos, "channels": channels, "sources": sources}


def _check_runtime(scan_id: str, deadline: float) -> dict:
    scan = get_scan(scan_id, include_opportunities=False, include_checkpoint=True)
    if not scan:
        raise NicheV2Error("Không tìm thấy scan.")
    if time.monotonic() >= deadline:
        raise ScanDeadlineExceeded(stage=str(scan.get("stage") or ""))
    if scan.get("cancelRequested"):
        raise ScanCanceled()
    return scan


def _bounded_backoff(scan_id: str, deadline: float, seconds: float) -> None:
    intervals = max(1, min(20, int(math.ceil(seconds / 0.1))))
    interval = seconds / intervals
    for _ in range(intervals):
        _check_runtime(scan_id, deadline)
        time.sleep(interval)


def _persist_refreshed_token(channel_id: int, encrypted: str, expiry: str, oauth_client_id: str) -> None:
    db.update_youtube_channel(
        channel_id,
        access_token_encrypted=encrypted,
        token_expiry=expiry,
        oauth_client_id=oauth_client_id,
        status="connected",
    )


def _cache_key(endpoint: str, params: dict[str, Any]) -> str:
    raw = json.dumps({"endpoint": endpoint, "params": params}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cached_api_json(
    scan_id: str,
    endpoint: str,
    params: dict[str, Any],
    *,
    token: str,
    proxy: str,
    deadline: float,
) -> dict:
    _check_runtime(scan_id, deadline)
    if endpoint not in ALLOWED_ENDPOINTS:
        raise NicheV2Error(f"Data API endpoint không được phép: {endpoint}.")
    key = _cache_key(endpoint, params)
    now = db.utc_now()
    conn = _connect()
    cached = conn.execute(
        "SELECT response_json FROM niche_v2_api_cache WHERE cache_key = ? AND expires_at > ?",
        (key, now),
    ).fetchone()
    conn.close()
    if cached:
        _record_cache_hit(scan_id)
        return _json(cached["response_json"], {})

    if endpoint == "search":
        cost = 100
    else:
        cost = 1

    query = urllib.parse.urlencode(params)
    request = urllib.request.Request(
        f"{YOUTUBE_API_BASE}/{endpoint}?{query}",
        headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
    )
    opener = create_proxy_opener(proxy, require_proxy=True)
    last_error: UpstreamAPIError | None = None
    payload: dict = {}
    for attempt in range(MAX_HTTP_RETRIES + 1):
        _check_runtime(scan_id, deadline)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ScanDeadlineExceeded(stage="source_discovery")
        _consume_api_attempt(scan_id, endpoint, cost, is_retry=attempt > 0)
        try:
            with opener.open(request, timeout=max(0.1, min(HTTP_TIMEOUT_SECONDS, remaining))) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("response_too_large")
            decoded = json.loads(raw.decode("utf-8"))
            payload = decoded if isinstance(decoded, dict) else {}
            last_error = None
            break
        except urllib.error.HTTPError as exc:
            status = int(exc.code or 0)
            raw_error = b""
            try:
                raw_error = exc.read(64 * 1024)
            finally:
                exc.close()
            reason = f"http_{status or 'unknown'}"
            try:
                decoded_error = json.loads(raw_error.decode("utf-8"))
                error_value = decoded_error.get("error") if isinstance(decoded_error, dict) else None
                if isinstance(error_value, dict):
                    errors = error_value.get("errors")
                    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                        reason = str(errors[0].get("reason") or reason)
                    elif error_value.get("status"):
                        reason = str(error_value.get("status"))
            except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
                pass
            retryable = status in {408, 425, 429, 500, 502, 503, 504}
            last_error = UpstreamAPIError(
                endpoint, status=status, reason=reason, attempts=attempt + 1, retryable=retryable
            )
            _record_failed_attempt(scan_id)
            if not retryable:
                break
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError, OSError, ValueError) as exc:
            reason = "response_too_large" if str(exc) == "response_too_large" else type(exc).__name__
            last_error = UpstreamAPIError(
                endpoint, reason=reason, attempts=attempt + 1, retryable=True
            )
            _record_failed_attempt(scan_id)
        if attempt < MAX_HTTP_RETRIES:
            _bounded_backoff(scan_id, deadline, min(2.0, float(2**attempt)))
    if last_error is not None:
        raise last_error

    _check_runtime(scan_id, deadline)
    conn = _connect()
    conn.execute(
        """
        INSERT INTO niche_v2_api_cache (cache_key, endpoint, response_json, captured_at, expires_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(cache_key) DO UPDATE SET response_json = excluded.response_json,
            captured_at = excluded.captured_at, expires_at = excluded.expires_at
        """,
        (key, endpoint, json.dumps(payload, ensure_ascii=False), db.utc_now(), _iso_after(hours=SEARCH_CACHE_HOURS)),
    )
    conn.commit()
    conn.close()
    return payload


def _batch_api_items(
    scan_id: str,
    endpoint: str,
    ids: Iterable[str],
    part: str,
    *,
    token: str,
    proxy: str,
    deadline: float,
) -> list[dict]:
    unique = list(dict.fromkeys(str(value) for value in ids if str(value)))
    results: list[dict] = []
    for start in range(0, len(unique), 50):
        batch = unique[start : start + 50]
        if not batch:
            continue
        payload = _cached_api_json(
            scan_id, endpoint, {"part": part, "id": ",".join(batch), "maxResults": 50},
            token=token, proxy=proxy, deadline=deadline,
        )
        results.extend(payload.get("items") or [])
    return results


def _common_terms(items: list[dict], limit: int = MAX_SEARCH_CALLS) -> list[str]:
    counts: Counter[str] = Counter()
    channels_by_term: dict[str, set[str]] = defaultdict(set)
    for item in items:
        snippet = item.get("snippet") or {}
        channel_id = str(snippet.get("channelId") or "")
        for term in set(_tokens(str(snippet.get("title") or ""))):
            if " " not in term or len(term) < 7:
                continue
            counts[term] += 1
            channels_by_term[term].add(channel_id)
    ranked = sorted(
        (term for term, count in counts.items() if count >= 2 and len(channels_by_term[term]) >= 2),
        key=lambda term: (-len(channels_by_term[term]), -counts[term], -len(term), term),
    )
    return ranked[:limit]


def _discover_sources(
    scan: dict, *, token: str, proxy: str, deadline: float
) -> tuple[list[dict], dict[str, set[str]], list[dict]]:
    scan_id = str(scan["id"])
    region = str(scan["regionCode"])
    language = str(scan["languageCode"])
    published_after = (
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=int(scan["publishedWithinDays"]))
    ).isoformat().replace("+00:00", "Z")
    source_items: dict[str, dict] = {}
    groups_by_video: dict[str, set[str]] = defaultdict(set)
    source_records: list[dict] = []

    def remember(items: Iterable[dict], group: str, source_type: str) -> None:
        count = 0
        for item in items:
            raw_id = item.get("id")
            video_id = str(raw_id.get("videoId") if isinstance(raw_id, dict) else raw_id or "")
            if not video_id:
                continue
            source_items.setdefault(video_id, item)
            groups_by_video[video_id].add(group)
            count += 1
        record = {"sourceType": source_type, "sourceKey": group, "status": "complete", "count": count}
        source_records.append(record)
        _record_source(
            scan_id, source_type=source_type, source_key=group,
            status="complete", payload={"count": count},
        )

    def optional_api(
        endpoint: str,
        params: dict[str, Any],
        *,
        source_type: str,
        source_key: str,
    ) -> dict:
        try:
            return _cached_api_json(
                scan_id, endpoint, params, token=token, proxy=proxy, deadline=deadline
            )
        except UpstreamAPIError as exc:
            if exc.status not in {400, 404}:
                raise
            warning = exc.warning(source_type=source_type, source_key=source_key)
            record = {
                "sourceType": source_type,
                "sourceKey": source_key,
                "status": warning["status"],
                "httpStatus": warning["httpStatus"],
                "reason": warning["reason"],
                "attempts": warning["attempts"],
                "count": 0,
            }
            source_records.append(record)
            _record_source(
                scan_id, source_type=source_type, source_key=source_key,
                status=warning["status"],
                payload={
                    "httpStatus": warning["httpStatus"],
                    "reason": warning["reason"],
                    "attempts": warning["attempts"],
                    "count": 0,
                },
            )
            return {}

    direct_channel_ids: list[str] = []
    if scan["mode"] == "discover":
        market_anchor_payload = optional_api(
            "videos",
            {
                "part": "snippet,contentDetails,statistics,topicDetails",
                "chart": "mostPopular", "regionCode": region, "maxResults": 50,
            },
            source_type="mostPopular", source_key="market-anchor",
        )
        if market_anchor_payload:
            remember(market_anchor_payload.get("items") or [], "market-anchor", "mostPopular")
        category_payload = optional_api(
            "videoCategories",
            {"part": "snippet", "regionCode": region, "hl": language},
            source_type="videoCategories", source_key=f"{region}/{language}",
        )
        categories = category_payload.get("items") or []
        if categories:
            _record_source(
                scan_id, source_type="videoCategories", source_key=f"{region}/{language}",
                status="complete", payload={"count": len(categories)},
            )
        assignable = [item for item in categories if (item.get("snippet") or {}).get("assignable") is not False][:8]
        for category in assignable:
            category_id = str(category.get("id") or "")
            category_title = str((category.get("snippet") or {}).get("title") or category_id)
            group = f"category:{category_title}"
            payload = optional_api(
                "videos",
                {
                    "part": "snippet,contentDetails,statistics,topicDetails",
                    "chart": "mostPopular", "regionCode": region,
                    "videoCategoryId": category_id, "maxResults": 25,
                },
                source_type="mostPopular", source_key=group,
            )
            if payload:
                remember(payload.get("items") or [], group, "mostPopular")
        queries = _common_terms(list(source_items.values()))
        if not queries:
            queries = [str((item.get("snippet") or {}).get("title") or "") for item in assignable[:MAX_SEARCH_CALLS]]
        for query in [value for value in queries if value][:MAX_SEARCH_CALLS]:
            group = f"query:{query}"
            payload = optional_api(
                "search",
                {
                    "part": "snippet", "type": "video", "q": query, "maxResults": 25,
                    "regionCode": region, "relevanceLanguage": language,
                    "publishedAfter": published_after, "order": "viewCount",
                },
                source_type="search", source_key=group,
            )
            if payload:
                remember(payload.get("items") or [], group, "search")
    else:
        market_anchor_payload = optional_api(
            "videos",
            {
                "part": "snippet,contentDetails,statistics,topicDetails",
                "chart": "mostPopular", "regionCode": region, "maxResults": 50,
            },
            source_type="mostPopular", source_key="market-anchor",
        )
        if market_anchor_payload:
            remember(market_anchor_payload.get("items") or [], "market-anchor", "mostPopular")
        for seed in scan.get("seeds") or []:
            channel_match = re.search(r"(?:channel/)?(UC[A-Za-z0-9_-]{20,30})", seed)
            if channel_match:
                direct_channel_ids.append(channel_match.group(1))
                record = {"sourceType": "seed_channel", "sourceKey": seed, "status": "complete", "count": 1}
                source_records.append(record)
                _record_source(
                    scan_id, source_type="seed_channel", source_key=seed,
                    status="complete", payload={"count": 1},
                )
                continue
            search_type = "channel" if "youtube.com/" in seed or seed.lstrip().startswith("@") else "video"
            query = seed.rsplit("/", 1)[-1].lstrip("@") if search_type == "channel" else seed
            payload = optional_api(
                "search",
                {
                    "part": "snippet", "type": search_type, "q": query, "maxResults": 25,
                    "regionCode": region, "relevanceLanguage": language,
                    **({"publishedAfter": published_after, "order": "viewCount"} if search_type == "video" else {}),
                },
                source_type="seed_channel" if search_type == "channel" else "search",
                source_key=str(seed),
            )
            if not payload:
                continue
            if search_type == "channel":
                for item in payload.get("items") or []:
                    channel_id = str((item.get("id") or {}).get("channelId") or "")
                    if channel_id:
                        direct_channel_ids.append(channel_id)
                count = len(payload.get("items") or [])
                source_records.append({"sourceType": "seed_channel", "sourceKey": seed, "status": "complete", "count": count})
                _record_source(
                    scan_id, source_type="seed_channel", source_key=seed,
                    status="complete", payload={"count": count},
                )
            else:
                remember(payload.get("items") or [], f"seed:{seed}", "search")

    missing_details = [video_id for video_id, item in source_items.items() if not (item.get("statistics") or {})]
    for item in _batch_api_items(
        scan_id, "videos", missing_details, "snippet,contentDetails,statistics,topicDetails",
        token=token, proxy=proxy, deadline=deadline,
    ):
        source_items[str(item.get("id") or "")] = item
    for channel_id in direct_channel_ids:
        groups_by_video[f"channel:{channel_id}"].add(f"seed-channel:{channel_id}")
    if direct_channel_ids:
        source_records.append({"sourceType": "direct_channels", "sourceKey": "seed", "status": "complete", "channelIds": direct_channel_ids})
        _record_source(
            scan_id, source_type="direct_channels", source_key="seed", status="complete",
            payload={"count": len(direct_channel_ids), "channelIds": direct_channel_ids},
        )
    return list(source_items.values()), groups_by_video, source_records


def _channel_from_api(item: dict) -> dict:
    snippet = item.get("snippet") or {}
    statistics_data = item.get("statistics") or {}
    hidden = bool(statistics_data.get("hiddenSubscriberCount"))
    subscribers = None if hidden else int(statistics_data.get("subscriberCount") or 0)
    return {
        "channel_id": str(item.get("id") or ""),
        "title": str(snippet.get("title") or ""),
        "created_at": str(snippet.get("publishedAt") or ""),
        "subscriber_count": subscribers,
        "hidden_subscriber_count": hidden,
        "video_count": int(statistics_data.get("videoCount") or 0),
        "view_count": int(statistics_data.get("viewCount") or 0),
    }


def _video_from_api(item: dict, *, content_format: str, source_groups: Iterable[str], is_anchor: bool) -> dict | None:
    snippet = item.get("snippet") or {}
    statistics_data = item.get("statistics") or {}
    video_id = str(item.get("id") or "")
    channel_id = str(snippet.get("channelId") or "")
    if (
        not video_id
        or not channel_id
        or "viewCount" not in statistics_data
        or snippet.get("liveBroadcastContent") in {"live", "upcoming"}
    ):
        return None
    published_at = str(snippet.get("publishedAt") or "")
    age = max(1.0, _age_days(published_at))
    return {
        "video_id": video_id,
        "channel_id": channel_id,
        "title": str(snippet.get("title") or ""),
        "tags": [str(value) for value in snippet.get("tags") or [] if str(value)],
        "published_at": published_at,
        "views": int(statistics_data.get("viewCount") or 0),
        "category_id": str(snippet.get("categoryId") or ""),
        "language": str(snippet.get("defaultLanguage") or snippet.get("defaultAudioLanguage") or ""),
        "content_format": content_format,
        "format_confidence": "verified",
        "source_groups": sorted(set(source_groups)),
        "is_anchor": bool(is_anchor),
        "views_per_day": int(statistics_data.get("viewCount") or 0) / age,
    }


def _update_verification_state(
    scan_id: str,
    *,
    verification: dict[str, Any],
    checkpoint: dict[str, Any] | None = None,
    progress: int | None = None,
) -> None:
    conn = _connect(immediate=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT call_ledger_json, checkpoint_json FROM niche_v2_scans WHERE id = ?",
            (scan_id,),
        ).fetchone()
        if not row:
            raise NicheV2Error("Không tìm thấy scan để ghi tiến độ verification.")
        ledger = _json(row["call_ledger_json"], {})
        ledger["verification"] = dict(verification)
        current_checkpoint = _json(row["checkpoint_json"], {})
        if checkpoint is not None:
            current_checkpoint["verification"] = dict(checkpoint)
        assignments = ["call_ledger_json = ?", "checkpoint_json = ?", "updated_at = ?"]
        values: list[Any] = [
            json.dumps(ledger, ensure_ascii=False),
            json.dumps(current_checkpoint, ensure_ascii=False),
            db.utc_now(),
        ]
        if progress is not None:
            assignments.append("progress = ?")
            values.append(max(45, min(79, int(progress))))
        values.append(scan_id)
        conn.execute(
            f"UPDATE niche_v2_scans SET {', '.join(assignments)} WHERE id = ?",
            values,
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _collect_verified_videos(
    scan: dict,
    source_items: list[dict],
    groups_by_video: dict[str, set[str]],
    *,
    token: str,
    proxy: str,
    gpm_profile_id: str,
    deadline: float,
    verification_deadline: float,
) -> tuple[list[dict], list[dict], dict[str, str]]:
    scan_id = str(scan["id"])
    anchor_video_ids = {
        video_id
        for video_id, groups in groups_by_video.items()
        if video_id and any(group == "market-anchor" or group.startswith("category:") for group in groups)
    }
    groups_by_channel: dict[str, set[str]] = defaultdict(set)
    source_views_by_channel: Counter[str] = Counter()
    for item in source_items:
        snippet = item.get("snippet") or {}
        channel_id = str(snippet.get("channelId") or "")
        video_id = str(item.get("id") or "")
        if channel_id:
            groups_by_channel[channel_id].update(groups_by_video.get(video_id) or [])
            source_views_by_channel[channel_id] = max(
                source_views_by_channel[channel_id], int((item.get("statistics") or {}).get("viewCount") or 0)
            )
    for synthetic, groups in groups_by_video.items():
        if synthetic.startswith("channel:"):
            groups_by_channel[synthetic.split(":", 1)[1]].update(groups)
    channel_ids = list(groups_by_channel)
    channel_items = _batch_api_items(
        scan_id, "channels", channel_ids, "snippet,statistics,contentDetails",
        token=token, proxy=proxy, deadline=verification_deadline,
    )
    channels = [_channel_from_api(item) for item in channel_items]
    max_age = int(scan["newChannelMaxAgeDays"])
    max_subscribers = int(scan["smallChannelMaxSubscribers"])
    channels.sort(
        key=lambda item: (
            not any(
                group.startswith(("seed:", "seed-channel:", "query:"))
                for group in groups_by_channel[item["channel_id"]]
            ),
            not (0 < _age_days(item["created_at"]) <= max_age),
            item["subscriber_count"] is None or item["subscriber_count"] > max_subscribers,
            -source_views_by_channel[item["channel_id"]],
            item["channel_id"],
        )
    )
    channels = channels[:MAX_CHANNELS]
    allowed_channels = {item["channel_id"] for item in channels}
    channel_map = {item["channel_id"]: item for item in channels}
    content_format = str((scan.get("formats") or [""])[0])
    checkpoint_root = dict(scan.get("checkpoint") or {})
    saved_checkpoint = dict(checkpoint_root.get("verification") or {})
    saved_at = _parse_time(saved_checkpoint.get("capturedAt"))
    checkpoint_valid = bool(
        saved_checkpoint.get("format") == content_format
        and saved_at
        and _age_days(saved_at.isoformat()) <= EVIDENCE_TTL_DAYS
    )
    verified_format_by_id = {
        str(video_id): content_format
        for video_id, saved_format in dict(saved_checkpoint.get("verifiedFormatById") or {}).items()
        if checkpoint_valid and str(saved_format) == content_format
    }
    verification_source = {
        str(video_id): str(source or "unknown")
        for video_id, source in dict(saved_checkpoint.get("verificationSource") or {}).items()
        if checkpoint_valid and str(video_id) in verified_format_by_id
    }
    processed_channels = {
        str(value) for value in (saved_checkpoint.get("processedChannels") or [])
    } if checkpoint_valid else set()
    successful_channels = {
        str(value) for value in (saved_checkpoint.get("successfulChannels") or [])
    } if checkpoint_valid else set()
    candidate_count = int(saved_checkpoint.get("candidateVideos") or 0) if checkpoint_valid else 0
    unknown_count = int(saved_checkpoint.get("unknownVideos") or 0) if checkpoint_valid else 0
    failures = int(saved_checkpoint.get("failures") or 0) if checkpoint_valid else 0
    proxy_failures = int(saved_checkpoint.get("proxyFailures") or 0) if checkpoint_valid else 0
    gpm_fallbacks = int(saved_checkpoint.get("gpmFallbacks") or 0) if checkpoint_valid else 0
    channels_attempted = len(processed_channels)
    budget_exhausted = False
    last_heartbeat_write = 0.0

    def snapshot(*, current_channel: str = "", current_phase: str = "") -> tuple[dict, dict]:
        now_iso = db.utc_now()
        verification = {
            "channelsPlanned": len(channels),
            "channelsProcessed": channels_attempted,
            "channelsSucceeded": len(successful_channels),
            "candidateVideos": candidate_count,
            "verifiedVideos": len(verified_format_by_id),
            "unknownVideos": unknown_count,
            "proxyFailures": proxy_failures,
            "gpmFallbacks": gpm_fallbacks,
            "currentChannel": current_channel,
            "currentPhase": current_phase,
            "lastHeartbeatAt": now_iso,
        }
        checkpoint = {
            "format": content_format,
            "processedChannels": sorted(processed_channels),
            "successfulChannels": sorted(successful_channels),
            "verifiedFormatById": dict(verified_format_by_id),
            "verificationSource": dict(verification_source),
            "candidateVideos": candidate_count,
            "unknownVideos": unknown_count,
            "failures": failures,
            "proxyFailures": proxy_failures,
            "gpmFallbacks": gpm_fallbacks,
            "capturedAt": now_iso,
        }
        return verification, checkpoint

    initial_verification, initial_checkpoint = snapshot()
    _update_verification_state(
        scan_id,
        verification=initial_verification,
        checkpoint=initial_checkpoint,
        progress=45 + int(34 * channels_attempted / max(1, len(channels))),
    )
    channel_loop_deadline = verification_deadline - VERIFICATION_METADATA_RESERVE_SECONDS
    for channel in channels:
        channel_id = str(channel["channel_id"])
        if len(successful_channels) >= MAX_CHANNELS_PER_FORMAT:
            break
        if channel_id in processed_channels:
            continue
        _check_runtime(scan_id, deadline)
        if time.monotonic() >= channel_loop_deadline:
            budget_exhausted = True
            break
        channel_deadline = min(
            channel_loop_deadline,
            time.monotonic() + CHANNEL_VERIFICATION_BUDGET_SECONDS,
        )
        channels_attempted += 1

        def heartbeat(event: dict[str, Any]) -> None:
            nonlocal last_heartbeat_write
            _check_runtime(scan_id, deadline)
            now_monotonic = time.monotonic()
            if now_monotonic - last_heartbeat_write < 2.0:
                return
            last_heartbeat_write = now_monotonic
            verification, checkpoint = snapshot(
                current_channel=channel_id,
                current_phase=str(event.get("phase") or "verification"),
            )
            _update_verification_state(
                scan_id,
                verification=verification,
                checkpoint=checkpoint,
                progress=45 + int(34 * channels_attempted / max(1, len(channels))),
            )

        try:
            result = competitor_radar.discover_videos(
                channel_id, proxy, gpm_profile_id,
                limit=MAX_UPLOADS_PER_CHANNEL_FORMAT,
                timeout_seconds=HTTP_TIMEOUT_SECONDS,
                use_rss=True,
                content_format=content_format,
                deadline=channel_deadline,
                cancel_check=lambda: _check_runtime(scan_id, deadline),
                progress_callback=heartbeat,
                candidate_limit=MAX_UPLOADS_PER_CHANNEL_FORMAT,
                max_watch_pages=MAX_AMBIGUOUS_WATCH_PAGES,
            )
        except competitor_radar.CompetitorDeadlineExceeded:
            failures += 1
            if time.monotonic() >= channel_loop_deadline:
                budget_exhausted = True
                break
            _record_source(
                scan_id,
                source_type="formatVerification",
                source_key=f"channel:{channel_id}:{content_format}",
                status="unknown",
                payload={"code": "channel_budget_exhausted", "reason": "channel_budget_exhausted", "attempts": 1},
            )
            verification, checkpoint = snapshot()
            _update_verification_state(
                scan_id,
                verification=verification,
                checkpoint=checkpoint,
                progress=45 + int(34 * channels_attempted / max(1, len(channels))),
            )
            continue
        except competitor_radar.CompetitorRadarError as exc:
            failures += 1
            proxy_failures += 1
            _record_source(
                scan_id,
                source_type="formatVerification",
                source_key=f"channel:{channel_id}:{content_format}",
                status="unknown",
                payload={"code": "format_source_unavailable", "reason": type(exc).__name__, "attempts": 1},
            )
            logger.info(
                "Niche v2 format verification skipped channel=%s format=%s error=%s",
                channel_id, content_format, security_logging.redact_sensitive(str(exc)),
            )
            verification, checkpoint = snapshot()
            _update_verification_state(
                scan_id,
                verification=verification,
                checkpoint=checkpoint,
                progress=45 + int(34 * channels_attempted / max(1, len(channels))),
            )
            continue
        records = list(result.get("items") or [])[:MAX_UPLOADS_PER_CHANNEL_FORMAT]
        candidate_count += len(records)
        if str(result.get("scan_source") or "") == "gpm_browser":
            gpm_fallbacks += 1
        expected = "short" if content_format == "shorts" else "long_form"
        eligible = 0
        for record in records:
            if record.get("eligibility_status") != "eligible" or record.get("content_type") != expected:
                unknown_count += 1
                continue
            video_id = str(record.get("youtube_video_id") or "")
            if not video_id:
                unknown_count += 1
                continue
            verified_format_by_id[video_id] = content_format
            verification_source[video_id] = str(result.get("scan_source") or "unknown")
            eligible += 1
        processed_channels.add(channel_id)
        if eligible:
            successful_channels.add(channel_id)
        _record_source(
            scan_id,
            source_type="formatVerification",
            source_key=f"channel:{channel_id}:{content_format}",
            status="complete" if eligible else "unknown",
            payload={
                "code": "", "reason": "" if eligible else "no_verified_candidates", "attempts": 1,
                "candidateCount": len(records), "verifiedCount": eligible,
                "source": str(result.get("scan_source") or "unknown"),
            },
        )
        verification, checkpoint = snapshot()
        _update_verification_state(
            scan_id,
            verification=verification,
            checkpoint=checkpoint,
            progress=45 + int(34 * channels_attempted / max(1, len(channels))),
        )

    all_verified_ids = list(dict.fromkeys(verified_format_by_id))
    details_by_id = {
        str(item.get("id") or ""): item
        for item in source_items
        if str(item.get("id") or "") in verified_format_by_id
        and "viewCount" in (item.get("statistics") or {})
    }
    missing_detail_ids = [video_id for video_id in all_verified_ids if video_id not in details_by_id]
    if missing_detail_ids:
        try:
            for item in _batch_api_items(
                scan_id,
                "videos",
                missing_detail_ids,
                "snippet,contentDetails,statistics,topicDetails",
                token=token,
                proxy=proxy,
                deadline=verification_deadline,
            ):
                video_id = str(item.get("id") or "")
                if video_id:
                    details_by_id[video_id] = item
        except ScanDeadlineExceeded:
            budget_exhausted = True
    details = list(details_by_id.values())
    if budget_exhausted:
        _record_source(
            scan_id,
            source_type="formatVerification",
            source_key="verification-budget",
            status="unavailable",
            payload={
                "code": "verification_budget_exhausted",
                "reason": "verification_budget_exhausted",
                "attempts": 1,
            },
        )
    videos: list[dict] = []
    for item in details:
        video_id = str(item.get("id") or "")
        channel_id = str((item.get("snippet") or {}).get("channelId") or "")
        if channel_id not in allowed_channels or video_id not in verified_format_by_id:
            continue
        value = _video_from_api(
            item,
            content_format=verified_format_by_id[video_id],
            source_groups=groups_by_channel[channel_id],
            is_anchor=video_id in anchor_video_ids,
        )
        if value:
            value["verification_source"] = verification_source.get(video_id, "unknown")
            videos.append(value)
    status = (
        "complete"
        if videos and failures == 0 and unknown_count == 0 and not budget_exhausted
        else "partial" if videos else "unavailable"
    )
    final_verification, final_checkpoint = snapshot()
    final_verification["verifiedVideos"] = len(videos)
    _update_verification_state(
        scan_id,
        verification=final_verification,
        checkpoint=final_checkpoint,
        progress=79,
    )
    return videos, list(channel_map.values()), {
        "formatVerification": status,
        "verificationFailures": str(failures),
        "budgetExhausted": "1" if budget_exhausted else "0",
    }


def _persist_collection(
    scan: dict, _source_records: list[dict], channels: list[dict], videos: list[dict]
) -> None:
    captured = db.utc_now()
    expires = _iso_after(days=EVIDENCE_TTL_DAYS)
    conn = _connect()
    conn.execute(
        "DELETE FROM niche_v2_channels WHERE scan_id = ? AND expires_at <= ?",
        (scan["id"], captured),
    )
    conn.execute(
        "DELETE FROM niche_v2_videos WHERE scan_id = ? AND expires_at <= ?",
        (scan["id"], captured),
    )
    formats_by_channel: dict[str, set[str]] = defaultdict(set)
    for video in videos:
        formats_by_channel[video["channel_id"]].add(video["content_format"])
    for channel in channels:
        for content_format in sorted(formats_by_channel.get(channel["channel_id"]) or {"unknown"}):
            conn.execute(
                """
                INSERT OR REPLACE INTO niche_v2_channels (
                    scan_id, youtube_channel_id, content_format, title, created_at_youtube,
                    subscriber_count, hidden_subscriber_count, source, payload_json, captured_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scan["id"], channel["channel_id"], content_format, channel["title"], channel["created_at"],
                    channel["subscriber_count"], 1 if channel["hidden_subscriber_count"] else 0,
                    "youtube_data", json.dumps({"videoCount": channel["video_count"], "viewCount": channel["view_count"]}),
                    captured, expires,
                ),
            )
    for video in videos:
        conn.execute(
            """
            INSERT OR REPLACE INTO niche_v2_videos (
                scan_id, video_id, youtube_channel_id, title, url, content_format,
                format_confidence, view_count, published_at, category_id, language_code,
                source, payload_json, captured_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scan["id"], video["video_id"], video["channel_id"], video["title"],
                f"https://www.youtube.com/watch?v={video['video_id']}", video["content_format"],
                video["format_confidence"], video["views"], video["published_at"], video["category_id"],
                video["language"], video.get("verification_source", ""),
                json.dumps({"tags": video["tags"], "sourceGroups": video["source_groups"], "isAnchor": video["is_anchor"]}, ensure_ascii=False),
                captured, expires,
            ),
        )
    conn.commit()
    conn.close()


def _evidence_for_videos(videos: list[dict], channel_map: dict[str, dict], *, approved: bool) -> list[dict]:
    evidence: list[dict] = []
    seen_channels: set[str] = set()
    for video in sorted(videos, key=lambda item: (-item["views"], item["video_id"]))[:100]:
        channel = channel_map.get(video["channel_id"]) or {}
        payload = {
            "viewCount": video["views"],
            "publishedAt": video["published_at"],
            "contentFormat": video["content_format"],
            "formatConfidence": video["format_confidence"],
            "verificationSource": video.get("verification_source", ""),
            "channelTitle": channel.get("title", ""),
            "subscriberCount": channel.get("subscriber_count"),
            "hiddenSubscriberCount": bool(channel.get("hidden_subscriber_count")),
        }
        if approved:
            payload.update(
                {
                    "viewsPerDay": round(float(video.get("views_per_day") or 0), 2),
                    "outlierMultiplier": round(float(video.get("outlier_multiplier") or 0), 2),
                    "breakout": bool(video.get("breakout")),
                }
            )
        evidence.append(
            {
                "source": "youtube_data",
                "evidenceType": "video",
                "videoId": video["video_id"],
                "channelId": video["channel_id"],
                "title": video["title"],
                "url": f"https://www.youtube.com/watch?v={video['video_id']}",
                "payload": payload,
            }
        )
        if video["channel_id"] not in seen_channels:
            seen_channels.add(video["channel_id"])
            evidence.append(
                {
                    "source": "youtube_data",
                    "evidenceType": "channel",
                    "channelId": video["channel_id"],
                    "title": channel.get("title", video["channel_id"]),
                    "url": f"https://www.youtube.com/channel/{video['channel_id']}",
                    "payload": {
                        "channelTitle": channel.get("title", ""),
                        "createdAt": channel.get("created_at", ""),
                        "subscriberCount": channel.get("subscriber_count"),
                        "hiddenSubscriberCount": bool(channel.get("hidden_subscriber_count")),
                    },
                }
            )
    return evidence


def _has_temporal_history(topic_key: str, content_format: str, captured_at: str) -> bool:
    captured = _parse_time(captured_at)
    if not captured:
        return False
    cutoff = (captured - dt.timedelta(hours=24)).isoformat()
    conn = _connect()
    row = conn.execute(
        """
        SELECT 1 FROM niche_v2_opportunities
        WHERE topic_key = ? AND content_format = ? AND captured_at <= ?
        LIMIT 1
        """,
        (topic_key, content_format, cutoff),
    ).fetchone()
    conn.close()
    return bool(row)


def _mark_outliers(videos: list[dict]) -> tuple[list[dict], dict[str, bool]]:
    by_channel_format: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for video in videos:
        by_channel_format[(video["channel_id"], video["content_format"])].append(video)
    baseline_ready: dict[str, bool] = defaultdict(bool)
    marked: list[dict] = []
    for (channel_id, _content_format), values in by_channel_format.items():
        ordered = sorted(values, key=lambda item: item["published_at"], reverse=True)
        for index, video in enumerate(ordered):
            prior = [item["views"] for item in ordered[index + 1 : index + 1 + MAX_UPLOADS_PER_CHANNEL_FORMAT]]
            value = dict(video)
            if len(prior) >= MIN_BASELINE_VIDEOS:
                baseline = statistics.median(prior)
                multiplier = value["views"] / baseline if baseline > 0 else 0.0
                value["baseline_views"] = baseline
                value["outlier_multiplier"] = multiplier
                value["breakout"] = multiplier >= BREAKOUT_MULTIPLIER
                value["strong_breakout"] = multiplier >= STRONG_BREAKOUT_MULTIPLIER
                baseline_ready[channel_id] = True
            else:
                value["baseline_views"] = None
                value["outlier_multiplier"] = None
                value["breakout"] = False
                value["strong_breakout"] = False
            marked.append(value)
    return marked, dict(baseline_ready)


def _basic_opportunities(scan: dict, videos: list[dict], channel_map: dict[str, dict]) -> list[tuple[dict, list[dict]]]:
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for video in videos:
        for group in video.get("source_groups") or [f"category:{video.get('category_id') or 'unknown'}"]:
            if scan["mode"] in {"seed", "validate"} and group == "market-anchor":
                continue
            groups[(video["content_format"], group)].append(video)
    captured = db.utc_now()
    expires = _iso_after(days=EVIDENCE_TTL_DAYS)
    results: list[tuple[dict, list[dict]]] = []
    for (content_format, group), members in sorted(
        groups.items(), key=lambda pair: (-len({item["channel_id"] for item in pair[1]}), -len(pair[1]), pair[0])
    )[:20]:
        channel_count = len({item["channel_id"] for item in members})
        terms = [group.split(":", 1)[-1]]
        topic_key = stable_topic_key(
            terms, region_code=scan["regionCode"], language_code=scan["languageCode"], content_format=content_format
        )
        label = terms[0].strip() or "YouTube category"
        opportunity_id = hashlib.sha256(f"{scan['id']}|{topic_key}|{content_format}".encode()).hexdigest()[:32]
        raw_views = [item["views"] for item in members]
        opportunity = {
            "id": opportunity_id,
            "scanId": scan["id"],
            "topicKey": topic_key,
            "label": label,
            "summary": "",
            "contentFormat": content_format,
            "groupingSource": group.split(":", 1)[0],
            "score": None,
            "rawScore": None,
            "band": "",
            "confidence": 0.0,
            "trend": "",
            "scoreHiddenReason": "Chế độ Basic: chưa xác nhận YouTube audit approval",
            "breakdown": {
                "rawEvidence": {
                    "videoCount": len(members),
                    "channelCount": channel_count,
                    "totalViews": sum(raw_views),
                    "averageViews": round(sum(raw_views) / len(raw_views), 2) if raw_views else 0,
                    "medianViews": round(float(statistics.median(raw_views)), 2) if raw_views else 0,
                }
            },
            "sampleVideoCount": len(members),
            "sampleChannelCount": channel_count,
            "capturedAt": captured,
            "expiresAt": expires,
        }
        results.append((opportunity, _evidence_for_videos(members, channel_map, approved=False)))
    return results


def _approved_opportunities(
    scan: dict, videos: list[dict], channel_map: dict[str, dict]
) -> list[tuple[dict, list[dict]]]:
    marked, baseline_ready = _mark_outliers(videos)
    candidate_videos = [
        item for item in marked
        if scan["mode"] == "discover"
        or any(group.startswith(("seed:", "seed-channel:")) for group in item.get("source_groups") or [])
    ]
    breakouts = [item for item in candidate_videos if item.get("breakout")]
    captured = db.utc_now()
    expires = _iso_after(days=EVIDENCE_TTL_DAYS)
    results: list[tuple[dict, list[dict]]] = []
    for cluster in cluster_breakout_videos(breakouts):
        content_formats = Counter(item["content_format"] for item in cluster["videos"])
        content_format = content_formats.most_common(1)[0][0]
        terms = cluster["terms"]
        topic_key = stable_topic_key(
            terms, region_code=scan["regionCode"], language_code=scan["languageCode"], content_format=content_format
        )
        related = [
            item for item in candidate_videos
            if item["content_format"] == content_format
            and any(term in set(_tokens(item["title"])) for term in terms)
        ]
        related_channels = {item["channel_id"] for item in related}
        cluster_breakouts = [item for item in breakouts if item["channel_id"] in related_channels and item["content_format"] == content_format]
        breakout_channels = {item["channel_id"] for item in cluster_breakouts}
        anchors = [item for item in marked if item["content_format"] == content_format and item.get("is_anchor")]
        anchor_vpd = [float(item["views_per_day"]) for item in anchors]
        related_vpd = [float(item["views_per_day"]) for item in related]
        median_vpd = statistics.median(related_vpd) if related_vpd else 0.0
        p75_vpd = _percentile(related_vpd, 0.75)
        recent_successes = sum(1 for item in cluster_breakouts if _age_days(item["published_at"]) <= 30)
        demand = (
            0.50 * percentile_rank(anchor_vpd, median_vpd)
            + 0.30 * percentile_rank(anchor_vpd, p75_vpd)
            + 0.20 * _clamp(recent_successes / 10.0)
        )
        anchor_p25 = _percentile(anchor_vpd, 0.25)
        demand_gate = _clamp(median_vpd / anchor_p25) if anchor_p25 > 0 else 0.0
        credible_recent = sum(1 for item in related if _age_days(item["published_at"]) <= scan["publishedWithinDays"])
        competition_gap = 1.0 - _clamp(credible_recent / 20.0)
        views_by_channel: Counter[str] = Counter()
        for item in related:
            views_by_channel[item["channel_id"]] += int(item["views"])
        total_views = sum(views_by_channel.values())
        top_three_share = sum(value for _, value in views_by_channel.most_common(3)) / total_views if total_views else 1.0
        authority_gap = 1.0 - _clamp((top_three_share - 0.35) / 0.55)
        supply_gap = 0.60 * competition_gap + 0.40 * authority_gap
        young_successes = 0
        for channel_id in breakout_channels:
            channel = channel_map.get(channel_id) or {}
            subscribers = channel.get("subscriber_count")
            if (
                0 < _age_days(channel.get("created_at")) <= scan["newChannelMaxAgeDays"]
                or (subscribers is not None and subscribers <= scan["smallChannelMaxSubscribers"])
            ):
                young_successes += 1
        newcomer_share = young_successes / len(breakout_channels) if breakout_channels else 0.0
        newcomer_proof = 0.70 * _clamp(len(breakout_channels) / 5.0) + 0.30 * newcomer_share

        language_values = [str(item.get("language") or "").casefold() for item in related]
        language_match = sum(1 for value in language_values if value.startswith(str(scan["languageCode"]).casefold()))
        language_unknown = sum(1 for value in language_values if not value)
        language_evidence = (
            (language_match + 0.5 * language_unknown) / len(language_values) if language_values else 0.0
        )
        baseline_completeness = (
            sum(1 for channel_id in related_channels if baseline_ready.get(channel_id)) / len(related_channels)
            if related_channels else 0.0
        )
        temporal_history = 1.0 if _has_temporal_history(topic_key, content_format, captured) else 0.0
        confidence = (
            0.25 * _clamp(len(related) / 30.0)
            + 0.20 * baseline_completeness
            + 0.20
            + 0.15 * language_evidence
            + 0.10 * _clamp(len(related_channels) / 5.0)
            + 0.10 * temporal_history
        )
        scored = calculate_opportunity_score(
            demand=demand,
            supply_gap=supply_gap,
            newcomer_proof=newcomer_proof,
            demand_gate=demand_gate,
            confidence=confidence,
            approved=True,
            breakout_channels=len(breakout_channels),
            verified_videos=len(related),
            anchor_videos=len(anchors),
        )
        recent = [item["views_per_day"] for item in related if _age_days(item["published_at"]) <= 30]
        prior = [item["views_per_day"] for item in related if 30 < _age_days(item["published_at"]) <= 120]
        trend = classify_trend(
            recent, prior, newcomer_share=newcomer_share, top_three_share=top_three_share
        )
        label = " · ".join(terms[:3]).title()
        opportunity_id = hashlib.sha256(f"{scan['id']}|{topic_key}|{content_format}".encode()).hexdigest()[:32]
        opportunity = {
            "id": opportunity_id,
            "scanId": scan["id"],
            "topicKey": topic_key,
            "label": label,
            "summary": "",
            "contentFormat": content_format,
            "groupingSource": "deterministic_tfidf",
            **scored,
            "trend": trend,
            "breakdown": {
                "formulaVersion": FORMULA_VERSION,
                "signals": scored["components"],
                "demandGate": round(demand_gate * 100.0, 2),
                "breakoutChannels": len(breakout_channels),
                "strongBreakouts": sum(1 for item in cluster_breakouts if item.get("strong_breakout")),
                "anchorVideos": len(anchors),
                "baselineCompleteness": round(baseline_completeness * 100.0, 2),
                "languageEvidence": round(language_evidence * 100.0, 2),
                "topThreeViewShare": round(top_three_share * 100.0, 2),
                "newcomerShare": round(newcomer_share * 100.0, 2),
                "terms": terms,
                "rawEvidence": {"videoCount": len(related), "channelCount": len(related_channels)},
            },
            "sampleVideoCount": len(related),
            "sampleChannelCount": len(related_channels),
            "capturedAt": captured,
            "expiresAt": expires,
        }
        results.append((opportunity, _evidence_for_videos(related, channel_map, approved=True)))
    return sorted(
        results,
        key=lambda pair: (
            pair[0]["score"] is None,
            -float(pair[0]["score"] or 0),
            -int(pair[0]["sampleChannelCount"]),
            pair[0]["label"],
        ),
    )[:20]


def _analyze(scan: dict, videos: list[dict], channels: list[dict]) -> list[tuple[dict, list[dict]]]:
    channel_map = {item["channel_id"]: item for item in channels}
    if scan["analyticsMode"] != "approved" or not get_settings()["analyticsApproved"]:
        return _basic_opportunities(scan, videos, channel_map)
    return _approved_opportunities(scan, videos, channel_map)


def apply_ai_labels(
    opportunities: list[tuple[dict, list[dict]]], response_text: str
) -> tuple[list[tuple[dict, list[dict]]], int]:
    """Apply only display labels/summaries from a strictly validated AI response."""
    cleaned = str(response_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start < 0 or end <= start:
            return opportunities, 0
        try:
            payload = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            return opportunities, 0
    labels = payload.get("labels") if isinstance(payload, dict) else None
    if not isinstance(labels, list):
        return opportunities, 0
    allowed = {item[0]["id"] for item in opportunities}
    replacements: dict[str, tuple[str, str]] = {}
    for value in labels[:10]:
        if not isinstance(value, dict):
            continue
        opportunity_id = str(value.get("id") or "")
        label = re.sub(r"\s+", " ", str(value.get("label") or "")).strip()
        summary = re.sub(r"\s+", " ", str(value.get("summary") or "")).strip()
        if opportunity_id not in allowed or not 3 <= len(label) <= 80 or len(summary) > 240:
            continue
        replacements[opportunity_id] = (label, summary)
    updated: list[tuple[dict, list[dict]]] = []
    for opportunity, evidence in opportunities:
        value = dict(opportunity)
        replacement = replacements.get(value["id"])
        if replacement:
            value["label"], value["summary"] = replacement
        updated.append((value, evidence))
    return updated, len(replacements)


def _enrich_labels_with_chatgpt(
    opportunities: list[tuple[dict, list[dict]]], *, scan_id: str, deadline: float
) -> tuple[list[tuple[dict, list[dict]]], str]:
    settings = get_settings()
    bounded = opportunities[:10]
    if not bounded or not settings["analyticsApproved"] or not settings["aiLabelsEnabled"]:
        return opportunities, "disabled" if not settings["aiLabelsEnabled"] else "skipped"
    _check_runtime(scan_id, deadline)
    clusters = [
        {
            "id": opportunity["id"],
            "terms": list((opportunity.get("breakdown") or {}).get("terms") or [])[:8],
            "contentFormat": opportunity["contentFormat"],
            "videoCount": int(opportunity.get("sampleVideoCount") or 0),
            "channelCount": int(opportunity.get("sampleChannelCount") or 0),
        }
        for opportunity, _evidence in bounded
    ]
    prompt = (
        "Bạn chỉ đặt tên ngắn gọn và tóm tắt các cụm chủ đề YouTube dưới đây. "
        "Không tính điểm, không đổi id, không thêm/xóa cụm, không suy đoán doanh thu. "
        "Trả về đúng JSON: {\"labels\":[{\"id\":\"...\",\"label\":\"3-80 ký tự\","
        "\"summary\":\"tối đa 240 ký tự\"}]}. Dữ liệu:\n"
        + json.dumps(clusters, ensure_ascii=False, separators=(",", ":"))
    )
    last_error = ""
    for attempt in range(2):
        submitted = False
        page = None
        context = None
        try:
            _check_runtime(scan_id, deadline)
            from playwright.sync_api import sync_playwright
            from nexus_engine.services import chatgpt_worker

            remaining = max(10, min(120, int(deadline - time.monotonic())))
            with sync_playwright() as playwright:
                context = chatgpt_worker.launch_chatgpt_context(
                    playwright.chromium,
                    None,
                    wait_timeout=min(20.0, float(remaining)),
                    retry_interval=1.0,
                )
                page = context.new_page()
                page.goto(
                    chatgpt_worker.DEFAULT_CHATGPT_BOOTSTRAP_URL,
                    wait_until="domcontentloaded",
                    timeout=min(30_000, remaining * 1000),
                )

                def mark_submitted() -> None:
                    nonlocal submitted
                    submitted = True

                response = chatgpt_worker.send_prompt(
                    page,
                    prompt,
                    on_prompt_submitted=mark_submitted,
                    response_timeout_seconds=remaining,
                )
                enriched, applied = apply_ai_labels(opportunities, response)
                if applied:
                    return enriched, "complete"
                last_error = "invalid_response"
        except ScanCanceled:
            raise
        except Exception as exc:
            last_error = type(exc).__name__
            logger.info(
                "Niche v2 AI label attempt %s failed before fallback: %s",
                attempt + 1,
                security_logging.redact_sensitive(str(exc)),
            )
            if submitted:
                break
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
        if attempt == 0:
            _bounded_backoff(scan_id, deadline, 1.0)
    logger.info("Niche v2 retained deterministic labels (%s).", last_error or "unavailable")
    return opportunities, "deterministic_fallback"


def _run_pipeline(scan_id: str) -> None:
    pipeline_started = time.monotonic()
    deadline = pipeline_started + JOB_DEADLINE_SECONDS
    preflight_deadline = pipeline_started + PREFLIGHT_BUDGET_SECONDS
    discovery_deadline = min(
        deadline - FINALIZATION_RESERVE_SECONDS,
        preflight_deadline + DISCOVERY_BUDGET_SECONDS,
    )
    initial = get_scan(scan_id, include_opportunities=False, include_checkpoint=True)
    if not initial:
        with _active_lock:
            _active_scans.discard(scan_id)
        return
    job_id = str(initial["jobId"])
    try:
        scan = _check_runtime(scan_id, deadline)
        _update_scan(
            scan_id, status="running", stage="preflight", progress=5,
            started_at=scan.get("startedAt") or db.utc_now(), error="",
            failed_stage="", completion_kind="",
        )
        db.update_system_job(job_id, status="running", progress="Đang kiểm tra OAuth, proxy và GPM", error="")
        channel = db.get_youtube_channel(int(scan["channelId"]), include_tokens=True)
        if not channel:
            raise NicheV2Error("Không tìm thấy kênh YouTube đã chọn.")
        proxy = str(channel.get("gpm_proxy_info") or "")
        gpm_profile_id = str(channel.get("gpm_profile_id") or "").strip()
        if not parse_proxy_url(proxy) or not gpm_profile_id:
            raise NicheV2Error("Proxy hoặc GPM profile không hợp lệ; scan dừng fail-closed.")
        token = youtube_comments.access_token_for_channel(channel, _persist_refreshed_token, proxy=proxy)
        if time.monotonic() >= preflight_deadline:
            raise NicheV2Error(
                "Preflight vượt ngân sách 60 giây.",
                code="preflight_timeout",
                retryable=True,
                stage="preflight",
            )
        scan = _check_runtime(scan_id, deadline)
        _update_scan(scan_id, stage="source_discovery", progress=15)
        db.update_system_job(job_id, progress="Đang tìm market anchors và seed evidence")
        source_items, groups_by_video, source_records = _discover_sources(
            scan, token=token, proxy=proxy, deadline=discovery_deadline
        )
        if not source_items and not any(record.get("channelIds") for record in source_records):
            raise NicheV2Error("Không tìm thấy source video/channel phù hợp.")
        source_status = dict(scan.get("sourceStatus") or {})
        source_status["youtubeData"] = "partial" if _source_warnings(scan_id) else "complete"
        _update_scan(scan_id, stage="format_verification", progress=45, sourceStatus=source_status)
        db.update_system_job(job_id, progress="Đang xác minh Shorts/Long-form qua Radar")
        scan = _check_runtime(scan_id, deadline)
        unused_discovery = max(0.0, discovery_deadline - time.monotonic())
        verification_deadline = min(
            deadline - FINALIZATION_RESERVE_SECONDS,
            time.monotonic() + VERIFICATION_BUDGET_SECONDS + unused_discovery,
        )
        videos, channels, verification = _collect_verified_videos(
            scan, source_items, groups_by_video,
            token=token, proxy=proxy, gpm_profile_id=gpm_profile_id, deadline=deadline,
            verification_deadline=verification_deadline,
        )
        source_status["formatVerification"] = verification["formatVerification"]
        if not videos:
            raise NicheV2Error(
                "Không có video nào xác minh được đúng format; score không được suy đoán.",
                code="no_verified_format_evidence",
                retryable=True,
                stage="format_verification",
            )
        _persist_collection(scan, source_records, channels, videos)
        _update_scan(scan_id, stage="analysis", progress=80, sourceStatus=source_status)
        db.update_system_job(job_id, progress="Đang dựng evidence và opportunity")
        scan = _check_runtime(scan_id, deadline)
        opportunities = _analyze(scan, videos, channels)
        if scan["analyticsMode"] == "approved":
            opportunities, source_status["aiLabels"] = _enrich_labels_with_chatgpt(
                opportunities,
                scan_id=scan_id,
                deadline=deadline - PERSISTENCE_RESERVE_SECONDS,
            )
        else:
            source_status["aiLabels"] = "disabled_basic_mode"
        saved_ids: set[str] = set()
        for opportunity, evidence in opportunities:
            _check_runtime(scan_id, deadline)
            _save_opportunity(opportunity, evidence)
            saved_ids.add(str(opportunity["id"]))
        conn = _connect()
        if saved_ids:
            placeholders = ",".join("?" for _ in saved_ids)
            conn.execute(
                f"""
                DELETE FROM niche_v2_opportunities
                WHERE scan_id = ? AND id NOT IN ({placeholders})
                  AND shortlisted = 0 AND user_label = '' AND notes = '' AND handoff_json = '{{}}'
                """,
                (scan_id, *sorted(saved_ids)),
            )
        else:
            conn.execute(
                """
                DELETE FROM niche_v2_opportunities
                WHERE scan_id = ? AND shortlisted = 0 AND user_label = ''
                  AND notes = '' AND handoff_json = '{}'
                """,
                (scan_id,),
            )
        conn.commit()
        conn.close()
        finished = db.utc_now()
        completion_kind = "partial" if (
            any(value == "partial" for value in source_status.values())
            or bool(_source_warnings(scan_id))
        ) else "complete"
        _update_scan(
            scan_id, status="completed", stage="completed", progress=100,
            sourceStatus=source_status, finished_at=finished,
            failure_code="", failure_retryable=0, failed_stage="",
            completion_kind=completion_kind,
        )
        db.update_system_job(
            job_id, status="completed",
            progress=(
                "Niche Research v2 hoàn tất với dữ liệu partial"
                if completion_kind == "partial" else "Niche Research v2 hoàn tất"
            ),
            result_json={
                "scan_id": scan_id,
                "opportunity_count": len(opportunities),
                "completion_kind": completion_kind,
            },
            finished_at=finished,
        )
    except ScanCanceled:
        finished = db.utc_now()
        latest = get_scan(scan_id, include_opportunities=False) or {}
        source_status = dict(latest.get("sourceStatus") or {})
        for key, value in list(source_status.items()):
            if value == "pending":
                source_status[key] = "not_run"
        _update_scan(
            scan_id, status="cancelled", stage="cancelled", finished_at=finished,
            sourceStatus=source_status, failure_code="cancelled", failure_retryable=1,
            failed_stage=str(latest.get("failedStage") or latest.get("stage") or ""),
            completion_kind="",
        )
        db.update_system_job(job_id, status="canceled", progress="Đã hủy Niche Research v2", finished_at=finished)
    except Exception as exc:
        safe_error = security_logging.redact_sensitive(str(exc))
        finished = db.utc_now()
        latest = get_scan(scan_id, include_opportunities=False) or {}
        failed_stage = str(latest.get("stage") or "failed")
        source_status = dict(latest.get("sourceStatus") or {})
        stage_source = {
            "source_discovery": "youtubeData",
            "format_verification": "formatVerification",
            "analysis": "aiLabels",
        }.get(failed_stage)
        for key, value in list(source_status.items()):
            if value == "pending":
                source_status[key] = "failed" if key == stage_source else "not_run"
        failure_code = str(
            getattr(exc, "code", "")
            or (exc.reason if isinstance(exc, UpstreamAPIError) else type(exc).__name__)
        )
        retryable = bool(getattr(exc, "retryable", False))
        error_stage = str(getattr(exc, "stage", "") or failed_stage)
        _update_scan(
            scan_id, status="failed", stage="failed", error=safe_error, finished_at=finished,
            sourceStatus=source_status, failure_code=failure_code,
            failure_retryable=1 if retryable else 0,
            failed_stage=error_stage, completion_kind="",
        )
        db.update_system_job(
            job_id, status="error", progress="Niche Research v2 thất bại", error=safe_error, finished_at=finished
        )
    finally:
        try:
            _release_quota(scan_id)
        except Exception as exc:
            logger.warning("Failed to release niche v2 quota: %s", security_logging.redact_sensitive(str(exc)))
        with _active_lock:
            _active_scans.discard(scan_id)


def start_scan(scan_id: str, *, already_claimed: bool = False) -> bool:
    if not already_claimed:
        with _active_lock:
            if scan_id in _active_scans:
                return False
            _active_scans.add(scan_id)
    thread = threading.Thread(
        target=_run_pipeline,
        args=(scan_id,),
        name=f"niche-v2-{scan_id[:8]}",
        daemon=True,
    )
    thread.start()
    return True


def request_cancel(scan_id: str) -> dict:
    scan = get_scan(scan_id, include_opportunities=False)
    if not scan:
        raise NicheV2Error("Không tìm thấy scan.")
    if scan["status"] not in {"queued", "running", "cancelling"}:
        raise NicheV2Error("Chỉ có thể hủy scan đang queued/running.")
    _update_scan(
        scan_id,
        status="cancelling",
        stage="cancelling",
        failed_stage=str(scan.get("stage") or ""),
        cancel_requested=True,
    )
    db.update_system_job(str(scan["jobId"]), status="canceling", progress="Đang hủy Niche Research v2", cancel_requested=1)
    return get_scan(scan_id, include_opportunities=True) or {}


def resume_scan(scan_id: str) -> dict:
    scan = get_scan(scan_id, include_opportunities=False, include_checkpoint=True)
    if not scan:
        raise NicheV2Error("Không tìm thấy scan.")
    if scan["status"] not in {"paused", "failed", "cancelled"}:
        raise NicheV2Error("Chỉ có thể resume scan paused, failed hoặc cancelled.")
    if scan["status"] == "failed" and not scan.get("retryable"):
        raise NicheV2Error(
            "Scan thất bại do lỗi không thể Retry; hãy sửa preflight hoặc tạo scan mới.",
            code="scan_not_retryable",
            stage=str(scan.get("failedStage") or scan.get("stage") or ""),
        )
    if len(scan.get("formats") or []) != 1:
        raise NicheV2Error(
            "Scan hai-format cũ không còn được hỗ trợ.",
            code="legacy_multi_format_unsupported",
        )
    settings = get_settings()
    if scan.get("analyticsMode") == "approved" and not settings["analyticsApproved"]:
        raise NicheV2Error(
            "Approval analytics đã tắt; không thể Retry scan Approved.",
            code="approval_disabled",
            stage="preflight",
        )
    preflight = capabilities(int(scan["channelId"]))
    unavailable = [
        key for key in ("oauth", "proxy", "gpm", "youtubeData")
        if preflight[key]["status"] != "complete"
    ]
    if unavailable:
        raise NicheV2Error(
            f"Preflight chưa đạt: {', '.join(unavailable)}.",
            code="preflight_failed",
            stage="preflight",
        )
    _channel, credential_key = _quota_context(int(scan["channelId"]))
    with _active_lock:
        if scan_id in _active_scans:
            raise NicheV2Error("Scan này đang chạy; không thể reserve Retry lần nữa.")
        _active_scans.add(scan_id)
    reservation = _estimated_reservation(scan["mode"], scan.get("seeds") or [])
    reserved = False
    previous_source_status = dict(scan.get("sourceStatus") or {})
    previous_job_status = {
        "failed": "error",
        "paused": "paused",
        "cancelled": "cancelled",
    }.get(str(scan.get("status") or ""), "paused")
    conn = _connect()
    previous_warning_rows = [
        dict(row)
        for row in conn.execute(
            """
            SELECT source_type, source_key, status, payload_json
            FROM niche_v2_sources
            WHERE scan_id = ? AND status IN ('unavailable', 'unknown', 'failed')
            """,
            (scan_id,),
        ).fetchall()
    ]
    conn.close()
    try:
        _reserve_quota(credential_key, reservation)
        reserved = True
        source_status = {
            "youtubeData": "pending",
            "formatVerification": "pending",
            "aiLabels": "pending" if scan.get("analyticsMode") == "approved" else "disabled_basic_mode",
        }
        _update_scan(
            scan_id, status="queued", stage="resume", progress=0, cancel_requested=False,
            error="", finished_at="", quota_reserved=reservation,
            quota_credential_key=credential_key, failure_code="", failure_retryable=0,
            failed_stage="", completion_kind="", sourceStatus=source_status,
        )
        conn = _connect()
        conn.execute(
            "DELETE FROM niche_v2_sources WHERE scan_id = ? AND status IN ('unavailable', 'unknown', 'failed')",
            (scan_id,),
        )
        conn.commit()
        conn.close()
        db.update_system_job(
            str(scan["jobId"]), status="queued", progress="Đang tiếp tục Niche Research v2",
            error="", finished_at="", cancel_requested=0,
        )
        start_scan(scan_id, already_claimed=True)
    except Exception:
        if reserved:
            period = _quota_period()
            conn = _connect()
            conn.execute(
                """
                UPDATE niche_v2_credential_quota_ledger
                SET reserved_units = MAX(0, reserved_units - ?), updated_at = ?
                WHERE period_key = ? AND credential_key = ?
                """,
                (reservation, db.utc_now(), period, credential_key),
            )
            conn.execute(
                "UPDATE niche_v2_scans SET quota_reserved = 0, updated_at = ? WHERE id = ?",
                (db.utc_now(), scan_id),
            )
            conn.commit()
            conn.close()
        _update_scan(
            scan_id,
            status=scan["status"],
            stage=scan["stage"],
            progress=scan["progress"],
            cancel_requested=False,
            error=scan.get("error") or "",
            finished_at=scan.get("finishedAt") or "",
            failure_code=scan.get("failureCode") or "",
            failure_retryable=1 if scan.get("retryable") else 0,
            failed_stage=scan.get("failedStage") or "",
            completion_kind=scan.get("completionKind") or "",
            sourceStatus=previous_source_status,
        )
        restore_conn: sqlite3.Connection | None = None
        try:
            restore_conn = _connect()
            restore_conn.execute(
                "DELETE FROM niche_v2_sources WHERE scan_id = ? AND status IN ('unavailable', 'unknown', 'failed')",
                (scan_id,),
            )
            for row in previous_warning_rows:
                restore_conn.execute(
                    """
                    INSERT INTO niche_v2_sources
                        (scan_id, source_type, source_key, status, payload_json, captured_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        scan_id,
                        row["source_type"],
                        row["source_key"],
                        row["status"],
                        row["payload_json"],
                        db.utc_now(),
                        _iso_after(days=EVIDENCE_TTL_DAYS),
                    ),
                )
            restore_conn.commit()
        except Exception as rollback_exc:
            logger.warning(
                "Failed to restore niche v2 source warnings after retry rollback: %s",
                security_logging.redact_sensitive(str(rollback_exc)),
            )
        finally:
            if restore_conn is not None:
                restore_conn.close()
        try:
            db.update_system_job(
                str(scan["jobId"]),
                status=previous_job_status,
                progress="Niche Research v2 chưa được chạy lại",
                error=scan.get("error") or "",
                finished_at=scan.get("finishedAt") or "",
                cancel_requested=0,
            )
        except Exception as rollback_exc:
            logger.warning(
                "Failed to restore niche v2 system job after retry rollback: %s",
                security_logging.redact_sensitive(str(rollback_exc)),
            )
        with _active_lock:
            _active_scans.discard(scan_id)
        raise
    return get_scan(scan_id, include_opportunities=True) or {}


def pause_interrupted_scans() -> int:
    now = db.utc_now()
    conn = _connect()
    cursor = conn.execute(
        """
        UPDATE niche_v2_scans
        SET status = 'paused', stage = 'paused', error = 'Ứng dụng đã dừng; bấm Resume để tiếp tục.',
            cancel_requested = 0, updated_at = ?
        WHERE status IN ('queued', 'running', 'cancelling')
        """,
        (now,),
    )
    conn.execute(
        """
        UPDATE system_jobs
        SET status = 'paused', progress = 'Niche Research v2 bị gián đoạn; chờ người dùng Resume',
            cancel_requested = 0, updated_at = ?
        WHERE job_type = 'niche_research_v2' AND status IN ('queued', 'running', 'canceling')
        """,
        (now,),
    )
    rows = conn.execute("SELECT id FROM niche_v2_scans WHERE status = 'paused' AND quota_reserved > 0").fetchall()
    conn.commit()
    conn.close()
    for row in rows:
        _release_quota(str(row["id"]))
    return int(cursor.rowcount)


def handoff_opportunity(
    opportunity_id: str,
    *,
    channel_ids: list[str],
    prompt_version: str,
    target_youtube_channel_id: int,
) -> dict:
    opportunity = get_opportunity(opportunity_id, include_evidence=True)
    if not opportunity:
        raise NicheV2Error("Không tìm thấy opportunity.")
    allowed: dict[str, dict] = {}
    for item in opportunity.get("evidence") or []:
        channel_id = str(item.get("channelId") or "")
        if channel_id:
            allowed.setdefault(channel_id, item)
            if item.get("evidenceType") == "channel":
                allowed[channel_id] = item
    requested = list(dict.fromkeys(str(value).strip() for value in channel_ids if str(value).strip()))
    if not 1 <= len(requested) <= 5:
        raise NicheV2Error("Handoff cần chọn từ 1 đến 5 evidence channels.")
    if any(channel_id not in allowed for channel_id in requested):
        raise NicheV2Error("Handoff chứa channel không thuộc evidence.")
    result = {"created": [], "alreadyExists": [], "failed": []}
    for youtube_channel_id in requested:
        evidence = allowed[youtube_channel_id]
        try:
            payload = evidence.get("payload") or {}
            competitor = db.upsert_competitor_channel(
                channel_id=youtube_channel_id,
                canonical_url=f"https://www.youtube.com/channel/{youtube_channel_id}",
                title=str(payload.get("channelTitle") or evidence.get("title") or youtube_channel_id),
            )
            rule = db.create_competitor_watch_rule(
                competitor_channel_id=int(competitor["id"]),
                prompt_version=prompt_version,
                target_youtube_channel_id=int(target_youtube_channel_id),
                status="paused",
                content_format=str(opportunity["contentFormat"]),
                dispatch_mode="monitor_only",
            )
            result["created"].append(rule)
        except Exception as exc:
            if "UNIQUE constraint failed" in str(exc):
                result["alreadyExists"].append(youtube_channel_id)
            else:
                result["failed"].append(
                    {"channelId": youtube_channel_id, "error": security_logging.redact_sensitive(str(exc))}
                )
    conn = _connect()
    conn.execute(
        "UPDATE niche_v2_opportunities SET handoff_json = ?, updated_at = ? WHERE id = ?",
        (
            json.dumps(
                {
                    "createdRuleIds": [item.get("id") for item in result["created"] if item.get("id")],
                    "alreadyExists": result["alreadyExists"], "failed": result["failed"],
                    "promptVersion": prompt_version, "targetYoutubeChannelId": target_youtube_channel_id,
                    "createdAt": db.utc_now(),
                },
                ensure_ascii=False,
            ),
            db.utc_now(), opportunity_id,
        ),
    )
    conn.commit()
    conn.close()
    return result
